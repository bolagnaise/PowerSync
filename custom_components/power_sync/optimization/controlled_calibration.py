"""Plan an opt-in controlled Powerwall calibration cycle.

Tesla raises ``CalibrationRequested`` when the gateway wants a full
discharge/charge cycle to recalibrate its state-of-charge estimate.  Left
alone, the gateway picks its own start time, which can drain the battery into
a cheap import window and refill it at peak prices.  Owner evidence (ticket
#202, 2026-11-21) showed a PowerSync-driven drain to about 8-10% followed by
a full charge, held near 100% for about an hour, cleared the request without
a Tesla-run calibration.

This module turns that into optimizer inputs.  It never sends a command: it
chooses a refill window and returns per-slot SOC targets (a drain ceiling
before the refill starts, then a full floor held for the hold period).  The
LP decides how to meet them at the lowest cost, and caps every target to what
the battery can physically reach, so the household plan never breaks.

Phases:
``draining``  -> SOC must reach the drain target before the refill window.
``refilling`` -> drained; charge to full by the end of the refill window.
``holding``   -> full; stay full until the hold period has elapsed.
``completed`` -> cycle finished; wait for Tesla to clear the request.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
from typing import Any


DEFAULT_DRAIN_SOC = 0.10
DEFAULT_FULL_SOC = 1.0
DEFAULT_HOLD_MINUTES = 60
# SOC tolerance for deciding that a phase target was reached.
DRAIN_REACHED_MARGIN = 0.02
FULL_REACHED_MARGIN = 0.025
# Never plan a refill that starts sooner than this; the drain needs time.
MIN_REFILL_LEAD = timedelta(hours=1)
# One controlled cycle per raised request.  Owner evidence (2026-11-26 to
# 2026-12-04): Tesla takes over the battery once per request; afterwards
# CalibrationRequested can stay raised for days through repeated full
# drains and hours held at 100%, while every command works.  Further cycles
# cannot clear it, so a lingering request is shown, not acted on.
MAX_CYCLES_PER_REQUEST = 1
# A phase that never progresses is abandoned rather than holding the plan
# hostage indefinitely.
MAX_CYCLE_DURATION = timedelta(hours=72)
MAX_REFILL_DURATION = timedelta(days=7)

PHASE_IDLE = "idle"
PHASE_DRAINING = "draining"
PHASE_REFILLING = "refilling"
PHASE_HOLDING = "holding"
PHASE_COMPLETED = "completed"


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


@dataclass
class ControlledCalibrationState:
    """Mutable cycle progress kept by the optimization coordinator."""

    phase: str = PHASE_IDLE
    started_at: datetime | None = None
    refill_start: datetime | None = None
    refill_end: datetime | None = None
    drained_at: datetime | None = None
    full_since: datetime | None = None
    completed_at: datetime | None = None
    cycles_this_request: int = 0
    # When Tesla was seen running its own calibration for this request.
    tesla_took_over_at: datetime | None = None
    last_reason: str | None = None

    @property
    def lingering(self) -> bool:
        """The request has had its calibration; a new cycle won't clear it."""
        return (
            self.tesla_took_over_at is not None
            or self.cycles_this_request >= MAX_CYCLES_PER_REQUEST
        )

    def reset_cycle(self) -> None:
        """Drop the cycle in progress but keep what this request has had."""
        cycles = self.cycles_this_request
        took_over = self.tesla_took_over_at
        self.reset()
        self.cycles_this_request = cycles
        self.tesla_took_over_at = took_over

    def reset(self) -> None:
        self.phase = PHASE_IDLE
        self.started_at = None
        self.refill_start = None
        self.refill_end = None
        self.drained_at = None
        self.full_since = None
        self.completed_at = None
        self.cycles_this_request = 0
        self.tesla_took_over_at = None
        self.last_reason = None

    def to_dict(self) -> dict[str, Any]:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value is not None else None

        return {
            "phase": self.phase,
            "started_at": iso(self.started_at),
            "refill_start": iso(self.refill_start),
            "refill_end": iso(self.refill_end),
            "drained_at": iso(self.drained_at),
            "full_since": iso(self.full_since),
            "completed_at": iso(self.completed_at),
            "cycles_this_request": self.cycles_this_request,
            "tesla_took_over_at": iso(self.tesla_took_over_at),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "ControlledCalibrationState":
        state = cls()
        if not isinstance(raw, dict):
            return state

        def parse(value: Any) -> datetime | None:
            if not isinstance(value, str):
                return None
            try:
                return _aware(datetime.fromisoformat(value))
            except ValueError:
                return None

        phase = raw.get("phase")
        if phase in (
            PHASE_IDLE, PHASE_DRAINING, PHASE_REFILLING, PHASE_HOLDING,
            PHASE_COMPLETED,
        ):
            state.phase = phase
        state.started_at = parse(raw.get("started_at"))
        state.refill_start = parse(raw.get("refill_start"))
        state.refill_end = parse(raw.get("refill_end"))
        state.drained_at = parse(raw.get("drained_at"))
        state.full_since = parse(raw.get("full_since"))
        state.completed_at = parse(raw.get("completed_at"))
        state.tesla_took_over_at = parse(raw.get("tesla_took_over_at"))
        try:
            state.cycles_this_request = max(0, int(raw.get("cycles_this_request") or 0))
        except (TypeError, ValueError):
            state.cycles_this_request = 0
        return state


@dataclass(frozen=True)
class ControlledCalibrationInputs:
    """Forecast and site facts for one planning pass (aligned per slot)."""

    now: datetime
    timestamps: list[datetime]
    import_prices: list[float]
    export_prices: list[float]
    solar_kw: list[float]
    load_kw: list[float]
    current_soc: float
    capacity_kwh: float
    max_charge_kw: float
    max_discharge_kw: float
    efficiency: float
    export_allowed: list[bool]
    grid_charge_allowed: list[bool]
    allow_grid_charge: bool
    natural_floor_soc: float
    drain_soc: float = DEFAULT_DRAIN_SOC
    full_soc: float = DEFAULT_FULL_SOC
    hold_minutes: int = DEFAULT_HOLD_MINUTES


@dataclass
class ControlledCalibrationPlan:
    """Per-slot SOC targets plus the public status of the cycle."""

    soc_ceiling_slots: list[float | None] | None
    soc_floor_slots: list[float | None] | None
    status: dict[str, Any] = field(default_factory=dict)


def _slot_minutes(timestamps: list[datetime]) -> float:
    if len(timestamps) >= 2:
        delta = (_aware(timestamps[1]) - _aware(timestamps[0])).total_seconds() / 60
        if delta > 0:
            return delta
    return 5.0


def _slot_index_at(timestamps: list[datetime], moment: datetime, slot_minutes: float) -> int:
    """Return the slot containing ``moment`` (may be outside the horizon)."""
    if not timestamps:
        return 0
    offset = (_aware(moment) - _aware(timestamps[0])).total_seconds() / 60
    return int(math.floor(offset / slot_minutes + 1e-9))


def _refill_window(
    inputs: ControlledCalibrationInputs,
    start: int,
    slot_hours: float,
    *,
    last_slot: int | None = None,
) -> tuple[int, float, int] | None:
    """Pick the cheapest charging slots from ``start``.

    Returns (end slot, cost $, first chosen slot).

    Every slot offers solar surplus (valued at the export price it forgoes)
    and, where grid charging is permitted, grid import at its price up to the
    charge rate.  The cheapest energy is taken first, earliest on ties, until
    the battery is full from the drain target: the same slots the optimizer
    would charge in.  The refill must finish by the end of the last chosen
    slot.  ``last_slot`` (exclusive) bounds the search; returns ``None`` when
    the battery cannot be filled before it.
    """
    n = len(inputs.timestamps) if last_slot is None else min(last_slot, len(inputs.timestamps))
    cap = max(1e-9, inputs.capacity_kwh)
    eff = max(1e-9, inputs.efficiency)
    need_kwh = max(0.0, inputs.full_soc - inputs.drain_soc) * cap / eff
    if need_kwh <= 1e-9:
        return (start + 1, 0.0, start) if start < n else None
    offers: list[tuple[float, int, float]] = []
    for idx in range(start, n):
        surplus_kw = max(0.0, inputs.solar_kw[idx] - inputs.load_kw[idx])
        solar_kw = min(inputs.max_charge_kw, surplus_kw)
        if solar_kw > 0:
            offers.append((max(0.0, inputs.export_prices[idx]), idx, solar_kw * slot_hours))
        if inputs.allow_grid_charge and inputs.grid_charge_allowed[idx]:
            grid_kw = max(0.0, inputs.max_charge_kw - solar_kw)
            if grid_kw > 0:
                offers.append((inputs.import_prices[idx], idx, grid_kw * slot_hours))
    offers.sort(key=lambda item: (item[0], item[1]))
    remaining = need_kwh
    cost = 0.0
    last = -1
    first = n
    for price, idx, kwh in offers:
        used = min(kwh, remaining)
        cost += used * price
        last = max(last, idx)
        first = min(first, idx)
        remaining -= used
        if remaining <= 1e-6:
            return last + 1, cost, first
    return None


def _drain_value(
    inputs: ControlledCalibrationInputs,
    end: int,
    slot_hours: float,
) -> tuple[float, float]:
    """Return (deepest reachable SOC, value $) of draining before ``end``.

    Drained energy is credited at the best prices it can earn before the
    refill: avoided import for household load, or export where permitted.
    """
    cap = max(1e-9, inputs.capacity_kwh)
    eff = max(1e-9, inputs.efficiency)
    need_kwh = max(0.0, inputs.current_soc - inputs.drain_soc) * cap * eff
    floor_kwh = max(0.0, inputs.current_soc - max(inputs.drain_soc, inputs.natural_floor_soc)) * cap * eff
    options: list[tuple[float, float]] = []
    for idx in range(0, min(end, len(inputs.timestamps))):
        net_load_kw = max(0.0, inputs.load_kw[idx] - inputs.solar_kw[idx])
        load_kw = min(inputs.max_discharge_kw, net_load_kw)
        if load_kw > 0:
            options.append((inputs.import_prices[idx], load_kw * slot_hours))
        if inputs.export_allowed[idx]:
            export_kw = max(0.0, inputs.max_discharge_kw - load_kw)
            if export_kw > 0:
                options.append((inputs.export_prices[idx], export_kw * slot_hours))
    options.sort(key=lambda item: item[0], reverse=True)
    remaining = min(need_kwh, floor_kwh)
    value = 0.0
    drained = 0.0
    for price, kwh in options:
        if remaining <= 1e-9:
            break
        used = min(kwh, remaining)
        value += used * price
        drained += used
        remaining -= used
    reachable_soc = inputs.current_soc - drained / (cap * eff)
    return reachable_soc, value


def choose_refill_window(
    inputs: ControlledCalibrationInputs,
) -> tuple[int, int, dict[str, Any]] | None:
    """Pick the refill start/end slots with the best drain-minus-refill value.

    Candidates start on whole hours at least ``MIN_REFILL_LEAD`` ahead and
    must leave room for the hold within the horizon.  Windows where the
    battery can reach the drain target are preferred; otherwise the deepest
    reachable drain wins.
    """
    n = len(inputs.timestamps)
    if n == 0:
        return None
    slot_minutes = _slot_minutes(inputs.timestamps)
    slot_hours = slot_minutes / 60
    hold_slots = max(1, int(math.ceil(inputs.hold_minutes / slot_minutes)))
    earliest = _aware(inputs.now) + MIN_REFILL_LEAD
    best: tuple[tuple, int, int, dict[str, Any]] | None = None
    for start in range(n):
        stamp = _aware(inputs.timestamps[start])
        if stamp < earliest or stamp.minute != 0:
            continue
        refill = _refill_window(
            inputs, start, slot_hours, last_slot=n - hold_slots
        )
        if refill is None:
            continue
        end, refill_cost, first = refill
        # The drain may use every slot before the first cheap charging slot.
        start = first
        reachable_soc, drain_value = _drain_value(inputs, start, slot_hours)
        reaches = reachable_soc <= inputs.drain_soc + DRAIN_REACHED_MARGIN
        net_value = drain_value - refill_cost
        # Prefer reaching the target, then net value, then the earlier window.
        key = (reaches, -round(reachable_soc, 3) if not reaches else 0.0, net_value, -start)
        if best is None or key > best[0]:
            best = (
                key,
                start,
                end,
                {
                    "drain_reachable": reaches,
                    "projected_drain_soc": round(max(0.0, reachable_soc), 4),
                    "estimated_drain_value": round(drain_value, 2),
                    "estimated_refill_cost": round(refill_cost, 2),
                },
            )
    if best is None:
        return None
    return best[1], best[2], best[3]


def choose_cheapest_refill(
    inputs: ControlledCalibrationInputs,
) -> tuple[int, float, int] | None:
    """Plan the refill of an already-drained battery in the cheapest slots.

    Used once the battery is drained without a still-future planned refill
    (for example after a restart lost the planned window).  Charging as soon
    as possible imported at night-time grid prices (owner report
    2026-12-03); instead the cheapest solar and grid energy in the forecast
    fills the battery, leaving room for the full hold.  Returns
    (end slot, cost $, first slot), or ``None`` when the forecast cannot fill it: there
    is no deadline yet and the optimizer charges as it normally would.
    """
    n = len(inputs.timestamps)
    if n == 0:
        return None
    slot_minutes = _slot_minutes(inputs.timestamps)
    hold_slots = max(1, int(math.ceil(inputs.hold_minutes / slot_minutes)))
    return _refill_window(
        inputs, 0, slot_minutes / 60, last_slot=n - hold_slots
    )


def _targets(
    n: int,
    *,
    drain_boundary: int | None,
    drain_soc: float,
    full_from: int | None,
    full_until: int | None,
    full_soc: float,
) -> tuple[list[float | None] | None, list[float | None] | None]:
    ceilings: list[float | None] | None = None
    floors: list[float | None] | None = None
    if drain_boundary is not None and 0 < drain_boundary <= n:
        ceilings = [None] * n
        ceilings[drain_boundary - 1] = drain_soc
    if full_from is not None and full_until is not None:
        lo = max(1, full_from)
        hi = min(n, full_until)
        if lo <= hi:
            floors = [None] * n
            for boundary in range(lo, hi + 1):
                floors[boundary - 1] = full_soc
    return ceilings, floors


def plan_controlled_calibration(
    state: ControlledCalibrationState,
    inputs: ControlledCalibrationInputs,
) -> ControlledCalibrationPlan:
    """Advance ``state`` from the measured SOC and return LP SOC targets.

    The caller decides eligibility (feature enabled, request raised, Tesla not
    running its own calibration).  This function only handles an eligible
    request.
    """
    now = _aware(inputs.now)
    timestamps = [_aware(stamp) for stamp in inputs.timestamps]
    n = len(timestamps)
    soc = max(0.0, min(1.0, _float(inputs.current_soc)))
    drain_soc = max(inputs.natural_floor_soc, inputs.drain_soc)
    inputs = ControlledCalibrationInputs(
        **{**inputs.__dict__, "drain_soc": drain_soc, "current_soc": soc}
    )
    slot_minutes = _slot_minutes(timestamps)
    hold = timedelta(minutes=max(1, inputs.hold_minutes))

    def status(**extra: Any) -> dict[str, Any]:
        return {
            "active": state.phase in (PHASE_DRAINING, PHASE_REFILLING, PHASE_HOLDING),
            **state.to_dict(),
            "drain_soc": round(drain_soc, 4),
            "full_soc": round(inputs.full_soc, 4),
            "hold_minutes": inputs.hold_minutes,
            "reason": state.last_reason,
            **extra,
        }

    if state.phase in (PHASE_IDLE, PHASE_COMPLETED) and state.lingering:
        state.last_reason = (
            "request_lingering_after_tesla_calibration"
            if state.tesla_took_over_at is not None
            else "request_lingering_after_cycle"
        )
        return ControlledCalibrationPlan(None, None, status(lingering=True))

    if state.phase == PHASE_IDLE:
        state.phase = PHASE_DRAINING
        state.started_at = now
        state.last_reason = "planning_drain"

    # The drain is bounded from the cycle start.  Tesla sets no deadline for
    # the refill, which may wait days for cheap energy; it gets its own,
    # longer bound from the moment the battery was drained.
    if (
        state.phase == PHASE_DRAINING
        and state.started_at is not None
        and now - state.started_at > MAX_CYCLE_DURATION
    ) or (
        state.phase in (PHASE_REFILLING, PHASE_HOLDING)
        and now - (state.drained_at or state.started_at or now) > MAX_REFILL_DURATION
    ):
        state.last_reason = (
            "abandoned_after_72h" if state.phase == PHASE_DRAINING
            else "refill_abandoned_after_7d"
        )
        state.phase = PHASE_COMPLETED
        state.completed_at = now
        state.cycles_this_request += 1
        return ControlledCalibrationPlan(None, None, status())

    # Phase progress from measured SOC.
    if state.phase == PHASE_DRAINING and soc <= drain_soc + DRAIN_REACHED_MARGIN:
        state.phase = PHASE_REFILLING
        state.drained_at = now
        state.last_reason = "drained"
        if state.refill_end is None or state.refill_end <= now:
            state.refill_start = None
            state.refill_end = None
    if state.phase in (PHASE_REFILLING, PHASE_HOLDING):
        if soc >= inputs.full_soc - FULL_REACHED_MARGIN:
            if state.full_since is None:
                state.full_since = now
            state.phase = PHASE_HOLDING
            if now - state.full_since >= hold:
                state.phase = PHASE_COMPLETED
                state.completed_at = now
                state.cycles_this_request += 1
                state.last_reason = "cycle_completed"
                return ControlledCalibrationPlan(None, None, status())
        elif state.phase == PHASE_HOLDING:
            # Dropped out of the hold before it finished: refill again.
            state.phase = PHASE_REFILLING
            state.full_since = None

    if n == 0:
        state.last_reason = "no_forecast"
        return ControlledCalibrationPlan(None, None, status())

    if state.phase == PHASE_DRAINING:
        if state.refill_start is None or state.refill_start < now + timedelta(minutes=slot_minutes):
            choice = choose_refill_window(inputs)
            if choice is None:
                state.refill_start = None
                state.refill_end = None
                state.last_reason = "no_refill_window_in_forecast"
                return ControlledCalibrationPlan(None, None, status())
            start, end, details = choice
            state.refill_start = timestamps[start]
            state.refill_end = (
                timestamps[end] if end < n
                else timestamps[-1] + timedelta(minutes=slot_minutes)
            )
            state.last_reason = (
                "planning_drain" if details["drain_reachable"]
                else "drain_target_not_reachable_in_forecast"
            )
        drain_boundary = _slot_index_at(timestamps, state.refill_start, slot_minutes)
        full_from = _slot_index_at(timestamps, state.refill_end, slot_minutes)
        hold_slots = max(1, int(math.ceil(inputs.hold_minutes / slot_minutes)))
        ceilings, floors = _targets(
            n,
            drain_boundary=drain_boundary,
            drain_soc=drain_soc,
            full_from=full_from,
            full_until=full_from + hold_slots,
            full_soc=inputs.full_soc,
        )
        return ControlledCalibrationPlan(ceilings, floors, status())

    if state.phase == PHASE_REFILLING:
        hold_slots = max(1, int(math.ceil(inputs.hold_minutes / slot_minutes)))
        # Re-plan the refill from the measured SOC on every cycle.  The end
        # chosen while draining assumed the battery would charge from the
        # planned start; when it did not (solar went to the house or car),
        # keeping that end as a deadline made the optimizer buy peak-priced
        # grid energy to meet it (owner site 2026-12-04: ~8 kW at 31c from
        # 09:00 to be full by 12:40 instead of using the free 10:00-14:00
        # window).  Tesla sets no refill deadline, so the cheapest remaining
        # slots always decide.
        refill = choose_cheapest_refill(
            ControlledCalibrationInputs(
                **{**inputs.__dict__, "drain_soc": soc}
            ),
        )
        if refill is None:
            # No Tesla deadline applies: wait for cheap energy to appear
            # in a later forecast instead of buying it at any price.
            state.refill_end = None
            state.last_reason = "refill_beyond_forecast"
            return ControlledCalibrationPlan(None, None, status())
        end = refill[0]
        state.refill_end = (
            timestamps[end] if end < n
            else timestamps[-1] + timedelta(minutes=slot_minutes)
        )
        state.last_reason = "refilling"
        full_from = _slot_index_at(timestamps, state.refill_end, slot_minutes)
        ceilings, floors = _targets(
            n,
            drain_boundary=None,
            drain_soc=drain_soc,
            full_from=full_from,
            full_until=full_from + hold_slots,
            full_soc=inputs.full_soc,
        )
        return ControlledCalibrationPlan(ceilings, floors, status())

    # Holding: stay full until the hold has elapsed.
    remaining = hold - (now - (state.full_since or now))
    hold_slots = max(1, int(math.ceil(remaining.total_seconds() / 60 / slot_minutes)))
    state.last_reason = "holding_full"
    ceilings, floors = _targets(
        n,
        drain_boundary=None,
        drain_soc=drain_soc,
        full_from=1,
        full_until=hold_slots,
        full_soc=inputs.full_soc,
    )
    return ControlledCalibrationPlan(ceilings, floors, status())
