"""Repairs notice for a gateway that refuses local battery control.

Powerwall firmware 27.2.0 accepts PowerSync's local key for monitoring but
refuses local battery commands ("authorized client: operation 1770 not
granted"). Re-pairing does not help. Tell the user what PowerSync does about it
instead of leaving them to find refusals in the log.
"""
from __future__ import annotations

import logging

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ISSUE_PREFIX = "powerwall_local_control_refused"


def issue_id(entry_id: str) -> str:
    return f"{ISSUE_PREFIX}_{entry_id}"


def async_raise_refusal_notice(hass, entry_id: str, method: str, firmware: str | None = None) -> None:
    """Show why local control stopped; ``method`` is the Preferred battery control.

    The notice is persistent. The hold itself is recorded separately
    (``async_record_refusal``). On Local V1R the notice offers to switch
    Preferred battery control to Automatic.
    """
    from homeassistant.helpers import issue_registry as ir

    from .cloud_dispatch import async_raise_remote_access_notice, relay_for

    data = getattr(hass, "data", None)
    relay = relay_for(data.get(DOMAIN, {}).get(entry_id) if isinstance(data, dict) else None)
    if relay is not None and relay.remote_access_refused and relay.cloud_refused():
        # Optimiser subscriber whose Powerwall refused Tesla's cloud route too:
        # Remote Service Access is off. That is the one thing to fix.
        _LOGGER.warning(
            "Powerwall refused battery control both locally and through Tesla's cloud; Remote "
            "Service Access is probably off in the Tesla app. PowerSync uses Tariff and tries "
            "Tesla's cloud again within the hour")
        ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
        async_raise_remote_access_notice(hass, entry_id)
        return

    local = method == "local"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry_id),
        data={"entry_id": entry_id, "firmware": firmware or ""},
        is_fixable=local,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=(f"{ISSUE_PREFIX}_local" if local else ISSUE_PREFIX),
    )


STORE_KEY = f"{DOMAIN}.local_control_refusal"


def _store(hass):
    from homeassistant.helpers.storage import Store

    return Store(hass, 1, STORE_KEY)


async def async_load_refusal(hass, entry_id: str) -> tuple[str, float | None] | None:
    """Refusal recorded before a restart, as (firmware, expiry).

    ``firmware`` is "" when the version was unknown; such a refusal carries a
    wall-clock ``expiry`` so a restart cannot extend the one-day hold. Returns
    None when no refusal is recorded. Kept apart from the Repairs issue, which
    the Switch to Automatic fix deletes.
    """
    data = await _store(hass).async_load()
    record = data.get(entry_id) if isinstance(data, dict) else None
    if not isinstance(record, dict):
        return None
    firmware = record.get("firmware")
    until = record.get("until")
    return (firmware if isinstance(firmware, str) else "",
            float(until) if type(until) in (int, float) else None)


async def async_record_refusal(hass, entry_id: str, firmware: str | None) -> None:
    import time

    from .control_method import LOCAL_REFUSED_SECONDS

    store = _store(hass)
    data = await store.async_load()
    data = dict(data) if isinstance(data, dict) else {}
    record = {"firmware": firmware or ""}
    if not firmware:
        record["until"] = time.time() + LOCAL_REFUSED_SECONDS
    data[entry_id] = record
    await store.async_save(data)


async def async_forget_refusal(hass, entry_id: str) -> None:
    store = _store(hass)
    data = await store.async_load()
    if isinstance(data, dict) and entry_id in data:
        data = dict(data)
        data.pop(entry_id)
        await store.async_save(data)


def async_clear_refusal_notice(hass, entry_id: str) -> None:
    from homeassistant.helpers import issue_registry as ir

    from .cloud_dispatch import async_clear_remote_access_notice

    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
    async_clear_remote_access_notice(hass, entry_id)
