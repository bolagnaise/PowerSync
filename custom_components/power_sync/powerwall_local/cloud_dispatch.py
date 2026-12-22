"""Battery dispatch through Tesla's cloud when the gateway refuses it locally.

Powerwall firmware 27.2.0 refuses PowerSync's signed battery dispatch over the
LAN ("authorized client: operation 1770 not granted"). The same signed command
is obeyed when Tesla's cloud relays it through the Fleet ``device_command``
endpoint, provided Remote Service Access is on in the Tesla app (Powerwall >
Settings > Manage Access). This route is only for optimiser subscribers.

PowerSync turns Remote Service Access on by itself: before the first cloud
dispatch it opens a short access window with the gateway's signed
``configure_remote_service`` command (local first, then through Tesla's
cloud), and closes it again once the battery is handed back. A window the
owner opened in the Tesla app is left alone.

When the cloud route is refused anyway, PowerSync uses Tariff, tells the user
how to turn access on, and tries the cloud again later.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any, Awaitable, Callable


_LOGGER = logging.getLogger(__name__)

# Tesla's cloud adds seconds of latency compared with the LAN's 12 s.
CLOUD_SIGNATURE_TTL_SECONDS = 30
# Cloud dispatches are checked less often than LAN ones, and an unchanged
# command is re-sent only as its lease runs down, to keep Tesla cloud calls low.
CLOUD_LEASE_SECONDS = 120
CLOUD_RENEW_SECONDS = 30
# After a cloud refusal (Remote Service Access off), try again after this long.
CLOUD_REFUSED_RETRY_SECONDS = 3600
# Remote Service Access window PowerSync opens for cloud dispatch. Long enough
# for a typical export or charge window; renewed while dispatch continues.
REMOTE_SERVICE_WINDOW_SECONDS = 1800
# Reopen when less than this is left, so a lease never outlives the window.
REMOTE_SERVICE_RENEW_MARGIN_SECONDS = 300
# When the gateway doesn't report the expiry, ours is estimated; allow for that.
_OWN_EXPIRY_TOLERANCE_SECONDS = 90
# The subscription check is cheap but runs on every route decision.
_ENTITLEMENT_CACHE_SECONDS = 60

RUNTIME_KEY = "powerwall_cloud_dispatch_relay"
REMOTE_ACCESS_ISSUE_PREFIX = "powerwall_remote_service_access_off"


class CloudDispatchRelay:
    """Route state for one paired gateway.

    ``entitled`` says whether this entry may use the cloud route (optimiser
    subscription and Fleet credentials). ``send`` relays signed bytes through
    the site control fence and returns (HTTP status, body text).
    """

    def __init__(self, *, entitled: Callable[[], bool],
                 send: Callable[[bytes], Awaitable[tuple[int | None, str]]],
                 monotonic: Callable[[], float] = time.monotonic,
                 remote_service_state: Callable[[], tuple[bool, float | None] | None] | None = None,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self._entitled = entitled
        self._send = send
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        # Latest gateway reading of Remote Service Access: (enabled, expiry
        # epoch seconds or None), or None when unknown.
        self._remote_service_state = remote_service_state
        # Wall-clock end of the access window PowerSync opened, if any.
        self.remote_service_open_until: float | None = None
        # Expiries of windows PowerSync opened recently. A gateway reading with
        # one of these is ours (perhaps a poll from before we closed it), not
        # a window the owner opened.
        self._own_expiries: list[float] = []
        self._entitled_cache: tuple[float, bool] | None = None
        # Set once the gateway refuses a local dispatch as not permitted.
        self.local_refused = False
        self.refused_until: float | None = None
        # True when the gateway itself refused the cloud route (Remote
        # Service Access off), not when the relay failed on the way.
        self.remote_access_refused = False

    def entitled(self) -> bool:
        now = self._monotonic()
        cached = self._entitled_cache
        if cached is not None and now - cached[0] < _ENTITLEMENT_CACHE_SECONDS:
            return cached[1]
        try:
            allowed = self._entitled() is True
        except Exception:  # noqa: BLE001 - an unknown subscription is not one
            _LOGGER.debug("Could not check cloud dispatch entitlement", exc_info=True)
            allowed = False
        self._entitled_cache = (now, allowed)
        return allowed

    def cloud_refused(self) -> bool:
        return self.refused_until is not None and self._monotonic() < self.refused_until

    def available(self) -> bool:
        """True while a dispatch refused locally may be sent through the cloud."""
        return not self.cloud_refused() and self.entitled()

    def active(self) -> bool:
        """True while dispatch goes through the cloud rather than the LAN."""
        return self.local_refused and self.available()

    def note_cloud_refused(self, *, remote_access: bool = False) -> None:
        self.refused_until = self._monotonic() + CLOUD_REFUSED_RETRY_SECONDS
        self.remote_access_refused = remote_access
        if remote_access:
            # The window we thought was open is not (closed in the Tesla app,
            # or it never opened): open it again next time.
            self.remote_service_open_until = None

    def remote_service_needed(self) -> bool:
        """True when an access window must be opened before a cloud dispatch."""
        now = self._wall_clock()
        if self._owner_window_open(now):
            # The owner opened or extended a window: use it, and never renew
            # (shorten) or close it as if it were ours.
            self.remote_service_open_until = None
            return False
        return (self.remote_service_open_until is None
                or self.remote_service_open_until - now <= REMOTE_SERVICE_RENEW_MARGIN_SECONDS)

    def _owner_window(self) -> tuple[bool, float | None]:
        """(open, expiry) of a window the owner opened, from the latest reading."""
        if self._remote_service_state is None:
            return False, None
        try:
            state = self._remote_service_state()
        except Exception:  # noqa: BLE001 - an unknown reading is not an open window
            return False, None
        if not state or state[0] is not True:
            return False, None
        expiry = state[1]
        if expiry is not None and self._is_own_expiry(expiry):
            return False, None
        return True, expiry

    def _is_own_expiry(self, expiry: float) -> bool:
        return any(abs(expiry - own) <= _OWN_EXPIRY_TOLERANCE_SECONDS for own in self._own_expiries)

    def _owner_window_open(self, now: float) -> bool:
        """The owner turned access on in the Tesla app, with time to spare."""
        open_, expiry = self._owner_window()
        return open_ and (expiry is None or expiry - now > REMOTE_SERVICE_RENEW_MARGIN_SECONDS)

    def note_remote_service_opened(self, expiry: float | None) -> None:
        self.remote_service_open_until = (
            expiry if expiry is not None else self._wall_clock() + REMOTE_SERVICE_WINDOW_SECONDS)
        self._own_expiries = (self._own_expiries + [self.remote_service_open_until])[-4:]

    def note_remote_service_closed(self) -> None:
        self.remote_service_open_until = None

    def may_close_remote_service(self) -> bool:
        """PowerSync opened the window, and the owner hasn't extended or replaced it since."""
        if self.remote_service_open_until is None:
            return False
        if self._owner_window()[0]:
            # The owner's own window now: leave it, and forget ours.
            self.remote_service_open_until = None
            return False
        return True

    @property
    def remote_service_opened_by_powersync(self) -> bool:
        return self.remote_service_open_until is not None

    def note_cloud_accepted(self) -> None:
        self.refused_until = None
        self.remote_access_refused = False

    async def send(self, signed: bytes, *, before_send: Callable[[], None] | None = None
                   ) -> tuple[int | None, str]:
        return await self._send(signed, before_send=before_send)


def envelope_from_reply(status: int | None, text: str) -> bytes | None:
    """The gateway's MessageEnvelope bytes from a ``device_command`` reply."""
    if status != 200:
        return None
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        return None
    response = body.get("response") if isinstance(body, dict) else None
    encoded = response.get("message_envelope_as_bytes") if isinstance(response, dict) else None
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return None


def remote_service_state_from_dcq(dcq: Any) -> tuple[bool, float | None] | None:
    """(enabled, expiry epoch) from DeviceControllerQuery ``system.supportMode``."""
    try:
        remote = dcq["system"]["supportMode"]["remoteService"]
    except (KeyError, TypeError):
        return None
    if not isinstance(remote, dict) or not isinstance(remote.get("isEnabled"), bool):
        return None
    expiry = remote.get("expiryTime")
    parsed: float | None = None
    if isinstance(expiry, (int, float)) and not isinstance(expiry, bool) and expiry > 0:
        parsed = float(expiry)
    elif isinstance(expiry, str) and expiry:
        from datetime import datetime
        try:
            parsed = datetime.fromisoformat(expiry.replace("Z", "+00:00")).timestamp()
        except ValueError:
            parsed = None
    return remote["isEnabled"], parsed


def relay_for(runtime: Any) -> CloudDispatchRelay | None:
    relay = runtime.get(RUNTIME_KEY) if isinstance(runtime, dict) else None
    return relay if isinstance(relay, CloudDispatchRelay) else None


def remote_access_issue_id(entry_id: str) -> str:
    return f"{REMOTE_ACCESS_ISSUE_PREFIX}_{entry_id}"


def async_raise_remote_access_notice(hass, entry_id: str) -> None:
    from homeassistant.helpers import issue_registry as ir

    from ..const import DOMAIN

    ir.async_create_issue(
        hass, DOMAIN, remote_access_issue_id(entry_id),
        data={"entry_id": entry_id}, is_fixable=False, is_persistent=False,
        severity=ir.IssueSeverity.WARNING, translation_key=REMOTE_ACCESS_ISSUE_PREFIX)


def async_clear_remote_access_notice(hass, entry_id: str) -> None:
    from homeassistant.helpers import issue_registry as ir

    from ..const import DOMAIN

    ir.async_delete_issue(hass, DOMAIN, remote_access_issue_id(entry_id))
