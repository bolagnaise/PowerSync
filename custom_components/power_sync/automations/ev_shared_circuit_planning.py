"""Planned charging speed for Teslas that power-share one circuit.

Tesla Wall Connectors in a power-sharing group offer every connected car its
split of the circuit, even while the cars sit idle: two parked cars on 32 A
each read a 16 A limit. A car that charges alone is offered the whole circuit
within minutes. The idle offer is therefore right for a command sent now and
wrong for a night's plan.

With "Chargers share one circuit" on, this module lets a plan use the circuit
limit while another car is on it. The other cars' planned current still comes
out of that limit, and every command still obeys the live offer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging
import time
from typing import Any, Mapping, Optional

from .ev_shared_circuit import shared_circuit_limit_amps

_LOGGER = logging.getLogger(__name__)

# Offers wander a little below an exact split while the group rebalances.
SHARE_TOLERANCE_AMPS = 2
# A car charging alone at full offer for this long without being offered more
# is on a charger that really is this slow. Raising the offer after another
# car finishes has been seen to take 21 minutes.
SOLO_PROOF_SECONDS = 25 * 60
# Plans refresh every 5 minutes while a car is plugged in. A longer silence
# means it was unplugged or unreadable, so the solo charge was interrupted.
SOLO_MAX_GAP_SECONDS = 11 * 60
# A must-reach plan finishes this early when it can, so the slow rise to the
# full circuit rate does not leave the car short at its deadline.
DEADLINE_LEAD = timedelta(seconds=SOLO_PROOF_SECONDS)


@dataclass
class _SoloOffer:
    """One car's offer while it charged alone, and whether it is proven."""

    amps: int
    since: float
    seen: float
    proven: bool = False


@dataclass(frozen=True)
class CircuitPlanningLimit:
    """How fast to plan one car, and the most other cars may take from it.

    ``deadline_lead`` is the spare time a must-reach plan should keep.
    """

    amps: int
    others_max_amps: Optional[float] = None
    deadline_lead: timedelta = timedelta(0)


def planning_amps_for_offer(
    offered_amps: int, limit_amps: float, chargers: int, ceiling_amps: float
) -> int:
    """Return the planning rate for an offer made to one of ``chargers`` cars.

    An offer well below an even split is the charger's own limit (a 10 A
    mobile connector, for example) and is kept.
    """
    if chargers < 2 or offered_amps < limit_amps / chargers - SHARE_TOLERANCE_AMPS:
        return offered_amps
    return max(offered_amps, int(min(limit_amps, ceiling_amps)))


async def resolve_circuit_planning_limit(
    executor: Any,
    vehicle_id: str,
    settings: Any,
    capability: Mapping[str, Any],
) -> CircuitPlanningLimit:
    """Return the planning limit for a Tesla whose live offer is known."""
    from . import actions

    offered = int(capability["max_charge_amps"])
    live = CircuitPlanningLimit(offered)
    hass, entry = executor.hass, getattr(executor, "config_entry", None)
    if entry is None:
        return live
    solo = executor.__dict__.setdefault("_shared_circuit_solo_offers", {})
    home_power = actions._get_home_power_settings(hass, entry)
    limit = shared_circuit_limit_amps(home_power)
    if limit is None or not capability.get("capability_known"):
        solo.pop(vehicle_id, None)
        return live

    if await executor._get_vehicle_location(vehicle_id) not in ("home", "unknown"):
        # Plugged in somewhere else: that charger's offer has no part in the
        # home circuit.
        solo.pop(vehicle_id, None)
        return live

    own_vin = _vin(executor, vehicle_id)
    others: dict[str, bool] = {}
    for other_id, other_settings in list(executor._settings.items()):
        other_vin = _vin(executor, other_id)
        if other_vin is None or other_vin == own_vin or other_vin in others:
            continue
        other = await executor._resolve_effective_charger_capability(
            other_id, other_settings
        )
        if not other or not other.get("association_known"):
            continue
        if await executor._get_vehicle_location(other_id) not in ("home", "unknown"):
            continue
        charging = _physically_charging(actions, hass, entry, other_vin)
        other_state = executor._state.get(other_id)
        if charging and not getattr(other_state, "is_charging", False):
            # Something other than Smart Schedule is charging it, so no plan
            # says when it stops: only the live offer is certain.
            solo.pop(vehicle_id, None)
            return live
        others[other_vin] = charging
    if not others:
        solo.pop(vehicle_id, None)
        return live

    chargers = len(others) + 1
    site_max = actions._get_home_power_max_charge_amps(hass, entry)
    ceiling = min(
        float(settings.max_charge_amps),
        float(site_max) if site_max is not None else float("inf"),
    )
    planned = planning_amps_for_offer(offered, limit, chargers, ceiling)
    if planned > offered and _offer_is_proven(
        solo, vehicle_id, offered,
        charging_alone=not any(others.values())
        and _commanded_amps(actions, entry, own_vin) >= offered - 1
        and _physically_charging(actions, hass, entry, own_vin),
    ):
        planned = offered
    elif planned <= offered:
        solo.pop(vehicle_id, None)
    if planned > offered:
        _LOGGER.debug(
            "Shared circuit: planning %s at %dA; its charger offers %dA while "
            "%d cars are plugged in",
            vehicle_id, planned, offered, chargers,
        )
    # Live control splits the circuit evenly, so other cars' plans can never
    # leave this one with less than its split, or than all it can use.
    return CircuitPlanningLimit(
        planned,
        limit - min(limit / chargers, planned),
        # Only a rate above the even split has to wait for the group to raise it.
        DEADLINE_LEAD if planned > limit / chargers else timedelta(0),
    )


def _offer_is_proven(
    solo: dict[str, _SoloOffer],
    vehicle_id: str,
    offered: int,
    *,
    charging_alone: bool,
) -> bool:
    """Return whether solo charging showed that this offer never rises."""
    now = time.monotonic()
    record = solo.get(vehicle_id)
    if record is not None and (
        offered > record.amps + 1
        or (not record.proven and now - record.seen > SOLO_MAX_GAP_SECONDS)
    ):
        record = None
    if record is not None and record.proven:
        return True
    if not charging_alone:
        solo.pop(vehicle_id, None)
        return False
    if record is None:
        record = solo[vehicle_id] = _SoloOffer(offered, now, now)
    record.seen = now
    record.proven = now - record.since >= SOLO_PROOF_SECONDS
    return record.proven


def _physically_charging(
    actions: Any, hass: Any, entry: Any, vin: Optional[str]
) -> bool:
    """Return whether the car itself reports charging, not just a command."""
    return bool(vin) and bool(actions._tesla_physical_charging_snapshot(
        hass, entry, vin, {"charger_type": "tesla", "vehicle_vin": vin},
    ).get("charging"))


def _commanded_amps(actions: Any, entry: Any, vin: Optional[str]) -> float:
    session = actions._dynamic_ev_state.get(entry.entry_id, {}).get(vin) or {}
    return float(session.get("current_amps") or 0) if session.get("active") else 0.0


def _vin(executor: Any, vehicle_id: str) -> Optional[str]:
    try:
        resolved = executor._resolve_vehicle_vin(vehicle_id)
    except (AttributeError, KeyError, TypeError):
        resolved = None
    vin = str(resolved or vehicle_id or "").upper()
    return vin if len(vin) == 17 and vin.isalnum() else None
