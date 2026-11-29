"""Authentication for Garmin Dive: ha-garmin wrapper + DIVE audience exchange + token refresh."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from ha_garmin import GarminAuth, GarminMFARequired

from .api import GarminDiveTokenRefreshError
from .const import TOKEN_REFRESH_SKEW_SECONDS

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .api import GarminDiveClient


def _chmod_user_only(path: str) -> None:
    """chmod 0o600 — owner-only read/write."""
    os.chmod(path, 0o600)


MfaProvider = Callable[[], Awaitable[str]]
TokenListener = Callable[[dict[str, Any]], None]


class GarminDiveAuthExpired(Exception):
    """The DIVE token pair is dead and could not be recovered.

    Raised when the stored DIVE refresh token is rejected *and* the persisted
    ha-garmin Connect session cannot mint a replacement. The integration must
    surface this as ``ConfigEntryAuthFailed`` so Home Assistant starts the
    reauth flow rather than retrying a credential that will never work.
    """


class GarminDiveAuth:
    """Holds an ha-garmin session + a separately-managed DIVE-scoped token pair."""

    def __init__(self, *, ha_auth: GarminAuth, api: GarminDiveClient) -> None:
        self._ha = ha_auth
        self._api = api
        self._dive_access_token: str | None = None
        self._dive_refresh_token: str | None = None
        self._dive_expires_at: float = 0.0
        self._profile_id: int | None = None
        self._profile_display_name: str | None = None
        self._session_path: str | None = None
        self._refresh_lock: asyncio.Lock | None = None
        # Invoked with serialize() output whenever the DIVE token pair changes,
        # so the caller can persist rotated tokens back to entry.data. Garmin
        # rotates the refresh token on every refresh; without this, a restart
        # reloads a stale token and setup fails with HTTP 400.
        self._token_listener: TokenListener | None = None

    def set_token_listener(self, listener: TokenListener | None) -> None:
        """Register a callback fired after every DIVE token change."""
        self._token_listener = listener

    # --- Login / MFA --------------------------------------------------------

    async def login(
        self,
        *,
        email: str,
        password: str,
        mfa_provider: MfaProvider | None = None,
    ) -> dict[str, Any]:
        """Run ha-garmin login, handle MFA, exchange to DIVE scope, fetch profile."""
        try:
            await self._ha.login(email, password)
        except GarminMFARequired:
            if mfa_provider is None:
                await self._ha.cancel_mfa()
                raise
            try:
                code = await mfa_provider()
            except BaseException:
                # The flow was abandoned (or cancelled) while waiting for the
                # code: release the login session ha-garmin holds open for MFA.
                await self._ha.cancel_mfa()
                raise
            await self._ha.complete_mfa(code)

        connect_token = self._ha.di_token  # Connect-API bearer
        assert connect_token is not None, "ha-garmin login completed without setting di_token"
        token_resp = await self._api.exchange_dive_audience(connect_bearer=connect_token)
        self._apply_dive_token(token_resp)

        profile = await self._api.get_social_profile(connect_bearer=connect_token)
        self._profile_id = int(profile["profileId"])
        self._profile_display_name = profile.get("displayName") or profile.get("fullName")

        return profile

    # --- Token access -------------------------------------------------------

    async def get_dive_token(self) -> str:
        """Return a Dive bearer, refreshing if within the skew window."""
        if (
            self._dive_access_token
            and self._dive_expires_at - time.time() > TOKEN_REFRESH_SKEW_SECONDS
        ):
            return self._dive_access_token
        return await self._refresh()

    async def _refresh(self) -> str:
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        async with self._refresh_lock:
            # Re-check inside the lock: a concurrent caller may have just refreshed.
            if (
                self._dive_access_token
                and self._dive_expires_at - time.time() > TOKEN_REFRESH_SKEW_SECONDS
            ):
                return self._dive_access_token
            if not self._dive_refresh_token:
                # No usable refresh token — fall straight through to the
                # Connect-session re-exchange rather than dead-ending.
                token_resp = await self._reexchange_via_connect()
            else:
                try:
                    token_resp = await self._api.refresh_dive_token(
                        refresh_token=self._dive_refresh_token
                    )
                except GarminDiveTokenRefreshError as err:
                    if not err.is_invalid_grant:
                        # Transient (e.g. 5xx) — let the coordinator retry
                        # with the existing refresh token still intact.
                        raise
                    # Dead/rotated DIVE refresh token: try to mint a new one
                    # from the still-valid persisted Connect session before
                    # forcing the user to reauthenticate.
                    token_resp = await self._reexchange_via_connect()
            self._apply_dive_token(token_resp)
            assert self._dive_access_token is not None
            return self._dive_access_token

    async def _reexchange_via_connect(self) -> dict[str, Any]:
        """Re-mint a DIVE token from the persisted ha-garmin Connect session.

        This is the same audience exchange ``login()`` performs, but driven by
        the saved Connect refresh token instead of a fresh password login. If
        the Connect session is also dead, there is nothing left to do but ask
        the user to reauthenticate.
        """
        with contextlib.suppress(Exception):
            await self._ha.refresh_session()
        connect_token = self._ha.di_token
        if not connect_token:
            raise GarminDiveAuthExpired(
                "DIVE refresh token rejected and the stored Garmin Connect "
                "session is no longer valid; reauthentication required"
            )
        try:
            return await self._api.exchange_dive_audience(connect_bearer=connect_token)
        except Exception as err:
            raise GarminDiveAuthExpired(
                "DIVE refresh token rejected and the Connect audience "
                "exchange failed; reauthentication required"
            ) from err

    def _apply_dive_token(self, resp: dict[str, Any]) -> None:
        self._dive_access_token = resp["access_token"]
        # Per RFC 6749 §6 the refresh response MAY omit refresh_token (no rotation).
        # Preserve the existing one in that case.
        new_refresh = resp.get("refresh_token")
        if new_refresh:
            self._dive_refresh_token = new_refresh
        self._dive_expires_at = time.time() + int(resp["expires_in"])
        # Persist the (possibly rotated) token pair so a later restart doesn't
        # reload a refresh token Garmin has already invalidated.
        if self._token_listener is not None:
            self._token_listener(self.serialize())

    # --- Persistence --------------------------------------------------------

    async def save_ha_garmin_session(self, hass: HomeAssistant, session_path: str) -> None:
        """Persist the upstream ha-garmin session JSON to ``session_path``.

        Tightens the file mode to 0o600 after the upstream library writes,
        because the upstream library does not chmod and the default umask
        leaves the OAuth tokens world-readable on shared HA configs.
        """
        await hass.async_add_executor_job(self._ha.save_session, session_path)
        await hass.async_add_executor_job(_chmod_user_only, session_path)
        self._session_path = session_path

    async def load_ha_garmin_session(self, hass: HomeAssistant, session_path: str) -> bool:
        """Load a previously saved ha-garmin session. Returns True on success."""
        ok = await hass.async_add_executor_job(self._ha.load_session, session_path)
        if ok:
            self._session_path = session_path
        return bool(ok)

    def serialize(self) -> dict[str, Any]:
        """Return a JSON-friendly dict suitable for storing in `entry.data`."""
        return {
            "dive_access_token": self._dive_access_token,
            "dive_refresh_token": self._dive_refresh_token,
            "dive_expires_at": self._dive_expires_at,
            "profile_id": self._profile_id,
            "profile_display_name": self._profile_display_name,
            "session_path": self._session_path,
        }

    @classmethod
    def from_entry_data(
        cls,
        data: dict[str, Any],
        *,
        ha_auth: GarminAuth,
        api: GarminDiveClient,
    ) -> GarminDiveAuth:
        auth = cls(ha_auth=ha_auth, api=api)
        auth._dive_access_token = data.get("dive_access_token")
        auth._dive_refresh_token = data.get("dive_refresh_token")
        auth._dive_expires_at = float(data.get("dive_expires_at") or 0)
        auth._profile_id = data.get("profile_id")
        auth._profile_display_name = data.get("profile_display_name")
        auth._session_path = data.get("session_path")
        return auth

    @property
    def profile_id(self) -> int | None:
        return self._profile_id

    @property
    def profile_display_name(self) -> str | None:
        return self._profile_display_name

    @property
    def session_path(self) -> str | None:
        return self._session_path
