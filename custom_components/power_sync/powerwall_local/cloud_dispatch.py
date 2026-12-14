"""Battery dispatch through Tesla's cloud when the gateway refuses it locally.

Powerwall firmware 27.2.0 refuses PowerSync's signed battery dispatch over the
LAN ("authorized client: operation 1770 not granted"). The same signed command
is obeyed when Tesla's cloud relays it through the Fleet ``device_command``
endpoint, provided Remote Service Access is on in the Tesla app (Powerwall >
Settings > Manage Access). This route is only for optimiser subscribers.

When the cloud route is refused too, Remote Service Access is off. PowerSync
then uses Tariff, tells the user how to turn access on, and tries the cloud
again later.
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
# Longer leases and renewals keep the number of cloud calls down
# (about two a minute instead of six).
CLOUD_LEASE_SECONDS = 90
CLOUD_RENEW_SECONDS = 30
# After a cloud refusal (Remote Service Access off), try again after this long.
CLOUD_REFUSED_RETRY_SECONDS = 3600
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
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._entitled = entitled
        self._send = send
        self._monotonic = monotonic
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
