"""Ease the Auto-Apply export floor ahead of a cheap or free refill window.

Auto-Apply sizes one software export floor so that energy left after the
day's export lasts until the next charge, usually through the night. That
floor also holds the battery back in the morning, when a cheap or free
grid-charge window is only hours away and could refill the battery anyway.

This module works out, for the slots before such a window on the same local
day, a lower export floor that the window can still refill:

* the window is a run of grid-chargeable slots that are free (net import
  price at or below 0.1c) or that the reference plan already grid-charges,
  widened to adjacent slots at the same price or cheaper;
* the refill floor is the refill target (100%, or the grid-charge SOC cap)
  minus what the battery can take in during the window at its charge limit
  after losses, from the grid alone, plus a safety margin;
* before the window, forecast net home load still to come is added, so the
  battery reaches the window no lower than the refill floor.

The result only ever lowers the applied floor and never goes below the
user's own minimum. It is pure: the coordinator feeds it plan and forecast
data and applies the floors to the solve and the live export guard.

``build_home_load_floor_slots`` is the overnight counterpart: it shapes the
applied floor for later export windows of the plan. The live guard keeps the
single applied floor, which every solve sizes for the window then in front.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
import math
from typing import Any

FREE_IMPORT_PRICE = 0.001  # $/kWh at or below which import counts as free
SAME_PRICE_TOLERANCE = 0.005  # $/kWh; widen a planned charge to equal prices
REFILL_MARGIN = 0.05  # SOC ratio kept spare for forecast and charge-rate error
REFILL_TOLERANCE = 0.02  # SOC ratio a plan may miss the refill target by
PLANNED_CHARGE_MIN_W = 100.0
SOLAR_SURPLUS_MIN_KW = 0.1


@dataclass(frozen=True)
class RefillWindow:
    """One cheap or free refill window and the easing in front of it."""

    start: int  # first slot of the window
    end: int  # one past the last slot of the window
    eased_start: int  # first slot whose floor was lowered
    refill_floor: float  # SOC the window can still refill from
    refill_target: float  # SOC the window must reach by its end


@dataclass(frozen=True)
class PreRefillFloorPlan:
    """Per-slot export floors with the eased pre-window slots."""

    floors: list[float]
    windows: list[RefillWindow] = field(default_factory=list)

    @property
    def solve_reserve(self) -> float:
        """Lowest floor in the plan; per-slot floors raise it elsewhere."""
        return min(self.floors) if self.floors else 0.0

    def eased_slots(self, applied_floor: float) -> list[int]:
        """Return slots whose floor is below the applied floor."""
        return [
            idx
            for idx, value in enumerate(self.floors)
            if value < applied_floor - 1e-4
        ]


def _value(values: Sequence[Any] | None, index: int, default: float = 0.0) -> float:
    if not values or index >= len(values):
        return default
    try:
        number = float(values[index])
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _flag(values: Sequence[Any] | None, index: int, default: bool) -> bool:
    if not values or index >= len(values):
        return default
    return bool(values[index])


def _is_planned_grid_charge(action: Any) -> bool:
    if getattr(action, "action", None) != "charge":
        return False
    try:
        return float(getattr(action, "battery_charge_w", 0.0) or 0.0) > PLANNED_CHARGE_MIN_W
    except (TypeError, ValueError):
        return False


def find_refill_windows(
    *,
    actions: Sequence[Any],
    net_import_prices: Sequence[float],
    grid_charge_ok: Sequence[bool],
) -> list[tuple[int, int]]:
    """Return (start, end) slot ranges of cheap or free refill windows."""
    slot_count = len(actions)
    chargeable = [_flag(grid_charge_ok, idx, False) for idx in range(slot_count)]
    prices = [_value(net_import_prices, idx, math.inf) for idx in range(slot_count)]
    seeds = [
        idx
        for idx in range(slot_count)
        if chargeable[idx]
        and (prices[idx] <= FREE_IMPORT_PRICE or _is_planned_grid_charge(actions[idx]))
    ]
    intervals: list[tuple[int, int]] = []
    last: tuple[int, int, float] | None = None  # start, end, ceiling
    for seed in seeds:
        ceiling = max(prices[seed], FREE_IMPORT_PRICE) + SAME_PRICE_TOLERANCE
        if last is not None and last[0] <= seed < last[1] and ceiling <= last[2]:
            continue  # its expansion is already inside the previous one
        start = seed
        while start - 1 >= 0 and chargeable[start - 1] and prices[start - 1] <= ceiling:
            start -= 1
        end = seed + 1
        while end < slot_count and chargeable[end] and prices[end] <= ceiling:
            end += 1
        intervals.append((start, end))
        last = (start, end, ceiling)
    # A dearer planned charge can widen back over an earlier free segment:
    # overlapping or touching ranges form one window.
    windows: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))
    return windows


def build_pre_refill_floor_plan(
    *,
    actions: Sequence[Any],
    net_import_prices: Sequence[float],
    grid_charge_ok: Sequence[bool],
    load_kw: Sequence[float] | None,
    solar_kw: Sequence[float] | None,
    applied_floor: float,
    minimum_floor: float,
    capacity_kwh: float,
    max_charge_kw: float,
    max_grid_import_kw: float | None,
    efficiency: float,
    interval_hours: float,
    refill_target: float,
    local_day: Callable[[datetime], date | None],
) -> PreRefillFloorPlan | None:
    """Return eased export floors, or None when nothing can be lowered.

    ``applied_floor`` is the Auto-Apply floor the solve would otherwise use
    everywhere; ``minimum_floor`` is the user's own minimum, never crossed.
    """
    slot_count = len(actions)
    applied = max(0.0, min(1.0, float(applied_floor)))
    minimum = max(0.0, min(applied, float(minimum_floor)))
    target = max(0.0, min(1.0, float(refill_target)))
    if (
        slot_count == 0
        or capacity_kwh <= 0
        or max_charge_kw <= 0
        or interval_hours <= 0
        or applied <= minimum + 1e-4
    ):
        return None
    eff = max(0.001, min(1.0, float(efficiency)))

    windows = find_refill_windows(
        actions=actions,
        net_import_prices=net_import_prices,
        grid_charge_ok=grid_charge_ok,
    )
    if not windows:
        return None
    in_window = [False] * slot_count
    for start, end in windows:
        for idx in range(start, end):
            in_window[idx] = True

    def _net_load_kw(idx: int) -> float:
        return max(0.0, _value(load_kw, idx) - _value(solar_kw, idx))

    floors = [applied] * slot_count
    eased_windows: list[RefillWindow] = []
    for start, end in windows:
        if start <= 0:
            continue
        window_day = local_day(getattr(actions[start], "timestamp", None))
        if window_day is None:
            continue
        refill_kwh = 0.0
        for idx in range(start, end):
            charge_kw = max_charge_kw
            if max_grid_import_kw is not None and max_grid_import_kw > 0:
                # Home load shares the grid connection with battery charging.
                charge_kw = min(charge_kw, max(0.0, max_grid_import_kw - _value(load_kw, idx)))
            refill_kwh += charge_kw * eff * interval_hours
        refill_floor = target - refill_kwh / capacity_kwh + REFILL_MARGIN
        if refill_floor >= applied - 1e-4:
            continue

        bridge_kwh = 0.0
        eased_start: int | None = None
        idx = start - 1
        while idx >= 0 and not in_window[idx]:
            if local_day(getattr(actions[idx], "timestamp", None)) != window_day:
                break
            floor = max(minimum, refill_floor + bridge_kwh / (capacity_kwh * eff))
            if floor >= applied - 1e-4:
                # Earlier slots carry more load to bridge; none can ease.
                break
            floors[idx] = min(floors[idx], floor)
            eased_start = idx
            # Slot idx's own load runs after an export in slot idx - 1.
            bridge_kwh += _net_load_kw(idx) * interval_hours
            idx -= 1
        if eased_start is not None:
            eased_windows.append(RefillWindow(
                start=start,
                end=end,
                eased_start=eased_start,
                refill_floor=max(minimum, refill_floor),
                refill_target=target,
            ))

    if not eased_windows:
        return None
    return PreRefillFloorPlan(floors=floors, windows=eased_windows)


def build_home_load_floor_slots(
    *,
    actions: Sequence[Any],
    load_kw: Sequence[float] | None,
    solar_kw: Sequence[float] | None,
    applied_floor: float,
    minimum_floor: float,
    capacity_kwh: float,
    efficiency: float,
    interval_hours: float,
) -> list[float] | None:
    """Let the Auto-Apply floor fall as the home uses the energy it holds.

    The applied floor is sized for the end of the first export window. By a
    later window in the same night the home has already used part of that
    energy, so each slot only needs the user's minimum plus the net home load
    still to come before the next charge. Slots at or after a charge, and
    stretches with no later charge in the forecast, keep the applied floor.
    Returns None when nothing can be lowered.
    """
    applied = max(0.0, min(1.0, float(applied_floor)))
    minimum = max(0.0, min(applied, float(minimum_floor)))
    if capacity_kwh <= 0 or interval_hours <= 0 or applied <= minimum + 1e-4:
        return None
    usable_kwh = capacity_kwh * max(0.001, min(1.0, float(efficiency)))

    floors = [applied] * len(actions)
    bridge_kwh: float | None = None  # None until a later charge is seen
    for idx in range(len(actions) - 1, -1, -1):
        net_kw = max(0.0, _value(load_kw, idx)) - max(0.0, _value(solar_kw, idx))
        charge_w = _value([getattr(actions[idx], "battery_charge_w", 0.0)], 0)
        if charge_w > PLANNED_CHARGE_MIN_W or -net_kw > SOLAR_SURPLUS_MIN_KW:
            bridge_kwh = 0.0
            continue
        if bridge_kwh is None:
            continue
        # Whole percent, rounded up like the applied floor the live guard uses.
        floor = math.ceil((minimum + bridge_kwh / usable_kwh) * 100 - 1e-9) / 100
        floors[idx] = min(applied, floor)
        # Slot idx's own load runs after an export in slot idx - 1.
        bridge_kwh += max(0.0, net_kw) * interval_hours
    return floors if min(floors, default=applied) < applied - 1e-4 else None


def plan_meets_refill(
    plan: PreRefillFloorPlan,
    actions: Sequence[Any],
    applied_floor: float,
) -> bool:
    """Check that every window the plan dipped into still refills on time.

    A window counts as used when any eased slot ends below the applied floor.
    The plan then has to reach the refill target by the window's last slot.
    """
    for window in plan.windows:
        if window.end > len(actions):
            return False
        used = any(
            _value([getattr(actions[idx], "soc", None)], 0, 1.0) < applied_floor - 0.005
            for idx in range(window.eased_start, window.start)
        )
        if not used:
            continue
        final_soc = getattr(actions[window.end - 1], "soc", None)
        if final_soc is None:
            return False
        if float(final_soc) < window.refill_target - REFILL_TOLERANCE:
            return False
    return True
