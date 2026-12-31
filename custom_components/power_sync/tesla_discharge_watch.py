"""Notify when a confirmed Tesla force discharge never discharges the battery."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
NO_DISCHARGE_DELAY = timedelta(minutes=5)
_MIN_DISCHARGE_KW = 0.1
# Readings this soon can still show the battery serving the home before the force.
_SETTLING = timedelta(minutes=1)
_EMPTY_SOC_PERCENT = 2.0
_TITLE = "Force Discharge Not Working"
_MESSAGE = (
    "Tesla confirmed the force discharge, but your Powerwall has not "
    "discharged for 5 minutes. Check the mode in the Tesla app. Selecting it "
    "again there may start the discharge. PowerSync has not re-sent the command."
)


def update_no_discharge_alert(
    hass, entry_id: str, battery_kw: float | None, soc: float | None,
    sampled_at: datetime,
) -> None:
    """Alert once per confirmed tariff discharge that never starts.

    Only watches the start: once the battery has discharged, a later stop can
    be normal (reserve reached). Notifies only; it never sends a command.
    """
    domain = hass.data.get(DOMAIN, {})
    state = (domain.get(entry_id) or {}).get("force_discharge_state") or {}
    watches = domain.setdefault("_tesla_no_discharge_watch", {})
    watch = watches.get(entry_id)
    confirmed_at = state.get("tariff_confirmed_at")
    running = (
        state.get("active") is True
        and confirmed_at is not None
        and not state.get("powerwall_local_dispatch")
        and not state.get("native_tariff_force")
    )
    if not running or (watch and watch["confirmed_at"] != confirmed_at):
        if watch:
            _dismiss(hass, entry_id, watch)
            watches.pop(entry_id, None)
        watch = None
    if (
        not running
        or battery_kw is None
        # A tariff refresh is awaiting readback; keep the watch as it is.
        or state.get("command_status") != "accepted"
        or sampled_at < confirmed_at + _SETTLING
    ):
        return
    if watch is None:
        watch = watches[entry_id] = {
            "confirmed_at": confirmed_at, "discharged": False, "alerted": False,
        }
    if watch["discharged"]:
        return
    if battery_kw >= _MIN_DISCHARGE_KW:
        watch["discharged"] = True
        _dismiss(hass, entry_id, watch)
        return
    if (
        watch["alerted"]
        or sampled_at - confirmed_at < NO_DISCHARGE_DELAY
        or (soc is not None and soc <= _EMPTY_SOC_PERCENT)
    ):
        return
    watch["alerted"] = True
    _LOGGER.warning(
        "Tesla confirmed the force discharge but the battery has not discharged "
        "for %d min (battery %.2f kW)",
        int((sampled_at - confirmed_at).total_seconds() // 60), battery_kw,
    )
    try:
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass, _MESSAGE, title=_TITLE, notification_id=_notification_id(entry_id))
    except Exception:
        _LOGGER.exception("Could not create no-discharge notification")

    async def push():
        try:
            from .automations.actions import _send_expo_push

            await asyncio.wait_for(_send_expo_push(
                hass, _TITLE, _MESSAGE, notification_type="force_discharge_idle"), timeout=20)
        except Exception:
            _LOGGER.exception("Could not send no-discharge push notification")

    if domain.get("push_tokens"):
        pending = push()
        try:
            hass.async_create_task(pending)
        except Exception:
            pending.close()
            _LOGGER.exception("Could not schedule no-discharge push notification")


def _notification_id(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_force_discharge_idle"


def _dismiss(hass, entry_id: str, watch: dict) -> None:
    if not watch["alerted"]:
        return
    try:
        from homeassistant.components import persistent_notification

        persistent_notification.async_dismiss(hass, _notification_id(entry_id))
    except Exception:
        _LOGGER.exception("Could not clear no-discharge notification")
