"""Pure allocation for EV chargers that share one supply circuit.

Some homes wire several chargers onto one circuit (for example two 32 A
chargers behind a shared 32 A or 50 A circuit). The site mains limit does not
protect that circuit, and each charger's own maximum does not either: two cars
at their own maximum can together draw twice the circuit's rating.

When the shared circuit setting is on, every PowerSync charger is treated as a
member of that circuit. The combined per-phase current PowerSync commands
across them must stay within ``shared_circuit_limit_amps``. Members split the
limit fairly: each receives its physical minimum first (sessions already
charging ahead of new starts), then the rest is shared equally up to what each
charger asked for.

This module holds no Home Assistant state, so its decisions can be tested on
their own. The command wrapper in ``actions.py`` supplies the live loads.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Iterable, Mapping

from .ev_phase_allocator import (
    MAX_SHARED_CIRCUIT_LIMIT_AMPS,
    MIN_SHARED_CIRCUIT_LIMIT_AMPS,
)


def shared_circuit_limit_amps(settings: Mapping[str, Any] | None) -> float | None:
    """Return the active shared circuit limit in amps, or ``None`` when off.

    An enabled setting with an unusable value returns the smallest legal
    limit rather than ``None``: a broken safety limit must not mean no limit.
    """
    if not isinstance(settings, Mapping) or not settings.get(
        "shared_circuit_enabled"
    ):
        return None
    try:
        limit = float(settings.get("shared_circuit_limit_amps"))
    except (TypeError, ValueError):
        return float(MIN_SHARED_CIRCUIT_LIMIT_AMPS)
    if not math.isfinite(limit) or limit < MIN_SHARED_CIRCUIT_LIMIT_AMPS:
        return float(MIN_SHARED_CIRCUIT_LIMIT_AMPS)
    return min(limit, float(MAX_SHARED_CIRCUIT_LIMIT_AMPS))


def shared_circuit_limit_kw(
    settings: Mapping[str, Any] | None,
    *,
    voltage: float = 240.0,
    phases: int = 1,
) -> float | None:
    """Return the shared circuit limit as charging power, or ``None`` when off."""
    limit = shared_circuit_limit_amps(settings)
    if limit is None:
        return None
    try:
        volts = float(voltage)
    except (TypeError, ValueError):
        volts = 240.0
    if not math.isfinite(volts) or volts <= 0:
        volts = 240.0
    phase_count = 3 if int(phases or 1) == 3 else 1
    return limit * volts * phase_count / 1000.0


@dataclass(frozen=True)
class CircuitLoad:
    """One charger's demand and committed current on the shared circuit.

    ``committed_amps`` is the current this charger may draw right now: the
    larger of what PowerSync last commanded and what it was seen drawing.
    """

    loadpoint_id: str
    requested_amps: float
    min_amps: int
    max_amps: int
    committed_amps: float = 0.0
    charging: bool = False
    priority: int = 1


@dataclass(frozen=True)
class CircuitDecision:
    """The final rate for one command and why."""

    amps: int
    fair_share_amps: int
    headroom_amps: float
    reason: str
    shares: dict[str, int]


def _clean(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def fair_shares(limit_amps: float, loads: Iterable[CircuitLoad]) -> dict[str, int]:
    """Split ``limit_amps`` between chargers without exceeding it.

    Minimums are granted first, charging sessions before new starts, then by
    priority and id so the result is deterministic. A charger whose minimum
    no longer fits receives 0 A. The remainder is water-filled equally up to
    each charger's request. Whole amps are floored, so the shares never sum
    above the limit.
    """
    records = list(loads)
    remaining = max(0.0, _clean(limit_amps))
    ordered = sorted(
        records,
        key=lambda load: (
            0 if load.charging else 1,
            int(load.priority),
            load.loadpoint_id,
        ),
    )
    caps: dict[str, float] = {}
    granted: dict[str, float] = {}
    for load in ordered:
        cap = min(
            max(0.0, _clean(load.requested_amps)),
            max(0.0, _clean(load.max_amps)),
        )
        minimum = max(1.0, _clean(load.min_amps, 1.0))
        if cap + 1e-9 < minimum or remaining + 1e-9 < minimum:
            granted[load.loadpoint_id] = 0.0
            caps[load.loadpoint_id] = 0.0
            continue
        granted[load.loadpoint_id] = minimum
        caps[load.loadpoint_id] = cap
        remaining -= minimum

    unsaturated = [
        load_id for load_id, cap in caps.items() if cap - granted[load_id] > 1e-9
    ]
    while remaining > 1e-9 and unsaturated:
        share = remaining / len(unsaturated)
        consumed = 0.0
        still_open: list[str] = []
        for load_id in unsaturated:
            addition = min(share, caps[load_id] - granted[load_id])
            granted[load_id] += addition
            consumed += addition
            if caps[load_id] - granted[load_id] > 1e-9:
                still_open.append(load_id)
        if consumed <= 1e-9:
            break
        remaining -= consumed
        unsaturated = still_open

    return {
        load_id: int(math.floor(amps + 1e-9)) for load_id, amps in granted.items()
    }


def decide_shared_circuit_amps(
    loadpoint_id: str,
    limit_amps: float,
    loads: Iterable[CircuitLoad],
) -> CircuitDecision:
    """Return the rate one charger may be commanded now.

    The rate is the smaller of its fair share and the headroom the other
    chargers leave right now. Headroom uses what the others are committed to,
    not their fair share, so a charger above its share must be lowered first
    before this one can rise. Below its minimum the rate is 0 A.
    """
    records = list(loads)
    target = next(
        (load for load in records if load.loadpoint_id == loadpoint_id), None
    )
    if target is None:
        raise ValueError(f"{loadpoint_id} is not among the circuit loads")
    limit = max(0.0, _clean(limit_amps))
    shares = fair_shares(limit, records)
    fair = shares.get(loadpoint_id, 0)
    others = sum(
        max(0.0, _clean(load.committed_amps))
        for load in records
        if load.loadpoint_id != loadpoint_id
    )
    headroom = max(0.0, limit - others)
    requested = min(
        max(0.0, _clean(target.requested_amps)),
        max(0.0, _clean(target.max_amps)),
    )
    amps = int(math.floor(min(requested, fair, headroom) + 1e-9))
    minimum = max(1, int(_clean(target.min_amps, 1.0)))
    if amps < minimum:
        amps = 0
    requested_int = int(math.floor(requested + 1e-9))
    if amps >= requested_int:
        reason = "allocated"
    elif amps <= 0 and fair < minimum:
        reason = "no_share"
    elif headroom + 1e-9 < fair:
        reason = "waiting_for_headroom"
    else:
        reason = "shared"
    return CircuitDecision(
        amps=amps,
        fair_share_amps=fair,
        headroom_amps=headroom,
        reason=reason,
        shares=shares,
    )
