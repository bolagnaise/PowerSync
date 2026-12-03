"""Controlled Powerwall calibration: planner phases and LP SOC targets."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
START = datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc)
_SENTINEL = object()
_STUBS = (
    "homeassistant",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.optimization",
    "power_sync.optimization.battery_efficiency",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.schedule_reader",
    "power_sync.solar_production",
)


@pytest.fixture()
def planner():
    spec = importlib.util.spec_from_file_location(
        "controlled_calibration_under_test",
        COMPONENT_ROOT / "optimization" / "controlled_calibration.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture()
def optimizer_module():
    saved = {name: sys.modules.get(name, _SENTINEL) for name in _STUBS}
    for name in _STUBS:
        sys.modules.pop(name, None)
    ha_root = types.ModuleType("homeassistant")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")
    ha_dt.now = lambda *a, **k: START
    ha_dt.utcnow = lambda *a, **k: START
    ha_dt.UTC = timezone.utc
    ha_util.dt = ha_dt
    ha_root.util = ha_util
    sys.modules["homeassistant"] = ha_root
    sys.modules["homeassistant.util"] = ha_util
    sys.modules["homeassistant.util.dt"] = ha_dt
    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = package
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync.optimization"] = optimization
    try:
        yield importlib.import_module("power_sync.optimization.battery_optimizer")
    finally:
        for name in _STUBS:
            if saved[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved[name]


def _day(n: int = 48):
    """A 30-minute day from 16:00: evening peak, free midday, solar."""
    hours = [(16 + i / 2) % 24 for i in range(n)]
    timestamps = [START + timedelta(minutes=30 * i) for i in range(n)]
    imp = [0.50 if 16 <= h < 21 else (0.0 if 11 <= h < 14 else 0.25) for h in hours]
    exp = [0.15 if 16 <= h < 21 else 0.05 for h in hours]
    solar = [max(0.0, 6 * (1 - abs(h - 12.5) / 5.5)) if 7 <= h < 18 else 0.0 for h in hours]
    load = [2.0 if 17 <= h < 22 else 0.8 for h in hours]
    return hours, timestamps, imp, exp, solar, load


def _inputs(planner, *, soc, now=START, export=True, n=48, **overrides):
    _, timestamps, imp, exp, solar, load = _day(n)
    values = dict(
        now=now,
        timestamps=timestamps,
        import_prices=imp,
        export_prices=exp,
        solar_kw=solar,
        load_kw=load,
        current_soc=soc,
        capacity_kwh=54.0,
        max_charge_kw=20.0,
        max_discharge_kw=20.0,
        efficiency=0.92,
        export_allowed=[export] * n,
        grid_charge_allowed=[True] * n,
        allow_grid_charge=True,
        natural_floor_soc=0.05,
    )
    values.update(overrides)
    return planner.ControlledCalibrationInputs(**values)


def test_drain_plan_targets_free_refill_window_after_peak(planner):
    state = planner.ControlledCalibrationState()
    plan = planner.plan_controlled_calibration(state, _inputs(planner, soc=0.72))

    assert state.phase == planner.PHASE_DRAINING
    # The refill uses the cheapest energy (free 11:00-14:00 grid, then
    # morning solar at its forgone export value); the drain must be finished
    # before the first of those slots, after the evening peak has paid for it.
    assert state.refill_start.day == 29 and 7 <= state.refill_start.hour <= 11
    assert state.refill_end.day == 29 and 11 <= state.refill_end.hour <= 14
    drain_idx = [i for i, v in enumerate(plan.soc_ceiling_slots) if v is not None]
    assert len(drain_idx) == 1
    assert plan.soc_ceiling_slots[drain_idx[0]] == pytest.approx(0.10)
    floors = [i for i, v in enumerate(plan.soc_floor_slots) if v is not None]
    assert floors and floors[0] > drain_idx[0]
    # One hour of 30-minute slots held full, plus the slot reaching full.
    assert len(floors) == 3
    assert plan.status["active"] is True


def test_drain_target_respects_hardware_floor(planner):
    state = planner.ControlledCalibrationState()
    plan = planner.plan_controlled_calibration(
        state, _inputs(planner, soc=0.72, natural_floor_soc=0.2)
    )
    assert max(v for v in plan.soc_ceiling_slots if v is not None) == pytest.approx(0.2)
    assert plan.status["drain_soc"] == pytest.approx(0.2)


def test_window_is_kept_between_replans(planner):
    state = planner.ControlledCalibrationState()
    planner.plan_controlled_calibration(state, _inputs(planner, soc=0.72))
    chosen = state.refill_start
    planner.plan_controlled_calibration(
        state, _inputs(planner, soc=0.6, now=START + timedelta(hours=2))
    )
    assert state.refill_start == chosen


def test_phases_drain_refill_hold_complete(planner):
    state = planner.ControlledCalibrationState()
    planner.plan_controlled_calibration(state, _inputs(planner, soc=0.72))

    later = START + timedelta(hours=18)
    plan = planner.plan_controlled_calibration(state, _inputs(planner, soc=0.11, now=later))
    assert state.phase == planner.PHASE_REFILLING
    assert plan.soc_ceiling_slots is None
    assert any(v is not None for v in plan.soc_floor_slots)

    full_at = later + timedelta(hours=3)
    plan = planner.plan_controlled_calibration(state, _inputs(planner, soc=0.99, now=full_at))
    assert state.phase == planner.PHASE_HOLDING
    assert plan.soc_floor_slots[0] == pytest.approx(1.0)

    plan = planner.plan_controlled_calibration(
        state, _inputs(planner, soc=0.985, now=full_at + timedelta(minutes=61))
    )
    assert state.phase == planner.PHASE_COMPLETED
    assert plan.soc_ceiling_slots is None and plan.soc_floor_slots is None

    # A request that lingers after its cycle is shown, never re-cycled
    # (owner evidence 2026-11-26..12-04: full cycles don't clear it).
    for later_h in (2, 26, 24 * 5):
        plan = planner.plan_controlled_calibration(
            state, _inputs(planner, soc=0.9, now=full_at + timedelta(hours=later_h))
        )
        assert plan.status["reason"] == "request_lingering_after_cycle"
        assert plan.status["lingering"] is True
        assert plan.soc_ceiling_slots is None and plan.soc_floor_slots is None
    assert state.phase == planner.PHASE_COMPLETED
    assert state.cycles_this_request == 1


def test_no_cycle_after_teslas_own_calibration(planner):
    state = planner.ControlledCalibrationState(tesla_took_over_at=START)
    plan = planner.plan_controlled_calibration(state, _inputs(planner, soc=0.72))
    assert state.phase == planner.PHASE_IDLE
    assert plan.soc_ceiling_slots is None and plan.soc_floor_slots is None
    assert plan.status["reason"] == "request_lingering_after_tesla_calibration"
    restored = planner.ControlledCalibrationState.from_dict(state.to_dict())
    assert restored.tesla_took_over_at == START and restored.lingering


def test_reset_cycle_keeps_request_history(planner):
    state = planner.ControlledCalibrationState(
        phase="refilling", started_at=START, cycles_this_request=1,
        tesla_took_over_at=START,
    )
    state.reset_cycle()
    assert state.phase == planner.PHASE_IDLE and state.started_at is None
    assert state.cycles_this_request == 1 and state.tesla_took_over_at == START
    state.reset()
    assert state.cycles_this_request == 0 and state.tesla_took_over_at is None


def test_hold_restarts_when_soc_drops_out(planner):
    state = planner.ControlledCalibrationState(
        phase="holding",
        started_at=START,
        full_since=START,
        refill_end=START,
    )
    planner.plan_controlled_calibration(
        state, _inputs(planner, soc=0.9, now=START + timedelta(minutes=30))
    )
    assert state.phase == planner.PHASE_REFILLING
    assert state.full_since is None


def test_state_round_trips(planner):
    state = planner.ControlledCalibrationState()
    planner.plan_controlled_calibration(state, _inputs(planner, soc=0.72))
    restored = planner.ControlledCalibrationState.from_dict(state.to_dict())
    assert restored.to_dict() == state.to_dict()


def _optimizer(module):
    return module.BatteryOptimizer(
        capacity_wh=54000,
        max_charge_w=20000,
        max_discharge_w=20000,
        backup_reserve=0.05,
        hardware_reserve=0.05,
        interval_minutes=30,
        horizon_hours=24,
    )


def _solve(module, ceilings=None, floors=None, export=True):
    _, _, imp, exp, solar, load = _day()
    return _optimizer(module).optimize(
        import_prices=imp,
        export_prices=exp,
        solar_forecast=solar,
        load_forecast=load,
        current_soc=0.72,
        allow_battery_export=export,
        soc_ceiling_slots=ceilings,
        soc_floor_slots=floors,
    )


def _targets(drain_hour=10.5, hold=(13.5, 14.0)):
    hours = _day()[0]
    ceilings = [None] * 48
    floors = [None] * 48
    ceilings[hours.index(drain_hour)] = 0.10
    for hour in hold:
        floors[hours.index(hour)] = 0.99
    return ceilings, floors


def _soc_after(result, hour):
    hours = _day()[0]
    # ScheduleAction.soc is the projected SOC at the end of that slot.
    return result.schedule.actions[hours.index(hour)].soc


def test_lp_meets_drain_and_full_targets(optimizer_module):
    ceilings, floors = _targets()
    result = _solve(optimizer_module, ceilings, floors)

    assert result.solver_used == "highs"
    assert result.lp_stats.get("soc_targets_applied") == 3
    # Morning solar in self-consumption can lift SOC slightly before the
    # boundary; what Tesla needs is the trough before the refill.
    hours = _day()[0]
    trough = min(
        result.schedule.actions[i].soc
        for i in range(hours.index(5.0), hours.index(11.0))
    )
    assert trough <= 0.10 + 0.01
    assert _soc_after(result, 13.5) >= 0.99 - 0.01


def test_lp_relaxes_unreachable_drain_without_failing(optimizer_module):
    ceilings, floors = _targets()
    result = _solve(optimizer_module, ceilings, floors, export=False)

    assert result.solver_used == "highs"
    assert result.feasible is True
    assert "soc_targets_dropped" not in result.lp_stats
    # Without export, household load alone cannot reach 10% by 11:00, but
    # the plan still drains as far as it can and refills to full.
    baseline = _solve(optimizer_module, export=False)
    assert _soc_after(result, 10.5) <= _soc_after(baseline, 10.5) + 1e-6
    assert _soc_after(result, 13.5) >= 0.98


def test_lp_without_targets_is_unchanged(optimizer_module):
    first = _solve(optimizer_module)
    second = _solve(optimizer_module, [None] * 48, [None] * 48)
    assert [a.soc for a in first.schedule.actions] == pytest.approx(
        [a.soc for a in second.schedule.actions]
    )
    assert "soc_targets_applied" not in second.lp_stats


def test_unusable_target_plan_falls_back_to_plain_solve(optimizer_module, monkeypatch):
    optimizer = _optimizer(optimizer_module)
    original = optimizer._optimize_core
    calls = []

    def core(**kwargs):
        calls.append(optimizer._soc_target_bounds)
        result = original(**kwargs)
        if optimizer._soc_target_bounds:
            result.feasible = False
        return result

    monkeypatch.setattr(optimizer, "_optimize_core", core)
    ceilings, floors = _targets()
    _, _, imp, exp, solar, load = _day()
    result = optimizer.optimize(
        import_prices=imp,
        export_prices=exp,
        solar_forecast=solar,
        load_forecast=load,
        current_soc=0.72,
        allow_battery_export=True,
        soc_ceiling_slots=ceilings,
        soc_floor_slots=floors,
    )
    assert calls[0] and calls[1] is None
    assert result.lp_stats["soc_targets_dropped"] is True
    assert result.feasible is True
    assert optimizer._soc_target_bounds is None


def test_targets_conflicting_with_a_deadline_stay_in_one_solve(
    optimizer_module, monkeypatch
):
    """Live 2026-12-01: hard calibration SOC bounds collided with other plan
    constraints, every cycle's first solve was infeasible and the targets were
    dropped. Soft targets keep one feasible solve and the cycle's intent."""
    optimizer = _optimizer(optimizer_module)
    optimizer.pre_window_slot = 20
    optimizer.pre_window_soc_target = 0.9
    calls = []
    original = optimizer._optimize_core

    def core(**kwargs):
        calls.append(bool(optimizer._soc_target_bounds))
        return original(**kwargs)

    monkeypatch.setattr(optimizer, "_optimize_core", core)
    _, _, imp, exp, solar, load = _day()
    ceilings = [None] * 48
    ceilings[19] = 0.10  # drain target in the same slot as a 90% deadline
    floors = [None] * 48
    result = optimizer.optimize(
        import_prices=imp, export_prices=exp, solar_forecast=solar,
        load_forecast=load, current_soc=0.72, allow_battery_export=True,
        soc_ceiling_slots=ceilings, soc_floor_slots=floors,
    )
    assert result.feasible and result.solver_used == "highs"
    assert result.lp_stats.get("soc_targets_applied") == 1
    assert "soc_targets_dropped" not in result.lp_stats
    assert calls == [True]


def test_cost_neutral_cap_outranks_soft_drain_target(optimizer_module):
    """Why the coordinator pauses Cost Neutral during a calibration drain:
    the earnings cap is hard and the drain target soft, so with a small cap
    the plan cannot export the battery down to the drain target."""
    hours, timestamps, imp, exp, solar, load = _day()
    ceilings, floors = _targets()
    capped = _optimizer(optimizer_module).optimize(
        import_prices=imp, export_prices=exp, solar_forecast=solar,
        load_forecast=load, current_soc=0.72, allow_battery_export=True,
        schedule_timestamps=timestamps, soc_ceiling_slots=ceilings,
        soc_floor_slots=floors, cost_neutral_earnings_cap=0.0,
        cost_neutral_slots=[True] * 48,
    )
    trough = min(a.soc for a in capped.schedule.actions[: hours.index(11.0)])
    assert capped.lp_stats.get("soc_targets_applied") == 3
    assert trough > 0.15


GOAL_TERMINAL_WEIGHTS = {"standard": 1.0, "profit_max": 0.3}


def _goal_solve(module, goal, *, acquisition_cost=0.0, charge_holds=None):
    _, timestamps, imp, exp, solar, load = _day()
    ceilings, floors = _targets()
    holds = charge_holds or [False] * 48
    return module.BatteryOptimizer(
        capacity_wh=54000,
        max_charge_w=20000,
        max_discharge_w=20000,
        backup_reserve=0.05,
        hardware_reserve=0.05,
        interval_minutes=30,
        horizon_hours=24,
        terminal_weight=GOAL_TERMINAL_WEIGHTS[goal],
    ).optimize(
        import_prices=imp,
        export_prices=exp,
        solar_forecast=solar,
        load_forecast=load,
        current_soc=0.72,
        allow_battery_export=True,
        schedule_timestamps=timestamps,
        acquisition_cost_kwh=acquisition_cost,
        block_battery_charge=holds,
        profit_max_solar_export_slots=holds,
        soc_ceiling_slots=ceilings,
        soc_floor_slots=floors,
    )


def _drain_trough(result):
    hours = _day()[0]
    return min(a.soc for a in result.schedule.actions[: hours.index(11.0)])


@pytest.mark.parametrize("goal", ["standard", "profit_max"])
@pytest.mark.parametrize("acquisition_cost", [0.0, 0.20])
def test_calibration_drains_and_refills_in_each_battery_goal(
    optimizer_module, goal, acquisition_cost,
):
    """Owner question 2026-12-02: does calibration work in Standard and Profit
    Max? With stored energy worth more than the 0.05-0.15 export price,
    Standard capped export to home load (a hard bound) and the drain stopped
    near 40%. A planned drain may now export below acquisition cost."""
    result = _goal_solve(
        optimizer_module, goal, acquisition_cost=acquisition_cost
    )
    assert result.solver_used == "highs"
    assert result.lp_stats.get("soc_targets_applied") == 3
    assert "soc_targets_dropped" not in result.lp_stats
    assert _drain_trough(result) <= 0.10 + 0.01
    assert _soc_after(result, 13.5) >= 0.99 - 0.01


def test_below_acquisition_export_stays_capped_without_a_drain(optimizer_module):
    hours, timestamps, imp, exp, solar, load = _day()
    result = _optimizer(optimizer_module).optimize(
        import_prices=imp, export_prices=exp, solar_forecast=solar,
        load_forecast=load, current_soc=0.72, allow_battery_export=True,
        schedule_timestamps=timestamps, acquisition_cost_kwh=0.20,
    )
    # No calibration: export at 0.05-0.15 stays below the 0.20 stored-energy
    # cost, so nothing is exported before the free midday charge.
    assert all(
        watts == 0.0
        for watts in result.schedule.battery_export_w[: hours.index(11.0)]
    )


def test_profit_max_hold_in_refill_window_blocks_refill(optimizer_module):
    """Why the coordinator releases Profit Max holds in the refill window:
    a hold blocks battery charging outright and outranks the refill target."""
    hours = _day()[0]
    holds = [11 <= h < 14 for h in hours]
    blocked = _goal_solve(optimizer_module, "profit_max", charge_holds=holds)
    assert _soc_after(blocked, 13.5) < 0.5
    released = _goal_solve(optimizer_module, "profit_max")
    assert _soc_after(released, 13.5) >= 0.99 - 0.01


def test_drained_without_planned_window_refills_in_cheapest_window(planner):
    """Owner report 2026-12-03: a restart lost the planned refill window.

    With the battery already drained the planner charged as soon as
    possible, importing about 14 kW at 31c from 03:00 instead of waiting for
    solar and the free midday window.
    """
    state = planner.ControlledCalibrationState()
    plan = planner.plan_controlled_calibration(
        state, _inputs(planner, soc=0.05)  # 16:00, evening peak at 50c
    )

    assert state.phase == planner.PHASE_REFILLING
    # Full is required at the end of the free 11:00-14:00 window, not
    # within a couple of hours of peak-price import.
    assert state.refill_end - START >= timedelta(hours=19)
    assert 11 <= state.refill_end.hour <= 14
    floors = [i for i, v in enumerate(plan.soc_floor_slots) if v is not None]
    assert floors and floors[0] >= 38


def test_cheapest_refill_falls_back_when_no_cheap_window(planner):
    flat = _inputs(planner, soc=0.1, import_prices=[0.3] * 48, export_prices=[0.0] * 48,
                   solar_kw=[0.0] * 48)
    end, cost, first = planner.choose_cheapest_refill(flat)
    assert first == 0  # equal cost everywhere: earliest wins
    assert end > first and cost > 0


def _amber_inputs(planner, *, soc, n=48, **overrides):
    """Dynamic pricing with no free window: 8c midday is the cheapest."""
    hours = [(3 + i / 2) % 24 for i in range(n)]
    start = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)  # 03:00 local
    imp = [0.08 if 9 <= h < 15 else (0.40 if 16 <= h < 21 else 0.31) for h in hours]
    exp = [0.02 if 9 <= h < 15 else 0.10 for h in hours]
    solar = [max(0.0, 6 * (1 - abs(h - 12.5) / 5.5)) if 7 <= h < 18 else 0.0 for h in hours]
    values = dict(
        now=start,
        timestamps=[start + timedelta(minutes=30 * i) for i in range(n)],
        import_prices=imp,
        export_prices=exp,
        solar_kw=solar,
        load_kw=[0.8] * n,
    )
    values.update(overrides)
    return _inputs(planner, soc=soc, n=n, **values), start


def test_refill_uses_the_optimizers_cheapest_slots_without_a_free_window(planner):
    """Amber-style prices: refill from solar and 8c midday grid, not 31c night."""
    inputs, start = _amber_inputs(planner, soc=0.05)
    state = planner.ControlledCalibrationState()
    plan = planner.plan_controlled_calibration(state, inputs)

    assert state.phase == planner.PHASE_REFILLING
    # Full by the end of the cheap midday energy (09:00-15:00 local), never
    # by an as-soon-as-possible deadline in the 31c night.
    assert timedelta(hours=7) <= state.refill_end - start <= timedelta(hours=12)
    floors = [i for i, v in enumerate(plan.soc_floor_slots) if v is not None]
    assert floors[0] >= 14


def test_refill_waits_when_the_forecast_cannot_fill_cheaply(planner):
    """No deadline, so no forced purchase, when cheap energy runs out."""
    inputs, _ = _amber_inputs(
        planner, soc=0.05, n=12, allow_grid_charge=False,
    )
    state = planner.ControlledCalibrationState()
    plan = planner.plan_controlled_calibration(state, inputs)

    assert state.phase == planner.PHASE_REFILLING
    assert state.refill_end is None
    assert plan.soc_floor_slots is None and plan.soc_ceiling_slots is None
    assert plan.status["reason"] == "refill_beyond_forecast"


def test_refill_is_not_abandoned_after_72h_but_after_7_days(planner):
    inputs, start = _amber_inputs(planner, soc=0.4, allow_grid_charge=False, n=12)
    state = planner.ControlledCalibrationState(
        phase="refilling",
        started_at=start - timedelta(days=4),
        drained_at=start - timedelta(days=3, hours=12),
    )
    planner.plan_controlled_calibration(state, inputs)
    assert state.phase == planner.PHASE_REFILLING

    state.drained_at = start - timedelta(days=8)
    plan = planner.plan_controlled_calibration(state, inputs)
    assert state.phase == planner.PHASE_COMPLETED
    assert plan.status["reason"] == "refill_abandoned_after_7d"


def test_refill_end_is_replanned_from_measured_soc(planner):
    """Owner site 2026-12-04 (GloBird, free 10:00-14:00).

    The refill end (12:40) was chosen while draining, assuming the battery
    would charge from solar from 05:00.  At 09:00 it was still at 14%, and the
    stored end acted as a deadline: the optimizer imported ~8 kW at 31c before
    the free window to be full by 12:40.  The end must follow the cheapest
    remaining slots from the measured SOC instead.
    """
    n = 48
    start = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)  # treat as local
    hours = [(9 + i / 2) % 24 for i in range(n)]
    imp = [
        0.0 if 10 <= h < 14 else (0.51 if 18 <= h < 21 else 0.31) for h in hours
    ]
    exp = [0.08 if 16 <= h < 23 else 0.0 for h in hours]
    stale_end = datetime(2026, 12, 4, 12, 40, tzinfo=timezone.utc)
    state = planner.ControlledCalibrationState(
        phase="refilling",
        started_at=start - timedelta(hours=26),
        drained_at=start - timedelta(hours=12),
        refill_start=start - timedelta(hours=4),
        refill_end=stale_end,
    )
    inputs = _inputs(
        planner,
        soc=0.14,
        now=start,
        n=n,
        timestamps=[start + timedelta(minutes=30 * i) for i in range(n)],
        import_prices=imp,
        export_prices=exp,
        solar_kw=[1.0] * n,
        load_kw=[1.5] * n,
        max_charge_kw=15.9,
    )

    plan = planner.plan_controlled_calibration(state, inputs)

    assert state.phase == planner.PHASE_REFILLING
    assert state.refill_end > stale_end
    assert state.refill_end <= datetime(2026, 12, 4, 14, 0, tzinfo=timezone.utc)
    floors = [i for i, v in enumerate(plan.soc_floor_slots) if v is not None]
    # Not full required before 13:00 (slot boundary 8 from 09:00).
    assert floors[0] >= 8
    # Filling by that end costs nothing: no 31c energy is needed.
    _, cost, _ = planner.choose_cheapest_refill(
        planner.ControlledCalibrationInputs(**{**inputs.__dict__, "drain_soc": 0.14})
    )
    assert cost == pytest.approx(0.0)
