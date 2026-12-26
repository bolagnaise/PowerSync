"""Hold PowerSync's automatic EV charging while a Powerwall is in a grid outage.

A car started by a schedule can empty the Powerwall and black out the house
(Discord #480). Scheduled, Price-Level and Smart Schedule therefore neither
start nor continue a charge while the Powerwall is off-grid. Manual charging,
Solar Surplus and charges started outside PowerSync are not touched.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from ..const import (
    CONF_EV_PAUSE_DURING_GRID_OUTAGE,
    DEFAULT_EV_PAUSE_DURING_GRID_OUTAGE,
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
    options = {
        **(getattr(config_entry, "data", None) or {}),
        **(getattr(config_entry, "options", None) or {}),
    }
    enabled = options.get(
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
                "Grid outage: pausing Scheduled, Price-Level and Smart Schedule "
                "car charging while the Powerwall is off-grid"
            )
        else:
            memory.pop("own", None)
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
