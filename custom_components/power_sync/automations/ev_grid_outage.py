"""Hold PowerSync's automatic EV charging while a Powerwall is in a grid outage.

A car started by a schedule can empty the Powerwall and black out the house
(Discord #480). Scheduled, Price-Level and Smart Schedule therefore neither
start nor continue a charge while the Powerwall is off-grid. Manual charging,
Solar Surplus and charges started outside PowerSync are not touched, unless the
owner of the site turns on the separate option to stop all car charging.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from ..const import (
    CONF_EV_PAUSE_DURING_GRID_OUTAGE,
    CONF_EV_STOP_ALL_DURING_GRID_OUTAGE,
    CONF_MONITORING_MODE,
    DEFAULT_EV_PAUSE_DURING_GRID_OUTAGE,
    DEFAULT_EV_STOP_ALL_DURING_GRID_OUTAGE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

GRID_OUTAGE_REASON = "Grid outage: the Powerwall is off-grid, automatic car charging is paused"
# Owner families whose sessions this hold covers.
GRID_OUTAGE_OWNER_FAMILIES = frozenset({"scheduled", "price_level", "smart_schedule"})
# Site telemetry can still read off-grid for a few polls after PowerSync
# reconnects from its own solar curtailment.
PLANNED_OFF_GRID_SETTLE_SECONDS = 300

_ON_GRID = frozenset({"active", "systemgridconnected"})
_OFF_GRID = frozenset({"inactive", "islanded", "off-grid", "systemislandedactive"})
_MEMORY_KEY = "_ev_grid_outage_hold"


def _off_grid(value: Any) -> bool | None:
    """Return the terminal grid state, or None while it is unknown."""
    status = value.strip().lower() if isinstance(value, str) else ""
    if status in _OFF_GRID:
        return True
    return False if status in _ON_GRID else None


def _entry_options(config_entry: Any) -> dict[str, Any]:
    return {
        **(getattr(config_entry, "data", None) or {}),
        **(getattr(config_entry, "options", None) or {}),
    }


def ev_outage_stops_all_charging(hass: Any, config_entry: Any) -> bool:
    """Return whether an outage must stop every car, whoever started it."""
    options = _entry_options(config_entry)
    return bool(
        options.get(
            CONF_EV_STOP_ALL_DURING_GRID_OUTAGE, DEFAULT_EV_STOP_ALL_DURING_GRID_OUTAGE
        )
        and not options.get(CONF_MONITORING_MODE, False)
        and ev_grid_outage_active(hass, config_entry)
    )


def ev_grid_outage_active(hass: Any, config_entry: Any) -> bool:
    """Return whether automatic EV charging must be held for a grid outage.

    An unknown grid state keeps the last known one: it neither starts nor ends
    an outage. Off-grid periods PowerSync opened for solar curtailment do not
    count.
    """
    domain_data = (getattr(hass, "data", None) or {}).get(DOMAIN) or {}
    entry_data = domain_data.get(getattr(config_entry, "entry_id", None))
    if not isinstance(entry_data, dict):
        return False
    coordinator = entry_data.get("tesla_coordinator")
    if coordinator is None:
        return False
    options = _entry_options(config_entry)
    stop_all = options.get(
        CONF_EV_STOP_ALL_DURING_GRID_OUTAGE, DEFAULT_EV_STOP_ALL_DURING_GRID_OUTAGE
    )
    enabled = stop_all or options.get(
        CONF_EV_PAUSE_DURING_GRID_OUTAGE, DEFAULT_EV_PAUSE_DURING_GRID_OUTAGE
    )

    memory = entry_data.setdefault(_MEMORY_KEY, {})
    data = getattr(coordinator, "data", None)
    observed = _off_grid(data.get("grid_status")) if isinstance(data, dict) else None
    if observed is not None:
        memory["off_grid"] = observed
    if observed is False:
        memory.pop("planned_at", None)

    now = time.monotonic()
    memory.setdefault("first_seen", now)
    fallback = (entry_data.get("powerwall_local") or {}).get("curtailment_fallback")
    if getattr(fallback, "active", False) is True:
        memory["planned_at"] = now
    planned_at = memory.get("planned_at")
    planned = planned_at is not None and now - planned_at < PLANNED_OFF_GRID_SETTLE_SECONDS

    active = bool(enabled and memory.get("off_grid") and not planned)
    if active != memory.get("active", False):
        memory["active"] = active
        if active:
            _LOGGER.warning(
                "Grid outage: %s while the Powerwall is off-grid",
                "stopping all car charging" if stop_all
                else "pausing Scheduled, Price-Level and Smart Schedule car charging",
            )
        else:
            memory.pop("own", None)
            memory.pop("stop_all_sent", None)
            _LOGGER.info("Grid outage hold ended: automatic car charging may resume")
    return active


# After this long without a draw, a later charge is no longer PowerSync's.
OWN_CHARGE_FORGET_SECONDS = 900
# A restart clears live ownership; adopt it only for an outage it ran into.
RESTART_ADOPT_SECONDS = 600


def _own_charges(hass: Any, config_entry: Any) -> dict[str, float]:
    entry_data = hass.data[DOMAIN][config_entry.entry_id]
    memory = entry_data.setdefault(_MEMORY_KEY, {})
    own = memory.setdefault("own", {})
    if memory.get("active") and not memory.get("restart_checked"):
        memory["restart_checked"] = True
        now = time.monotonic()
        recovered = entry_data.get("ev_recovered_ownership")
        if (
            isinstance(recovered, dict)
            and now - memory.get("first_seen", now) <= RESTART_ADOPT_SECONDS
        ):
            from .ev_ownership import owner_family

            for vehicle_id, lease in recovered.items():
                if (
                    isinstance(lease, dict)
                    and owner_family(lease.get("owner_mode")) in GRID_OUTAGE_OWNER_FAMILIES
                ):
                    own[vehicle_id] = now
    return own


def note_unconfirmed_outage_stop(hass: Any, config_entry: Any, vehicle_id: str) -> None:
    """Remember that PowerSync's own charge may still run after a failed stop."""
    _own_charges(hass, config_entry)[vehicle_id] = time.monotonic()


def is_own_outage_charge(hass: Any, config_entry: Any, vehicle_ids: Any) -> bool:
    """Return whether an observed, unowned charge is one PowerSync started.

    Call only while the car is seen charging: that keeps the memory alive.
    """
    own = _own_charges(hass, config_entry)
    now = time.monotonic()
    for vehicle_id in vehicle_ids:
        seen_at = own.get(vehicle_id)
        if seen_at is None:
            continue
        if now - seen_at > OWN_CHARGE_FORGET_SECONDS:
            own.pop(vehicle_id, None)
            continue
        own[vehicle_id] = now
        return True
    return False


def forget_outage_charge(hass: Any, config_entry: Any, vehicle_ids: Any) -> None:
    """Drop the memory once a stop was accepted."""
    own = _own_charges(hass, config_entry)
    for vehicle_id in vehicle_ids:
        own.pop(vehicle_id, None)


# How soon a Stop is repeated for a car that still reads as charging. A failed
# Stop is repeated quickly; an accepted one is given time to show in telemetry.
STOP_ALL_RETRY_SECONDS = 60
STOP_ALL_CONFIRM_SECONDS = 300


def _recent_outage_stop(hass: Any, config_entry: Any, vehicle_id: str) -> bool:
    """Return whether a charging mode just sent its own outage Stop."""
    from .ev_ownership import _ownership_loadpoint_id, get_ev_last_commands

    last = get_ev_last_commands(hass, config_entry).get(
        _ownership_loadpoint_id(hass, config_entry, vehicle_id)
    )
    if (
        not isinstance(last, dict)
        or last.get("reason") != GRID_OUTAGE_REASON
        or not str(last.get("command") or "").startswith("stop")
    ):
        return False
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(last["at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False
    limit = STOP_ALL_CONFIRM_SECONDS if last.get("success") else STOP_ALL_RETRY_SECONDS
    return 0 <= age < limit


def _sent_stops(hass: Any, config_entry: Any) -> dict[str, Any]:
    """Return {physical charge: (sent at, accepted, stop params) or None}."""
    return hass.data[DOMAIN][config_entry.entry_id].setdefault(
        _MEMORY_KEY, {}
    ).setdefault("stop_all_sent", {})


def outage_stop_due(
    hass: Any, config_entry: Any, key: str, vehicle_id: str, params: dict[str, Any],
    *, charging: bool | None,
) -> bool:
    """Return whether to send a Stop now, and remember that it is being sent.

    ``charging`` is None when nothing current says either way. That never
    starts a Stop, but it does not end the retries of a failed one either.
    """
    sent = _sent_stops(hass, config_entry)
    last = sent.get(key)
    if charging is False:
        # A later charge is a new one: stop it without waiting.
        sent[key] = None
        return False
    if charging is None and (last is None or last[1]):
        return False
    now = time.monotonic()
    if last is not None:
        if now - last[0] < (STOP_ALL_CONFIRM_SECONDS if last[1] else STOP_ALL_RETRY_SECONDS):
            return False
    elif key not in sent and _recent_outage_stop(hass, config_entry, vehicle_id):
        return False
    sent[key] = (now, False, params)
    return True


def note_outage_stop_accepted(hass: Any, config_entry: Any, key: str) -> None:
    """Give an accepted Stop time to show before it is repeated."""
    sent = _sent_stops(hass, config_entry)
    if sent.get(key):
        sent[key] = (time.monotonic(), True, sent[key][2])


def failed_outage_stops(hass: Any, config_entry: Any) -> dict[str, dict[str, Any]]:
    """Return the stop params of every Stop that has not been accepted."""
    return {
        key: dict(last[2])
        for key, last in _sent_stops(hass, config_entry).items()
        if last and not last[1]
    }


def outage_charger_stop_exhausted(
    hass: Any, config_entry: Any, key: str, *, charging: bool | None,
) -> bool:
    """Return whether the car itself should be asked instead of its charger.

    Stopping both would leave the car needing its own Start after the outage.
    """
    last = _sent_stops(hass, config_entry).get(key)
    if last:
        return time.monotonic() - last[0] >= STOP_ALL_RETRY_SECONDS
    return charging is not True
