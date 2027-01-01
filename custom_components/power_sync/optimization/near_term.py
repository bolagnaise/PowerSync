"""Near-term plan refresh for fresh 5-minute prices.

A full 48-hour solve can take minutes on small Home Assistant hosts, which is
longer than a 5-minute price interval. Repairing only the next two hours of
the committed plan against the newest live price is a small model that solves
in well under a second. The full plan stays authoritative outside that window
and keeps its own policies: the repair ends the window at the plan's battery
level, keeps the plan's EV charging, and under Cost Neutral never exports more
battery energy than the plan did in any slot.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import math
from typing import Any

from .schedule_reader import OptimizationSchedule, ScheduleAction

# Two hours at 5-minute resolution.
NEAR_TERM_WINDOW_SLOTS = 24
# Never repair a plan this old; the next full solve owns that decision.
NEAR_TERM_MAX_PLAN_AGE = timedelta(minutes=60)
# A full cycle at least this long means a fresh price would otherwise wait
# for the whole solve before any command reflects it.
NEAR_TERM_SLOW_CYCLE_SECONDS = 20.0
# Ignore live price corrections smaller than this (c/kWh).
NEAR_TERM_MIN_PRICE_DELTA_C = 0.5
# The repair may end the window this far (SOC fraction) below the plan.
NEAR_TERM_TERMINAL_SOC_TOLERANCE = 0.005
# A plan slot with less battery export than this (W) is not an export slot.
NEAR_TERM_EXPORT_THRESHOLD_W = 100.0
# Cost Neutral export cap headroom above the plan's grid export (W).
NEAR_TERM_COST_NEUTRAL_EXPORT_HEADROOM_W = 50.0


@dataclass(frozen=True)
class NearTermSnapshot:
    """Inputs and outcome of the committed full solve, aligned by slot."""

    committed_at: datetime
    interval_minutes: int
    timestamps: list[datetime]
    import_prices: list[float]
    export_prices: list[float]
    solar_kw: list[float]
    load_kw: list[float]
    cost_function: str
    acquisition_cost_kwh: float
    battery_export_allowed: bool | list[bool]
    battery_charge_blocked: list[bool]
    allow_grid_charge: bool
    grid_charge_allowed: list[bool]
    priority_export_slots: list[bool]
    disable_idle: bool
    grid_export_limits_w: list[float | None] | None
    prevent_simultaneous_grid_flow: bool
    profit_max_solar_export_slots: list[bool]
    price_valid_slots: list[bool] | None
    acquisition_cost_known_zero: bool
    cost_neutral_active: bool
    backup_reserve: float | None
    export_reserve_floor: float | None
    export_reserve_floor_slots: list[float] | None
    pre_window_slot: int | None
    pre_window_soc_target: float
    plan_actions: list[ScheduleAction]
    plan_battery_to_grid_w: list[float]
    plan_grid_export_w: list[float]
    # Raw Amber-format rows the full solve priced against.
    price_rows: list[dict[str, Any]] = field(default_factory=list)
    optimizer_template: Any = None
    plan_revision: int = 0
    # Battery loss already included in ``load_kw``.
    idle_loss_kw: list[float] = field(default_factory=list)
    # Actual import tariff per slot ($/kWh), before LP-only adjustments.
    display_import_prices: list[float] | None = None


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def amber_row_bounds(row: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """Return an Amber-format row's [start, end) interval."""
    end = _parse_time(row.get("endTime") or row.get("nemTime"))
    start = _parse_time(row.get("startTime"))
    if start is None and end is not None:
        try:
            start = end - timedelta(minutes=int(row.get("duration")))
        except (TypeError, ValueError):
            start = None
    if start is None or end is None or end <= start:
        return None
    return start, end


def amber_raw_price_c(
    rows: list[dict[str, Any]],
    when: datetime,
    channel: str,
) -> float | None:
    """Raw ``perKwh`` (c/kWh) of the row covering ``when`` for one channel.

    A settled ``CurrentInterval`` row wins over a forecast for the same time.
    """
    best: tuple[int, float] | None = None
    for row in rows or ():
        if not isinstance(row, dict) or row.get("channelType") != channel:
            continue
        bounds = amber_row_bounds(row)
        if bounds is None or not bounds[0] <= when < bounds[1]:
            continue
        try:
            value = float(row.get("perKwh"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        rank = 1 if row.get("type") == "CurrentInterval" else 0
        if best is None or rank > best[0]:
            best = (rank, value)
    return best[1] if best is not None else None


def current_interval_end(rows: list[dict[str, Any]]) -> datetime | None:
    """End of the settled current interval in Amber-format ``current`` rows."""
    ends = [
        bounds[1]
        for row in rows or ()
        if isinstance(row, dict)
        and row.get("type", "CurrentInterval") == "CurrentInterval"
        and (bounds := amber_row_bounds(row)) is not None
    ]
    return min(ends) if ends else None


def slot_index(timestamps: list[datetime], interval_minutes: int, now: datetime) -> int | None:
    """Index of the plan slot containing ``now``."""
    width = timedelta(minutes=max(1, int(interval_minutes or 5)))
    for index, start in enumerate(timestamps):
        if start <= now < start + width:
            return index
    return None


@dataclass(frozen=True)
class NearTermInputs:
    """Keyword arguments for ``BatteryOptimizer.optimize`` plus provenance."""

    start: int
    window: int
    kwargs: dict[str, Any]
    terminal_floor: float
    import_delta: float
    export_delta: float


def _slice(values: Any, start: int, end: int, default: Any) -> list[Any]:
    if values is None:
        return [default] * (end - start)
    out = list(values[start:end])
    if len(out) < end - start:
        out.extend([default] * (end - start - len(out)))
    return out


def build_near_term_inputs(
    snapshot: NearTermSnapshot,
    *,
    now: datetime,
    soc: float,
    live_rows: list[dict[str, Any]],
    initial_solar_energy_kwh: float = 0.0,
    window_slots: int = NEAR_TERM_WINDOW_SLOTS,
) -> NearTermInputs | None:
    """Build the short repair solve, or ``None`` when it would change nothing.

    Only the slots inside the live settled interval receive the new price; the
    rest of the window keeps the forecast the full plan used. The price change
    is applied as the difference between the live raw price and the raw price
    the full solve saw for the same interval, so any provider adjustments the
    price builder applied to that slot are preserved.
    """
    start = slot_index(snapshot.timestamps, snapshot.interval_minutes, now)
    total = min(len(snapshot.timestamps), len(snapshot.plan_actions))
    if start is None or start >= total - 1:
        return None
    end = min(total, start + max(2, int(window_slots)))
    window = end - start

    live_end = current_interval_end(live_rows)
    if live_end is None:
        return None
    live_import = amber_raw_price_c(live_rows, now, "general")
    live_feed_in = amber_raw_price_c(live_rows, now, "feedIn")
    seen_import = amber_raw_price_c(snapshot.price_rows, now, "general")
    seen_feed_in = amber_raw_price_c(snapshot.price_rows, now, "feedIn")
    # $/kWh. Amber feed-in is negative when export is paid.
    import_delta = (
        (live_import - seen_import) / 100.0
        if live_import is not None and seen_import is not None
        else 0.0
    )
    export_delta = (
        -(live_feed_in - seen_feed_in) / 100.0
        if live_feed_in is not None and seen_feed_in is not None
        else 0.0
    )
    if (
        abs(import_delta) * 100.0 < NEAR_TERM_MIN_PRICE_DELTA_C
        and abs(export_delta) * 100.0 < NEAR_TERM_MIN_PRICE_DELTA_C
    ):
        return None

    timestamps = list(snapshot.timestamps[start:end])
    import_prices = _slice(snapshot.import_prices, start, end, 0.0)
    export_prices = _slice(snapshot.export_prices, start, end, 0.0)
    for offset, stamp in enumerate(timestamps):
        if stamp < live_end:
            import_prices[offset] += import_delta
            export_prices[offset] += export_delta

    plan = snapshot.plan_actions
    # The plan's LP-scheduled EV draw becomes fixed demand: the repair may not
    # move a car's charging, only the home battery around it.
    load_kw = [
        max(0.0, float(base or 0.0))
        + max(0.0, float(getattr(plan[start + offset], "ev_charge_w", 0.0) or 0.0)) / 1000.0
        for offset, base in enumerate(_slice(snapshot.load_kw, start, end, 0.0))
    ]

    export_allowed: bool | list[bool]
    if isinstance(snapshot.battery_export_allowed, bool):
        export_allowed = snapshot.battery_export_allowed
    else:
        export_allowed = [
            bool(value)
            for value in _slice(snapshot.battery_export_allowed, start, end, False)
        ]
    export_limits = (
        _slice(snapshot.grid_export_limits_w, start, end, None)
        if snapshot.grid_export_limits_w is not None
        else None
    )
    if snapshot.cost_neutral_active:
        # Cost Neutral caps discretionary export earnings across the day. The
        # repair cannot see the day, so it may only keep or reduce the plan's
        # battery export in each slot.
        allowed = (
            [export_allowed] * window
            if isinstance(export_allowed, bool)
            else list(export_allowed)
        )
        limits = list(export_limits) if export_limits is not None else [None] * window
        for offset in range(window):
            planned_battery_w = float(
                _slice(snapshot.plan_battery_to_grid_w, start + offset, start + offset + 1, 0.0)[0]
                or 0.0
            )
            if planned_battery_w <= NEAR_TERM_EXPORT_THRESHOLD_W:
                allowed[offset] = False
                continue
            planned_grid_w = float(
                _slice(snapshot.plan_grid_export_w, start + offset, start + offset + 1, 0.0)[0]
                or 0.0
            )
            cap = planned_grid_w + NEAR_TERM_COST_NEUTRAL_EXPORT_HEADROOM_W
            limits[offset] = cap if limits[offset] is None else min(float(limits[offset]), cap)
        export_allowed = allowed
        export_limits = limits

    plan_end_soc = getattr(plan[end - 1], "soc", None)
    if plan_end_soc is None:
        return None
    terminal_floor = max(0.0, float(plan_end_soc) - NEAR_TERM_TERMINAL_SOC_TOLERANCE)
    soc_floor_slots: list[float | None] = [None] * window
    soc_floor_slots[-1] = terminal_floor

    if snapshot.export_reserve_floor_slots is not None:
        export_floor: float | list[float] | None = [
            float(value or 0.0)
            for value in _slice(snapshot.export_reserve_floor_slots, start, end, 0.0)
        ]
    else:
        export_floor = snapshot.export_reserve_floor

    kwargs: dict[str, Any] = {
        "import_prices": import_prices,
        "export_prices": export_prices,
        "solar_forecast": _slice(snapshot.solar_kw, start, end, 0.0),
        "load_forecast": load_kw,
        "current_soc": max(0.0, min(1.0, float(soc))),
        "cost_function": snapshot.cost_function,
        "acquisition_cost_kwh": snapshot.acquisition_cost_kwh,
        "allow_battery_export": export_allowed,
        "block_battery_charge": [
            bool(value) for value in _slice(snapshot.battery_charge_blocked, start, end, False)
        ],
        "allow_grid_charge": snapshot.allow_grid_charge,
        "grid_charge_allowed": [
            bool(value) for value in _slice(snapshot.grid_charge_allowed, start, end, True)
        ],
        "export_reserve_floor": export_floor,
        "schedule_timestamps": timestamps,
        "priority_export_slots": [
            bool(value) for value in _slice(snapshot.priority_export_slots, start, end, False)
        ],
        "priority_export_enabled": any(
            _slice(snapshot.priority_export_slots, start, end, False)
        ),
        "disable_idle": snapshot.disable_idle,
        "grid_export_limits_w": export_limits,
        "prevent_simultaneous_grid_flow": snapshot.prevent_simultaneous_grid_flow,
        "profit_max_solar_export_slots": [
            bool(value)
            for value in _slice(snapshot.profit_max_solar_export_slots, start, end, False)
        ],
        "price_valid_slots": (
            [bool(value) for value in _slice(snapshot.price_valid_slots, start, end, True)]
            if snapshot.price_valid_slots is not None
            else None
        ),
        "acquisition_cost_known_zero": snapshot.acquisition_cost_known_zero,
        "initial_solar_energy_kwh": max(0.0, float(initial_solar_energy_kwh or 0.0)),
        "soc_floor_slots": soc_floor_slots,
    }
    return NearTermInputs(
        start=start,
        window=window,
        kwargs=kwargs,
        terminal_floor=terminal_floor,
        import_delta=import_delta,
        export_delta=export_delta,
    )


def prepare_near_term_optimizer(snapshot: NearTermSnapshot, start: int, window: int) -> Any:
    """Return an independent optimizer configured like the committed solve."""
    import copy

    template = snapshot.optimizer_template
    if template is None:
        return None
    optimizer = copy.copy(template)
    if snapshot.backup_reserve is not None:
        optimizer.backup_reserve = snapshot.backup_reserve
    # Stored energy left at the window end has no value of its own: the
    # terminal floor already reserves what the full plan needs afterwards.
    optimizer.terminal_weight = 0.0
    optimizer._soc_target_bounds = None
    optimizer._regression_recorder = None
    optimizer.set_quota_bonus_groups(
        import_group_ids=None,
        import_caps_by_group=None,
        export_group_ids=None,
        export_caps_by_group=None,
    )
    deadline = snapshot.pre_window_slot
    if deadline is not None and 0 < deadline - start <= window:
        optimizer.pre_window_slot = deadline - start
        optimizer.pre_window_soc_target = snapshot.pre_window_soc_target
    else:
        optimizer.pre_window_slot = None
        optimizer.pre_window_soc_target = 0.0
    return optimizer


def near_term_result_usable(result: Any, inputs: NearTermInputs) -> str | None:
    """Return why a repair result must be discarded, or ``None`` if usable."""
    if result is None:
        return "no_result"
    if getattr(result, "solver_used", None) != "highs":
        return f"solver_{getattr(result, 'solver_used', None)}"
    if not getattr(result, "feasible", False) or getattr(result, "degraded", False):
        return "infeasible"
    stats = getattr(result, "lp_stats", {}) or {}
    if stats.get("soc_targets_dropped"):
        return "terminal_floor_dropped"
    reason = str(stats.get("fallback_reason") or "")
    if reason and not reason.endswith("projected_highs"):
        return reason
    actions = list(getattr(getattr(result, "schedule", None), "actions", None) or [])
    if len(actions) != inputs.window:
        return "window_mismatch"
    end_soc = getattr(actions[-1], "soc", None)
    if end_soc is None or end_soc < inputs.terminal_floor - 0.005:
        return "terminal_floor_missed"
    return None


def patch_schedule(
    schedule: OptimizationSchedule,
    plan_actions: list[ScheduleAction],
    start: int,
    repaired: list[ScheduleAction],
) -> OptimizationSchedule:
    """Replace the repaired window in a copy of the committed schedule."""
    actions = list(schedule.actions)
    for offset, action in enumerate(repaired):
        index = start + offset
        if index >= len(actions) or index >= len(plan_actions):
            break
        planned = plan_actions[index]
        actions[index] = replace(
            action,
            timestamp=planned.timestamp,
            ev_charge_w=planned.ev_charge_w,
        )
    return replace(schedule, actions=actions)


def patch_series(
    values: list[float] | None,
    start: int,
    repaired: list[float] | None,
) -> list[float] | None:
    """Replace the repaired window in a copy of one per-slot plan series."""
    if values is None:
        return None
    out = list(values)
    for offset, value in enumerate(repaired or ()):
        if start + offset < len(out):
            out[start + offset] = value
    return out
