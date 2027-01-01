"""Regression tests for battery-to-grid export gating."""

from __future__ import annotations

import importlib
import ast
import json
import logging
import sys
import textwrap
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"

_SENTINEL = object()

_STUB_MODULE_NAMES = (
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


def _install_stubs() -> None:
    ha_root = types.ModuleType("homeassistant")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")
    ha_dt.now = lambda *args, **kwargs: datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
    ha_dt.utcnow = lambda *args, **kwargs: datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
    ha_dt.UTC = timezone.utc
    ha_util.dt = ha_dt
    ha_root.util = ha_util

    sys.modules["homeassistant"] = ha_root
    sys.modules["homeassistant.util"] = ha_util
    sys.modules["homeassistant.util.dt"] = ha_dt

    ps_module = types.ModuleType("power_sync")
    ps_module.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = ps_module

    optimization_module = types.ModuleType("power_sync.optimization")
    optimization_module.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync.optimization"] = optimization_module


@pytest.fixture()
def battery_optimizer_module():
    saved_modules = {
        name: sys.modules.get(name, _SENTINEL)
        for name in _STUB_MODULE_NAMES
    }
    for name in _STUB_MODULE_NAMES:
        sys.modules.pop(name, None)

    _install_stubs()
    module = importlib.import_module("power_sync.optimization.battery_optimizer")
    try:
        yield module
    finally:
        for name in _STUB_MODULE_NAMES:
            if saved_modules[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_modules[name]


def _optimizer(module):
    return module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )


def test_update_config_applies_horizon_hours(battery_optimizer_module):
    optimizer = _optimizer(battery_optimizer_module)

    optimizer.update_config(horizon_hours=12)

    assert optimizer.horizon_hours == 12
    assert optimizer._align_forecasts([0.1] * 200, [0.1] * 200, [0.0] * 200, [0.0] * 200) == 144


def test_learned_physical_efficiency_keeps_legacy_economic_arbitrage_guard(
    battery_optimizer_module,
):
    efficiency_module = importlib.import_module(
        "power_sync.optimization.battery_efficiency"
    )
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
    )
    optimizer.apply_resolved_parameters(
        efficiency_module.ResolvedOptimizerParameters(
            charge_efficiency=0.99,
            discharge_efficiency=0.99,
            physical_round_trip_efficiency=0.99**2,
            economic_round_trip_efficiency=0.92**2,
            battery_efficiency_confidence=1.0,
            battery_efficiency_source="learned",
            battery_efficiency_candidate_rte=0.98,
        )
    )

    result = optimizer.optimize(
        import_prices=[0.10, 0.50],
        export_prices=[0.0, 0.11],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 0.0],
        current_soc=0.0,
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert max(result.grid_import_w) == pytest.approx(0.0, abs=0.1)
    assert max(result.grid_export_w) == pytest.approx(0.0, abs=0.1)
    assert optimizer.physical_round_trip_efficiency == pytest.approx(0.99**2)
    assert optimizer.economic_round_trip_efficiency == pytest.approx(0.92**2)


def test_grid_import_limit_caps_grid_sourced_charge(battery_optimizer_module):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=100000,
        max_charge_w=13600,
        max_discharge_w=13600,
        max_grid_import_w=11100,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 12

    result = optimizer.optimize(
        import_prices=[0.0] * 6 + [0.50] * 6,
        export_prices=[0.0] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[1.0] * n,
        current_soc=0.20,
        allow_grid_charge=True,
    )

    assert max(result.grid_import_w) <= 11100.1
    assert max(action.battery_charge_w for action in result.schedule.actions) == pytest.approx(
        10100.0,
        abs=0.1,
    )


@pytest.mark.parametrize("use_highs", [True, False])
def test_manual_discharge_projection_stays_fixed_in_both_solver_paths(
    battery_optimizer_module,
    monkeypatch,
    use_highs,
):
    """Manual discharge is fixed before any coordinator post-processing."""
    if use_highs and not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", use_highs)

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=48_000,
        max_charge_w=22_000,
        max_discharge_w=22_000,
        backup_reserve=0.80,
        hardware_reserve=0.05,
        efficiency=0.92,
        interval_minutes=5,
        horizon_hours=4,
        terminal_weight=0.3,
    )
    n = 48
    manual_slots = ["export"] * 6 + [None] * (n - 6)
    required_discharge_kw = [22.0] * 6 + [0.0] * (n - 6)
    result = optimizer.optimize(
        import_prices=[0.2163] * n,
        export_prices=[0.28] * n,
        solar_forecast=[5.0] * 6 + [2.0] * 10 + [0.0] * (n - 16),
        load_forecast=[1.0] * n,
        current_soc=1.0,
        allow_battery_export=[True] * n,
        block_battery_charge=[False] * n,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * n,
        export_reserve_floor=0.80,
        schedule_timestamps=[
            datetime(2026, 10, 6, 6, 10, tzinfo=timezone.utc)
            + timedelta(minutes=5 * idx)
            for idx in range(n)
        ],
        manual_control={
            "mode_slots": manual_slots,
            "required_charge_kw": [0.0] * n,
            "required_discharge_kw": required_discharge_kw,
        },
    )

    assert result.feasible is True
    assert result.solver_used == ("highs" if use_highs else "greedy")
    assert [action.action for action in result.schedule.actions[:6]] == [
        "export"
    ] * 6
    assert [action.battery_discharge_w for action in result.schedule.actions[:6]] == (
        pytest.approx([22_000.0] * 6, abs=0.1)
    )


@pytest.mark.parametrize("use_highs", [True, False])
@pytest.mark.parametrize("allow_grid_charge", [True, False])
def test_negative_import_grid_only_blocks_discharge_and_respects_charge_permission(
    battery_optimizer_module, monkeypatch, use_highs, allow_grid_charge,
):
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", use_highs)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.15,
        efficiency=0.95,
        interval_minutes=5,
        horizon_hours=1,
    )
    result = optimizer.optimize(
        import_prices=[-0.20] * 6 + [0.50] * 6,
        export_prices=[0.80] * 6 + [0.00] * 6,
        solar_forecast=[0.0] * 12,
        load_forecast=[2.0] * 12,
        current_soc=0.5,
        allow_battery_export=True,
        allow_grid_charge=allow_grid_charge,
        disable_idle=True,
        grid_only_slots=[True] * 6 + [False] * 6,
    )

    assert result.solver_used == ("highs" if use_highs else "greedy")
    held = result.schedule.actions[:6]
    assert all(action.battery_discharge_w == 0 for action in held)
    assert all(action.reason == "negative_import_grid_only" for action in held)
    assert result.grid_import_w[:6] == pytest.approx(
        [2000 + action.battery_charge_w for action in held], abs=1,
    )
    assert any(action.battery_charge_w > 0 for action in held) == allow_grid_charge
    assert any(action.battery_discharge_w > 0 for action in result.schedule.actions[6:])


def test_demand_import_protection_charges_before_demand_when_battery_is_at_reserve(
    battery_optimizer_module,
):
    config = importlib.import_module("power_sync.demand_charge_config")
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.15,
        efficiency=0.92,
        interval_minutes=30,
        horizon_hours=1,
    )
    retail_prices = [0.40, -0.15]
    export_prices = [0.0, 0.0]
    result = optimizer.optimize(
        import_prices=config.demand_import_objective_prices(
            retail_prices, export_prices, [False, True],
            optimizer.economic_round_trip_efficiency,
        ),
        export_prices=export_prices,
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 2.0],
        current_soc=0.15,
        allow_battery_export=False,
        allow_grid_charge=True,
        grid_charge_allowed=[True, False],
    )

    assert result.feasible and result.solver_used == "highs"
    before, demand = result.schedule.actions
    assert before.action == "charge"
    assert demand.battery_discharge_w == pytest.approx(2000.0, abs=1)
    assert result.grid_import_w[1] == pytest.approx(0.0, abs=1)
    assert retail_prices == [0.40, -0.15]


@pytest.mark.parametrize("target", [.5, .8])
@pytest.mark.parametrize("solar_scale", [.5, 1.0])
@pytest.mark.parametrize("no_idle", [False, True])
def test_charge_by_time_target_does_not_cap_profitable_charging(
    battery_optimizer_module, target, solar_scale, no_idle,
):
    """The target is a minimum: a lower one must not cut the evening fill."""
    start = datetime(2026, 12, 8, 9, 15)
    stamps = [start + timedelta(minutes=5 * slot) for slot in range(576)]

    def curve(points):
        values = []
        for stamp in stamps:
            hour = stamp.hour + stamp.minute / 60
            (x0, y0), (x1, y1) = next(
                pair for pair in zip(points, points[1:]) if pair[0][0] <= hour < pair[1][0]
            )
            values.append(y0 + (y1 - y0) * (hour - x0) / (x1 - x0))
        return values

    retail = curve([(0, .175), (6, .17), (9, .12), (12.5, .113), (13.5, .09), (14.5, .08),
        (15, .08), (16, .10), (18, .165), (19, .185), (21, .187), (24, .175)])
    export = curve([(0, .10), (6, .095), (9, .05), (12, .033), (14, .005), (15, .005),
        (16, .02), (16.5, .08), (18, .13), (19, .148), (20.99, .15), (21, .112), (24, .10)])
    load = curve([(0, .8), (6, .8), (8, 1.2), (12, 2), (18, 2.5), (21, 2), (24, .9)])
    solar = [solar_scale * v for v in curve([(0, 0), (6, 0), (8, 3), (12, 8), (14, 8), (16, 5), (19.5, 0), (24, 0)])]
    demand = [15 <= s.hour < 21 for s in stamps]

    def plan(soc_target):
        optimizer = battery_optimizer_module.BatteryOptimizer(
            capacity_wh=54_000, max_charge_w=20_000, max_discharge_w=20_000,
            max_grid_export_w=30_000, backup_reserve=.2, hardware_reserve=.05,
            efficiency=.803 ** .5, interval_minutes=5, horizon_hours=48,
            allow_greedy_fallback=False,
        )
        if soc_target is not None:
            optimizer.pre_window_soc_target = soc_target
            optimizer.pre_window_slot = 69  # 15:00
        result = optimizer.optimize(
            import_prices=retail, export_prices=export, solar_forecast=solar,
            load_forecast=load, current_soc=.08, acquisition_cost_kwh=.10,
            allow_battery_export=True, allow_grid_charge=True,
            grid_charge_allowed=[not slot for slot in demand],
            schedule_timestamps=stamps, disable_idle=no_idle,
        )
        assert result.feasible and result.solver_used == "highs"
        return result

    without, with_target = plan(None), plan(target)
    assert without.schedule.actions[68].soc > target + .05
    assert with_target.schedule.actions[68].soc == pytest.approx(
        without.schedule.actions[68].soc, abs=.01
    )


@pytest.mark.parametrize("load_scale", [1.0, 1.6])
@pytest.mark.parametrize("hardware_reserve", [0.0, 0.1])
def test_no_idle_charges_enough_for_the_whole_demand_window(
    battery_optimizer_module, load_scale, hardware_reserve,
):
    """No Idle spends energy the first solve held, so charging must grow."""
    config = importlib.import_module("power_sync.demand_charge_config")
    start = datetime(2026, 12, 7, 12, 55)
    stamps = [start + timedelta(minutes=5 * slot) for slot in range(576)]

    def curve(points):
        values = []
        for stamp in stamps:
            hour = stamp.hour + stamp.minute / 60
            (x0, y0), (x1, y1) = next(
                pair for pair in zip(points, points[1:]) if pair[0][0] <= hour < pair[1][0]
            )
            values.append(y0 + (y1 - y0) * (hour - x0) / (x1 - x0))
        return values

    retail = curve([
        (0, .168), (5, .158), (7, .17), (9, .155), (13, .152), (14, .149),
        (16, .149), (17, .152), (18, .165), (20, .185), (22, .172), (24, .168),
    ])
    export = curve([
        (0, .095), (5, .086), (9, .08), (15, .065), (16.99, .076),
        (17, .117), (20, .149), (20.99, .147), (21, .107), (24, .095),
    ])
    load = [load_scale * value for value in curve([
        (0, .8), (6, .8), (8, 1.2), (12, 2), (18, 2.5), (21, 2), (24, .9),
    ])]
    solar = [
        (.14 if stamp.day == 7 else .4) * value
        for stamp, value in zip(stamps, curve([
            (0, 0), (6, 0), (8, 1.5), (12, 5), (14, 5), (16, 3), (19.5, 0), (24, 0),
        ]))
    ]
    demand = [15 <= stamp.hour < 21 for stamp in stamps]
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=54_000, max_charge_w=20_000, max_discharge_w=20_000,
        max_grid_export_w=30_000, backup_reserve=.1,
        hardware_reserve=hardware_reserve, efficiency=.803 ** .5,
        interval_minutes=5, horizon_hours=48, allow_greedy_fallback=False,
    )
    prices = config.demand_import_objective_prices(
        [price + (.04 if slot else 0) for price, slot in zip(retail, demand)],
        export, demand, optimizer.economic_round_trip_efficiency,
    )

    result = optimizer.optimize(
        import_prices=prices, export_prices=export, solar_forecast=solar,
        load_forecast=load, current_soc=.14, acquisition_cost_kwh=.15,
        allow_battery_export=True, allow_grid_charge=True,
        grid_charge_allowed=[not slot for slot in demand],
        schedule_timestamps=stamps, disable_idle=True,
    )

    assert result.feasible and result.solver_used == "highs"
    assert all(action.action != "idle" for action in result.schedule.actions)
    today = [i for i, slot in enumerate(demand) if slot and stamps[i].day == 7]
    assert all(result.schedule.actions[i].action != "charge" for i in today)
    assert sum(result.grid_import_w[i] for i in today) / 12_000 < .2


@pytest.mark.parametrize("start_hour", [9, 11])
@pytest.mark.parametrize(
    ("capacity_wh", "energy_kwh", "minimum_soc"),
    [(56_000, (24.7,), .9), (70_000, (24.7, 9.6), .85), (90_000, (24.7, 9.6), .85)],
)
def test_no_idle_fills_battery_while_cars_charge_in_cheap_window(
    battery_optimizer_module, start_hour, capacity_wh, energy_kwh, minimum_soc,
):
    """Cars must not drain the battery in the window meant to fill it."""
    ev_load_plan = importlib.import_module("power_sync.optimization.ev_load_plan")
    start = datetime(2026, 12, 8, start_hour, 5)
    stamps = [start + timedelta(minutes=5 * slot) for slot in range(576)]
    cheap = [
        slot for slot, stamp in enumerate(stamps)
        if stamp.day == 8 and 11 <= stamp.hour < 16
    ]
    plans = []
    for index, energy in enumerate(energy_kwh):
        power = [0.0] * 576
        for slot in cheap[:int(energy / .9 / 11 * 12) + 3]:
            power[slot] = 11.04
        plans.append(ev_load_plan.EVChargePlan(
            vehicle_id=f"car_{index}", max_power_kw=tuple(power),
            energy_needed_kwh=energy, min_power_kw=3.45,
            allow_grid=(True,) * 576, allow_solar=(True,) * 576,
            allow_battery=(True,) * 576, window_source=("grid_offpeak",) * 576,
            initially_charging=index == 0,
        ))
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=capacity_wh, max_charge_w=15_000, max_discharge_w=15_000,
        max_grid_import_w=25_200, max_grid_export_w=15_000, backup_reserve=.2,
        hardware_reserve=.1, efficiency=.92 ** .5, interval_minutes=5,
        horizon_hours=48, allow_greedy_fallback=False,
    )

    result = optimizer.optimize(
        import_prices=[
            .066 if 11 <= s.hour < 16 else .4538 if 16 <= s.hour < 21 else .2402
            for s in stamps
        ],
        export_prices=[.25 if 17 <= s.hour < 21 else .02 for s in stamps],
        solar_forecast=[
            max(0.0, 4.5 * (1 - ((s.hour + s.minute / 60 - 12) / 6.5) ** 2))
            for s in stamps
        ],
        load_forecast=[
            3.0 if 16 <= s.hour < 22 else 2.0 if 7 <= s.hour else 1.2
            for s in stamps
        ],
        current_soc=.31, acquisition_cost_kwh=.05, allow_battery_export=True,
        allow_grid_charge=True, schedule_timestamps=stamps, disable_idle=True,
        ev_plan=plans,
    )

    assert result.feasible and result.solver_used == "highs"
    assert all(action.action != "idle" for action in result.schedule.actions)
    assert result.schedule.actions[cheap[-1]].soc >= minimum_soc
    for plan in plans:
        delivered = sum(result.ev_charge_by_vehicle_w[plan.vehicle_id]) / 12_000
        assert delivered * .9 >= plan.energy_needed_kwh - .1


def test_highs_result_retains_solved_solar_curtailment_in_watts(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        max_grid_export_w=0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.20],
        export_prices=[-1.0],
        solar_forecast=[5.0],
        load_forecast=[0.0],
        current_soc=1.0,
        allow_grid_charge=True,
    )

    assert result.solver_used == "highs"
    assert result.solar_curtailment_w == pytest.approx([5000.0], abs=0.1)


def test_profit_max_direct_solar_export_has_distinct_internal_action(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        1,
        grid_import=[0.0],
        grid_export=[4.0],
        battery_charge=[0.0],
        battery_discharge=[0.0],
        solar=[5.0],
        load=[1.0],
        soc_0=0.5,
        block_battery_charge=[True],
        profit_max_solar_export_slots=[True],
    )

    action = schedule.actions[0]
    assert action.action == "solar_export"
    assert action.reason == "profit_max_solar_export"
    assert action.battery_charge_w == 0
    assert action.battery_discharge_w == 0
    assert action.to_dict() == {
        "timestamp": action.timestamp.isoformat(),
        "action": "self_consumption",
        "action_detail": "solar_export",
        "action_reason": "profit_max_solar_export",
        "power_w": 4000.0,
        "soc": 0.5,
    }


def test_natural_solar_export_without_profit_reason_stays_self_consumption(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        1,
        grid_import=[0.0],
        grid_export=[4.0],
        battery_charge=[0.0],
        battery_discharge=[0.0],
        solar=[5.0],
        load=[1.0],
        soc_0=1.0,
        profit_max_solar_export_slots=[False],
    )

    assert schedule.actions[0].action == "self_consumption"
    assert "action_detail" not in schedule.actions[0].to_dict()


def test_profit_max_reason_threads_through_lp_and_recharges_later(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        max_grid_import_w=6000,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.3,
    )

    result = optimizer.optimize(
        import_prices=[0.40, 0.40],
        export_prices=[0.50, 0.01],
        solar_forecast=[5.0, 5.0],
        load_forecast=[1.0, 1.0],
        current_soc=0.5,
        block_battery_charge=[True, False],
        allow_grid_charge=True,
        grid_charge_allowed=[False, False],
        profit_max_solar_export_slots=[True, False],
    )

    assert result.feasible
    assert result.schedule.actions[0].action == "solar_export"
    assert result.schedule.actions[0].battery_discharge_w == 0
    assert result.schedule.actions[1].action == "self_consumption"
    assert result.schedule.actions[1].battery_charge_w > 100


def test_known_free_inventory_keeps_solar_refill_for_later_priority_export(
    battery_optimizer_module,
):
    """Lower-FIT known-free export must not suppress a solar refill."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=1000,
        max_charge_w=1000,
        max_discharge_w=1000,
        backup_reserve=0.0,
        hardware_reserve=0.05,
        efficiency=0.92,
        terminal_weight=0.3,
        interval_minutes=5,
        horizon_hours=3,
    )
    result = optimizer.optimize(
        import_prices=[0.2163] * 36,
        export_prices=[0.03] * 12 + [0.28] * 12 + [0.03] * 12,
        solar_forecast=[1.0] * 12 + [0.0] * 24,
        load_forecast=[0.1] * 36,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True,
        allow_battery_export=True,
        allow_grid_charge=True,
        priority_export_enabled=True,
        priority_export_slots=[False] * 12 + [True] * 12 + [False] * 12,
    )

    assert result.feasible is True
    assert (
        sum(action.battery_charge_w for action in result.schedule.actions) / 12000
        > 0.8
    )
    assert sum(result.grid_export_w[12:24]) / 12000 > 0.1
    # The refill is solar-only; known-free inventory must not authorize
    # grid-import-to-export passthrough in the lower-FIT slots.
    assert max(result.grid_import_w[:12]) == pytest.approx(0.0, abs=0.1)
    assert max(
        action.battery_charge_w for action in result.schedule.actions[:12]
    ) == pytest.approx(900.0, abs=0.1)


def test_positive_acquisition_cost_keeps_solar_refill_before_deadline_export(
    battery_optimizer_module,
):
    """A profitable low-FIT slot must still admit solar-only refill."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        backup_reserve=0.05,
        hardware_reserve=0.0,
        efficiency=1.0,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 1.0

    result = optimizer.optimize(
        import_prices=[0.2163] * 3,
        export_prices=[0.28, 0.03, 0.28],
        solar_forecast=[0.0, 10.9, 0.0],
        load_forecast=[0.0] * 3,
        current_soc=1.0,
        acquisition_cost_kwh=0.01498081,
        allow_battery_export=[True] * 3,
        allow_grid_charge=True,
        priority_export_slots=[True, False, True],
        priority_export_enabled=True,
        prevent_simultaneous_grid_flow=True,
    )

    assert result.feasible is True
    assert result.schedule.actions[1].battery_charge_w > 9_000
    assert result.grid_import_w[1] == pytest.approx(0.0, abs=0.1)
    assert result.grid_export_w[0] > 1_000


@pytest.mark.parametrize(
    ("solar", "block_solar", "manual_charge", "expects_export"),
    [
        ([1.0, 0.0, 0.0, 0.0], False, False, True),
        ([0.0, 0.0, 1.0, 0.0], False, False, True),
        ([0.0, 0.0, 0.0, 0.0], False, False, False),
        ([1.0, 0.0, 0.0, 0.0], True, False, False),
        ([1.0, 0.0, 0.0, 0.0], False, True, False),
    ],
)
def test_no_grid_priority_export_uses_only_earlier_solved_solar_charge(
    battery_optimizer_module, solar, block_solar, manual_charge, expects_export,
):
    """Ticket #133: today's paid inventory must not price tomorrow's solar."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5_000, max_discharge_w=5_000,
        backup_reserve=0.20, hardware_reserve=0.0, efficiency=0.92,
        interval_minutes=60, horizon_hours=4, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.528] * 4,
        export_prices=[0.0, 0.10, 0.0, 0.10],
        solar_forecast=solar, load_forecast=[0.0] * 4, current_soc=0.50,
        acquisition_cost_kwh=0.1169503,
        allow_grid_charge=False,
        allow_battery_export=[False, True, False, True],
        block_battery_charge=[block_solar, True, False, True],
        priority_export_slots=[False, True, False, True],
        priority_export_enabled=True,
        manual_control={
            "mode_slots": ["charge", None, None, None],
            "required_charge_kw": [2.0, 0.0, 0.0, 0.0],
        } if manual_charge else None,
    )
    exported_kwh = sum(result.battery_to_grid_w) / 1000
    assert result.feasible
    assert result.solver_used == "highs"
    assert (exported_kwh > 0.1) is expects_export
    assert min(a.soc for a in result.schedule.actions) >= 0.20
    if expects_export:
        # Paid starting inventory cannot multiply one solar charge across the
        # two export windows. Future solar cannot fund an earlier export.
        assert exported_kwh <= sum(solar) * 0.92**2 + 1e-5
        charged_kwh = sum(a.battery_charge_w for a in result.schedule.actions) / 1000
        assert exported_kwh <= charged_kwh * 0.92**2 + 1e-5
        assert max(result.grid_import_w) < 0.1
        if solar[2]:
            assert result.battery_to_grid_w[1] < 0.1
    else:
        assert exported_kwh == pytest.approx(0.0, abs=1e-5)


def test_no_grid_solar_refill_to_full_keeps_tomorrow_super_export(
    battery_optimizer_module,
):
    """Reported variant: 100% at 17:55 must not retain yesterday's energy cost."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=49_800, max_charge_w=10_000, max_discharge_w=10_000,
        backup_reserve=0.20, hardware_reserve=0.0, interval_minutes=5,
        horizon_hours=48,
    )
    start = datetime(2026, 10, 28, 21, 5, tzinfo=timezone(timedelta(hours=11)))
    timestamps = [start + timedelta(minutes=5 * i) for i in range(576)]
    export = [18 <= t.hour < 21 for t in timestamps]
    result = optimizer.optimize(
        import_prices=[0.0 if 11 <= t.hour < 14 else 0.528 for t in timestamps],
        export_prices=[0.10 if enabled else 0.0 for enabled in export],
        solar_forecast=[9.7 if 8 <= t.hour < 18 else 0.0 for t in timestamps],
        load_forecast=[1.8] * 576, current_soc=0.56,
        acquisition_cost_kwh=0.1169503, allow_grid_charge=False,
        grid_charge_allowed=[False] * 576,
        allow_battery_export=export, block_battery_charge=export,
        priority_export_slots=export, priority_export_enabled=True,
        schedule_timestamps=timestamps,
    )
    before_export = next(i for i,t in enumerate(timestamps)
        if t.day == 29 and t.hour == 17 and t.minute == 55)
    assert result.feasible
    assert result.solver_used == "highs"
    assert result.schedule.actions[before_export].soc == pytest.approx(1.0, abs=0.001)
    assert any(a.action == "export" for a in result.schedule.actions[before_export + 1:])
    assert sum(result.battery_to_grid_w) / 12000 > 1.0


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    ("initial_solar", "priority", "site_limit", "home", "expects_export"),
    [
        (1.0, True, 5000, 0.0, True),
        (1.0, True, 200, 0.0, True),
        (1.0, True, 0, 0.0, False),
        (1.0, True, 5000, 0.2, True),
        (1.0, True, 5000, 1.0, False),
        (1.0, False, 5000, 0.0, False),
        (0.0, True, 5000, 0.0, False),
        (float("nan"), True, 5000, 0.0, False),
    ],
)
def test_active_priority_export_uses_bounded_measured_solar_inventory(
    battery_optimizer_module, monkeypatch, fallback,
    initial_solar, priority, site_limit, home, expects_export,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not fallback)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5000, max_discharge_w=5000,
        backup_reserve=0.2, hardware_reserve=0.0, efficiency=0.92,
        interval_minutes=60, horizon_hours=2, terminal_weight=0.0,
        max_grid_export_w=site_limit,
    )
    result = optimizer.optimize(
        import_prices=[0.528] * 2, export_prices=[0.10] * 2,
        solar_forecast=[0.0] * 2, load_forecast=[home] * 2, current_soc=0.592,
        acquisition_cost_kwh=0.44, allow_grid_charge=False,
        allow_battery_export=True, priority_export_slots=priority,
        priority_export_enabled=priority, initial_solar_energy_kwh=initial_solar,
    )
    exported = sum(result.battery_to_grid_w) / 1000
    assert result.feasible
    assert (exported > 0.1) is expects_export
    if expects_export:
        assert exported <= max(0.0, initial_solar * 0.92**2 - 2 * home) + 1e-6
    assert max(result.grid_export_w) <= site_limit + 0.1
    assert min(a.soc for a in result.schedule.actions) >= 0.2
    assert max(result.grid_import_w) < 0.1


@pytest.mark.parametrize("fallback", [False, True])
def test_initial_solar_credit_does_not_cross_a_recharge_or_manual_override(
    battery_optimizer_module, monkeypatch, fallback,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not fallback)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5000, max_discharge_w=5000,
        backup_reserve=0.2, hardware_reserve=0.0, efficiency=0.92,
        interval_minutes=60, horizon_hours=4, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.528] * 4, export_prices=[0.10, 0.0, 0.0, 0.10],
        solar_forecast=[0.0] * 4, load_forecast=[0.0] * 4, current_soc=0.592,
        acquisition_cost_kwh=0.44, allow_grid_charge=False,
        allow_battery_export=[True, False, False, True],
        priority_export_slots=[True, False, False, True], priority_export_enabled=True,
        initial_solar_energy_kwh=1.0,
        manual_control={"mode_slots": [None, "charge", None, None],
                        "required_charge_kw": [0.0, 1.0, 0.0, 0.0]},
    )
    assert result.feasible
    assert result.battery_to_grid_w[0] > 100
    assert result.battery_to_grid_w[3] < 0.1


def test_grid_import_limit_still_allows_solar_assisted_full_charge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=100000,
        max_charge_w=13600,
        max_discharge_w=13600,
        max_grid_import_w=11100,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 12

    result = optimizer.optimize(
        import_prices=[0.0] * 6 + [0.50] * 6,
        export_prices=[0.0] * n,
        solar_forecast=[5.0] * n,
        load_forecast=[1.0] * n,
        current_soc=0.20,
        allow_grid_charge=True,
    )

    assert max(result.grid_import_w) <= 11100.1
    assert max(action.battery_charge_w for action in result.schedule.actions) == pytest.approx(
        13600.0,
        abs=0.1,
    )


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize("solar_kw", [0.0, 1.8, 10.0])
def test_grid_and_solar_share_7_9_kw_battery_charge_limit(
    battery_optimizer_module, monkeypatch, backend, solar_kw,
):
    if backend == "greedy":
        monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=20000,
        max_charge_w=7900,
        max_discharge_w=7900,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    result = optimizer.optimize(
        import_prices=[0.0] * 6 + [0.4] * 6,
        export_prices=[0.0] * 12,
        solar_forecast=[solar_kw] * 12,
        load_forecast=[0.26] * 12,
        current_soc=0.20,
        allow_grid_charge=True,
    )

    assert result.feasible
    assert result.solver_used == backend
    previous_soc = 0.20
    for action in result.schedule.actions:
        assert action.battery_charge_w <= 7900.1
        assert action.soc - previous_soc <= 7.9 * optimizer.efficiency / 12 / 20 + 0.0002
        previous_soc = action.soc


def test_grid_charge_soc_cap_chooses_cheapest_eligible_slot(battery_optimizer_module):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=0.50,
        interval_minutes=60,
        horizon_hours=4,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 0.50
    optimizer.pre_window_slot = 4

    result = optimizer.optimize(
        import_prices=[0.30, 0.28, 0.05, 0.04],
        export_prices=[0.0, 0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 0.0, 0.0],
        current_soc=0.20,
        allow_battery_export=[False] * 4,
        block_battery_charge=[False] * 4,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 4,
    )

    assert result.feasible is True
    assert result.grid_import_w[:3] == pytest.approx([0.0, 0.0, 0.0])
    assert result.grid_import_w[3] == pytest.approx(2950.0)


def test_grid_charge_soc_cap_blocks_grid_energy_but_allows_solar_charge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=0.50,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 0.70
    optimizer.pre_window_slot = 1

    result = optimizer.optimize(
        import_prices=[0.01],
        export_prices=[0.0],
        solar_forecast=[5.0],
        load_forecast=[0.0],
        current_soc=0.50,
        allow_battery_export=[False],
        block_battery_charge=[False],
        allow_grid_charge=True,
        grid_charge_allowed=[True],
    )

    assert result.feasible is True
    assert result.grid_import_w == pytest.approx([0.0])
    assert result.schedule.actions[0].battery_charge_w > 0


def test_grid_charge_soc_cap_caps_unreachable_deadline_without_solar(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=0.50,
        interval_minutes=60,
        horizon_hours=4,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 0.70
    optimizer.pre_window_slot = 4

    result = optimizer.optimize(
        import_prices=[0.30, 0.28, 0.05, 0.04],
        export_prices=[0.0, 0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 0.0, 0.0],
        current_soc=0.20,
        allow_battery_export=[False] * 4,
        block_battery_charge=[False] * 4,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 4,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"
    # Once the configured deadline is already unreachable, do not subtract a
    # fresh 0.5% from the reachable grid-charge cap on every rolling solve.
    assert sum(result.grid_import_w) == pytest.approx(3000.0)
    assert result.grid_import_w[3] == pytest.approx(3000.0)


def test_highs_charge_by_time_deadline_protects_target_when_starting_at_target(
    battery_optimizer_module,
):
    """Starting at target must protect the future deadline from later load."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=0.65,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[1.00, 0.05, 0.10],
        export_prices=[0.0] * 3,
        solar_forecast=[0.0] * 3,
        load_forecast=[1.0, 0.0, 1.0],
        current_soc=1.0,
        allow_battery_export=[False] * 3,
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"
    assert result.schedule.actions[1].soc >= 0.995 - 1e-4
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(0.0)


def test_highs_charge_by_time_deadline_protects_near_full_high_load_variant(
    battery_optimizer_module,
):
    """A 99.9% start must still honor a reachable 100% deadline target."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[1.00, 0.05, 0.10],
        export_prices=[0.0] * 3,
        solar_forecast=[0.0] * 3,
        load_forecast=[3.14, 0.0, 0.0],
        current_soc=0.999,
        allow_battery_export=[False] * 3,
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"
    assert result.schedule.actions[1].soc >= 0.995 - 1e-4


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("cost_neutral", [False, True])
def test_greedy_uses_solar_before_paid_morning_topup(
    battery_optimizer_module, monkeypatch, timeout, cost_neutral,
):
    """Ticket 410: a lower morning retail price must not outrank free PV."""
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", timeout)
    if timeout:
        monkeypatch.setattr(module, "_solve_lp_highs", lambda *args, **kwargs:
            types.SimpleNamespace(success=False, x=None, fun=None, status=13,
                                  message="Time limit reached"))
    optimizer = module.BatteryOptimizer(
        capacity_wh=24180, max_charge_w=12600, max_discharge_w=14400,
        backup_reserve=0.05, hardware_reserve=0.05,
        interval_minutes=5, horizon_hours=1, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.091, 0.20, 0.30, 0.30],
        export_prices=[0.0] * 4,
        solar_forecast=[0.0, 10.0, 0.0, 0.0],
        load_forecast=[0.0, 1.0, 6.0, 0.0],
        current_soc=0.052, allow_battery_export=False, disable_idle=True,
        cost_neutral_earnings_cap=1.87 if cost_neutral else None,
        cost_neutral_slots=[True] * 4,
    )
    assert result.solver_used == "greedy"
    assert result.grid_import_w == pytest.approx([0.0] * 4, abs=0.1)
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert result.schedule.actions[2].battery_discharge_w == pytest.approx(6000)


@pytest.mark.parametrize("cost_neutral", [False, True])
def test_greedy_sunny_48h_plan_keeps_deadline_without_grid_topups(
    battery_optimizer_module, monkeypatch, cost_neutral,
):
    """The reported two-day geometry must not displace midday PV with grid."""
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", True)
    monkeypatch.setattr(module, "_solve_lp_highs", lambda *args, **kwargs:
        types.SimpleNamespace(success=False, x=None, fun=None, status=13,
                              message="Time limit reached"))
    fixture = json.loads((ROOT / "tests/fixtures/ticket_410_sunny_fallback.json").read_text())
    rows = [row[1:] for row in fixture["runs"] for _ in range(row[0])]
    imports, exports, solar, load = map(list, zip(*rows))
    start = datetime.fromisoformat(fixture["start"])
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(len(rows))]
    deadline = next(idx for idx, ts in enumerate(timestamps) if ts.hour == 16 and ts.minute == 0)
    optimizer = module.BatteryOptimizer(
        capacity_wh=24180, max_charge_w=12600, max_discharge_w=14400,
        max_grid_export_w=5000, backup_reserve=0.05, hardware_reserve=0.05,
        interval_minutes=5, horizon_hours=48,
    )
    optimizer.pre_window_slot = deadline
    optimizer.pre_window_soc_target = 1.0
    plan = module.CostNeutralPlan(
        day_ids=[ts.date().isoformat() for ts in timestamps],
        earnings_caps_by_day={"2026-11-07": 1.841568, "2026-11-08": 0.0, "2026-11-09": 1.87},
        forecast_import_costs_by_day={}, fixed_cost_allowances_by_day={},
        settlement_import_prices=imports, settlement_export_prices=exports,
        current_day="2026-11-07",
    ) if cost_neutral else None
    result = optimizer.optimize(
        import_prices=imports, export_prices=exports,
        solar_forecast=solar, load_forecast=load, current_soc=0.052,
        allow_battery_export=cost_neutral, disable_idle=True,
        schedule_timestamps=timestamps, cost_neutral_plan=plan,
    )
    assert result.solver_used == "greedy"
    assert result.feasible
    assert result.schedule.actions[deadline - 1].soc >= 0.995 - 1e-4
    assert all(a.action != "charge" for a in result.schedule.actions[:deadline])
    assert result.grid_import_w[:deadline] == pytest.approx([0.0] * deadline, abs=0.1)


@pytest.mark.parametrize("solar,blocked", [
    ([0.0, 3.0, 0.0, 0.0], False),
    ([0.0, 0.0, 0.0, 10.0], False),
    ([0.0, 10.0, 0.0, 0.0], True),
])
def test_greedy_keeps_paid_charge_when_solar_cannot_serve_load(
    battery_optimizer_module, monkeypatch, solar, blocked,
):
    """Insufficient, late or blocked PV must not erase a useful grid purchase."""
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", False)
    optimizer = module.BatteryOptimizer(
        capacity_wh=24180, max_charge_w=12600, max_discharge_w=14400,
        backup_reserve=0.05, hardware_reserve=0.05,
        interval_minutes=5, horizon_hours=1, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.091, 0.20, 0.30, 0.30], export_prices=[0.0] * 4,
        solar_forecast=solar, load_forecast=[0.0, 1.0, 6.0, 0.0],
        current_soc=0.052, disable_idle=True,
        block_battery_charge=[False, blocked, False, False],
    )
    assert result.schedule.actions[0].action == "charge"
    assert result.grid_import_w[0] > 100.0
    assert result.grid_import_w[2] == pytest.approx(0.0, abs=0.1)


def test_greedy_charge_by_time_preserves_rolling_target_margin(
    battery_optimizer_module, monkeypatch
):
    """A rolling fallback solve just below target must not drop the deadline."""
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=0.65,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[1.00, 0.05, 0.10],
        export_prices=[0.0] * 3,
        solar_forecast=[0.0] * 3,
        load_forecast=[1.0, 0.0, 1.0],
        current_soc=0.999,
        allow_battery_export=[False] * 3,
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[1].soc >= 0.9988
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(0.0)


def test_greedy_charge_by_time_allows_solar_refill_before_deadline(
    battery_optimizer_module, monkeypatch
):
    """The fallback may self-consume when planned solar restores the target."""
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[0.50] * 3,
        export_prices=[0.0] * 3,
        solar_forecast=[0.0, 1.0, 0.0],
        load_forecast=[1.0, 0.0, 1.0],
        current_soc=1.0,
        allow_battery_export=[False] * 3,
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].soc == pytest.approx(0.9)
    assert result.schedule.actions[1].soc >= 0.995 - 1e-4


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("efficiency,solar_kw", [(1.0, 7.0), (0.92, 8.0)])
@pytest.mark.parametrize("policy", ["cost_neutral", "solar_only"])
def test_greedy_deadline_uses_unused_native_solar_after_self_consumption(
    battery_optimizer_module, monkeypatch, timeout, efficiency, solar_kw, policy,
):
    """A fallback must use available PV before requiring an overnight hold."""
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", timeout)
    if timeout:
        monkeypatch.setattr(
            module, "_solve_lp_highs",
            lambda *args, **kwargs: types.SimpleNamespace(
                success=False, x=None, fun=None, status=13,
                message="Time limit reached",
            ),
        )
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=solar_kw * 1000,
        max_discharge_w=5000, efficiency=efficiency,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=2, terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 1.0
    plan = module.CostNeutralPlan(
        day_ids=["2026-10-13", "2026-10-14"],
        earnings_caps_by_day={"2026-10-13": 11.9, "2026-10-14": 2.6},
        forecast_import_costs_by_day={"2026-10-13": 0, "2026-10-14": 0},
        fixed_cost_allowances_by_day={"2026-10-13": 11.9, "2026-10-14": 2.6},
        settlement_import_prices=[0.4156444, 0.1],
        settlement_export_prices=[0.1568616, 0.05],
        current_day="2026-10-13",
    )
    result = optimizer.optimize(
        import_prices=[0.4156444, 0.1], export_prices=[0.1568616, 0.05],
        solar_forecast=[0.0, solar_kw], load_forecast=[1.0, 0.0],
        current_soc=0.4, acquisition_cost_kwh=0.2627,
        allow_battery_export=True, allow_grid_charge=policy == "cost_neutral",
        cost_neutral_plan=plan if policy == "cost_neutral" else None,
    )

    assert result.solver_used == "greedy"
    if timeout:
        assert result.lp_stats["fallback_reason"] == "solver_failed"
    first, refill = result.schedule.actions
    assert first.action == "self_consumption"
    assert first.battery_discharge_w == pytest.approx(1000.0)
    assert first.soc == pytest.approx(0.4 - 0.1 / efficiency, abs=0.0001)
    assert refill.action == "self_consumption"
    assert refill.battery_charge_w == pytest.approx(
        (0.6 + 0.1 / efficiency) * 10000 / efficiency,
        abs=0.1,
    )
    assert refill.battery_discharge_w == 0.0
    assert refill.soc == pytest.approx(1.0, abs=0.0001)
    assert result.grid_import_w == pytest.approx([0.0, 0.0])
    assert result.grid_export_w[1] == pytest.approx(
        solar_kw * 1000 - refill.battery_charge_w, abs=0.1,
    )


@pytest.mark.parametrize("solar_kw,max_charge_w", [(6.0, 7000), (7.0, 6000)])
def test_deadline_native_solar_hold_keeps_real_recharge_limits(
    battery_optimizer_module, solar_kw, max_charge_w,
):
    """Unused grid capacity cannot replace missing PV or a charge-rate limit."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=max_charge_w,
        max_discharge_w=5000, efficiency=1.0,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=2, terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 1.0
    schedule = optimizer._build_schedule(
        n=2, grid_import=[1.0, 0.0], grid_export=[0.0, solar_kw - 6.0],
        battery_charge=[0.0, 6.0], battery_discharge=[0.0, 0.0],
        solar=[0.0, solar_kw], load=[1.0, 0.0], soc_0=0.4,
        import_prices=[0.4156444, 0.1], export_prices=[0.1568616, 0.05],
        allow_grid_charge=True,
    )

    assert schedule.actions[0].action == "idle"
    assert schedule.actions[0].battery_discharge_w == 0.0
    assert schedule.actions[1].battery_charge_w == pytest.approx(6000.0)
    assert schedule.actions[1].soc == pytest.approx(1.0)


@pytest.mark.parametrize("restriction", ["blocked", "manual_idle", "manual_charge", "solar_export"])
def test_deadline_native_solar_respects_future_control_restrictions(
    battery_optimizer_module, restriction,
):
    """A future forced hold or charging restriction cannot fund natural use."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=7000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=2, terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 1.0
    charge_kw = 6.0 if restriction in ("blocked", "manual_charge") else 0.0
    schedule = optimizer._build_schedule(
        n=2, grid_import=[1.0, 0.0], grid_export=[0.0, 7.0 - charge_kw],
        battery_charge=[0.0, charge_kw], battery_discharge=[0.0, 0.0],
        solar=[0.0, 7.0], load=[1.0, 0.0], soc_0=0.4,
        import_prices=[0.4156444, 0.1], export_prices=[0.1568616, 0.05],
        allow_grid_charge=True,
        block_battery_charge=[False, restriction == "blocked"],
        manual_control_slots=[None, {
            "manual_idle": "idle", "manual_charge": "charge",
        }.get(restriction)],
        profit_max_solar_export_slots=[False, restriction == "solar_export"],
    )

    assert schedule.actions[0].action == "idle"
    assert schedule.actions[0].battery_discharge_w == 0.0
    if restriction == "manual_charge":
        assert schedule.actions[1].action == "charge"
        assert schedule.actions[1].battery_charge_w == pytest.approx(6000.0)
    else:
        assert schedule.actions[1].battery_charge_w == 0.0


def test_greedy_deadline_solar_projection_respects_charge_rate(
    battery_optimizer_module, monkeypatch
):
    """Forecast solar cannot refill faster than the battery charge limit."""
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=1000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[0.50] * 3,
        export_prices=[0.0] * 3,
        solar_forecast=[0.0, 10.0, 0.0],
        load_forecast=[5.0, 0.0, 0.0],
        current_soc=1.0,
        allow_battery_export=[False] * 3,
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[1].soc >= 0.995 - 1e-4


def test_greedy_deadline_solar_ignores_disallowed_export_price(
    battery_optimizer_module, monkeypatch
):
    """A high FiT cannot suppress refill when battery export is disabled."""
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[0.50] * 3,
        export_prices=[0.0, 1.0, 0.0],
        solar_forecast=[0.0, 1.0, 0.0],
        load_forecast=[1.0, 0.0, 1.0],
        current_soc=1.0,
        allow_battery_export=[False] * 3,
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[1].soc >= 0.995 - 1e-4


def test_greedy_deadline_clamp_keeps_idle_flows_consistent(
    battery_optimizer_module, monkeypatch
):
    """A clipped export must not leave discharge flow attached to IDLE."""
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        grid_charge_soc_cap=0.65,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_slot = 2

    result = optimizer.optimize(
        import_prices=[0.30] * 3,
        export_prices=[1.00, 0.0, 0.0],
        solar_forecast=[0.0] * 3,
        load_forecast=[1.0, 0.0, 1.0],
        current_soc=1.0,
        allow_battery_export=[True, False, False],
        block_battery_charge=[False] * 3,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 3,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "idle"
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(0.0)
    assert result.grid_import_w[0] == pytest.approx(1000.0)


def test_grid_charge_soc_cap_reopens_after_export_before_charge_by_time_deadline(
    battery_optimizer_module,
):
    """A charge deadline cannot truncate an earlier two-hour export window."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=49_000,
        max_charge_w=10_000,
        max_discharge_w=7_500,
        efficiency=0.95,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        grid_charge_soc_cap=0.95,
        interval_minutes=5,
        horizon_hours=4,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.00
    optimizer.pre_window_slot = 48

    result = optimizer.optimize(
        import_prices=[0.50] * 24 + [0.05] * 24,
        export_prices=[1.00] * 24 + [0.0] * 24,
        solar_forecast=[0.0] * 44 + [7.0] * 4,
        load_forecast=[0.0] * 48,
        current_soc=0.96,
        allow_battery_export=[True] * 24 + [False] * 24,
        block_battery_charge=[True] * 24 + [False] * 24,
        allow_grid_charge=True,
        grid_charge_allowed=[False] * 24 + [True] * 24,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"
    assert result.grid_export_w[:24] == pytest.approx([7500.0] * 24, abs=0.1)
    assert sum(result.grid_export_w[:24]) / 1000.0 / 12.0 == pytest.approx(
        15.0,
        abs=1e-3,
    )
    assert result.schedule.actions[-1].soc >= 0.995 - 1e-4


def test_zero_grid_import_limit_is_treated_as_unset_cap(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=100000,
        max_charge_w=7000,
        max_discharge_w=7000,
        max_grid_import_w=0,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 12

    result = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.50] * 6,
        export_prices=[0.0] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.6] * n,
        current_soc=0.95,
        allow_grid_charge=True,
    )

    assert optimizer.max_grid_import_w is None
    assert max(result.grid_import_w) > 500.0
    assert max(action.battery_charge_w for action in result.schedule.actions) > 500.0
    assert any(action.action == "charge" for action in result.schedule.actions)


def test_self_consumption_schedule_soc_uses_hardware_floor_above_optimizer_reserve(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.10,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 12

    schedule = optimizer._build_schedule(
        n=n,
        grid_import=[5.0] * n,
        grid_export=[0.0] * n,
        battery_charge=[0.0] * n,
        battery_discharge=[0.0] * n,
        solar=[0.0] * n,
        load=[5.0] * n,
        soc_0=0.20,
        import_prices=[0.50] * n,
        export_prices=[0.0] * n,
    )

    assert min(action.soc for action in schedule.actions) >= 0.05
    assert schedule.actions[-1].soc == pytest.approx(0.05, abs=0.001)


def test_self_consumption_schedule_uses_hardware_floor_when_below_optimizer_reserve(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.10,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 12

    schedule = optimizer._build_schedule(
        n=n,
        grid_import=[5.0] * n,
        grid_export=[0.0] * n,
        battery_charge=[0.0] * n,
        battery_discharge=[0.0] * n,
        solar=[0.0] * n,
        load=[5.0] * n,
        soc_0=0.07,
        import_prices=[0.50] * n,
        export_prices=[0.0] * n,
    )

    assert min(action.soc for action in schedule.actions) >= 0.05
    assert schedule.actions[-1].soc == pytest.approx(0.05, abs=0.001)


def test_below_reserve_lp_hold_preserved_before_planned_charge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=42000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.35,
        hardware_reserve=0.10,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 12
    battery_charge = [0.0] * n
    battery_charge[4] = 10.0
    grid_import = [1.0] * n
    grid_import[4] = 11.0

    schedule = optimizer._build_schedule(
        n=n,
        grid_import=grid_import,
        grid_export=[0.0] * n,
        battery_charge=battery_charge,
        battery_discharge=[0.0] * n,
        solar=[0.0] * n,
        load=[1.0] * n,
        soc_0=0.11,
        import_prices=[0.30] * n,
        export_prices=[0.0] * n,
    )

    assert schedule.actions[0].action == "idle"
    assert schedule.actions[0].soc == pytest.approx(0.11, abs=0.001)
    assert schedule.actions[4].action == "charge"


def test_pre_window_target_is_capped_by_grid_import_limit(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=100000,
        max_charge_w=13600,
        max_discharge_w=13600,
        max_grid_import_w=11100,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    optimizer.pre_window_slot = 6
    optimizer.pre_window_soc_target = 1.0
    n = 12

    result = optimizer.optimize(
        import_prices=[0.0] * 6 + [0.50] * 6,
        export_prices=[0.0] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[1.0] * n,
        current_soc=0.50,
        allow_grid_charge=True,
    )

    assert max(result.grid_import_w) <= 11100.1


def test_pre_window_reachability_buffer_does_not_ratchet_deadline_down(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=1000,
        max_discharge_w=1000,
        efficiency=1.0,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    optimizer.pre_window_soc_target = 1.0
    current_soc = 0.60

    # Re-solve the same physically tight deadline after each executed slot.
    # A feasibility margin may lower the target once, but each new solve must
    # not grant another margin and progressively abandon reachable SOC.
    for slots_to_deadline in range(4, 0, -1):
        optimizer.pre_window_slot = slots_to_deadline
        result = optimizer.optimize(
            import_prices=[0.50]
            + [0.10] * (slots_to_deadline - 1)
            + [0.50] * (5 - slots_to_deadline),
            export_prices=[0.0] * 4 + [0.50],
            solar_forecast=[0.0] * 5,
            load_forecast=[0.0] * 5,
            current_soc=current_soc,
            acquisition_cost_kwh=0.0,
            allow_battery_export=[False] * 4 + [True],
            allow_grid_charge=True,
        )
        assert result.feasible is True
        current_soc = result.schedule.actions[0].soc

    assert current_soc >= 0.994


def test_pre_window_reachability_uses_grid_import_charge_limit_source():
    source = (COMPONENT_ROOT / "optimization" / "battery_optimizer.py").read_text()

    pre_window_block = source.split("pre_window_boundary = self._period_index_for_base_slot", 1)[1]
    pre_window_block = pre_window_block.split("# === Variable bounds ===", 1)[0]

    assert "self._charge_limit_kw(" in pre_window_block
    assert "_deadline_charge_limit_kw(t)" in pre_window_block
    assert "p_block_charge[t]" in pre_window_block
    assert "self.max_charge_kw * eff * sum" not in pre_window_block


def test_pre_window_target_is_capped_by_charge_blocked_slots(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.16,
        hardware_reserve=0.10,
        interval_minutes=5,
        horizon_hours=1,
    )
    optimizer.pre_window_slot = 6
    optimizer.pre_window_soc_target = 1.0
    n = 12

    result = optimizer.optimize(
        import_prices=[0.05] * n,
        export_prices=[0.0] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.5] * n,
        current_soc=0.201,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * n,
        block_battery_charge=[True] * 6 + [False] * 6,
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"


def test_lp_solver_uses_extended_time_limit(battery_optimizer_module, monkeypatch):
    captured = {}

    def fake_solve(c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit):
        captured["time_limit"] = time_limit
        return battery_optimizer_module._HighsResult(
            x=None, success=False, message="Time limit reached.", status=0, fun=None,
        )

    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", True)
    monkeypatch.setattr(battery_optimizer_module, "_solve_lp_highs", fake_solve)
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.10] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.80,
    )

    assert captured["time_limit"] == (
        battery_optimizer_module.LP_SOLVER_TIME_LIMIT_SECONDS
    )
    assert captured["time_limit"] == 30.0
    assert result.solver_used == "greedy"


def test_default_blocks_battery_export_when_fit_beats_import(battery_optimizer_module):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.069] * 12,
        export_prices=[0.12] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
    )

    assert max(result.grid_export_w) <= 1e-6
    assert all(action.action != "export" for action in result.schedule.actions)
    assert max(action.battery_discharge_w for action in result.schedule.actions) <= 500.1


@pytest.mark.parametrize("fallback_mode", ["unavailable", "lp_exception"])
def test_known_zero_acquisition_allows_lower_fit_export_in_fallback(
    battery_optimizer_module, monkeypatch, fallback_mode
):
    """Known-free inventory remains exportable when the LP falls back."""
    monkeypatch.setattr(
        battery_optimizer_module,
        "HIGHS_AVAILABLE",
        fallback_mode == "lp_exception",
    )

    def _run(known_zero):
        optimizer = battery_optimizer_module.BatteryOptimizer(
            capacity_wh=41930,
            max_charge_w=10000,
            max_discharge_w=10000,
            max_grid_export_w=5000,
            backup_reserve=0.20,
            hardware_reserve=0.0,
            efficiency=0.92,
            interval_minutes=5,
            horizon_hours=1,
            terminal_weight=0.0,
        )
        if fallback_mode == "lp_exception":
            monkeypatch.setattr(
                optimizer,
                "_solve_lp",
                lambda *args, **kwargs: (_ for _ in ()).throw(
                    RuntimeError("forced focused fallback")
                ),
            )
        return optimizer.optimize(
            import_prices=[0.4069, 0.0555],
            export_prices=[0.18, 0.0],
            solar_forecast=[0.0, 6.0],
            load_forecast=[1.0, 1.0],
            current_soc=0.69,
            acquisition_cost_kwh=0.0,
            acquisition_cost_known_zero=known_zero,
            allow_battery_export=True,
            allow_grid_charge=True,
        )

    unknown_result = _run(False)
    known_result = _run(True)

    assert unknown_result.solver_used == "greedy"
    assert known_result.solver_used == "greedy"
    assert max(unknown_result.grid_export_w) <= 1e-6
    assert max(known_result.grid_export_w) == pytest.approx(5000.0)
    assert known_result.schedule.actions[0].action == "export"


def test_explicit_battery_export_true_allows_export_when_profitable(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=True,
    )

    assert max(result.grid_export_w) > 100.0
    assert any(action.action == "export" for action in result.schedule.actions)


def test_grid_export_cap_limits_lp_export_plan_and_api_series(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=48000,
        max_charge_w=15000,
        max_discharge_w=15000,
        max_grid_export_w=5000,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.4] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=True,
    )

    assert result.feasible is True
    assert max(result.grid_export_w) <= 5000.1
    export_actions = [action for action in result.schedule.actions if action.action == "export"]
    assert export_actions
    assert max(action.power_w for action in export_actions) <= 5000.1
    assert max(result.schedule.to_api_response()["battery_export_w"]) <= 5000.1


def test_grid_export_cap_allows_extra_discharge_for_home_load(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10600,
        max_discharge_w=10600,
        max_grid_export_w=5500,
        max_battery_export_w=5500,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[1.00] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[2.0] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    assert any(action.action == "export" for action in result.schedule.actions)
    assert max(result.grid_export_w) <= 5500.1
    assert max(action.power_w for action in result.schedule.actions) <= 5500.1
    assert max(action.battery_discharge_w for action in result.schedule.actions) > 7000


def test_schedule_api_splits_export_discharge_from_home_load(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10600,
        max_discharge_w=10600,
        max_grid_export_w=5500,
        max_battery_export_w=5500,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[1.00] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[2.0] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    api = result.schedule.to_api_response()
    export_idx = next(
        idx
        for idx, action in enumerate(result.schedule.actions)
        if action.action == "export"
    )

    assert api["battery_export_w"][export_idx] == pytest.approx(5500, abs=0.1)
    assert api["battery_consume_w"][export_idx] == pytest.approx(2000, abs=0.1)
    assert api["discharge_w"][export_idx] == pytest.approx(7500, abs=0.1)


def test_zero_grid_export_cap_blocks_battery_export_plan(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10000,
        max_discharge_w=10000,
        max_grid_export_w=0,
        max_battery_export_w=0,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[1.00] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.0] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    assert max(result.grid_export_w) <= 1e-6
    assert all(action.action != "export" for action in result.schedule.actions)


def test_target_export_cap_is_separate_from_total_discharge(battery_optimizer_module):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10000,
        max_discharge_w=10000,
        max_battery_export_w=1000,
        backup_reserve=0.10,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[1.00] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[2.0] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    assert any(action.action == "export" for action in result.schedule.actions)
    assert max(result.grid_export_w) <= 1000.1
    assert max(action.power_w for action in result.schedule.actions) <= 1000.1
    assert max(action.battery_discharge_w for action in result.schedule.actions) > 2500


def test_negative_max_battery_export_w_is_normalized_not_inverted(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        max_battery_export_w=-500,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    # A negative config value must not survive raw — it should normalize away
    # (no additional battery-export cap) rather than flow into
    # `solar_surplus_kw + max_battery_export_kw` and invert the LP bound.
    assert optimizer.max_battery_export_w is None
    assert optimizer.max_battery_export_kw is None

    optimizer.update_config(max_battery_export_w=-500)

    assert optimizer.max_battery_export_w is None
    assert optimizer.max_battery_export_kw is None


def test_pad_array_honors_default_for_short_nonempty_array(battery_optimizer_module):
    optimizer = _optimizer(battery_optimizer_module)

    padded = optimizer._pad_array([1.0, 2.0], 5, 9.0)

    assert padded == [1.0, 2.0, 9.0, 9.0, 9.0]


@pytest.mark.parametrize("limit", ["kTimeLimit", "kIterationLimit"])
def test_solve_lp_highs_keeps_time_limit_incumbent(
    battery_optimizer_module, monkeypatch, limit
):
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")

    real_highspy = module.highspy

    class _FakeHighs:
        def __init__(self):
            self._n_cols = 0

        def setOptionValue(self, *args, **kwargs):
            pass

        def addCol(self, obj, lo, hi, *args, **kwargs):
            self._n_cols += 1

        def addRow(self, *args, **kwargs):
            pass

        def run(self):
            pass

        def getModelStatus(self):
            return getattr(real_highspy.HighsModelStatus, limit)

        def modelStatusToString(self, status):
            return "Time limit reached."

        def getInfo(self):
            info = types.SimpleNamespace()
            info.primal_solution_status = real_highspy.kSolutionStatusFeasible
            return info

        def getSolution(self):
            sol = types.SimpleNamespace()
            sol.col_value = [1.5] * self._n_cols
            return sol

        def getObjectiveValue(self):
            return 3.0

    fake_highspy = types.SimpleNamespace(
        kHighsInf=real_highspy.kHighsInf,
        Highs=_FakeHighs,
        HighsModelStatus=real_highspy.HighsModelStatus,
        kSolutionStatusFeasible=real_highspy.kSolutionStatusFeasible,
    )
    monkeypatch.setattr(module, "highspy", fake_highspy)

    A_eq = module._LpMatrix((0, 1))
    A_ub = module._LpMatrix((0, 1))
    result = module._solve_lp_highs(
        c=[1.0],
        A_ub=A_ub,
        b_ub=[],
        A_eq=A_eq,
        b_eq=[],
        bounds=[(0, 5)],
        time_limit=1.0,
    )

    # A time-limited solve with a feasible incumbent should be used instead
    # of being discarded and falling all the way to the greedy fallback.
    assert result.success is True
    assert result.x == [1.5]
    assert result.fun == 3.0


def test_solar_surplus_export_still_works_when_battery_export_blocked(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.069] * 12,
        export_prices=[0.12] * 12,
        solar_forecast=[2.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=1.0,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
    )

    assert min(result.grid_export_w) >= 1499.0
    assert max(result.grid_export_w) <= 1500.1
    assert all(action.action != "export" for action in result.schedule.actions)


def test_grid_export_cannot_come_from_grid_passthrough(battery_optimizer_module):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.0] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=True,
    )

    assert max(result.grid_export_w) <= 1e-6
    assert max(result.grid_import_w) <= 1e-6


def test_zerohero_bonus_cap_limits_intentional_battery_export(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("ZeroHero bonus cap is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 36,
        export_prices=[0.0] * 36,
        export_bonus_prices=[0.15] * 36,
        export_bonus_cap_kwh=1.0,
        solar_forecast=[0.0] * 36,
        load_forecast=[0.0] * 36,
        current_soc=0.90,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 36,
        block_battery_charge=[True] * 36,
    )

    exported_kwh = sum(w / 1000 * optimizer.dt_hours for w in result.grid_export_w)

    assert result.feasible is True
    assert exported_kwh <= 1.001
    assert any(action.action == "export" for action in result.schedule.actions)


def test_zerocharge_import_bonus_cap_limits_free_grid_import_value(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("ZeroCharge import cap is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.40] * 36,
        export_prices=[0.0] * 36,
        import_bonus_prices=[0.40] * 36,
        import_bonus_cap_kwh=1.0,
        solar_forecast=[0.0] * 36,
        load_forecast=[0.0] * 36,
        current_soc=0.20,
        allow_battery_export=False,
        allow_grid_charge=True,
    )

    imported_kwh = sum(w / 1000 * optimizer.dt_hours for w in result.grid_import_w)

    assert result.feasible is True
    assert imported_kwh <= 1.001
    assert any(action.action == "charge" for action in result.schedule.actions)


def test_zerohero_solar_surplus_shares_bonus_bucket_before_battery_export(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("ZeroHero bonus cap is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=50000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.05,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 36,
        export_prices=[0.0] * 36,
        export_bonus_prices=[0.15] * 36,
        export_bonus_cap_kwh=1.0,
        solar_forecast=[2.0] * 36,
        load_forecast=[0.0] * 36,
        current_soc=0.90,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 36,
        block_battery_charge=[True] * 36,
    )

    battery_export_kwh = sum(
        max(0.0, w / 1000 - 2.0) * optimizer.dt_hours
        for w in result.grid_export_w
    )

    assert result.feasible is True
    assert battery_export_kwh <= 1.001


def test_below_reserve_can_grid_charge_during_cheap_window(battery_optimizer_module):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.08] * 12 + [0.30] * 24,
        export_prices=[0.05] * 36,
        solar_forecast=[0.0] * 36,
        load_forecast=[1.0] * 36,
        current_soc=0.0,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 36,
    )

    cheap_window = result.schedule.actions[:12]
    assert any(action.action == "charge" for action in cheap_window)
    assert max(action.battery_charge_w for action in cheap_window) > 1000


def test_below_optimizer_reserve_lp_uses_hardware_floor(
    battery_optimizer_module,
    monkeypatch,
):
    captured = {}

    def fake_solve(c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit):
        captured["bounds"] = bounds
        return battery_optimizer_module._HighsResult(
            x=[0.0] * len(c), success=True,
            message="Optimal", status=0, fun=0.0,
        )

    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", True)
    monkeypatch.setattr(battery_optimizer_module, "_solve_lp_highs", fake_solve)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.50,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    optimizer.optimize(
        import_prices=[0.0] * 12,
        export_prices=[0.20] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.0] * 12,
        current_soc=0.15,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
    )

    assert captured["bounds"][-1][0] == pytest.approx(0.5)


def test_below_optimizer_reserve_allows_natural_self_consumption(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.13,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.30] * 12,
        export_prices=[0.05] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.12,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 12,
    )

    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].battery_discharge_w > 0
    assert result.schedule.actions[0].battery_charge_w == 0


def test_below_optimizer_reserve_blocks_lp_battery_export(
    battery_optimizer_module,
    monkeypatch,
):
    captured = {}

    def fake_solve(c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit):
        captured["bounds"] = bounds
        captured["variable_count"] = len(c)
        return battery_optimizer_module._HighsResult(
            x=[0.0] * len(c), success=True,
            message="Optimal", status=0, fun=0.0,
        )

    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", True)
    monkeypatch.setattr(battery_optimizer_module, "_solve_lp_highs", fake_solve)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.149,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
    )

    assert result.solver_used == "highs"
    period_count = (captured["variable_count"] - 1) // 7
    grid_export_bounds = captured["bounds"][period_count:period_count * 2]
    assert grid_export_bounds
    assert all(bound[1] == 0.0 for bound in grid_export_bounds)
    assert result.schedule.actions[0].action == "self_consumption"
    assert max(result.grid_export_w) <= 1e-6
    assert all(action.action != "export" for action in result.schedule.actions)


def test_below_optimizer_reserve_allows_later_export_after_recovery(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Reserve recovery export gating is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=2,
    )
    n = 24
    export_slots = [False] * 12 + [True] * 12

    result = optimizer.optimize(
        import_prices=[0.05] * 12 + [0.30] * 12,
        export_prices=[0.0] * 12 + [0.50] * 12,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=0.04,
        acquisition_cost_kwh=0.0,
        allow_battery_export=export_slots,
        block_battery_charge=export_slots,
        allow_grid_charge=True,
    )

    early_actions = result.schedule.actions[:12]
    later_actions = result.schedule.actions[12:]
    assert any(action.action == "charge" for action in early_actions)
    assert any(action.action == "export" for action in later_actions)
    assert max(result.grid_export_w[12:]) > 1000
    assert min(action.soc for action in later_actions) >= 0.15


def test_below_optimizer_reserve_uses_effective_prior_charge_cost_for_later_export(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Reserve recovery export gating is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=27000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.25,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=2,
    )
    n = 24
    export_slots = [False] * 12 + [True] * 12

    result = optimizer.optimize(
        import_prices=[0.0404447] * 12 + [0.50] * 12,
        export_prices=[0.0] * 12 + [0.1209348] * 12,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=0.249999,
        acquisition_cost_kwh=0.2752386,
        allow_battery_export=export_slots,
        block_battery_charge=[False] * 12 + [True] * 12,
        allow_grid_charge=True,
    )

    early_actions = result.schedule.actions[:12]
    later_export_actions = [
        action for action in result.schedule.actions[12:]
        if action.action == "export"
    ]
    assert any(action.action == "charge" for action in early_actions)
    assert later_export_actions
    assert max(result.grid_export_w[12:]) > 1000
    assert min(action.soc for action in later_export_actions) >= 0.25 - 1e-6


def test_below_reserve_priority_export_does_not_recover_at_bad_import_price(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Reserve recovery export gating is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=2,
    )
    n = 24
    export_slots = [False] * 12 + [True] * 12

    result = optimizer.optimize(
        import_prices=[0.42] * n,
        export_prices=[0.0] * 12 + [0.45] * 12,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=0.04,
        acquisition_cost_kwh=0.0,
        allow_battery_export=export_slots,
        block_battery_charge=export_slots,
        allow_grid_charge=True,
        priority_export_slots=export_slots,
        priority_export_enabled=True,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions[:12]) <= 1e-6
    assert all(action.action != "charge" for action in result.schedule.actions[:12])
    assert max(result.grid_export_w[12:]) <= 1e-6
    assert all(action.action != "export" for action in result.schedule.actions[12:])


def test_below_optimizer_reserve_later_export_respects_configured_floor(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Reserve recovery export gating is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.30,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=3,
    )
    n = 36
    export_slots = [False] * 12 + [True] * 24

    result = optimizer.optimize(
        import_prices=[0.05] * 12 + [0.40] * 24,
        export_prices=[0.0] * 12 + [0.50] * 24,
        solar_forecast=[0.0] * n,
        load_forecast=[0.1] * n,
        current_soc=0.14,
        acquisition_cost_kwh=0.0,
        allow_battery_export=export_slots,
        block_battery_charge=export_slots,
        allow_grid_charge=True,
    )

    export_actions = [action for action in result.schedule.actions if action.action == "export"]
    assert export_actions
    assert max(result.grid_export_w[12:]) > 1000
    assert min(action.soc for action in export_actions) >= 0.30


def test_below_optimizer_reserve_blocks_greedy_battery_export(
    battery_optimizer_module,
    monkeypatch,
):
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.149,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "self_consumption"
    assert max(result.grid_export_w) <= 1e-6
    assert all(action.action != "export" for action in result.schedule.actions)


def test_below_optimizer_reserve_greedy_allows_natural_self_consumption(
    battery_optimizer_module,
    monkeypatch,
):
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.13,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.30] * 12,
        export_prices=[0.05] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.12,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 12,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].battery_discharge_w > 0
    assert result.schedule.actions[0].battery_charge_w == 0


def test_greedy_fallback_export_clamp_respects_export_reserve_after_self_use(
    battery_optimizer_module,
    monkeypatch,
):
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.05, 0.50],
        export_prices=[0.05, 1.00, 0.05],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 0.0, 0.0],
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False, True, False],
        export_reserve_floor=0.60,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[1].action == "export"
    assert result.schedule.actions[1].soc >= 0.60 - 1e-6
    # Raw result grid flows must match the reserve-clamped emitted schedule; the
    # fallback must not report the larger pre-clamp export below the reserve.
    assert result.grid_export_w[1] == pytest.approx(
        result.schedule.actions[1].battery_discharge_w,
        abs=1.0,
    )
    assert result.grid_export_w[1] <= 850.0


def test_reserve_floor_self_consumption_forecasts_net_load_drain(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        n=1,
        grid_import=[1.0],
        grid_export=[0.0],
        battery_charge=[0.0],
        battery_discharge=[0.0],
        solar=[0.4],
        load=[1.4],
        soc_0=0.25,
        import_prices=[0.30],
        export_prices=[0.05],
    )

    assert schedule.actions[0].soc < 0.25
    assert schedule.actions[0].battery_discharge_w == 1000.0
    assert schedule.actions[0].action == "self_consumption"
    api = schedule.to_api_response()
    assert api["discharge_w"] == [1000.0]
    assert api["battery_consume_w"] == [1000.0]
    assert api["battery_export_w"] == [0.0]


def test_schedule_soc_display_holds_at_optimizer_reserve(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        n=1,
        grid_import=[0.0],
        grid_export=[0.0],
        battery_charge=[0.0],
        battery_discharge=[1.35],
        solar=[0.0],
        load=[1.35],
        soc_0=0.20,
        import_prices=[0.30],
        export_prices=[0.05],
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].soc == pytest.approx(0.20)
    assert schedule.to_api_response()["soc"][0] == schedule.actions[0].soc


def test_schedule_soc_display_uses_hardware_floor_when_known(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        n=1,
        grid_import=[0.0],
        grid_export=[0.0],
        battery_charge=[0.0],
        battery_discharge=[1.35],
        solar=[0.0],
        load=[1.35],
        soc_0=0.20,
        import_prices=[0.30],
        export_prices=[0.05],
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].soc < 0.20
    assert schedule.to_api_response()["soc"][0] == schedule.actions[0].soc


def test_schedule_export_display_blocks_export_at_optimizer_floor(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        n=1,
        grid_import=[0.0],
        grid_export=[1.35],
        battery_charge=[0.0],
        battery_discharge=[1.35],
        solar=[0.0],
        load=[0.0],
        soc_0=0.20,
        import_prices=[0.30],
        export_prices=[0.50],
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].battery_discharge_w == 0
    assert schedule.actions[0].soc == pytest.approx(0.20)
    assert schedule.to_api_response()["soc"][0] == schedule.actions[0].soc


def test_schedule_api_reports_self_consumption_discharge_for_charts(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        n=1,
        grid_import=[0.0],
        grid_export=[0.0],
        battery_charge=[0.0],
        battery_discharge=[1.2],
        solar=[0.0],
        load=[1.2],
        soc_0=0.50,
        import_prices=[0.30],
        export_prices=[0.05],
    )

    assert schedule.actions[0].action == "self_consumption"
    api = schedule.to_api_response()
    assert api["discharge_w"] == [1200.0]
    assert api["battery_consume_w"] == [1200.0]
    assert api["battery_export_w"] == [0.0]


def test_battery_export_mask_allows_only_explicit_slots(battery_optimizer_module):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 6 + [True] * 6,
    )

    assert max(result.grid_export_w[:6]) <= 1e-6
    assert max(result.grid_export_w[6:]) > 100.0
    assert all(action.action != "export" for action in result.schedule.actions[:6])
    assert any(action.action == "export" for action in result.schedule.actions[6:])


def test_charge_block_mask_prevents_charging_during_export_window(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    blocked = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.50] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    assert max(action.battery_charge_w for action in blocked.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in blocked.schedule.actions)


def test_synthetic_price_tail_does_not_pin_solar_charge(
    battery_optimizer_module,
):
    """Forward-filled dynamic prices must not hard-block solar charging."""
    common = {
        "import_prices": [0.15] * 6 + [0.2410967] * 18,
        "export_prices": [0.15] * 6 + [0.0733648] * 18,
        "solar_forecast": [0.0] * 4 + [4.0] * 3 + [0.0] * 17,
        "load_forecast": [0.0] * 7 + [1.0] * 8 + [0.0] * 9,
        "current_soc": 0.85,
        "acquisition_cost_kwh": 0.05,
        "allow_battery_export": [True] * 24,
        "allow_grid_charge": False,
    }

    synthetic_tail_optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=24,
        terminal_weight=0.0,
    )
    synthetic_tail = synthetic_tail_optimizer.optimize(
        **common,
        price_valid_slots=[True] * 6 + [False] * 18,
    )

    real_flat_tail_optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=24,
        terminal_weight=0.0,
    )
    real_flat_tail = real_flat_tail_optimizer.optimize(
        **common,
        price_valid_slots=[True] * 24,
    )

    assert synthetic_tail.feasible is True
    assert real_flat_tail.feasible is True
    assert synthetic_tail.battery_to_grid_w[0] > 1000
    assert real_flat_tail.battery_to_grid_w[0] <= 1e-6
    assert sum(
        action.battery_charge_w for action in synthetic_tail.schedule.actions[4:7]
    ) > sum(
        action.battery_charge_w for action in real_flat_tail.schedule.actions[4:7]
    )


def test_charge_block_mask_prevents_greedy_fallback_charging(
    battery_optimizer_module,
    monkeypatch,
):
    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = _optimizer(battery_optimizer_module)

    unblocked = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.30] * 6,
        export_prices=[0.04] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[False] * 12,
    )
    blocked = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.30] * 6,
        export_prices=[0.04] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    assert max(action.battery_charge_w for action in unblocked.schedule.actions) > 100
    assert max(action.battery_charge_w for action in blocked.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in blocked.schedule.actions)


def test_charge_block_mask_overrides_free_import_force_charge(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    unblocked = optimizer.optimize(
        import_prices=[0.0] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[False] * 12,
    )
    blocked = optimizer.optimize(
        import_prices=[0.0] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.1] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12,
        block_battery_charge=[True] * 12,
    )

    assert any(action.action == "charge" for action in unblocked.schedule.actions)
    assert all(action.action == "charge" for action in unblocked.schedule.actions)
    assert all(action.power_w == 7000 for action in unblocked.schedule.actions)
    assert all(action.battery_charge_w == 7000 for action in unblocked.schedule.actions)
    assert max(action.battery_discharge_w for action in unblocked.schedule.actions) <= 1e-6
    assert unblocked.schedule.charge_w == [7000] * 12
    assert max(action.battery_charge_w for action in blocked.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in blocked.schedule.actions)


def test_zerohero_free_import_window_reports_continuous_force_charge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=48000,
        max_charge_w=12000,
        max_discharge_w=12000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=14,
    )
    free_start = 11 * 12
    free_slots = 3 * 12
    prices = [0.363] * free_start + [0.0] * free_slots

    result = optimizer.optimize(
        import_prices=prices,
        export_prices=[0.0] * len(prices),
        solar_forecast=[0.0] * len(prices),
        load_forecast=[1.0] * len(prices),
        current_soc=0.42,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        block_battery_charge=False,
    )

    free_window = result.schedule.actions[free_start:free_start + free_slots]

    assert len(free_window) == 36
    assert all(action.action == "charge" for action in free_window)
    assert all(action.power_w == 12000 for action in free_window)
    assert all(action.battery_charge_w == 12000 for action in free_window)
    assert max(action.battery_discharge_w for action in free_window) <= 1e-6
    assert result.schedule.charge_w[free_start:free_start + free_slots] == [12000] * 36


def test_zerohero_schedule_uses_forecast_timestamps_when_solver_clock_drifts(
    battery_optimizer_module,
):
    battery_optimizer_module.dt_util.now = (
        lambda *args, **kwargs: datetime(2026, 6, 10, 8, 15, tzinfo=timezone.utc)
    )
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=48000,
        max_charge_w=12000,
        max_discharge_w=12000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=14,
    )
    n = 14 * 12
    forecast_start = datetime(2026, 6, 10, 8, 0, tzinfo=timezone.utc)
    schedule_timestamps = [
        forecast_start + timedelta(minutes=5 * idx)
        for idx in range(n)
    ]
    free_start = 3 * 12
    free_slots = 3 * 12
    prices = [0.363] * n
    for idx in range(free_start, free_start + free_slots):
        prices[idx] = 0.0

    result = optimizer.optimize(
        import_prices=prices,
        export_prices=[0.0] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[1.0] * n,
        current_soc=0.42,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        block_battery_charge=False,
        schedule_timestamps=schedule_timestamps,
    )

    free_window = result.schedule.actions[free_start:free_start + free_slots]

    assert all(action.action == "charge" for action in free_window)
    assert free_window[0].timestamp == datetime(
        2026, 6, 10, 11, 0, tzinfo=timezone.utc
    )
    assert free_window[-1].timestamp + timedelta(minutes=5) == datetime(
        2026, 6, 10, 14, 0, tzinfo=timezone.utc
    )
    assert result.schedule.last_updated == forecast_start


def test_zerohero_free_import_before_positive_fit_schedules_export(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32200,
        max_charge_w=10500,
        max_discharge_w=9900,
        backup_reserve=0.30,
        interval_minutes=5,
        horizon_hours=24,
    )
    n = 24 * 12
    free_start = 11 * 12
    free_slots = 3 * 12
    export_start = 18 * 12
    export_slots = 3 * 12
    import_prices = [0.363] * n
    export_prices = [0.0] * n

    for idx in range(free_start, free_start + free_slots):
        import_prices[idx] = 0.0
    for idx in range(16 * 12, 23 * 12):
        import_prices[idx] = 0.495
    for idx in range(export_start, export_start + export_slots):
        export_prices[idx] = 0.15

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * n,
        current_soc=0.34,
        acquisition_cost_kwh=0.363,
        allow_battery_export=[price > 0 for price in export_prices],
    )

    free_window = result.schedule.actions[free_start:free_start + free_slots]
    export_window = result.schedule.actions[export_start:export_start + export_slots]

    assert any(action.action == "charge" for action in free_window)
    assert max(action.battery_charge_w for action in free_window) > 10000
    assert any(action.action == "export" for action in export_window)
    assert max(result.grid_export_w[export_start:export_start + export_slots]) > 1000


def test_grid_charge_allowed_by_default_for_profitable_export(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.50] * 6,
        export_prices=[0.0] * 6 + [0.50] * 6,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 6 + [True] * 6,
    )

    assert any(action.action == "charge" for action in result.schedule.actions[:6])
    assert max(action.battery_charge_w for action in result.schedule.actions[:6]) > 1000


def test_cheap_import_charge_not_blocked_by_lower_fit_than_acquisition_cost(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.069] * 12 + [0.2856] * 24,
        export_prices=[0.12] * 36,
        solar_forecast=[0.0] * 36,
        load_forecast=[0.5] * 36,
        current_soc=0.23,
        acquisition_cost_kwh=0.2856,
        allow_battery_export=[True] * 36,
    )

    cheap_window = result.schedule.actions[:12]
    assert any(action.action == "charge" for action in cheap_window)
    assert max(action.battery_charge_w for action in cheap_window) > 1000
    assert result.schedule.actions[-1].soc > 0.20


def test_fit_export_above_acquisition_not_blocked_by_peak_import(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32000,
        max_charge_w=10000,
        max_discharge_w=10000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=48,
    )
    n = 48 * 12
    import_prices = [0.42] * n
    export_prices = [0.0] * n
    allow_export = [False] * n

    # Current time is 16:35: today's Flow Power Happy Hour starts in 55 minutes.
    # The coincident peak network tariff makes import more expensive than the
    # FIT, but the battery's acquisition cost is still below that FIT.
    today_start = 11
    tomorrow_start = today_start + 24 * 12
    for start, import_price in ((today_start, 0.498), (tomorrow_start, 0.3474)):
        for idx in range(start, start + 24):
            import_prices[idx] = import_price
            export_prices[idx] = 0.45
            allow_export[idx] = True

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * n,
        current_soc=0.99,
        acquisition_cost_kwh=0.322,
        allow_battery_export=allow_export,
    )

    today_window = result.schedule.actions[today_start:today_start + 24]
    assert any(action.action == "export" for action in today_window)
    assert max(result.grid_export_w[today_start:today_start + 24]) > 1000


@pytest.mark.parametrize(
    ("future_load_kw", "terminal_weight", "expects_export"),
    [(0.0, 0.0, True), (0.4, 1.0, False)],
)
def test_solar_only_acquisition_removes_only_flow_happy_hour_export_veto(
    battery_optimizer_module,
    future_load_kw,
    terminal_weight,
    expects_export,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=48,
        terminal_weight=terminal_weight,
    )
    n = 48 * 12
    happy_hour_slots = 7
    import_prices = [0.43] * n
    import_prices[0] = 0.532
    export_prices = [0.0] * n
    export_prices[:happy_hour_slots] = [0.35] * happy_hour_slots
    export_allowed = [idx < happy_hour_slots for idx in range(n)]

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * happy_hour_slots
        + [future_load_kw] * (n - happy_hour_slots),
        current_soc=0.94,
        acquisition_cost_kwh=0.0,
        allow_battery_export=export_allowed,
        block_battery_charge=export_allowed,
        priority_export_slots=export_allowed,
        priority_export_enabled=True,
    )

    exported = any(
        action.action == "export"
        for action in result.schedule.actions[:happy_hour_slots]
    )
    assert exported is expects_export
    if expects_export:
        assert max(result.grid_export_w[:happy_hour_slots]) > 1_000
    else:
        assert max(result.grid_export_w[:happy_hour_slots]) == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("acquisition_cost", "expects_export"),
    [(0.43, False), (0.43 * 0.20, True)],
)
def test_solar_filled_battery_can_export_before_next_high_solar_day(
    battery_optimizer_module,
    acquisition_cost,
    expects_export,
):
    """Discord #338: value only the unknown overnight inventory portion."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=48,
    )
    n = 48 * 12
    happy_hour_start = 18
    happy_hour_end = happy_hour_start + 24
    next_day_solar_start = 16 * 12
    next_day_solar_end = next_day_solar_start + 8 * 12
    export_prices = [0.0] * n
    export_prices[happy_hour_start:happy_hour_end] = [0.35] * (
        happy_hour_end - happy_hour_start
    )
    export_allowed = [
        happy_hour_start <= idx < happy_hour_end for idx in range(n)
    ]
    solar_forecast = [0.0] * n
    solar_forecast[next_day_solar_start:next_day_solar_end] = [5.0] * (
        next_day_solar_end - next_day_solar_start
    )

    result = optimizer.optimize(
        import_prices=[0.43] * n,
        export_prices=export_prices,
        solar_forecast=solar_forecast,
        load_forecast=[0.4] * n,
        current_soc=1.0,
        acquisition_cost_kwh=acquisition_cost,
        allow_battery_export=export_allowed,
        block_battery_charge=export_allowed,
        priority_export_slots=export_allowed,
        priority_export_enabled=True,
    )

    exported = any(
        action.action == "export"
        for action in result.schedule.actions[happy_hour_start:happy_hour_end]
    )
    assert exported is expects_export


def test_priority_export_uses_surplus_above_optimizer_floor(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=24200,
        max_charge_w=12000,
        max_discharge_w=12000,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=5,
        horizon_hours=12,
    )
    n = 12 * 12
    export_start = 12
    export_end = export_start + 24
    next_charge_start = export_end + 36
    import_prices = [0.42] * n
    export_prices = [0.0] * n
    allow_export = [False] * n
    block_charge = [False] * n
    for idx in range(export_start, export_end):
        import_prices[idx] = 0.486
        export_prices[idx] = 0.45
        allow_export[idx] = True
        block_charge[idx] = True
    for idx in range(next_charge_start, next_charge_start + 24):
        import_prices[idx] = 0.303

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * n,
        current_soc=0.49,
        acquisition_cost_kwh=0.334,
        allow_battery_export=allow_export,
        block_battery_charge=block_charge,
        priority_export_enabled=True,
    )

    export_window = result.schedule.actions[export_start:export_end]
    export_actions = [action for action in export_window if action.action == "export"]
    assert export_actions
    assert max(result.grid_export_w[export_start:export_end]) > 1000
    assert min(action.soc for action in export_actions) >= 0.10
    assert "home_load_bridge_kwh" not in result.reserve_recommendation


def test_priority_export_does_not_add_a_mandatory_home_load_bridge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=24200,
        max_charge_w=12000,
        max_discharge_w=12000,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=5,
        horizon_hours=4,
    )
    n = 4 * 12
    export_prices = [0.45] * 12 + [0.0] * (n - 12)
    allow_export = [idx < 12 for idx in range(n)]

    result = optimizer.optimize(
        import_prices=[0.486] * 12 + [0.42] * (n - 24) + [0.303] * 12,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * 12 + [4.0] * (n - 12),
        current_soc=0.18,
        acquisition_cost_kwh=0.334,
        allow_battery_export=allow_export,
        block_battery_charge=allow_export,
        priority_export_enabled=True,
    )

    export_window = result.schedule.actions[:12]
    assert any(action.action == "export" for action in export_window)
    assert max(result.grid_export_w[:12]) > 100


def test_priority_export_applies_to_generic_export_windows(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=4,
    )
    n = 4 * 12
    allow_export = [12 <= idx < 24 for idx in range(n)]
    import_prices = [0.30] * n
    export_prices = [0.0] * n
    for idx in range(12, 24):
        import_prices[idx] = 0.42
        export_prices[idx] = 0.35
    for idx in range(36, 48):
        import_prices[idx] = 0.20

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.3] * n,
        current_soc=0.70,
        acquisition_cost_kwh=0.20,
        allow_battery_export=allow_export,
        priority_export_enabled=True,
    )

    export_window = result.schedule.actions[12:24]
    assert any(action.action == "export" for action in export_window)
    assert max(result.grid_export_w[12:24]) > 1000


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_agl_reward_export_pairs_with_profitable_future_recharge(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    if backend == "highs" and not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS")
    monkeypatch.setattr(
        battery_optimizer_module,
        "HIGHS_AVAILABLE",
        backend == "highs",
    )

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=40_000,
        max_charge_w=28_200,
        max_discharge_w=20_000,
        efficiency=0.92,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=5,
        horizon_hours=4,
        terminal_weight=0.3,
    )
    n = 48
    reward_slots = [idx < 12 for idx in range(n)]
    result = optimizer.optimize(
        import_prices=[0.5341] * 12 + [0.162] * 36,
        export_prices=[0.26] * 12 + [0.01] * 36,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * n,
        current_soc=0.887,
        acquisition_cost_kwh=0.5341,
        allow_battery_export=[True] * n,
        block_battery_charge=[False] * n,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * n,
        priority_export_slots=reward_slots,
        priority_export_enabled=True,
    )

    assert result.schedule.actions[0].action == "export"
    assert max(result.grid_export_w[:12]) > 1_000
    assert max(
        action.battery_charge_w
        for action in result.schedule.actions[12:]
    ) > 1_000
    assert min(action.soc for action in result.schedule.actions) >= 0.10


def test_priority_export_bonus_is_not_counted_in_predicted_cost(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=24200,
        max_charge_w=12000,
        max_discharge_w=12000,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=5,
        horizon_hours=4,
    )
    n = 4 * 12
    import_prices = [0.42] * n
    export_prices = [0.0] * n
    allow_export = [False] * n
    for idx in range(12, 24):
        import_prices[idx] = 0.486
        export_prices[idx] = 0.45
        allow_export[idx] = True
    for idx in range(36, 48):
        import_prices[idx] = 0.303

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.4] * n,
        current_soc=0.49,
        acquisition_cost_kwh=0.334,
        allow_battery_export=allow_export,
        block_battery_charge=allow_export,
        priority_export_enabled=True,
    )

    dt = optimizer.dt_hours
    actual_cost = sum(
        import_prices[idx] * result.grid_import_w[idx] / 1000 * dt
        - export_prices[idx] * result.grid_export_w[idx] / 1000 * dt
        for idx in range(n)
    )
    assert result.schedule.predicted_cost == round(actual_cost, 2)


def test_priority_export_bonus_window_exports_below_acquisition_cost(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32200,
        max_charge_w=10000,
        max_discharge_w=5000,
        max_battery_export_w=5000,
        backup_reserve=0.18,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=24,
    )
    n = 24 * 12
    export_start = 44
    export_end = export_start + 36
    zerocharge_start = 248
    zerocharge_end = zerocharge_start + 36
    import_prices = [0.418] * n
    export_prices = [0.0] * n
    export_bonus_prices = [0.0] * n
    import_bonus_prices = [0.0] * n
    allow_export = [False] * n
    block_charge = [False] * n
    for idx in range(export_start, export_end):
        # ZeroHero models Super Export as a capped bonus on top of a 0c base FiT.
        export_bonus_prices[idx] = 0.15
        allow_export[idx] = True
        block_charge[idx] = True
    for idx in range(zerocharge_start, zerocharge_end):
        import_bonus_prices[idx] = import_prices[idx]

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.2] * n,
        current_soc=1.0,
        acquisition_cost_kwh=0.418,
        allow_battery_export=allow_export,
        block_battery_charge=block_charge,
        export_bonus_prices=export_bonus_prices,
        export_bonus_cap_kwh=15.0,
        import_bonus_prices=import_bonus_prices,
        import_bonus_cap_kwh=50.0,
        priority_export_slots=allow_export,
        priority_export_enabled=True,
    )

    export_window = result.schedule.actions[export_start:export_end]
    assert any(action.action == "export" for action in export_window)
    assert max(result.grid_export_w[export_start:export_end]) > 1000
    assert min(action.soc for action in export_window) >= 0.25


def test_priority_export_pairs_with_next_days_zerocharge_allowance(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=81_100,
        max_charge_w=15_000,
        max_discharge_w=15_000,
        max_battery_export_w=15_000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=24,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 1, 17, 15, tzinfo=aest)
    n = 24 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    import_prices = [0.33] * n
    export_prices = [0.0] * n
    import_bonus_prices = [0.0] * n
    grid_charge_allowed = [False] * n
    export_allowed = [False] * n
    priority_export = [False] * n
    import_groups: list[str | None] = [None] * n
    tomorrow_key = (start + timedelta(days=1)).date().isoformat()
    for idx, timestamp in enumerate(timestamps):
        if timestamp.date() == start.date() and 18 <= timestamp.hour < 21:
            export_prices[idx] = 0.15
            export_allowed[idx] = True
            priority_export[idx] = True
        if timestamp.date() == (start + timedelta(days=1)).date() and (
            11 <= timestamp.hour < 14
        ):
            import_bonus_prices[idx] = import_prices[idx]
            grid_charge_allowed[idx] = True
            import_groups[idx] = tomorrow_key

    optimizer.set_quota_bonus_groups(
        import_group_ids=import_groups,
        import_caps_by_group={tomorrow_key: 50.0},
        export_group_ids=None,
        export_caps_by_group=None,
    )
    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        import_bonus_prices=import_bonus_prices,
        import_bonus_cap_kwh=50.0,
        solar_forecast=[0.0] * n,
        load_forecast=[0.8] * n,
        current_soc=1.0,
        acquisition_cost_kwh=0.33,
        allow_battery_export=export_allowed,
        block_battery_charge=priority_export,
        allow_grid_charge=True,
        grid_charge_allowed=grid_charge_allowed,
        priority_export_slots=priority_export,
        priority_export_enabled=True,
        schedule_timestamps=timestamps,
    )

    current_export_slots = [
        idx for idx, enabled in enumerate(priority_export) if enabled
    ]
    tomorrow_charge_slots = [
        idx for idx, enabled in enumerate(grid_charge_allowed) if enabled
    ]
    assert any(
        result.schedule.actions[idx].action == "export"
        for idx in current_export_slots
    )
    assert any(
        result.schedule.actions[idx].action == "charge"
        for idx in tomorrow_charge_slots
    )


def test_zerohero_future_group_activates_when_current_group_is_exhausted(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32_200,
        max_charge_w=10_000,
        max_discharge_w=5_000,
        max_battery_export_w=5_000,
        backup_reserve=0.18,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=30,
        terminal_weight=0.0,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 6, 17, 0, tzinfo=aest)
    n = 30 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    today = start.date().isoformat()
    tomorrow = (start + timedelta(days=1)).date().isoformat()
    export_prices = [0.0] * n
    export_bonus_prices = [0.0] * n
    allow_export = [False] * n
    export_groups: list[str | None] = [None] * n
    for idx, timestamp in enumerate(timestamps):
        if timestamp.date().isoformat() not in {today, tomorrow}:
            continue
        if not 18 <= timestamp.hour < 21:
            continue
        export_bonus_prices[idx] = 0.15
        allow_export[idx] = True
        export_groups[idx] = timestamp.date().isoformat()

    optimizer.set_quota_bonus_groups(
        import_group_ids=None,
        import_caps_by_group=None,
        export_group_ids=export_groups,
        export_caps_by_group={today: 0.0, tomorrow: 15.0},
    )
    result = optimizer.optimize(
        import_prices=[0.30] * n,
        export_prices=export_prices,
        export_bonus_prices=export_bonus_prices,
        export_bonus_cap_kwh=0.0,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=1.0,
        acquisition_cost_kwh=0.0,
        allow_battery_export=allow_export,
        block_battery_charge=[False] * n,
        allow_grid_charge=False,
        priority_export_slots=[group == tomorrow for group in export_groups],
        priority_export_enabled=True,
        schedule_timestamps=timestamps,
    )

    current_slots = [
        idx for idx, group in enumerate(export_groups) if group == today
    ]
    future_slots = [
        idx for idx, group in enumerate(export_groups) if group == tomorrow
    ]
    assert current_slots and future_slots
    assert max(result.grid_export_w[idx] for idx in current_slots) == pytest.approx(0.0)
    assert max(result.grid_export_w[idx] for idx in future_slots) > 1_000, repr(result.lp_stats)
    assert (
        sum(result.grid_export_w[idx] for idx in future_slots)
        * optimizer.dt_hours
        / 1000
        <= 15.001
    )


def test_zerohero_low_value_export_does_not_force_paid_prefill_without_priority(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32200,
        max_charge_w=10000,
        max_discharge_w=5000,
        max_battery_export_w=5000,
        backup_reserve=0.24,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=8,
    )
    n = 8 * 12
    export_start = 40
    export_end = export_start + 36
    import_prices = [0.407] * 16 + [0.528] * 24 + [0.528] * 36 + [0.407] * 20
    export_prices = [0.0] * n
    export_bonus_prices = [0.0] * n
    allow_export = [False] * n
    block_charge = [False] * n
    load = [0.4] * n
    for idx in range(16, 40):
        load[idx] = 3.6
    for idx in range(export_start, export_end):
        export_prices[idx] = 0.10
        export_bonus_prices[idx] = 0.05
        allow_export[idx] = True
        block_charge[idx] = True

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=load,
        current_soc=0.608,
        acquisition_cost_kwh=0.0,
        allow_battery_export=allow_export,
        block_battery_charge=block_charge,
        export_bonus_prices=export_bonus_prices,
        export_bonus_cap_kwh=15.0,
        priority_export_slots=[False] * n,
        priority_export_enabled=False,
    )

    pre_export = result.schedule.actions[:export_start]
    assert max(action.battery_charge_w for action in pre_export) == pytest.approx(0.0)
    assert max(result.grid_export_w[export_start:export_end]) == pytest.approx(0.0)


@pytest.mark.parametrize("acquisition_cost", [0.0, 0.069, 0.12])
def test_cheap_import_charge_not_blocked_by_positive_fit_at_reserve(
    battery_optimizer_module,
    acquisition_cost,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.069] * 12 + [0.2856] * 24,
        export_prices=[0.12] * 36,
        solar_forecast=[0.0] * 36,
        load_forecast=[0.5] * 36,
        current_soc=0.20,
        acquisition_cost_kwh=acquisition_cost,
        allow_battery_export=[True] * 36,
    )

    cheap_window = result.schedule.actions[:12]
    assert any(action.action == "charge" for action in cheap_window)
    assert max(action.battery_charge_w for action in cheap_window) > 1000
    assert result.schedule.actions[-1].soc > 0.20


def test_reserve_recommendation_reports_bridge_floor_before_next_charge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.45] * 36,
        export_prices=[0.0] * 36,
        solar_forecast=[0.0] * 12 + [5.0] * 12 + [0.0] * 12,
        load_forecast=[1.0] * 36,
        current_soc=0.70,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 36,
    )

    recommendation = result.reserve_recommendation

    assert recommendation["next_charge_reason"] == "forecast_solar_surplus"
    assert recommendation["suggested_optimizer_reserve_percent"] > 20
    assert 55 <= recommendation["minimum_forecast_soc_percent"] <= 65
    assert recommendation["needs_optimizer_reserve_raise"] is True
    assert recommendation["minimum_forecast_soc_time"].startswith("2026-05-04T00:")
    assert recommendation["protects_until"].startswith("2026-05-04T01:")


def test_reserve_recommendation_does_not_hold_full_soc_without_discharge_bridge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.45] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[5.0] * 12,
        load_forecast=[1.0] * 12,
        current_soc=1.0,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 12,
    )

    recommendation = result.reserve_recommendation

    assert recommendation["next_charge_reason"] == "forecast_solar_surplus"
    assert recommendation["minimum_forecast_soc_percent"] >= 98
    assert recommendation["suggested_optimizer_reserve_percent"] == 20
    assert recommendation["needs_optimizer_reserve_raise"] is False
    assert recommendation["note"] == "No discharge bridge before next charge"


def test_reserve_recommendation_marks_no_charge_in_horizon(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    result = optimizer.optimize(
        import_prices=[0.45] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[1.0] * 12,
        current_soc=0.70,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 12,
    )

    recommendation = result.reserve_recommendation

    assert recommendation["next_charge_reason"] == "no_charge_in_horizon"
    assert recommendation["note"] == "No charging opportunity in optimizer horizon"
    assert recommendation["protects_until"].startswith("2026-05-04T00:55")


def test_reserve_recommendation_does_not_create_home_load_export_bridge(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.05,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=2,
    )

    start = datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
    actions = []
    for idx in range(24):
        action = "export" if idx < 6 else "self_consumption"
        actions.append(
            battery_optimizer_module.ScheduleAction(
                timestamp=start + idx * battery_optimizer_module.timedelta(minutes=5),
                action=action,
                power_w=5000 if action == "export" else 0,
                soc=0.9,
                battery_charge_w=0,
                battery_discharge_w=5000 if action == "export" else 0,
            )
        )
    schedule = battery_optimizer_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    recommendation = optimizer._build_reserve_recommendation(
        schedule,
        solar=[0.0] * 18 + [5.0] * 6,
        load=[1.0] * 24,
    )

    assert "home_load_bridge_next_charge_reason" not in recommendation
    assert "home_load_bridge_kwh" not in recommendation
    assert "home_load_export_floor_percent" not in recommendation


def test_export_reserve_floor_limits_planned_export_and_home_load_projection(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.05,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    n = 36

    result = optimizer.optimize(
        import_prices=[0.30] * n,
        export_prices=[0.50] * 12 + [0.0] * (n - 12),
        solar_forecast=[0.0] * n,
        load_forecast=[0.5] * n,
        current_soc=0.90,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * 12 + [False] * (n - 12),
        export_reserve_floor=0.56,
    )

    export_actions = [a for a in result.schedule.actions if a.action == "export"]
    assert export_actions
    # Forced export is gated at the floor: it never drives SOC below it.
    assert min(action.soc for action in export_actions) >= 0.55
    # After the export window, self-consumption draws the reported SOC naturally below the export
    # floor (it is an export gate, not a hard SOC floor), matching what the
    # battery actually does — but never below the real hardware reserve.
    self_consumption_socs = [
        a.soc for a in result.schedule.actions if a.action == "self_consumption"
    ]
    assert self_consumption_socs and min(self_consumption_socs) < 0.56
    assert min(action.soc for action in result.schedule.actions) >= 0.05 - 1e-6


def test_high_export_reserve_floor_limits_first_export_window(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=32000,
        max_charge_w=15000,
        max_discharge_w=15000,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=4,
    )
    optimizer.export_reserve_floor = 0.92
    n = 6

    schedule = optimizer._build_schedule(
        n=n,
        grid_import=[0.0, 0.0, 0.9, 0.9, 0.9, 0.9],
        grid_export=[15.0, 15.0, 0.0, 0.0, 0.0, 0.0],
        battery_charge=[0.0] * n,
        battery_discharge=[15.0, 15.0, 0.0, 0.0, 0.0, 0.0],
        solar=[0.0] * n,
        load=[0.9] * n,
        soc_0=0.975,
        import_prices=[0.50] * n,
        export_prices=[0.50] * n,
    )

    export_actions = [a for a in schedule.actions if a.action == "export"]
    assert export_actions
    assert min(action.soc for action in export_actions) >= 0.92
    assert min(action.soc for action in schedule.actions) < 0.92
    assert schedule.actions[2].action == "self_consumption"
    assert schedule.actions[2].battery_discharge_w > 0


def test_export_capped_solar_surplus_during_charge_block_stays_feasible(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=30400,
        max_charge_w=10600,
        max_discharge_w=10600,
        max_grid_export_w=5000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=48,
    )
    optimizer.pre_window_slot = 36
    optimizer.pre_window_soc_target = 1.0
    n = 576
    export_slots = [False] * n
    for idx in range(40, 88):
        export_slots[idx] = True
    solar_forecast = [0.0] * n
    for idx in range(121):
        solar_forecast[idx] = max(0.0, 12.8 * (1 - abs(idx - 30) / 60))

    result = optimizer.optimize(
        import_prices=[0.25] * n,
        export_prices=[0.45 if allowed else 0.0 for allowed in export_slots],
        solar_forecast=solar_forecast,
        load_forecast=[1.9] * n,
        current_soc=1.0,
        acquisition_cost_kwh=0.0,
        allow_battery_export=export_slots,
        block_battery_charge=export_slots,
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"
    assert max(result.grid_export_w) <= 5000.1


def test_build_schedule_caps_export_actions_at_optimizer_reserve(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 6

    schedule = optimizer._build_schedule(
        n,
        grid_import=[0.0] * n,
        grid_export=[5.0] * n,
        battery_charge=[0.0] * n,
        battery_discharge=[5.0] * n,
        solar=[0.0] * n,
        load=[0.0] * n,
        soc_0=0.20,
        import_prices=[0.30] * n,
        export_prices=[0.50] * n,
        block_battery_charge=[True] * n,
    )

    export_actions = [a for a in schedule.actions if a.action == "export"]
    assert export_actions
    assert all(a.soc >= 0.15 - 1e-6 for a in export_actions)
    assert any(a.action == "self_consumption" for a in schedule.actions)
    assert all(
        not (
            action.action == "export"
            and action.battery_discharge_w > 0
            and action.soc < 0.15 - 1e-6
        )
        for action in schedule.actions
    )


def test_build_schedule_does_not_invent_priority_export_from_idle(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )
    n = 3

    schedule = optimizer._build_schedule(
        n,
        grid_import=[0.5, 0.5, 0.5],
        grid_export=[0.0, 0.0, 0.0],
        battery_charge=[0.0, 0.0, 0.0],
        battery_discharge=[0.0, 0.0, 0.0],
        solar=[0.0, 0.0, 0.0],
        load=[0.5, 0.5, 0.5],
        soc_0=0.66,
        import_prices=[0.30, 0.30, 0.30],
        export_prices=[0.45, 0.45, 0.45],
        block_battery_charge=[True, True, True],
        priority_export_slots=[True, True, True],
    )

    assert schedule.actions[0].action == "idle"
    assert schedule.actions[0].power_w == 0.0
    assert schedule.actions[0].battery_discharge_w == 0.0


def test_build_schedule_does_not_invent_priority_export_from_self_consumption(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=49000,
        max_charge_w=10000,
        max_discharge_w=7500,
        max_grid_export_w=7500,
        backup_reserve=0.15,
        hardware_reserve=0.15,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        1,
        grid_import=[0.0],
        grid_export=[0.0],
        battery_charge=[0.0],
        battery_discharge=[2.0],
        solar=[0.0],
        load=[2.0],
        soc_0=0.90,
        import_prices=[0.486],
        export_prices=[0.45],
        block_battery_charge=[True],
        priority_export_slots=[True],
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].power_w == 2000.0
    assert schedule.actions[0].battery_discharge_w == 2000.0


def test_build_schedule_keeps_non_priority_profitable_hold_idle(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        1,
        grid_import=[0.5],
        grid_export=[0.0],
        battery_charge=[0.0],
        battery_discharge=[0.0],
        solar=[0.0],
        load=[0.5],
        soc_0=0.66,
        import_prices=[0.30],
        export_prices=[0.45],
        block_battery_charge=[True],
        priority_export_slots=[False],
    )

    assert schedule.actions[0].action == "idle"


def test_positive_fit_iog_charge_does_not_create_all_day_export_loop(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=48,
    )

    cheap_slots = 202
    n = 576
    result = optimizer.optimize(
        import_prices=[0.069] * cheap_slots + [0.2856] * (n - cheap_slots),
        export_prices=[0.12] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.7] * n,
        current_soc=0.19,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * n,
    )

    cheap_window = result.schedule.actions[:cheap_slots]
    charge_actions = [action for action in cheap_window if action.action == "charge"]

    assert charge_actions
    assert max(action.battery_charge_w for action in charge_actions) > 1000
    assert len(charge_actions) < 40
    assert max(result.grid_export_w[:cheap_slots]) <= 1e-6
    assert all(action.action != "export" for action in cheap_window)


def test_disallow_grid_charge_blocks_forced_grid_charging(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.50] * 6,
        export_prices=[0.0] * 6 + [0.50] * 6,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 6 + [True] * 6,
        allow_grid_charge=False,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert max(result.grid_import_w) <= 500.1


def test_disallow_grid_charge_blocks_negative_import_force_charge(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[-0.05] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        allow_grid_charge=False,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert max(result.grid_import_w) <= 500.1


def test_disallow_grid_charge_ignores_pre_export_fill_target(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)
    optimizer.pre_window_slot = 6
    optimizer.pre_window_soc_target = 1.0

    result = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.50] * 6,
        export_prices=[0.0] * 6 + [0.50] * 6,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 6 + [True] * 6,
        allow_grid_charge=False,
    )

    assert result.feasible is True
    assert max(action.battery_charge_w for action in result.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in result.schedule.actions)


def test_pre_export_fill_target_respects_configured_soc(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)
    optimizer.pre_window_slot = 6
    optimizer.pre_window_soc_target = 0.2

    result = optimizer.optimize(
        import_prices=[0.05] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.0] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * 12,
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert result.schedule.actions[5].soc >= 0.195
    assert result.schedule.actions[5].soc < 0.5


def test_pre_export_fill_target_leaves_room_for_forecast_solar(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=10000,
        max_discharge_w=10000,
        efficiency=1.0,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 0.90
    optimizer.pre_window_solar_credit_factor = 0.80
    optimizer.pre_window_solar_buffer_soc = 0.03

    result = optimizer.optimize(
        import_prices=[0.05] * 5,
        export_prices=[0.0, 0.0, 0.0, 0.0, 0.50],
        solar_forecast=[0.0, 0.0, 2.0, 2.0, 0.0],
        load_forecast=[0.0] * 5,
        current_soc=0.50,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False, False, False, False, True],
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert max(action.soc for action in result.schedule.actions[:2]) <= 0.72
    assert result.schedule.actions[3].soc >= 0.895
    early_grid_import_kwh = sum(result.grid_import_w[:2]) / 1000
    assert early_grid_import_kwh <= 2.2


@pytest.mark.parametrize("starting_soc", [0.45, 0.99])
@pytest.mark.parametrize("deadline", [None, 120])
def test_curtailment_forecast_preserves_solar_for_the_chosen_dispatch(
    battery_optimizer_module, monkeypatch, starting_soc, deadline,
):
    """A hypothetical full battery must not erase usable future solar.

    Exercise the shipped coordinator input block and real solver together:
    two sunny days, a cheap midday import period and premium evening export.
    Curtailment can discard surplus after filling, but is not a forecast loss
    that needs to be replaced with paid grid charging.
    """
    import logging
    import math
    from types import SimpleNamespace

    source = (COMPONENT_ROOT / "optimization/coordinator.py").read_text()
    method = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_optimization"
    )
    body = next(
        node.body for node in method.body if isinstance(node, ast.Try)
        and any(isinstance(child, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "solar_forecast"
            for target in child.targets
        ) for child in node.body)
    )
    def assigns(node, name):
        return isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in node.targets
        )
    start = next(i for i, node in enumerate(body) if assigns(node, "solar_forecast"))
    end = next(i for i, node in enumerate(body) if assigns(node, "solver_solar_forecast"))

    # Only the curtailment configuration transport is faked. The forecast
    # preparation, explicit production-stop projection and LP are real code.
    const = types.ModuleType("power_sync.const")
    for name in ("AC_INVERTER", "BATTERY", "SIGENERGY_DC"):
        key = f"CONF_{name}_CURTAILMENT_ENABLED"
        setattr(const, key, key.lower())
    monkeypatch.setitem(sys.modules, "power_sync.const", const)
    curtail_config = types.ModuleType("power_sync.curtailment_config")
    curtail_config.get_curtailment_price_thresholds = lambda entry: (0.0, 0.2)
    monkeypatch.setitem(sys.modules, "power_sync.curtailment_config", curtail_config)

    solar, load, imports, exports = [], [], [], []
    for slot in range(576):
        hour = (6 + slot / 12) % 24
        solar.append(max(0.0, min(10.0, 11 * math.sin(math.pi * (hour - 6) / 12))))
        load.append(1.0 if hour < 17 else 2.5)
        imports.append(0.10 if 11 <= hour < 14 else 0.30)
        exports.append(0.27 if 18 <= hour < 20 else -0.02)
    coordinator = SimpleNamespace(
        _entry=SimpleNamespace(entry_id="test", options={
            const.CONF_AC_INVERTER_CURTAILMENT_ENABLED: True,
        }),
        _config=SimpleNamespace(max_charge_w=15000, battery_capacity_wh=27000,
                                interval_minutes=5),
        _observe_solar_forecast_accuracy=lambda forecast, soc: None,
        _apply_solar_nowcast_derate=lambda forecast, soc: list(forecast),
        hass=SimpleNamespace(data={}),
    )
    namespace = dict(self=coordinator, solar=[v * 1000 for v in solar],
                     load=[v * 1000 for v in load], soc=starting_soc,
                     export_prices=exports, import_prices=imports,
                     demand_slots=None,
                     DOMAIN="power_sync", _LOGGER=logging.getLogger(__name__),
                     __package__="power_sync.optimization")
    exec(compile(ast.Module(body=body[start:end + 1], type_ignores=[]),
                 "coordinator_solar_inputs", "exec"), namespace)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=27000, max_charge_w=15000, max_discharge_w=10000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=5, horizon_hours=48,
    )
    optimizer.pre_window_slot = deadline
    optimizer.pre_window_soc_target = 1.0 if deadline else 0.0
    result = optimizer.optimize(
        import_prices=imports, export_prices=exports,
        solar_forecast=namespace["solver_solar_forecast"], load_forecast=load,
        current_soc=starting_soc, acquisition_cost_kwh=0.05,
    )

    assert result.feasible is True
    assert result.solver_used == "highs"
    assert not any(action.action == "charge" for action in result.schedule.actions)
    assert namespace["solver_solar_forecast"] == pytest.approx(solar)
    if deadline:
        assert result.schedule.actions[deadline - 1].soc >= 0.99


def test_pre_export_fill_uses_learned_kwh_shortfall_when_confident(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=10000,
        max_discharge_w=10000,
        efficiency=1.0,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 0.90
    optimizer.pre_window_solar_error_margin_kwh = 0.5
    optimizer.pre_window_solar_learning_confidence = 1.0

    ceilings = optimizer._pre_window_solar_prefill_ceilings(
        pre_window_boundary=4,
        target_soc=0.90,
        solar=[0.0, 0.0, 2.0, 2.0, 0.0],
        load=[0.0] * 5,
        dt_hours=[1.0] * 5,
        reserve_floor=[0.05] * 6,
        current_soc=0.50,
    )

    # Four kWh expected minus a learned 0.5 kWh shortfall leaves room down to
    # 65% SOC, instead of the legacy 71% ceiling (80% credit + 3% buffer).
    assert ceilings[1] == pytest.approx(0.65)
    assert ceilings[2] == pytest.approx(0.65)

    result = optimizer.optimize(
        import_prices=[0.05] * 5,
        export_prices=[0.0, 0.0, 0.0, 0.0, 0.50],
        solar_forecast=[0.0, 0.0, 2.0, 2.0, 0.0],
        load_forecast=[0.0] * 5,
        current_soc=0.50,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False, False, False, False, True],
        allow_grid_charge=True,
    )

    # Learning changes only the solar headroom allowance; the hard deadline
    # floor remains unchanged.
    assert result.feasible is True
    assert result.schedule.actions[3].soc >= 0.895


def test_pre_export_fill_target_still_prefills_without_forecast_solar(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=10000,
        max_discharge_w=10000,
        efficiency=1.0,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 0.90

    result = optimizer.optimize(
        import_prices=[0.05] * 5,
        export_prices=[0.0, 0.0, 0.0, 0.0, 0.50],
        solar_forecast=[0.0] * 5,
        load_forecast=[0.0] * 5,
        current_soc=0.50,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False, False, False, False, True],
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert result.schedule.actions[0].soc >= 0.895


def test_pre_export_solar_ceiling_does_not_force_discharge_for_headroom(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=10000,
        max_discharge_w=10000,
        efficiency=1.0,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 0.90

    result = optimizer.optimize(
        import_prices=[0.05] * 5,
        export_prices=[0.0, 0.0, 0.0, 0.0, 0.50],
        solar_forecast=[0.0, 0.0, 2.0, 2.0, 0.0],
        load_forecast=[0.0] * 5,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False, False, False, False, True],
        allow_grid_charge=True,
    )

    assert result.feasible is True
    assert max(action.battery_discharge_w for action in result.schedule.actions[:4]) <= 1e-6
    assert min(action.soc for action in result.schedule.actions[:4]) >= 0.80


def _next_day_charge_by_time_optimizer(module):
    """Production geometry: 5-min slots over a 48 h horizon."""
    return module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        efficiency=1.0,
        backup_reserve=0.05,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=48,
        terminal_weight=0.0,
    )


def _next_day_charge_by_time_plan(
    module,
    *,
    solar_kw: float,
    night_price_delta: float = 0.0,
):
    """Solve an evening-armed Charge By Time target that lands the next day."""
    n = 576
    deadline = 210  # 17.5 h ahead: armed ~21:30 for a 15:00 next-day target
    sunrise = 114  # 09:30 next day
    solar = [solar_kw if sunrise <= idx < deadline else 0.0 for idx in range(n)]
    import_prices = [
        0.20 + (night_price_delta if idx < sunrise else 0.0) for idx in range(n)
    ]

    optimizer = _next_day_charge_by_time_optimizer(module)
    optimizer.pre_window_slot = deadline
    optimizer.pre_window_soc_target = 1.0

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=[0.03] * n,
        solar_forecast=solar,
        load_forecast=[0.0] * n,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[False] * n,
        allow_grid_charge=True,
    )
    dt_hours = 5 / 60
    return {
        "result": result,
        "night_import_kwh": sum(result.grid_import_w[:sunrise]) / 1000 * dt_hours,
        "day_import_kwh": sum(result.grid_import_w[sunrise:deadline]) / 1000 * dt_hours,
        "soc_at_deadline": result.schedule.actions[deadline - 1].soc,
        "cost": result.schedule.predicted_cost,
    }


def test_next_day_charge_by_time_waits_for_forecast_solar_under_flat_prices(
    battery_optimizer_module,
):
    """A next-day deadline must not front-load the top-up across a solar day.

    Charge By Time armed in the evening for the following afternoon leaves a
    runway containing a whole forecast solar day. Under a flat import price the
    placement of the grid top-up is a pure tie, so it belongs after sunrise
    where a re-solve can still shrink it once solar over-delivers.
    """
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    plan = _next_day_charge_by_time_plan(battery_optimizer_module, solar_kw=1.0)

    assert plan["result"].feasible is True
    # Forecast solar alone cannot reach the target, so a top-up is required...
    assert plan["day_import_kwh"] > 1.0
    # ...but none of it is bought before the sun is even up.
    assert plan["night_import_kwh"] <= 0.05
    assert plan["soc_at_deadline"] >= 0.99


def test_next_day_charge_by_time_placement_moves_energy_without_changing_cost(
    battery_optimizer_module,
):
    """The deferred top-up must be the same energy at the same cost."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    module = battery_optimizer_module
    flat = _next_day_charge_by_time_plan(module, solar_kw=1.0)
    # A cheaper night is a real price signal, not a tie: it must still win.
    cheap_night = _next_day_charge_by_time_plan(
        module, solar_kw=1.0, night_price_delta=-0.0001
    )

    assert cheap_night["night_import_kwh"] > 1.0
    total_flat = flat["night_import_kwh"] + flat["day_import_kwh"]
    total_cheap = cheap_night["night_import_kwh"] + cheap_night["day_import_kwh"]
    assert total_flat == pytest.approx(total_cheap, abs=0.05)
    assert flat["soc_at_deadline"] == pytest.approx(
        cheap_night["soc_at_deadline"], abs=0.005
    )
    assert flat["cost"] == pytest.approx(cheap_night["cost"], abs=0.01)


def test_deadline_without_forecast_solar_keeps_earliest_first_import(
    battery_optimizer_module,
):
    """Guard the Flow Power Happy Hour fix: no solar means charge early."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    plan = _next_day_charge_by_time_plan(battery_optimizer_module, solar_kw=0.0)

    assert plan["result"].feasible is True
    assert plan["night_import_kwh"] > 1.0
    assert plan["day_import_kwh"] <= 0.05
    assert plan["soc_at_deadline"] >= 0.99
    first_charge = next(
        idx
        for idx, action in enumerate(plan["result"].schedule.actions)
        if action.battery_charge_w > 100
    )
    assert first_charge == 0


def _deadline_bias_plan(
    module,
    *,
    solar_kw: float,
    deadline: int,
    solar_until: int,
    solar_from: int = 0,
    current_soc: float = 0.20,
    capacity_wh: int = 50_000,
    max_charge_w: int = 23_000,
    learned_margin_kwh: float | None = None,
    learning_confidence: float = 0.0,
):
    """Solve a Charge By Time deadline and report where import sits vs the bias.

    Returns the base slot at which the earliest-first import bias starts
    alongside the first slot the plan actually imports in, so a test can assert
    the top-up is placed *from* the bias start rather than backwards into the
    stretch where forecast solar can still fill the battery for free.
    """
    n = 576
    solar = [
        solar_kw if solar_from <= idx < solar_until else 0.0 for idx in range(n)
    ]

    optimizer = module.BatteryOptimizer(
        capacity_wh=capacity_wh,
        max_charge_w=max_charge_w,
        max_discharge_w=max_charge_w,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=48,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = deadline
    optimizer.pre_window_soc_target = 1.0
    optimizer.pre_window_solar_error_margin_kwh = learned_margin_kwh
    optimizer.pre_window_solar_learning_confidence = learning_confidence

    captured: dict = {}
    original = module.BatteryOptimizer._deadline_import_bias_start

    def _capture(self, **kwargs):
        start = original(self, **kwargs)
        captured["bias_period"] = start
        captured["periods"] = kwargs["periods"]
        return start

    module.BatteryOptimizer._deadline_import_bias_start = _capture
    try:
        result = optimizer.optimize(
            import_prices=[0.20] * n,
            export_prices=[0.03] * n,
            solar_forecast=solar,
            load_forecast=[0.0] * n,
            current_soc=current_soc,
            acquisition_cost_kwh=0.0,
            allow_battery_export=[False] * n,
            allow_grid_charge=True,
        )
    finally:
        module.BatteryOptimizer._deadline_import_bias_start = original

    periods = captured["periods"]
    bias_period = captured["bias_period"]
    bias_slot = (
        periods[bias_period].start if bias_period < len(periods) else deadline
    )
    import_slots = [
        idx for idx, watts in enumerate(result.grid_import_w[:deadline])
        if watts > 100
    ]
    dt_hours = 5 / 60
    return {
        "result": result,
        "bias_slot": bias_slot,
        "first_import_slot": import_slots[0] if import_slots else None,
        "import_kwh": sum(result.grid_import_w[:deadline]) / 1000 * dt_hours,
        "soc_at_deadline": result.schedule.actions[deadline - 1].soc,
        "cost": result.schedule.predicted_cost,
    }


def test_deadline_import_starts_at_the_bias_not_backwards_from_it(
    battery_optimizer_module,
):
    """The deadline top-up must be placed *from* the earliest-first bias start.

    Both tie-break branches share one epsilon scale, so an unoffset pre-bias
    branch made the period immediately *before* the bias start the cheapest
    import period in the whole horizon whenever the bias start sat past the
    midpoint of the period array. The LP then packed the entire top-up
    backwards from the bias start, back into the stretch where credited
    forecast solar could still have filled that headroom for free.
    """
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    # Evening-armed 100% by 15:00 the next day, weak forecast solar day.
    plan = _deadline_bias_plan(
        battery_optimizer_module,
        solar_kw=0.5,
        deadline=210,
        solar_from=114,
        solar_until=210,
    )

    assert plan["result"].feasible is True
    # A top-up is genuinely required and the deadline is still met...
    assert plan["import_kwh"] > 1.0
    assert plan["soc_at_deadline"] >= 0.99
    # ...and the runway from the bias start is long enough to hold all of it,
    # so none of it belongs before the bias start.
    assert plan["first_import_slot"] is not None
    assert plan["first_import_slot"] >= plan["bias_slot"]


def test_deadline_import_placement_is_a_tie_break_not_a_cost_change(
    battery_optimizer_module,
):
    """Correcting the ordering must move energy, never change the economics."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    module = battery_optimizer_module
    plan = _deadline_bias_plan(
        module, solar_kw=0.5, deadline=210, solar_from=114, solar_until=210
    )

    # Same deadline, same forecast: total import, SOC at the deadline and the
    # predicted cost are all fixed by the constraints, not by the tie-break.
    assert plan["import_kwh"] == pytest.approx(35.75, abs=0.5)
    assert plan["soc_at_deadline"] >= 0.99
    assert plan["cost"] == pytest.approx(plan["import_kwh"] * 0.20, abs=0.05)


def test_same_day_charge_by_time_deadline_does_not_import_before_the_bias(
    battery_optimizer_module,
):
    """Reported variant: 100% by 15:00 set on the same morning.

    Discord #339 reopened with a same-day deadline rather than the
    evening-armed next-day one v2.12.1140 addressed. A same-day 15:00 target
    resolves to a short runway whose bias start falls early in the period
    array, so it never tripped the backwards-packing ordering - lock that in
    so a future change to either tie-break branch cannot regress it.
    """
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    # Solved at 08:00 local: 15:00 is +7 h = 84 slots, solar runs to 16:00.
    plan = _deadline_bias_plan(
        battery_optimizer_module,
        solar_kw=1.0,
        deadline=84,
        solar_until=96,
        current_soc=0.30,
    )

    assert plan["result"].feasible is True
    assert plan["import_kwh"] > 1.0
    assert plan["soc_at_deadline"] >= 0.99
    assert plan["first_import_slot"] is not None
    assert plan["first_import_slot"] >= plan["bias_slot"]


def test_learned_solar_allowance_does_not_collapse_the_deadline_import_bias(
    battery_optimizer_module,
):
    """Discord #339 on v2.12.1162: the top-up was still bought straight away.

    ``SolarForecastLearner.allowance_kwh`` is the P90 of a *whole day's*
    forecast shortfall, but ``_pre_window_credited_solar_kwh`` subtracted it in
    full from the partial-day surplus still ahead of the deadline. Once the
    allowance exceeded that surplus the credit was zero at *every* boundary,
    ``_deadline_import_bias_start`` reported period 0, and the LP packed the
    entire evening-armed top-up into the first off-peak slot on a flat tariff -
    while the same solve still relied on the raw forecast to finish the SOC.
    The v2.12.1162 tie-break offset cannot help: it is a no-op by construction
    when the bias starts at period 0.
    """
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    module = battery_optimizer_module
    geometry = dict(solar_kw=0.5, deadline=210, solar_from=114, solar_until=210)
    legacy = _deadline_bias_plan(module, **geometry)
    # 8 h x 0.5 kW = 4 kWh of pre-deadline surplus against a 6 kWh daily P90
    # miss - the collapse condition, and a realistic one on a big battery.
    learned = _deadline_bias_plan(
        module, **geometry, learned_margin_kwh=6.0, learning_confidence=1.0
    )

    # The bias start is a question about the surplus ahead of the deadline, so
    # a whole-day allowance must not move it at all...
    assert legacy["bias_slot"] > 0
    assert learned["bias_slot"] == legacy["bias_slot"]
    assert learned["first_import_slot"] is not None
    assert learned["first_import_slot"] >= learned["bias_slot"]
    # ...and this stays a placement change: same energy, same cost, same SOC.
    assert learned["import_kwh"] == pytest.approx(legacy["import_kwh"], abs=0.05)
    assert learned["cost"] == pytest.approx(legacy["cost"], abs=0.05)
    assert learned["soc_at_deadline"] >= 0.99


def test_same_day_deadline_keeps_its_bias_under_a_learned_allowance(
    battery_optimizer_module,
):
    """The same-day variant of #339 collapses on a smaller allowance still."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")

    module = battery_optimizer_module
    geometry = dict(solar_kw=1.0, deadline=84, solar_until=96, current_soc=0.30)
    legacy = _deadline_bias_plan(module, **geometry)
    learned = _deadline_bias_plan(
        module, **geometry, learned_margin_kwh=8.0, learning_confidence=1.0
    )

    assert legacy["bias_slot"] > 0
    assert learned["bias_slot"] == legacy["bias_slot"]
    assert learned["first_import_slot"] is not None
    assert learned["first_import_slot"] >= learned["bias_slot"]
    assert learned["soc_at_deadline"] >= 0.99


def test_disallow_grid_charge_still_allows_solar_surplus_charging(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.30] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[5.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        allow_grid_charge=False,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions) > 1000
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert max(result.grid_import_w) <= 1e-6


def test_grid_charge_mask_blocks_forced_grid_charging_above_price_cap(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.50] * 6,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        allow_grid_charge=True,
        grid_charge_allowed=[False] * 12,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions) <= 1e-6
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert max(result.grid_import_w) <= 500.1


def test_grid_charge_mask_still_allows_cheap_slots(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.05] * 6 + [0.50] * 6,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 6 + [False] * 6,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions[:6]) > 1000
    assert max(action.battery_charge_w for action in result.schedule.actions[6:]) <= 1e-6


def test_grid_charge_mask_still_allows_solar_surplus_charging(
    battery_optimizer_module,
):
    optimizer = _optimizer(battery_optimizer_module)

    result = optimizer.optimize(
        import_prices=[0.30] * 12,
        export_prices=[0.0] * 12,
        solar_forecast=[5.0] * 12,
        load_forecast=[0.5] * 12,
        current_soc=0.05,
        acquisition_cost_kwh=0.0,
        allow_battery_export=False,
        allow_grid_charge=True,
        grid_charge_allowed=[False] * 12,
    )

    assert max(action.battery_charge_w for action in result.schedule.actions) > 1000
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert max(result.grid_import_w) <= 1e-6


def test_tiered_lp_periods_reduce_flat_48h_horizon(battery_optimizer_module):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        interval_minutes=5,
        horizon_hours=48,
    )
    n = 576

    periods = optimizer._build_lp_periods(
        n,
        import_prices=[0.25] * n,
        export_prices=[0.08] * n,
        solar=[0.0] * n,
        load=[0.7] * n,
        allow_battery_export=[False] * n,
        block_battery_charge=[False] * n,
    )

    assert len(periods) == 132
    assert len(periods) < 160
    assert periods[0].slot_count == 1
    assert periods[72].slot_count == 6
    assert periods[-1].slot_count == 12


def test_tiered_lp_periods_split_on_masks_prices_and_deadline(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        interval_minutes=5,
        horizon_hours=48,
    )
    optimizer.pre_window_slot = 100
    n = 144
    allow_export = [False] * n
    allow_export[111:] = [True] * (n - 111)
    import_prices = [0.25] * n
    import_prices[120:] = [0.29] * (n - 120)

    periods = optimizer._build_lp_periods(
        n,
        import_prices=import_prices,
        export_prices=[0.08] * n,
        solar=[0.0] * n,
        load=[0.7] * n,
        allow_battery_export=allow_export,
        block_battery_charge=[False] * n,
    )

    boundaries = {period.end for period in periods}
    assert 100 in boundaries
    assert 111 in boundaries
    assert 120 in boundaries


def test_tiered_lp_periods_split_on_solar_surplus_changes(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        interval_minutes=5,
        horizon_hours=12,
    )
    n = 144
    solar = [0.0] * n
    for idx in range(75, 78):
        solar[idx] = 5.0

    periods = optimizer._build_lp_periods(
        n,
        import_prices=[0.30] * n,
        export_prices=[0.08] * n,
        solar=solar,
        load=[0.5] * n,
        allow_battery_export=[False] * n,
        block_battery_charge=[False] * n,
    )

    boundaries = {period.end for period in periods}
    assert 75 in boundaries
    assert 78 in boundaries


def test_no_grid_charge_does_not_expand_solar_charge_into_dark_slots(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.20,
        interval_minutes=5,
        horizon_hours=12,
    )
    n = 144
    solar = [0.0] * n
    for idx in range(75, 78):
        solar[idx] = 5.0

    result = optimizer.optimize(
        import_prices=[0.30] * n,
        export_prices=[0.08] * n,
        solar_forecast=solar,
        load_forecast=[0.5] * n,
        current_soc=0.20,
        allow_battery_export=False,
        allow_grid_charge=False,
    )

    assert result.solver_used == "highs"
    assert max(
        result.schedule.actions[idx].battery_charge_w
        for idx in range(72, 75)
    ) <= 1e-6
    assert max(
        result.schedule.actions[idx].battery_charge_w
        for idx in range(75, 78)
    ) > 1000


def test_sparse_lp_stats_and_schedule_expansion(
    battery_optimizer_module,
    monkeypatch,
):
    captured = {}

    def fake_solve(c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit):
        captured["A_eq"] = A_eq
        captured["A_ub"] = A_ub
        captured["bounds"] = bounds
        return battery_optimizer_module._HighsResult(
            x=[0.0] * len(c), success=True,
            message="Optimal", status=0, fun=0.0,
        )

    monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", True)
    monkeypatch.setattr(battery_optimizer_module, "_solve_lp_highs", fake_solve)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        interval_minutes=5,
        horizon_hours=48,
    )
    n = 576

    result = optimizer.optimize(
        import_prices=[0.25] * n,
        export_prices=[0.08] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.7] * n,
        current_soc=0.50,
        allow_battery_export=[False] * n,
    )

    assert result.solver_used == "highs"
    assert len(result.schedule.actions) == n
    assert len(result.grid_import_w) == n
    assert result.lp_stats["backend"] == "highspy"
    assert result.lp_stats["base_steps"] == n
    assert result.lp_stats["period_count"] == 132
    assert result.lp_stats["variables"] == 7 * 132 + 1
    assert result.lp_stats["constraints"] == captured["A_eq"].shape[0] + captured["A_ub"].shape[0]
    assert len(captured["bounds"]) == result.lp_stats["variables"]


def test_priority_export_bridge_nets_import_bonus_hd7(battery_optimizer_module):
    """HD-7: the priority-export bridge-to-recharge floor must net an
    import-bonus (ZeroCharge/import-bonus window) off the raw import price
    when checking for a cheap recharge opportunity, not compare raw import
    prices alone -- otherwise the bridge over-reserves straight through a
    window that is actually cheap to recharge in.
    """
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.0,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=1,
    )

    priority_export_slots = [True, True, False, False, False, False]
    export_prices = [0.10, 0.10, 0.0, 0.0, 0.0, 0.0]
    import_prices = [0.0, 0.0, 0.15, 0.15, 0.15, 0.15]
    solar = [0.0] * 6
    load = [0.0, 0.0, 2.0, 2.0, 2.0, 2.0]
    block_battery_charge = [False] * 6
    grid_charge_allowed = [True] * 6

    # Without an import bonus, the raw import price (0.15) stays above the
    # cheap-recharge threshold (reference export 0.10) for the whole
    # horizon, so the bridge floor keeps accumulating home load through
    # idx 2-5.
    no_bonus_floors = optimizer._priority_export_reserve_floor_slots(
        import_prices,
        export_prices,
        solar,
        load,
        priority_export_slots,
        block_battery_charge,
        True,
        grid_charge_allowed,
        import_bonus_prices=[0.0] * 6,
    )
    assert no_bonus_floors is not None
    assert no_bonus_floors[0] == pytest.approx(0.6667 / 13.5, abs=0.001)

    # A ZeroCharge/import-bonus window at idx 2 nets the effective import
    # price down to 0.07 (<= 0.10 cheap-recharge price), so the bridge scan
    # must stop right there instead of over-reserving straight through it.
    bonus_floors = optimizer._priority_export_reserve_floor_slots(
        import_prices,
        export_prices,
        solar,
        load,
        priority_export_slots,
        block_battery_charge,
        True,
        grid_charge_allowed,
        import_bonus_prices=[0.0, 0.0, 0.08, 0.0, 0.0, 0.0],
    )
    assert bonus_floors is None


def test_generic_export_reserves_only_forecast_future_load_energy(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    n = 36
    export_slots = 18
    result = optimizer.optimize(
        import_prices=[0.10] * export_slots + [0.50] * (n - export_slots),
        export_prices=[0.40] * export_slots + [0.0] * (n - export_slots),
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * export_slots + [1.0] * 12 + [0.0] * 6,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )

    planned_export_kwh = sum(result.battery_to_grid_w) / 1000.0 / 12.0
    guard = result.lp_stats["battery_export_constraints"]

    assert result.solver_used == "highs"
    assert planned_export_kwh == pytest.approx(5.0, abs=0.02)
    assert guard["active_reasons"] == [
        "future_self_consumption_energy_reservation"
    ]
    assert guard["future_reserved_kwh"] == pytest.approx(1.0, abs=1e-6)
    assert guard["future_protected_energy_kwh"] == pytest.approx(3.0, abs=1e-6)
    assert guard["future_planned_export_kwh"] == pytest.approx(5.0, abs=0.02)
    assert result.future_export_protection_floor_slots[:export_slots] == pytest.approx(
        [0.30] * export_slots,
        abs=1e-6,
    )


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.parametrize(
    ("auto_floor", "expected_floor"),
    [
        # Manual 20% plus the 1 kWh (10%) overnight load is 30%.
        (0.20, 0.30),
        (0.30, 0.30),
        # A higher Auto-Apply floor still wins over the reservation.
        (0.40, 0.40),
    ],
)
def test_auto_apply_floor_does_not_reserve_the_same_home_load_twice(
    battery_optimizer_module, monkeypatch, use_fallback, auto_floor, expected_floor,
):
    """ticket-244: a 30% bridge floor plus the same load held back 45%."""
    if use_fallback:
        monkeypatch.setattr(battery_optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=auto_floor,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.export_reservation_base = 0.20
    n = 36
    export_slots = 18
    result = optimizer.optimize(
        import_prices=[0.10] * export_slots + [0.50] * (n - export_slots),
        export_prices=[0.40] * export_slots + [0.0] * (n - export_slots),
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * export_slots + [1.0] * 12 + [0.0] * 6,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )

    assert (result.solver_used == "highs") is not use_fallback
    assert result.future_export_protection_floor_slots[:export_slots] == pytest.approx(
        [expected_floor] * export_slots, abs=1e-6,
    )
    assert sum(result.battery_to_grid_w) / 12000.0 == pytest.approx(
        (0.80 - expected_floor) * 10.0, abs=0.02
    )


@pytest.mark.parametrize("allow_grid_charge", [False, True])
@pytest.mark.parametrize("efficiency", [1.0, 0.9])
def test_low_soc_solar_refill_can_fund_protected_evening_export(
    battery_optimizer_module, allow_grid_charge, efficiency,
):
    """A morning solve must keep usable solar for the better evening FIT."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=efficiency,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.30] * 12 + [0.58] * 12 + [0.56] * 12
        + [0.58] * 12 + [0.56] * 12,
        export_prices=[0.05] * 12 + [0.17] * 12 + [0.26] * 12
        + [0.0] * 12 + [0.126] * 12,
        solar_forecast=[5.0] * 12 + [0.0] * 48,
        load_forecast=[0.0] * 36 + [1.0] * 12 + [0.0] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True,
        allow_grid_charge=allow_grid_charge,
        allow_battery_export=[False] * 12 + [True] * 24
        + [False] * 12 + [True] * 12,
    )

    assert result.solver_used == "highs"
    assert sum(result.battery_to_grid_w[24:36]) / 12000 == pytest.approx(
        5.0 * efficiency**2 - 1.0, abs=0.02
    )
    assert max(result.battery_to_grid_w[12:24]) <= 1e-6
    assert max(result.battery_to_grid_w[48:]) <= 1e-6
    assert result.schedule.actions[35].soc >= 0.20 + 0.10 / efficiency - 1e-4


@pytest.mark.parametrize("greedy", [False, True])
@pytest.mark.parametrize("solar_case", ["stored", "blocked", "sold", "future"])
def test_protected_export_credits_only_earlier_stored_solar(
    battery_optimizer_module, monkeypatch, greedy, solar_case,
):
    """Grid refill, unabsorbed PV and tomorrow's solar add no export credit."""
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not greedy)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=0.20, hardware_reserve=0.0,
        interval_minutes=5, horizon_hours=5, terminal_weight=0.0,
    )
    solar = [5.0] * 12 + [0.0] * 48
    if solar_case == "future":
        solar = [0.0] * 48 + [5.0] * 12
    result = optimizer.optimize(
        import_prices=[0.80] * 12 + [0.05] * 12 + [0.56] * 12 + [0.58] * 24,
        export_prices=[0.60 if solar_case == "sold" else 0.0] * 12
        + [0.0] * 12 + [0.26] * 12 + [0.0] * 24,
        solar_forecast=solar,
        load_forecast=[0.0] * 36 + [1.0] * 12 + [0.0] * 12,
        current_soc=0.20,
        acquisition_cost_kwh=0.0, acquisition_cost_known_zero=True,
        allow_grid_charge=True,
        allow_battery_export=[False] * 24 + [True] * 12 + [False] * 24,
        block_battery_charge=[solar_case == "blocked"] * 12 + [False] * 48,
        manual_control={
            "mode_slots": ["export" if solar_case == "sold" else None] * 12
            + [None] * 48,
            "required_discharge_kw": [0.0] * 60,
        },
    )
    assert result.solver_used == ("greedy" if greedy else "highs")
    exported = sum(result.battery_to_grid_w[24:36]) / 12000
    if solar_case == "stored":
        assert exported == pytest.approx(4.0, abs=0.02)
    else:
        assert exported == pytest.approx(0.0, abs=1e-6)
    if solar_case == "sold":
        assert sum(result.grid_export_w[:12]) / 12000 == pytest.approx(5.0)


@pytest.mark.parametrize("greedy", [False, True])
@pytest.mark.parametrize("native_home_use", [False, True])
def test_grid_refill_cannot_reuse_depleted_solar_export_credit(
    battery_optimizer_module, monkeypatch, greedy, native_home_use,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not greedy)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=0.20, hardware_reserve=0.0,
        interval_minutes=5, horizon_hours=5, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.80] * 12 + [0.05 if native_home_use else 0.80] * 12
        + [0.05] * 12 + [0.56] * 12 + [0.58] * 12,
        export_prices=[0.0] * 12 + [0.05 if native_home_use else 0.0] * 12
        + [0.0] * 12 + [0.26] * 12 + [0.0] * 12,
        solar_forecast=[5.0] * 12 + [0.0] * 48,
        load_forecast=[0.0] * 12 + [5.0] * 12 + [0.0] * 24 + [1.0] * 12,
        current_soc=0.20, acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True, allow_grid_charge=True,
        allow_battery_export=[False] * 36 + [True] * 12 + [False] * 12,
        disable_idle=True,
        block_battery_charge=[False] * 12 + [native_home_use] * 12 + [False] * 36,
        manual_control={
            "mode_slots": [None] * 24 + ["charge"] * 12 + [None] * 24,
            "required_charge_kw": [0.0] * 24 + [5.0] * 12 + [0.0] * 24,
        },
    )
    assert result.solver_used == ("greedy" if greedy else "highs")
    assert result.schedule.actions[23].soc <= 0.20 + 1e-4
    assert any(a.battery_charge_w > 100 for a in result.schedule.actions[24:36])
    assert max(result.battery_to_grid_w[36:48]) <= 1e-6


@pytest.mark.parametrize("greedy", [False, True])
def test_same_period_solar_cannot_fund_protected_export(
    battery_optimizer_module, monkeypatch, greedy,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not greedy)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=0.20, hardware_reserve=0.0,
        interval_minutes=60, horizon_hours=4, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.80, 0.05, 0.56, 0.58],
        export_prices=[0.0, 0.0, 0.26, 0.0],
        solar_forecast=[0.1, 0.0, 5.0, 0.0],
        load_forecast=[0.0, 0.0, 0.0, 1.0],
        current_soc=0.20, acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True,
        allow_battery_export=[False, False, True, False],
    )
    assert result.solver_used == ("greedy" if greedy else "highs")
    assert result.battery_to_grid_w[2] <= 1e-6


@pytest.mark.parametrize("greedy", [False, True])
def test_repeated_protected_windows_share_stored_solar_credit(
    battery_optimizer_module, monkeypatch, greedy,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not greedy)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=0.20, hardware_reserve=0.0,
        interval_minutes=5, horizon_hours=5, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.30] * 12 + [0.56] * 12 + [0.58] * 12
        + [0.56] * 12 + [0.58] * 12,
        export_prices=[0.0] * 12 + [0.26] * 12 + [0.0] * 12
        + [0.26] * 12 + [0.0] * 12,
        solar_forecast=[5.0] * 12 + [0.0] * 48,
        load_forecast=[0.0] * 24 + [1.0] * 12 + [0.0] * 12 + [1.0] * 12,
        current_soc=0.20, acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True, allow_grid_charge=False,
        allow_battery_export=[False] * 12 + [True] * 12 + [False] * 12
        + [True] * 12 + [False] * 12,
    )
    assert result.solver_used == ("greedy" if greedy else "highs")
    exported = sum(result.battery_to_grid_w) / 12000
    assert 0.0 < exported <= 3.0 + 1e-6
    assert min(a.soc for a in result.schedule.actions) >= 0.20 - 1e-4


def test_greedy_manual_solar_credit_is_limited_by_actual_charge_room(
    battery_optimizer_module, monkeypatch,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", False)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=0.20, hardware_reserve=0.0,
        interval_minutes=5, horizon_hours=5, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.05] * 36 + [0.56] * 12 + [0.58] * 12,
        export_prices=[0.0] * 36 + [0.26] * 12 + [0.0] * 12,
        solar_forecast=[0.0] * 24 + [5.0] * 12 + [0.0] * 24,
        load_forecast=[0.0] * 48 + [1.0] * 12,
        current_soc=0.20, acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True,
        allow_battery_export=[False] * 36 + [True] * 12 + [False] * 12,
        manual_control={
            # Explicit grid prefill establishes partial PV headroom without
            # relying on the fallback making an unnecessary paid purchase.
            "mode_slots": ["charge"] * 12 + [None] * 12
            + ["charge"] * 12 + [None] * 24,
            "required_charge_kw": [5.0] * 12 + [0.0] * 12
            + [5.0] * 12 + [0.0] * 24,
        },
    )
    assert result.solver_used == "greedy"
    stored_solar = sum(a.battery_charge_w for a in result.schedule.actions[24:36]) / 12000
    assert stored_solar == pytest.approx(3.0, abs=0.01)
    assert sum(result.battery_to_grid_w[36:48]) / 12000 <= 2.0 + 1e-6


def test_future_load_reservation_blocks_only_export_not_current_home_use(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    n = 36
    export_slots = 12
    result = optimizer.optimize(
        import_prices=[0.10] * export_slots + [0.50] * (n - export_slots),
        export_prices=[0.40] * export_slots + [0.0] * (n - export_slots),
        solar_forecast=[0.0] * n,
        load_forecast=[0.5] * export_slots + [3.0] * 24,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )

    assert max(result.battery_to_grid_w[:export_slots]) <= 1e-6
    assert any(
        action.action == "self_consumption"
        and action.battery_discharge_w > 100
        for action in result.schedule.actions[:export_slots]
    )
    guard = result.lp_stats["battery_export_constraints"]
    assert guard["future_reservation_active"] is True
    assert guard["future_protected_energy_kwh"] == pytest.approx(8.0)
    assert guard["future_planned_export_kwh"] == 0.0


def test_future_load_reservation_never_blocks_direct_solar_export(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    n = 36
    export_slots = 12
    result = optimizer.optimize(
        import_prices=[0.10] * export_slots + [0.50] * (n - export_slots),
        export_prices=[0.40] * export_slots + [0.0] * (n - export_slots),
        solar_forecast=[2.0] * export_slots + [0.0] * (n - export_slots),
        load_forecast=[0.0] * export_slots + [4.0] * 24,
        current_soc=1.0,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )

    assert max(result.battery_to_grid_w[:export_slots]) <= 1e-6
    assert max(result.grid_export_w[:export_slots]) == pytest.approx(2000.0)
    assert result.lp_stats["battery_export_constraints"][
        "future_export_budget_kwh"
    ] == 0.0


def test_greedy_generic_export_uses_same_future_energy_reservation(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    n = 36
    export_slots = 18
    result = optimizer._solve_greedy(
        n,
        [0.10] * export_slots + [0.50] * (n - export_slots),
        [0.40] * export_slots + [0.0] * (n - export_slots),
        [0.0] * n,
        [0.0] * export_slots + [1.0] * 12 + [0.0] * 6,
        0.80,
        "cost",
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )

    planned_export_kwh = sum(result.battery_to_grid_w) / 1000.0 / 12.0
    guard = result.lp_stats["battery_export_constraints"]

    assert result.solver_used == "greedy"
    assert planned_export_kwh == pytest.approx(5.0, abs=0.02)
    assert guard["future_reserved_kwh"] == pytest.approx(1.0, abs=1e-6)
    assert guard["future_planned_export_kwh"] == pytest.approx(5.0, abs=0.02)


def test_acquisition_cost_block_is_reported_separately_from_future_reservation(
    battery_optimizer_module,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=1,
        terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=[0.10] * 12,
        export_prices=[0.30] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.0] * 12,
        current_soc=0.80,
        acquisition_cost_kwh=0.40,
        allow_battery_export=[True] * 12,
        allow_grid_charge=False,
    )

    guard = result.lp_stats["battery_export_constraints"]
    assert max(result.battery_to_grid_w) <= 1e-6
    assert guard["active_reasons"] == ["acquisition_cost"]
    assert guard["acquisition_blocked_periods"] > 0


@pytest.mark.parametrize("use_highs", [True, False])
@pytest.mark.parametrize(
    ("refill_source", "allow_grid_charge", "cheap_price"),
    [
        ("grid", True, 0.0),
        ("grid", True, 0.04),
        ("solar", True, 0.0),
        ("solar", False, 0.0),
    ],
)
def test_profit_max_pairs_ordinary_export_with_cheaper_refill(
    battery_optimizer_module, monkeypatch, use_highs, refill_source,
    allow_grid_charge, cheap_price,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", use_highs)
    grid_refill = refill_source == "grid"
    kwargs = dict(
        import_prices=[0.51, 0.31, cheap_price if grid_refill else 0.31],
        export_prices=[0.10, 0.0, 0.0 if grid_refill else cheap_price],
        solar_forecast=[0.0, 0.0, 0.0 if grid_refill else 2.0],
        load_forecast=[0.0, 0.5, 0.0],
        current_soc=0.65,
        acquisition_cost_kwh=0.107,
        allow_battery_export=[True, False, False],
        allow_grid_charge=allow_grid_charge,
    )

    def solve(*, profit_max=True, **overrides):
        optimizer = module.BatteryOptimizer(
            capacity_wh=10000, max_charge_w=2000, max_discharge_w=5000,
            max_grid_import_w=2000, max_grid_export_w=5000,
            backup_reserve=0.05, hardware_reserve=0.0,
            interval_minutes=60, horizon_hours=3, terminal_weight=0.3 if profit_max else 1.0,
        )
        return optimizer.optimize(**(kwargs | overrides))

    baseline = solve(profit_max=False)
    candidate = solve()
    assert candidate.solver_used == ("highs" if use_highs else "greedy")
    assert baseline.battery_to_grid_w[0] == pytest.approx(0)
    assert candidate.battery_to_grid_w[0] > 1000
    assert candidate.battery_to_grid_w[0] <= 2000 * 0.92**2 + 1
    assert candidate.schedule.actions[0].soc >= 0.05
    assert candidate.schedule.actions[2].battery_charge_w >= 1000

    for overrides in (
        {"price_valid_slots": [True, True, False]},
        {"block_battery_charge": [False, False, True]},
        {"allow_battery_export": False},
        {"current_soc": 0.05},
        (
            {"import_prices": [0.51, 0.31, 0.10]}
            if grid_refill else {"export_prices": [0.10, 0.0, 0.10]}
        ),
    ):
        assert solve(**overrides).battery_to_grid_w[0] == pytest.approx(0)


def test_profit_max_refill_cannot_back_two_exports_with_the_same_charge(
    battery_optimizer_module,
):
    result = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=20000, max_charge_w=2000, max_discharge_w=7000,
        max_grid_import_w=2000, max_grid_export_w=5000, backup_reserve=0.05,
        hardware_reserve=0.0, interval_minutes=60, horizon_hours=4,
        terminal_weight=0.3,
    ).optimize(
        import_prices=[0.50, 0.50, 0.0, 0.0],
        export_prices=[0.14, 0.10, 0.0, 0.0],
        solar_forecast=[0.0] * 4,
        load_forecast=[0.0, 0.0, 0.0, 2.0],
        current_soc=0.70,
        acquisition_cost_kwh=0.16,
        allow_battery_export=[True, True, False, False],
    )

    assert result.solver_used == "highs"
    assert result.battery_to_grid_w[0] > 1000
    assert sum(result.battery_to_grid_w[:2]) <= 2000 * 0.92**2 + 1


@pytest.mark.parametrize("use_highs", [True, False])
@pytest.mark.parametrize("start_soc, export_cap_w", [(0.80, 846.4), (0.10, 460.0)])
def test_profit_max_ordinary_refill_respects_rebate_and_export_reserve(
    battery_optimizer_module, monkeypatch, use_highs, start_soc, export_cap_w,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", use_highs)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=4000, max_discharge_w=5000,
        max_grid_import_w=4000, max_grid_export_w=5000,
        backup_reserve=0.05, hardware_reserve=0.0,
        interval_minutes=60, horizon_hours=3,
        terminal_weight=0.3,
    )
    result = optimizer.optimize(
        import_prices=[0.51, 0.25, 0.25],
        export_prices=[0.10, 0.0, 0.0],
        solar_forecast=[0.0] * 3,
        load_forecast=[0.0] * 3,
        current_soc=start_soc,
        acquisition_cost_kwh=0.107,
        allow_battery_export=[True, False, False],
        import_bonus_prices=[0.0, 0.0, 0.25],
        import_bonus_cap_kwh=1.0,
    )

    assert result.solver_used == ("highs" if use_highs else "greedy")
    assert result.battery_to_grid_w[0] == pytest.approx(export_cap_w, abs=1)
    assert result.schedule.actions[0].soc >= 0.05 - 1e-6
    assert result.grid_import_w[2] <= 1001


@pytest.mark.parametrize("use_highs", [True, False])
def test_profit_max_refill_preserves_more_valuable_home_use_before_refill(
    battery_optimizer_module, monkeypatch, use_highs,
):
    module = battery_optimizer_module
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", use_highs)
    result = module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        backup_reserve=0.05, hardware_reserve=0.0,
        interval_minutes=60, horizon_hours=3, terminal_weight=0.3,
    ).optimize(
        import_prices=[0.51, 0.51, 0.0],
        export_prices=[0.10, 0.0, 0.0],
        solar_forecast=[0.0] * 3,
        load_forecast=[0.0, 3.5, 0.0],
        current_soc=0.40,
        acquisition_cost_kwh=0.107,
        allow_battery_export=[True, False, False],
        disable_idle=True,
    )

    assert result.solver_used == ("highs" if use_highs else "greedy")
    assert result.battery_to_grid_w[0] == pytest.approx(180.0, abs=1)
    assert result.schedule.actions[0].soc >= 0.05
    assert result.grid_import_w[1] == pytest.approx(0, abs=1)


def _planned_export_window_optimizer(module):
    """Optimizer for the #334 planned-evening-export-window regressions."""
    return module.BatteryOptimizer(
        capacity_wh=10000,
        max_charge_w=5000,
        max_discharge_w=5000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
    )


def _solve_planned_export_window(module, later_import, later_load=6.0):
    n = 36
    export_slots = 18
    return _planned_export_window_optimizer(module).optimize(
        import_prices=[0.10] * export_slots + [later_import] * (n - export_slots),
        export_prices=[0.40] * export_slots + [0.0] * (n - export_slots),
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * export_slots + [later_load] * 12 + [0.0] * 6,
        current_soc=0.80,
        acquisition_cost_kwh=0.0,
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )


def _planned_export_kwh(result):
    return sum(result.battery_to_grid_w) / 1000.0 / 12.0


def test_future_load_reservation_ignores_load_cheaper_than_the_feed_in(
    battery_optimizer_module,
):
    """Later load below the feed-in price must not reserve stored energy.

    Holding a kWh back from a 40 c/kWh export to serve 11 c/kWh household load
    is a loss.  The guard used to compare that later load against the export
    slot's own *import* price, which the battery is not paying while it
    discharges, so it reserved the whole evening window anyway.
    """
    result = _solve_planned_export_window(battery_optimizer_module, 0.11)

    guard = result.lp_stats["battery_export_constraints"]

    assert result.solver_used == "highs"
    assert guard["future_reserved_kwh"] == pytest.approx(0.0, abs=1e-6)
    assert guard["future_reservation_active"] is False
    assert "future_self_consumption_energy_reservation" not in guard[
        "active_reasons"
    ]
    assert _planned_export_kwh(result) == pytest.approx(6.0, abs=0.02)


def test_planned_export_window_survives_far_horizon_import_refresh(
    battery_optimizer_module,
):
    """An ordinary price refresh must not delete an already-planned window.

    A 0.06 c/kWh move on import prices hours after the export window used to
    take the reservation from 0 kWh to the full usable capacity in one step,
    zeroing the export budget and replacing every export slot with
    self_consumption.
    """
    before = _solve_planned_export_window(battery_optimizer_module, 0.1005)
    after = _solve_planned_export_window(battery_optimizer_module, 0.1011)

    def _export_actions(result):
        return sum(
            1
            for action in result.schedule.actions[:18]
            if action.action == "export"
        )

    assert _planned_export_kwh(before) == pytest.approx(6.0, abs=0.02)
    assert _planned_export_kwh(after) == pytest.approx(
        _planned_export_kwh(before), abs=0.02
    )
    assert _export_actions(after) == _export_actions(before)
    assert after.lp_stats["battery_export_constraints"][
        "future_export_budget_kwh"
    ] == pytest.approx(8.0, abs=1e-6)


def test_low_soc_is_not_held_for_a_window_its_slot_floor_forbids(
    battery_optimizer_module,
):
    """A lower solve reserve with per-slot floors must not buy a useless hold."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=54000, max_charge_w=10000, max_discharge_w=10000,
        backup_reserve=0.15, hardware_reserve=0.05,
        interval_minutes=5, horizon_hours=12,
    )
    n = 144
    window = [idx < 24 or 84 <= idx < 108 for idx in range(n)]
    result = optimizer.optimize(
        import_prices=[0.30] * n,
        export_prices=[0.50 if on else 0.0 for on in window],
        solar_forecast=[0.0] * n,
        load_forecast=[0.78] * n,
        current_soc=0.27,
        allow_battery_export=window,
        allow_grid_charge=False,
        export_reserve_floor=[0.30] * 120 + [0.15] * 24,
    )
    assert result.feasible
    assert not [a for a in result.schedule.actions if a.action == "idle"]


def test_future_load_reservation_still_holds_load_dearer_than_the_feed_in(
    battery_optimizer_module,
):
    """The guard's genuine anti-arbitrage case must keep firing."""
    result = _solve_planned_export_window(battery_optimizer_module, 0.41)

    guard = result.lp_stats["battery_export_constraints"]

    assert guard["future_reserved_kwh"] == pytest.approx(6.0, abs=1e-6)
    assert guard["future_protected_energy_kwh"] == pytest.approx(8.0, abs=1e-6)
    assert guard["future_export_budget_kwh"] == pytest.approx(0.0, abs=1e-6)
    assert guard["active_reasons"] == [
        "future_self_consumption_energy_reservation"
    ]
    assert _planned_export_kwh(result) == pytest.approx(0.0, abs=1e-6)


def test_greedy_future_load_reservation_uses_the_same_export_value_threshold(
    battery_optimizer_module,
):
    """The greedy fallback must apply the same export-value threshold."""
    n = 36
    export_slots = 18
    optimizer = _planned_export_window_optimizer(battery_optimizer_module)
    common = dict(
        allow_battery_export=[True] * export_slots + [False] * (n - export_slots),
    )
    cheap = optimizer._solve_greedy(
        n,
        [0.10] * export_slots + [0.11] * (n - export_slots),
        [0.40] * export_slots + [0.0] * (n - export_slots),
        [0.0] * n,
        [0.0] * export_slots + [1.0] * 12 + [0.0] * 6,
        0.80,
        "cost",
        **common,
    )
    dear = optimizer._solve_greedy(
        n,
        [0.10] * export_slots + [0.50] * (n - export_slots),
        [0.40] * export_slots + [0.0] * (n - export_slots),
        [0.0] * n,
        [0.0] * export_slots + [1.0] * 12 + [0.0] * 6,
        0.80,
        "cost",
        **common,
    )

    assert cheap.lp_stats["battery_export_constraints"][
        "future_reserved_kwh"
    ] == pytest.approx(0.0, abs=1e-6)
    assert dear.lp_stats["battery_export_constraints"][
        "future_reserved_kwh"
    ] == pytest.approx(1.0, abs=1e-6)


@pytest.mark.parametrize("terminal_weight", [0.0, 0.3])
def test_amber_confidence_lp_captures_current_spike_and_retains_larger_later_value(battery_optimizer_module, terminal_weight):
    import importlib.util
    path = COMPONENT_ROOT / "optimization/price_forecast_confidence.py"
    spec = importlib.util.spec_from_file_location("amber_lp_policy", path)
    policy = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = policy
    spec.loader.exec_module(policy)
    now = datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
    intervals = [policy.AmberPriceInterval(t, t + 1, now + timedelta(hours=t), "CurrentInterval" if t == 0 else "ForecastInterval") for t in range(5)]
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        max_grid_export_w=5000, efficiency=1.0, backup_reserve=0.2,
        hardware_reserve=0.2, interval_minutes=60, horizon_hours=5,
        terminal_weight=terminal_weight,
    )
    def solve(exports):
        return optimizer.optimize(import_prices=[0.3] * 5, export_prices=exports,
            solar_forecast=[0.0] * 5, load_forecast=[0.0] * 5,
            current_soc=0.7, allow_grid_charge=False, allow_battery_export=True)
    raw = [10.0, 0.05, 24.0, 0.05, 0.05]
    old = solve(raw)
    weighted, _ = policy.weight_amber_export_forecast(raw, intervals, now)
    new = solve(weighted)
    assert old.feasible and new.feasible
    assert old.solver_used == new.solver_used == "highs"
    assert old.grid_export_w[0] == pytest.approx(0.0, abs=1)
    assert old.grid_export_w[2] > 4900
    assert new.grid_export_w[0] > 4900
    assert min(new.schedule.soc) >= 0.2 - 1e-5
    assert max(new.grid_export_w) <= 5000 + 1e-5
    assert max(new.grid_import_w) == pytest.approx(0.0, abs=1)
    # At the original decision time, a genuinely larger later forecast is
    # still valuable. When that interval becomes current it is undamped.
    strong = [10.0, 0.05, 40.0, 0.05, 0.05]
    strong_weighted, _ = policy.weight_amber_export_forecast(strong, intervals, now)
    future = solve(strong_weighted)
    assert future.grid_export_w[0] == pytest.approx(0, abs=1)
    assert future.grid_export_w[2] > 4900
    actual, _ = policy.weight_amber_export_forecast(strong, intervals, now + timedelta(hours=2))
    assert actual[2] == 40.0
    faded, _ = policy.weight_amber_export_forecast([10.0, 0.05, 0.05, 0.05, 0.05], intervals, now + timedelta(hours=1))
    assert faded[2] == 0.05

@pytest.mark.parametrize(
    ("status", "message", "failure"),
    [
        (13, "Time limit reached", "timeout"),
        (14, "Iteration limit reached", "iteration_limit"),
        (8, "Infeasible", "infeasible"),
        (10, "Unbounded", "failed"),
    ],
)
def test_projection_failure_retains_plan_and_accurate_provenance(
    battery_optimizer_module, monkeypatch, status, message, failure,
):
    """Ticket 410: a later limited solve must not invalidate or mislabel a plan."""
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=7_000, max_discharge_w=5_000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=2, efficiency=1.0, terminal_weight=0.0,
    )
    real_solve = module._solve_lp_highs
    calls = []

    def fail_later(*args, **kwargs):
        if calls:
            calls.append(None)
            return module._HighsResult(None, False, message, status, None)
        solved = real_solve(*args, **kwargs)
        calls.append(solved)
        return solved

    monkeypatch.setattr(module, "_solve_lp_highs", fail_later)
    result = optimizer._solve_lp(
        2, [0.4, 0.1], [0.15, 0.05], [0, 7], [1, 0], 0.4,
        "cost", 0.0, allow_battery_export=[False, False],
        allow_grid_charge=False,
    )
    assert len(calls) == 2
    assert result.feasible and result.solver_used == "highs"
    assert result.lp_stats["status"] == calls[0].status
    assert result.lp_stats["message"] == calls[0].message
    assert result.lp_stats["fallback_reason"] == (
        f"mode_projection_{failure}_projected_highs"
    )
    assert result.lp_stats["mode_projection_failure_status"] == status
    assert result.lp_stats["mode_projection_failure_message"] == message
    assert result.lp_stats["mode_converged"] is False
    # Retained actions and reserve limits still describe a usable trajectory.
    assert result.schedule.actions
    assert all(action.soc >= 0.05 for action in result.schedule.actions)

    # Exercise the actual get_api_data stats block with this retained result;
    # no HA or hardware is required for diagnostic serialization.
    source = (COMPONENT_ROOT / "optimization/coordinator.py").read_text()
    method_source = source[source.index("    def get_api_data("):]
    method_source = method_source.split("\n    def ", 1)[0].split("\n    async def ", 1)[0]
    method = ast.parse(textwrap.dedent(method_source)).body[0]
    stats_nodes = []
    for index, node in enumerate(method.body):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "lp_stats"
            for target in node.targets
        ):
            stats_nodes = method.body[index:index + 2]
            break
    assert stats_nodes
    scope = {"self": types.SimpleNamespace(_last_optimizer_result=result)}
    exec(compile(ast.Module(body=stats_nodes, type_ignores=[]), "get_api_data_stats", "exec"), scope)
    data = json.loads(json.dumps(scope["lp_stats"]))
    assert data["status"] == calls[0].status
    assert data["mode_projection_failure_status"] == status
    assert data["mode_projection_failure_message"] == message


def test_projection_failure_logs_replayable_failed_pass_inputs(
    battery_optimizer_module, monkeypatch, caplog,
):
    """Ticket 410: a failed pass logs the inputs HiGHS rejected, once, at DEBUG."""
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=7_000, max_discharge_w=5_000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=2, efficiency=1.0, terminal_weight=0.0,
    )
    real_solve = module._solve_lp_highs
    calls = []

    def fail_later(*args, **kwargs):
        if calls:
            calls.append(None)
            return module._HighsResult(None, False, "Infeasible", 8, None)
        solved = real_solve(*args, **kwargs)
        calls.append(solved)
        return solved

    monkeypatch.setattr(module, "_solve_lp_highs", fail_later)

    def solve():
        return optimizer._solve_lp(
            2, [0.4, 0.1], [0.15, 0.05], [0, 7], [1, 0], 0.4,
            "cost", 0.0, allow_battery_export=[False, False],
            allow_grid_charge=False,
            cost_neutral_earnings_cap=1.25,
            cost_neutral_slots=[True, False],
        )

    prefix = "Optimizer command-mode projection failure inputs: "
    caplog.set_level(logging.INFO, logger=module._LOGGER.name)
    solve()
    assert not [r for r in caplog.records if r.getMessage().startswith(prefix)]

    calls.clear()
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=module._LOGGER.name)
    result = solve()
    assert result.lp_stats["fallback_reason"] == (
        "mode_projection_infeasible_projected_highs"
    )
    messages = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)
    ]
    assert len(messages) == 1 and "\n" not in messages[0]
    record = json.loads(messages[0][len(prefix):])
    assert record["schema"] == "powersync_mode_projection_failure_v2"
    assert record["pass"] == 2 and record["status"] == 8
    assert record["soc_0"] == pytest.approx(0.4)
    assert record["solar_kw"] == [0.0, 7.0] and record["load_kw"] == [1.0, 0.0]
    assert record["battery"]["capacity_kwh"] == pytest.approx(10.0)
    assert record["cost_neutral"]["earnings_cap"] == pytest.approx(1.25)
    assert record["cost_neutral"]["slots"] == [[0, 1, True], [1, 2, False]]
    # The rejected command modes cover every slot, and the previous pass that
    # produced them is included so the failed pass can be rebuilt offline.
    assert record["mode_runs"][0][0] == 0 and record["mode_runs"][-1][1] == 2
    assert len(record["previous_pass"]["soc"]) == 2
    assert record["previous_pass"]["soc"] == pytest.approx(
        [action.soc for action in result.schedule.actions], abs=1e-4
    )
    # v2: prices and the remaining policy inputs ride along, so the pass
    # can be rebuilt without the matching solve diagnostic.
    inputs = record["solve_inputs"]
    assert inputs["import_prices"] == pytest.approx([0.4, 0.1])
    assert inputs["export_prices"] == pytest.approx([0.15, 0.05])
    assert inputs["allow_battery_export"] == [[0, 2, False]]
    assert inputs["ev_plan"] is None


def test_projection_failure_record_includes_ev_plan_for_replay(
    battery_optimizer_module, monkeypatch, caplog,
):
    """Ticket 410: a plugged-in car's plan was missing, so the pass could not be rebuilt."""
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    ev_module = sys.modules["power_sync.optimization.ev_load_plan"]
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=7_000, max_discharge_w=5_000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=3, efficiency=1.0, terminal_weight=0.0,
    )
    real_solve = module._solve_lp_highs
    calls = []

    def fail_later(*args, **kwargs):
        if calls:
            return module._HighsResult(None, False, "Infeasible", 8, None)
        solved = real_solve(*args, **kwargs)
        calls.append(solved)
        return solved

    monkeypatch.setattr(module, "_solve_lp_highs", fail_later)
    plan = ev_module.normalize_ev_charge_plan(
        ev_module.EVChargePlan(
            vehicle_id="car", max_power_kw=(0.0, 7.0, 7.0),
            energy_needed_kwh=4.0,
        ),
        3,
    )
    caplog.set_level(logging.DEBUG, logger=module._LOGGER.name)
    result = optimizer._solve_lp(
        3, [0.4, 0.1, 0.3], [0.15, 0.05, 0.1], [0, 7, 0], [1, 0, 1], 0.6,
        "cost", 0.0, allow_battery_export=[False, False, False],
        cost_neutral_earnings_cap=1.25,
        cost_neutral_slots=[True, True, True],
        ev_plan=plan,
    )
    assert result.lp_stats["fallback_reason"] == (
        "mode_projection_infeasible_projected_highs"
    )
    prefix = "Optimizer command-mode projection failure inputs: "
    messages = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)
    ]
    assert len(messages) == 1 and "\n" not in messages[0]
    record = json.loads(messages[0][len(prefix):])
    ev = record["solve_inputs"]["ev_plan"]
    assert ev["vehicle_id"] == "car"
    assert ev["energy_needed_kwh"] == pytest.approx(4.0)
    assert ev["max_power_kw"] == [[0, 1, 0.0], [1, 3, 7.0]]
    # The previous pass's car draw is needed to rebuild required self-use.
    previous_ev = record["previous_pass"]["ev_charge_w"]
    assert set(previous_ev) == set(result.ev_charge_by_vehicle_w)
    for vehicle, series in result.ev_charge_by_vehicle_w.items():
        assert previous_ev[vehicle] == pytest.approx(series, abs=0.1)
    assert record["solve_inputs"]["import_prices"] == pytest.approx([0.4, 0.1, 0.3])


@pytest.mark.parametrize("above_floor_kwh", [0.0, 0.005, 0.02])
def test_battery_may_rest_just_above_a_car_battery_floor(
    battery_optimizer_module, above_floor_kwh,
):
    """Ticket 480: levels within 10 Wh above the car's floor were infeasible."""
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    ev_module = sys.modules["power_sync.optimization.ev_load_plan"]
    optimizer = module.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=3, efficiency=1.0, terminal_weight=0.0,
    )
    plan = ev_module.normalize_ev_charge_plan(
        ev_module.EVChargePlan(
            vehicle_id="car", max_power_kw=(0.0, 0.0, 5.0), energy_needed_kwh=4.0,
            allow_grid=(False,) * 3, allow_battery=(False,) * 3,
            battery_floor_soc=(0.8,) * 3, stop_at_battery_floor=(True,) * 3,
        ),
        3,
    )
    result = optimizer._solve_lp(
        3, [0.3] * 3, [0.02] * 3, [0.0] * 3, [0.0] * 3,
        0.8 + above_floor_kwh / 40, "cost", 0.0,
        allow_battery_export=[False] * 3, block_battery_charge=[True] * 3,
        ev_plan=[plan],
    )
    assert result.solver_used == "highs"
    assert "mode_projection_failure_status" not in result.lp_stats
    assert sum(result.ev_charge_by_vehicle_w.get("car", [0.0])) == 0


def test_projection_failure_record_accepts_per_vehicle_ev_plan_list(
    battery_optimizer_module, monkeypatch, caplog,
):
    """Ticket 410: the coordinator hands the LP a list of per-vehicle plans.

    Building the DEBUG failure record from that list raised
    "'list' object has no attribute 'vehicle_id'", which aborted the whole
    Cost Neutral solve to a self-consumption hold instead of keeping the
    previous projected HiGHS plan.
    """
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    ev_module = sys.modules["power_sync.optimization.ev_load_plan"]
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=7_000, max_discharge_w=5_000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=3, efficiency=1.0, terminal_weight=0.0,
    )
    real_solve = module._solve_lp_highs
    calls = []

    def fail_later(*args, **kwargs):
        if calls:
            return module._HighsResult(None, False, "Infeasible", 8, None)
        solved = real_solve(*args, **kwargs)
        calls.append(solved)
        return solved

    monkeypatch.setattr(module, "_solve_lp_highs", fail_later)
    plans = [
        ev_module.normalize_ev_charge_plan(
            ev_module.EVChargePlan(
                vehicle_id="car", max_power_kw=(0.0, 7.0, 7.0),
                energy_needed_kwh=4.0,
            ),
            3,
        )
    ]
    caplog.set_level(logging.DEBUG, logger=module._LOGGER.name)
    result = optimizer._solve_lp(
        3, [0.4, 0.1, 0.3], [0.15, 0.05, 0.1], [0, 7, 0], [1, 0, 1], 0.6,
        "cost", 0.0, allow_battery_export=[False, False, False],
        cost_neutral_earnings_cap=1.25,
        cost_neutral_slots=[True, True, True],
        ev_plan=plans,
    )
    assert result.lp_stats["fallback_reason"] == (
        "mode_projection_infeasible_projected_highs"
    )
    prefix = "Optimizer command-mode projection failure inputs: "
    messages = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)
    ]
    assert len(messages) == 1
    record = json.loads(messages[0][len(prefix):])
    ev = record["solve_inputs"]["ev_plan"]
    assert isinstance(ev, list) and len(ev) == 1
    assert ev[0]["vehicle_id"] == "car"
    assert ev[0]["max_power_kw"] == [[0, 1, 0.0], [1, 3, 7.0]]


def test_projection_failure_record_error_keeps_previous_plan(
    battery_optimizer_module, monkeypatch, caplog,
):
    """A DEBUG record that cannot be built must not abort the solve."""
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=7_000, max_discharge_w=5_000,
        backup_reserve=0.20, hardware_reserve=0.05,
        interval_minutes=60, horizon_hours=2, efficiency=1.0, terminal_weight=0.0,
    )
    real_solve = module._solve_lp_highs
    calls = []

    def fail_later(*args, **kwargs):
        if calls:
            return module._HighsResult(None, False, "Infeasible", 8, None)
        solved = real_solve(*args, **kwargs)
        calls.append(solved)
        return solved

    def broken(*_args, **_kwargs):
        raise AttributeError("boom")

    monkeypatch.setattr(module, "_solve_lp_highs", fail_later)
    monkeypatch.setattr(optimizer, "_mode_projection_solve_inputs", broken)
    caplog.set_level(logging.DEBUG, logger=module._LOGGER.name)
    result = optimizer._solve_lp(
        2, [0.4, 0.1], [0.15, 0.05], [0, 7], [1, 0], 0.4,
        "cost", 0.0, allow_battery_export=[False, False],
        cost_neutral_earnings_cap=1.25,
        cost_neutral_slots=[True, True],
    )
    assert result.lp_stats["fallback_reason"] == (
        "mode_projection_infeasible_projected_highs"
    )


@pytest.mark.parametrize("status", [13, 14])
def test_primary_limit_without_incumbent_returns_labeled_greedy_plan(
    battery_optimizer_module, monkeypatch, status,
):
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("highspy unavailable")
    message = "Time limit reached" if status == 13 else "Iteration limit reached"
    monkeypatch.setattr(
        module, "_solve_lp_highs",
        lambda *args, **kwargs: module._HighsResult(None, False, message, status, None),
    )
    optimizer = _optimizer(module)
    result = optimizer._solve_lp(
        2, [0.4, 0.1], [0.15, 0.05], [0, 7], [1, 0], 0.4, "cost",
        allow_battery_export=[False, False], allow_grid_charge=False,
    )
    assert result.solver_used == "greedy"
    assert result.lp_stats["fallback_reason"] == "solver_failed"
    assert result.lp_stats["status"] == status
    assert result.lp_stats["message"] == message


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        ("timeout", "solver_failed"),
        ("infeasible", "infeasible_self_consumption_hold"),
        ("exception", "lp_exception"),
        ("unavailable", "highs_unavailable"),
    ],
)
def test_live_policy_returns_native_schedule_on_solver_failure(
    battery_optimizer_module, monkeypatch, failure, expected_reason,
):
    module = battery_optimizer_module
    optimizer = module.BatteryOptimizer(
        capacity_wh=24180, max_charge_w=12600, backup_reserve=0.30,
        hardware_reserve=0.05, allow_greedy_fallback=False,
    )
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 1.0
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", failure != "unavailable")

    def fail_solve(*args, **kwargs):
        if failure == "exception":
            raise RuntimeError("Native solver raised")
        if failure == "infeasible":
            return module._HighsResult(None, False, "Infeasible", 8, None)
        return module._HighsResult(None, False, "Time limit reached", 13, None)

    def reject_greedy(*args, **kwargs):
        pytest.fail("Live optimizer must not run the greedy planner")

    monkeypatch.setattr(module, "_solve_lp_highs", fail_solve)
    monkeypatch.setattr(optimizer, "_solve_greedy", reject_greedy)
    at = datetime(2026, 11, 22, 6, 30, tzinfo=timezone(timedelta(hours=10)))
    timestamps = [at + timedelta(minutes=5 * idx) for idx in range(4)]
    result = optimizer.optimize(
        import_prices=[0.096, 0.25, 0.0, 0.25],
        export_prices=[0.001, 0.01, 0.0, 0.40],
        solar_forecast=[1.9, 0.0, 4.0, 0.0],
        load_forecast=[0.7, 3.0, 0.7, 3.0],
        current_soc=0.064,
        allow_battery_export=True,
        allow_grid_charge=True,
        priority_export_slots=[False, False, False, True],
        schedule_timestamps=timestamps,
    )

    assert result.degraded
    assert not result.feasible
    assert result.solver_used == "self_consumption_hold"
    assert result.lp_stats["fallback_reason"] == expected_reason
    assert not result.free_import_command_slots
    assert not result.reserve_recommendation
    actions = result.schedule.actions
    assert [action.timestamp for action in actions] == timestamps
    assert {action.action for action in actions} == {"self_consumption"}
    assert actions[0].battery_charge_w == pytest.approx(1200.0)
    assert actions[2].battery_charge_w == pytest.approx(3300.0)
    assert actions[3].soc >= optimizer.hardware_reserve
    assert result.grid_export_w == pytest.approx([0.0] * 4)


def test_live_policy_keeps_valid_projected_highs_plan_on_later_timeout(
    battery_optimizer_module, monkeypatch,
):
    module = battery_optimizer_module
    optimizer = module.BatteryOptimizer(allow_greedy_fallback=False)
    solve = module._solve_lp_highs
    calls = 0

    def time_out_after_first_pass(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return solve(*args, **kwargs)
        return module._HighsResult(None, False, "Time limit reached", 13, None)

    monkeypatch.setattr(module, "_solve_lp_highs", time_out_after_first_pass)
    result = optimizer.optimize(
        import_prices=[0.25, 0.25], export_prices=[0.08, 0.08],
        solar_forecast=[0.0, 0.0], load_forecast=[0.7, 0.7],
        current_soc=0.50,
    )

    assert calls == 2
    assert result.feasible
    assert not result.degraded
    assert result.solver_used == "highs"
    assert result.lp_stats["fallback_reason"] == "mode_projection_timeout_projected_highs"


@pytest.mark.parametrize("starting_soc", [0.24, 0.37])
@pytest.mark.parametrize("disable_idle", [False, True])
def test_hold_cheap_charge_for_later_home_import_peak(
    battery_optimizer_module, starting_soc, disable_idle,
):
    """An LP hold must preserve energy for home use even without export value."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=27000, max_charge_w=10000, max_discharge_w=10000,
        backup_reserve=0.2, hardware_reserve=0.2, interval_minutes=60,
        horizon_hours=13, efficiency=0.92,
    )
    n = 13
    schedule = optimizer._build_schedule(
        n, grid_import=[1.0] * 12 + [0.0], grid_export=[0.0] * n,
        battery_charge=[0.0] * n, battery_discharge=[0.0] * 12 + [1.0],
        solar=[0.0] * n, load=[1.0] * n, soc_0=starting_soc,
        import_prices=[0.114] + [0.1285] * 11 + [0.1776],
        export_prices=[0.096] * n, disable_idle=disable_idle,
    )
    if disable_idle:
        assert schedule.actions[0].action == "self_consumption"
        assert schedule.actions[0].reason is None
    else:
        assert all(a.action == "idle" for a in schedule.actions[:12])
        assert all(a.reason == "future_home_use_hold" for a in schedule.actions[:12])
        assert schedule.actions[11].soc == pytest.approx(starting_soc, abs=1e-4)
        assert schedule.actions[12].battery_discharge_w > 900


@pytest.mark.parametrize("later_discharge", [0.0, 1.0])
@pytest.mark.parametrize("later_price", [0.1, 0.1776])
def test_home_import_hold_requires_planned_higher_value_discharge(
    battery_optimizer_module, later_discharge, later_price,
):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=27000, backup_reserve=0.2, hardware_reserve=0.2,
        interval_minutes=60, horizon_hours=2,
    )
    schedule = optimizer._build_schedule(
        2, grid_import=[1.0, 1.0 - later_discharge], grid_export=[0.0, 0.0],
        battery_charge=[0.0, 0.0], battery_discharge=[0.0, later_discharge],
        solar=[0.0, 0.0], load=[1.0, 1.0], soc_0=0.5,
        import_prices=[0.1285, later_price], export_prices=[0.096, 0.096],
    )
    expected = "idle" if later_discharge and later_price > 0.1285 else "self_consumption"
    assert schedule.actions[0].action == expected


@pytest.mark.parametrize(
    ("acquisition_cost_kwh", "known_zero"),
    [(0.0, False), (0.0, True)],
)
def test_below_reserve_free_import_window_recovers_later_super_export(
    battery_optimizer_module,
    acquisition_cost_kwh,
    known_zero,
):
    """Ticket #469: a morning SOC below the reserve must not cancel the
    evening ZeroHero Super Export when the free midday window refills it."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Reserve recovery export gating is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=18000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.53,
        interval_minutes=5,
        horizon_hours=24,
    )
    n = 24 * 12
    free_window = range(12, 48)
    super_export = range(84, 120)
    import_prices = [0.385] * n
    for idx in range(60, 120):
        import_prices[idx] = 0.463
    for idx in range(144, n):
        import_prices[idx] = 0.165
    import_bonus_prices = [0.0] * n
    for idx in free_window:
        import_bonus_prices[idx] = import_prices[idx]
    export_bonus_prices = [0.0] * n
    export_slots = [False] * n
    for idx in super_export:
        export_bonus_prices[idx] = 0.10
        export_slots[idx] = True

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=[0.05] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.3] * n,
        current_soc=0.35,
        acquisition_cost_kwh=acquisition_cost_kwh,
        acquisition_cost_known_zero=known_zero,
        allow_battery_export=export_slots,
        block_battery_charge=export_slots,
        export_bonus_prices=export_bonus_prices,
        export_bonus_cap_kwh=10.0,
        import_bonus_prices=import_bonus_prices,
        import_bonus_cap_kwh=100.0,
    )

    window = list(super_export)
    exported_kwh = sum(result.grid_export_w[idx] / 1000 * optimizer.dt_hours for idx in window)
    assert result.feasible is True
    assert any(result.schedule.actions[idx].action == "export" for idx in window)
    assert exported_kwh > 1.0
    # Forced export still stops at the optimiser reserve.
    assert min(result.schedule.actions[idx].soc for idx in window) >= 0.53 - 0.01
    # Exporting energy refilled by the free window never needs paid grid
    # import afterwards (pre-window load is held at the observed SOC).
    paid_import_kwh = sum(
        result.grid_import_w[idx] / 1000 * optimizer.dt_hours
        for idx in range(free_window.stop, n)
    )
    assert paid_import_kwh <= 1e-3


@pytest.mark.parametrize(
    ("current_soc", "acquisition_cost_kwh", "known_zero"),
    [
        (0.35, 0.0, False),
        (0.35, 0.0, True),
        (0.35, 0.385, False),
    ],
)
def test_free_import_window_with_all_slot_export_permission_keeps_premium_export(
    battery_optimizer_module,
    current_soc,
    acquisition_cost_kwh,
    known_zero,
):
    """Ticket #469 follow-up: CovaU-style providers allow base-FiT export in
    every positive-price slot. The free midday window must still count as
    recovery headroom, and the free refill must not be priced at retail when
    deciding whether the evening premium export is profitable."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Reserve recovery export gating is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=18000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.53,
        interval_minutes=5,
        horizon_hours=24,
    )
    n = 24 * 12
    free_window = range(12, 48)
    premium_export = range(84, 120)
    import_prices = [0.385] * n
    for idx in range(60, 120):
        import_prices[idx] = 0.463
    for idx in range(144, n):
        import_prices[idx] = 0.165
    import_bonus_prices = [0.0] * n
    for idx in free_window:
        import_bonus_prices[idx] = import_prices[idx]
    export_bonus_prices = [0.0] * n
    priority_slots = [False] * n
    for idx in premium_export:
        export_bonus_prices[idx] = 0.10
        priority_slots[idx] = True
    export_prices = [0.05] * n

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.3] * n,
        current_soc=current_soc,
        acquisition_cost_kwh=acquisition_cost_kwh,
        acquisition_cost_known_zero=known_zero,
        # Coordinator mask: every positive-FiT slot may export.
        allow_battery_export=[price > 0 for price in export_prices],
        priority_export_slots=priority_slots,
        export_bonus_prices=export_bonus_prices,
        export_bonus_cap_kwh=30.0,
        import_bonus_prices=import_bonus_prices,
        import_bonus_cap_kwh=50.0,
    )

    window = list(premium_export)
    exported_kwh = sum(
        result.grid_export_w[idx] / 1000 * optimizer.dt_hours for idx in window
    )
    assert result.feasible is True
    assert exported_kwh > 1.0
    export_socs = [
        action.soc for action in result.schedule.actions if action.action == "export"
    ]
    assert export_socs
    assert min(export_socs) >= 0.53 - 0.01


def test_free_import_credit_does_not_create_grid_passthrough_on_flat_tariff(
    battery_optimizer_module,
):
    """Ticket #469 follow-up: netting the free-import credit into acquisition
    cost must not let the plan import and export in the same slot, and must
    still refill the battery in the free window on a flat retail tariff."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("Export acquisition guard is enforced by the LP optimizer")

    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=18000,
        max_charge_w=5000,
        max_discharge_w=5000,
        backup_reserve=0.53,
        interval_minutes=5,
        horizon_hours=24,
    )
    n = 24 * 12
    free_window = range(12, 48)
    import_prices = [0.385] * n
    import_bonus_prices = [0.0] * n
    for idx in free_window:
        import_bonus_prices[idx] = import_prices[idx]
    export_bonus_prices = [0.0] * n
    priority_slots = [False] * n
    for idx in range(84, 120):
        export_bonus_prices[idx] = 0.10
        priority_slots[idx] = True
    export_prices = [0.05] * n

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=[0.0] * n,
        load_forecast=[0.3] * n,
        current_soc=0.35,
        acquisition_cost_kwh=0.385,
        allow_battery_export=[True] * n,
        priority_export_slots=priority_slots,
        export_bonus_prices=export_bonus_prices,
        export_bonus_cap_kwh=30.0,
        import_bonus_prices=import_bonus_prices,
        import_bonus_cap_kwh=50.0,
    )

    assert result.feasible is True
    assert max(result.schedule.actions[idx].soc for idx in free_window) >= 0.95
    for idx in range(n):
        assert not (
            result.grid_import_w[idx] > 1.0 and result.grid_export_w[idx] > 1.0
        ), idx


def _free_window_day(module, tiebreak=None, monkeypatch=None):
    """Owner report 2026-11-30 (GloBird FOUR4FREE): 0c import and 0c export
    from 10:00 to 14:00, 31c/0c around it. Battery fills early, then ~8 kW of
    spare solar has nowhere to go but the grid."""
    if tiebreak is not None:
        monkeypatch.setattr(module, "SOLAR_DISPOSAL_TIEBREAK_PER_KWH", tiebreak)
    optimizer = module.BatteryOptimizer(
        capacity_wh=54_000, max_charge_w=15_700, max_discharge_w=12_000,
        backup_reserve=0.05, hardware_reserve=0.0,
        interval_minutes=5, horizon_hours=6,
    )
    n = 72  # 09:00-15:00 in 5-minute slots
    hours = [9 + i / 12 for i in range(n)]
    free = [10 <= h < 14 for h in hours]
    return optimizer.optimize(
        import_prices=[0.0 if f else 0.31 for f in free],
        export_prices=[0.0] * n,
        solar_forecast=[12.0] * n,
        load_forecast=[4.0] * n,
        current_soc=0.9,
        allow_grid_charge=True,
    )


def test_zero_value_export_is_not_reported_as_curtailment(battery_optimizer_module):
    result = _free_window_day(battery_optimizer_module)

    assert result.solver_used == "highs"
    # Exporting at 0c and curtailing cost the same; automatic curtailment only
    # acts on negative export, so the plan must export rather than report
    # arbitrary curtailed slots.
    assert max(result.solar_curtailment_w) == pytest.approx(0.0, abs=1.0)


def test_disposal_tiebreak_leaves_battery_and_grid_decisions_unchanged(
    battery_optimizer_module, monkeypatch,
):
    module = battery_optimizer_module
    with_tiebreak = _free_window_day(module)
    without = _free_window_day(module, tiebreak=0.0, monkeypatch=monkeypatch)

    kwh = lambda series: sum(series) * 5 / 60 / 1000
    # Without the tie-break this day reports tens of kWh of arbitrary
    # "curtailment"; with it, none.
    assert kwh(with_tiebreak.solar_curtailment_w) == pytest.approx(0.0, abs=0.01)
    # Reported grid flows are derived from the battery schedule, so equal
    # flows and battery energy mean no decision moved.
    for name in ("grid_import_w", "grid_export_w", "battery_to_grid_w"):
        assert kwh(getattr(with_tiebreak, name)) == pytest.approx(kwh(getattr(without, name)), abs=0.05), name
    charge = lambda r: kwh(a.battery_charge_w for a in r.schedule.actions)
    discharge = lambda r: kwh(a.battery_discharge_w for a in r.schedule.actions)
    assert charge(with_tiebreak) == pytest.approx(charge(without), abs=0.05)
    assert discharge(with_tiebreak) == pytest.approx(discharge(without), abs=0.05)
    # The objective moves only by the tie-break itself on exported surplus.
    surplus_kwh = (12.0 - 4.0) * 6
    assert abs(with_tiebreak.objective_value - without.objective_value) <= (
        module.SOLAR_DISPOSAL_TIEBREAK_PER_KWH * surplus_kwh + 1e-6
    )


def test_negative_export_still_prefers_curtailment(battery_optimizer_module):
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5_000, max_discharge_w=5_000,
        backup_reserve=0.0, hardware_reserve=0.0,
        interval_minutes=60, horizon_hours=2, terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.20, 0.20],
        export_prices=[-0.05, -0.05],
        solar_forecast=[5.0, 5.0],
        load_forecast=[1.0, 1.0],
        current_soc=1.0,
        allow_grid_charge=True,
    )

    assert result.solver_used == "highs"
    # Automatic curtailment acts on negative export, so the plan curtails the
    # whole surplus rather than exporting it.
    assert result.solar_curtailment_w == pytest.approx([4000.0, 4000.0], abs=1.0)


def test_simultaneous_solar_charge_and_battery_export_reports_net_flow(
    battery_optimizer_module,
):
    """Ticket 242: free (curtailed) solar lets the LP charge and discharge in
    one slot. The schedule must report the net flow, not battery export."""
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=48000,
        max_charge_w=25000,
        max_discharge_w=25000,
        max_grid_export_w=10000,
        backup_reserve=0.02,
        interval_minutes=60,
        horizon_hours=1,
    )

    schedule = optimizer._build_schedule(
        1,
        grid_import=[0.0],
        grid_export=[10.0],
        battery_charge=[15.0],
        battery_discharge=[10.0],
        solar=[20.0],
        load=[5.0],
        soc_0=0.9,
    )

    action = schedule.actions[0]
    assert action.action != "export"
    assert action.battery_discharge_w == 0
    assert action.battery_charge_w == pytest.approx(5000.0)
    assert action.soc > 0.9


def test_full_battery_with_curtailed_midday_solar_keeps_evening_export(
    battery_optimizer_module,
):
    """Ticket 242: a full battery at midday with solar above the export limit
    must still export through the whole evening priority window."""
    module = battery_optimizer_module
    tz = timezone(timedelta(hours=11))
    start = datetime(2026, 12, 13, 12, 0, tzinfo=tz)
    interval = 15
    n = 24 * 60 // interval
    timestamps = [start + timedelta(minutes=interval * i) for i in range(n)]

    def hour(ts):
        return ts.hour + ts.minute / 60

    def solar_kw(ts):
        x = hour(ts)
        if 6 <= x < 10:
            return 4.0 * (x - 6)
        if 10 <= x < 15:
            return 22.0
        if 15 <= x < 19:
            return 22.0 * (19 - x) / 4
        return 0.0

    priority = [17 <= ts.hour < 21 for ts in timestamps]
    optimizer = module.BatteryOptimizer(
        capacity_wh=48000,
        max_charge_w=25000,
        max_discharge_w=25000,
        max_grid_export_w=10000,
        backup_reserve=0.02,
        interval_minutes=interval,
        horizon_hours=24,
    )
    result = optimizer.optimize(
        import_prices=[
            0.11 if 10 <= ts.hour < 14 else 0.42 if 16 <= ts.hour < 21 else 0.32
            for ts in timestamps
        ],
        export_prices=[0.28 if p else 0.03 for p in priority],
        solar_forecast=[solar_kw(ts) for ts in timestamps],
        load_forecast=[5.0 if 7 <= hour(ts) < 22 else 0.7 for ts in timestamps],
        current_soc=1.0,
        allow_battery_export=True,
        priority_export_slots=priority,
        priority_export_enabled=True,
        disable_idle=True,
        export_reserve_floor=0.16,
        schedule_timestamps=timestamps,
    )

    assert result.solver_used == "highs"
    actions = result.schedule.actions
    before_window = [i for i, ts in enumerate(timestamps) if ts.hour < 17 and ts.day == 13]
    assert all(actions[i].action != "export" for i in before_window)
    assert min(actions[i].soc for i in before_window) > 0.95
    window = [i for i, p in enumerate(priority) if p and timestamps[i].day == 13]
    exported_kwh = sum(result.grid_export_w[i] for i in window) * interval / 60000
    # Old behaviour exported 12.5 kWh and held ~54% overnight.
    assert exported_kwh > 20.0
    assert actions[window[-1]].soc < 0.35


@pytest.mark.parametrize("command_w", [21_000, 10_000])
@pytest.mark.parametrize("with_command", [True, False])
def test_manual_discharge_above_site_export_limit_stays_feasible(
    battery_optimizer_module, command_w, with_command,
):
    """Ticket #244: a manual discharge above the export limit must still plan.

    Pinning the commanded 21 kW behind a 5 kW site export limit made the LP
    infeasible, so the plan fell back to the native self-consumption hold and
    showed the battery barely moving while the hardware exported 5 kW.
    """
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    from power_sync.optimization.manual_control import (
        build_manual_control_projection,
    )

    n = 96  # 8 h of 5-minute slots
    start = datetime(2026, 12, 16, 11, 10, tzinfo=timezone.utc)
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=67_500, max_charge_w=10_000, max_discharge_w=command_w,
        max_grid_export_w=5_000, backup_reserve=0.1, hardware_reserve=0.1,
        efficiency=0.92, interval_minutes=5, horizon_hours=8,
        terminal_weight=0.3, allow_greedy_fallback=False,
    )
    projection = build_manual_control_projection(
        {
            "active": True, "type": "discharge", "source": "user",
            "expires_at": start + timedelta(hours=6), "power_w": command_w,
        },
        timestamps, current_soc=0.685, capacity_wh=67_500,
        max_charge_w=10_000, max_discharge_w=command_w, hardware_reserve=0.1,
        efficiency=0.92, interval_minutes=5,
    )
    payload = projection.optimizer_payload()
    if not with_command:
        payload.pop("command_discharge_kw")
    result = optimizer.optimize(
        import_prices=[0.25] * n, export_prices=[0.16] * n,
        solar_forecast=[0.0] * n, load_forecast=[1.0] * n, current_soc=0.685,
        allow_battery_export=[True] * n, allow_grid_charge=True,
        grid_charge_allowed=[True] * n, schedule_timestamps=timestamps,
        manual_control=payload,
    )

    assert result.feasible
    assert (result.lp_stats or {}).get("fallback_reason") is None
    assert max(result.grid_export_w) <= 5_000 + 0.1
    socs = [action.soc for action in result.schedule.actions]
    # The executable 6 kW (5 kW export + 1 kW home) is planned in the first hour.
    assert socs[12] < 0.685 - 0.08
    if with_command:
        # Re-projected at the executable rate, the timer runs to the floor.
        assert socs[72] == pytest.approx(0.1, abs=0.005)


def _manual_discharge_with_solar(module, *, solar, soc, stores_solar, reserve=0.05,
                                 highs=True, monkeypatch=None,
                                 capacity_wh=13_500, publish=False):
    """Solve a manual discharge; ``publish`` adds the coordinator's final pass."""
    from power_sync.optimization.manual_control import (
        build_manual_control_projection,
    )

    if not highs:
        monkeypatch.setattr(module, "HIGHS_AVAILABLE", False)
    n = 96  # 8 h of 5-minute slots, the first 4 h under manual discharge
    start = datetime(2026, 12, 27, 23, 10, tzinfo=timezone.utc)
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    optimizer = module.BatteryOptimizer(
        capacity_wh=capacity_wh, max_charge_w=5_000, max_discharge_w=11_500,
        max_grid_export_w=5_000, backup_reserve=reserve,
        hardware_reserve=reserve, efficiency=0.89, interval_minutes=5,
        horizon_hours=8, terminal_weight=0.3, allow_greedy_fallback=not highs,
    )
    projection = build_manual_control_projection(
        {
            "active": True, "type": "discharge", "source": "user",
            "expires_at": start + timedelta(hours=4), "power_w": 11_500,
        },
        timestamps, current_soc=soc, capacity_wh=capacity_wh, max_charge_w=5_000,
        max_discharge_w=11_500, hardware_reserve=reserve, efficiency=0.89,
        interval_minutes=5, stores_solar_above_export_limit=stores_solar,
    )
    solar_kw = solar if isinstance(solar, list) else [solar] * n
    result = optimizer.optimize(
        import_prices=[0.17] * n, export_prices=[0.05] * n,
        solar_forecast=solar_kw, load_forecast=[1.4] * n, current_soc=soc,
        allow_battery_export=[True] * n, allow_grid_charge=True,
        grid_charge_allowed=[True] * n, schedule_timestamps=timestamps,
        manual_control=projection.optimizer_payload(),
    )
    if not publish:
        return result
    return optimizer.reconcile_result_with_schedule(
        result, result.schedule, import_prices=[0.17] * n,
        export_prices=[0.05] * n, solar=solar_kw, load=[1.4] * n,
        initial_soc=soc,
    )


@pytest.mark.parametrize("highs", [True, False])
def test_published_manual_discharge_keeps_solar_above_the_export_limit(
    battery_optimizer_module, monkeypatch, highs,
):
    """Ticket 271: the final schedule pass must not drop the stored solar."""
    if highs and not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    # 3 h with surplus above the 5 kW limit, then 1 h that leaves room under it.
    solar = [8.4] * 36 + [3.4] * 60
    kwargs = dict(
        solar=solar, soc=0.54, stores_solar=True, highs=highs,
        monkeypatch=monkeypatch, capacity_wh=14_100,
    )
    solved = _manual_discharge_with_solar(battery_optimizer_module, **kwargs)
    result = _manual_discharge_with_solar(
        battery_optimizer_module, publish=True, **kwargs,
    )

    actions = result.schedule.actions
    # 8.4 kW solar - 1.4 kW home - 5 kW export limit leaves 2 kW to store.
    assert actions[0].action == "export"
    assert actions[0].battery_charge_w == pytest.approx(2_000, abs=1)
    assert actions[35].soc == pytest.approx(0.54 + 6 * 0.89 / 14.1, abs=0.005)
    assert result.grid_export_w[:36] == pytest.approx([5_000] * 36, abs=1)
    assert actions[36].battery_charge_w == 0
    assert actions[36].battery_discharge_w == pytest.approx(3_000, abs=1)
    assert [a.soc for a in actions[:48]] == pytest.approx(
        [a.soc for a in solved.schedule.actions[:48]], abs=0.005
    )


def test_published_manual_discharge_never_charges_other_systems(
    battery_optimizer_module,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    result = _manual_discharge_with_solar(
        battery_optimizer_module, solar=8.4, soc=0.54, stores_solar=False,
        publish=True,
    )

    assert all(a.battery_charge_w == 0 for a in result.schedule.actions[:48])


@pytest.mark.parametrize("highs", [True, False])
def test_manual_discharge_stores_solar_above_the_export_limit(
    battery_optimizer_module, monkeypatch, highs,
):
    """Ticket 271: a Powerwall charges from solar a 5 kW limit keeps on site."""
    if highs and not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    result = _manual_discharge_with_solar(
        battery_optimizer_module, solar=7.4, soc=0.03, stores_solar=True,
        highs=highs, monkeypatch=monkeypatch,
    )

    assert result.feasible
    manual = result.schedule.actions[:48]
    assert {action.action for action in manual} == {"export"}
    assert all(action.battery_discharge_w == 0 for action in manual)
    # 7.4 kW solar - 1.4 kW home - 5 kW export limit leaves 1 kW to store.
    assert manual[0].battery_charge_w == pytest.approx(1_000, abs=1)
    assert result.grid_export_w[:48] == pytest.approx([5_000] * 48, abs=1)
    assert max(result.grid_import_w[:48]) <= 1
    assert manual[-1].soc == pytest.approx(0.03 + 4 * 0.89 / 13.5, abs=0.005)


def test_manual_discharge_only_adds_what_solar_leaves_under_the_limit(
    battery_optimizer_module,
):
    """Surplus solar fills the limit first; the battery only tops it up."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    solar = [4.4] * 12 + [11.4] * 12 + [4.4] * 72
    result = _manual_discharge_with_solar(
        battery_optimizer_module, solar=solar, soc=0.5, stores_solar=True,
    )

    assert result.feasible
    actions = result.schedule.actions
    # 3 kW of surplus solar leaves 2 kW of the 5 kW limit for the battery.
    assert actions[0].battery_discharge_w == pytest.approx(2_000, abs=1)
    assert actions[0].battery_charge_w == 0
    assert actions[15].battery_discharge_w == 0
    assert actions[15].battery_charge_w == pytest.approx(5_000, abs=1)
    assert actions[23].soc > actions[11].soc
    assert max(result.grid_export_w[:48]) <= 5_000 + 1


def test_manual_discharge_reuses_stored_solar_after_starting_below_reserve(
    battery_optimizer_module,
):
    """Below reserve, recovery gating must not make the manual slots infeasible."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    solar = [11.4] * 12 + [3.4] * 84
    result = _manual_discharge_with_solar(
        battery_optimizer_module, solar=solar, soc=0.03, stores_solar=True,
    )

    assert result.feasible
    assert (result.lp_stats or {}).get("fallback_reason") is None
    actions = result.schedule.actions
    assert actions[11].soc > 0.3
    # 2 kW of surplus solar leaves 3 kW of the limit for the battery.
    assert actions[12].battery_discharge_w == pytest.approx(3_000, abs=1)
    assert actions[47].soc == pytest.approx(0.05, abs=0.005)


def test_manual_discharge_stops_storing_solar_when_full(battery_optimizer_module):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    result = _manual_discharge_with_solar(
        battery_optimizer_module, solar=11.4, soc=0.95, stores_solar=True,
    )

    assert result.feasible
    assert (result.lp_stats or {}).get("fallback_reason") is None
    assert result.schedule.actions[47].soc == pytest.approx(1.0, abs=0.005)
    assert result.schedule.actions[47].battery_charge_w == pytest.approx(0, abs=1)


def test_manual_discharge_never_charges_other_systems(battery_optimizer_module):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    result = _manual_discharge_with_solar(
        battery_optimizer_module, solar=7.4, soc=0.03, stores_solar=False,
    )

    assert result.feasible
    assert all(a.battery_charge_w == 0 for a in result.schedule.actions[:48])


def _priority_window_with_solar(module, surplus_kw, *, enforced_kw=5.0, soc=0.5,
                                limit_w=5_000, priority=True, acquisition=0.0,
                                import_c=0.12, block_charge=False):
    """One hour of high-price export, solar surplus set for the middle slots."""
    n = 48
    optimizer = module.BatteryOptimizer(
        capacity_wh=54_000, max_charge_w=16_000, max_discharge_w=16_000,
        max_grid_export_w=limit_w, backup_reserve=0.15, hardware_reserve=0.0,
        interval_minutes=5, horizon_hours=4, terminal_weight=0.3,
    )
    optimizer.solar_fill_export_limit_kw = enforced_kw
    solar = [4.0] * 4 + [1.0 + surplus_kw] * 4 + [4.0] * 4 + [0.0] * 36
    load = [1.0] * n
    export_prices = [0.17] * 12 + [0.02] * 36
    import_prices = [max(0.45, import_c)] * 12 + [import_c] * 36
    slots = [priority] * 12 + [False] * 36
    result = optimizer.optimize(
        import_prices=import_prices, export_prices=export_prices,
        solar_forecast=solar, load_forecast=load, current_soc=soc,
        allow_battery_export=slots, priority_export_slots=slots,
        priority_export_enabled=True, acquisition_cost_kwh=acquisition,
        block_battery_charge=[block_charge and slot for slot in slots],
    )
    reconciled = optimizer.reconcile_result_with_schedule(
        result, result.schedule, import_prices=import_prices,
        export_prices=export_prices, solar=solar, load=load, initial_soc=soc,
    )
    return module, reconciled


@pytest.mark.parametrize(
    ("surplus_kw", "charge_w", "export_w"),
    [(4.95, 0, 4_950), (5.05, 50, 5_000), (8.0, 3_000, 5_000)],
)
def test_priority_export_continues_when_solar_fills_the_limit(
    battery_optimizer_module, surplus_kw, charge_w, export_w,
):
    """Ticket 244: self-consumption would store this solar instead of selling it."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    module, result = _priority_window_with_solar(battery_optimizer_module, surplus_kw)

    assert (result.lp_stats or {}).get("fallback_reason") is None
    actions = result.schedule.actions
    assert [action.action for action in actions[:12]] == ["export"] * 12
    for idx in range(4, 8):
        assert actions[idx].reason == module.SOLAR_FILLS_EXPORT_LIMIT_REASON
        assert actions[idx].battery_discharge_w == 0
        assert actions[idx].battery_charge_w == pytest.approx(charge_w, abs=1)
        assert result.grid_export_w[idx] == pytest.approx(export_w, abs=1)
    assert actions[0].reason is None
    assert actions[0].battery_discharge_w == pytest.approx(2_000, abs=1)


@pytest.mark.parametrize(
    "overrides",
    [
        {"enforced_kw": None},  # gateway limit unset or unknown
        {"enforced_kw": 10.0},  # software limit tighter than the gateway's
        {"soc": 0.10},  # below the optimizer reserve
        {"priority": False},  # outside a planned export window
        # selling stored energy here would lose money
        {"soc": 0.16, "acquisition": 0.60, "import_c": 0.60},
    ],
)
def test_solar_only_slots_are_not_commanded_without_every_safeguard(
    battery_optimizer_module, overrides,
):
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    module, result = _priority_window_with_solar(
        battery_optimizer_module, 8.0, **overrides
    )

    for action in result.schedule.actions[4:8]:
        assert action.action == "self_consumption"
        assert action.reason != module.SOLAR_FILLS_EXPORT_LIMIT_REASON


def test_solar_filled_export_stores_the_excess_when_charging_is_blocked(
    battery_optimizer_module,
):
    """Export windows block planned charging, but a Powerwall still stores it."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    _module, result = _priority_window_with_solar(
        battery_optimizer_module, 8.0, block_charge=True
    )

    actions = result.schedule.actions
    assert [action.action for action in actions[:12]] == ["export"] * 12
    assert actions[5].battery_charge_w == pytest.approx(3_000, abs=1)
    assert actions[7].soc > actions[3].soc


def test_solar_filled_export_reverts_when_solar_no_longer_fills_the_limit(
    battery_optimizer_module,
):
    """A stale marker must not keep a 0 W export alive after a new forecast."""
    if not battery_optimizer_module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS LP solver")
    module, result = _priority_window_with_solar(battery_optimizer_module, 8.0)
    optimizer = module.BatteryOptimizer(
        capacity_wh=54_000, max_grid_export_w=5_000, backup_reserve=0.15,
    )
    optimizer.solar_fill_export_limit_kw = 5.0
    n = len(result.schedule.actions)
    reconciled = optimizer.reconcile_result_with_schedule(
        result, result.schedule, import_prices=[0.45] * n,
        export_prices=[0.17] * n, solar=[3.0] * n, load=[1.0] * n,
        initial_soc=0.5,
    )

    assert reconciled.schedule.actions[5].action == "self_consumption"
    assert reconciled.schedule.actions[5].reason is None


@pytest.mark.parametrize("terminal_weight", [1.0, 0.3])
def test_grid_charge_slot_does_not_hide_solar_refill_from_priority_export(
    battery_optimizer_module, terminal_weight,
):
    """A planned grid charge must not cancel solar-backed overnight export.

    Ticket 244: Export Boost makes the night a priority window. The first pass
    backed that export with the next day's solar. Later passes label solar
    charging ``self_use``; once the plan also held one grid-charge slot (here
    from a Controlled Calibration refill target), only that slot counted as
    refill and most of the night's export was dropped.
    """
    hours = 24
    night = range(0, 6)
    solar = [0.0] * 6 + [6.0] * 6 + [0.0] * 12
    refill_floor: list[float | None] = [None] * hours
    refill_floor[20] = 1.0

    def solve(soc_floor_slots):
        return battery_optimizer_module.BatteryOptimizer(
            capacity_wh=20000, max_charge_w=5000, max_discharge_w=5000,
            max_grid_import_w=10000, max_grid_export_w=3000,
            backup_reserve=0.10, hardware_reserve=0.0,
            interval_minutes=60, horizon_hours=hours,
            terminal_weight=terminal_weight,
        ).optimize(
            import_prices=[0.25] * 6 + [0.05] * 6 + [0.30] * 8 + [0.05] + [0.30] * 3,
            export_prices=[0.15] * 6 + [0.0] * 18,
            solar_forecast=solar,
            load_forecast=[0.5] * hours,
            current_soc=0.80,
            acquisition_cost_kwh=0.24,
            allow_battery_export=[slot in night for slot in range(hours)],
            allow_grid_charge=True,
            priority_export_slots=[slot in night for slot in range(hours)],
            priority_export_enabled=True,
            soc_floor_slots=soc_floor_slots,
        )

    without_charge = solve(None)
    with_charge = solve(refill_floor)

    assert with_charge.solver_used == "highs"
    assert any(a.action == "charge" for a in with_charge.schedule.actions)
    expected_kwh = sum(without_charge.battery_to_grid_w[slot] for slot in night) / 1000
    actual_kwh = sum(with_charge.battery_to_grid_w[slot] for slot in night) / 1000
    assert expected_kwh > 8.0
    assert actual_kwh == pytest.approx(expected_kwh, abs=0.2)
    assert with_charge.schedule.actions[5].soc == pytest.approx(
        without_charge.schedule.actions[5].soc, abs=0.01
    )


def test_planning_for_overnight_loss_keeps_the_battery_going_until_solar(
    battery_optimizer_module,
):
    """Ticket #271: the evening sale must leave energy for the battery's own loss."""
    efficiency_module = importlib.import_module(
        "power_sync.optimization.battery_efficiency"
    )
    slots, loss_kw, capacity = 14 * 12, 0.12, 14.5
    evening = 2 * 12
    solar_start = 12 * 12
    solar = [0.0] * solar_start + [4.0] * (slots - solar_start)
    load = [0.25] * slots
    export_prices = [0.35] * evening + [0.02] * (slots - evening)

    def plan(planned_loss_kw):
        optimizer = battery_optimizer_module.BatteryOptimizer(
            capacity_wh=capacity * 1000,
            max_charge_w=5000,
            max_discharge_w=5000,
            backup_reserve=0.0,
            hardware_reserve=0.0,
            interval_minutes=5,
            horizon_hours=14,
        )
        series = efficiency_module.idle_loss_series(load, solar, planned_loss_kw)
        result = optimizer.optimize(
            import_prices=[0.45] * slots,
            export_prices=export_prices,
            solar_forecast=solar,
            load_forecast=[a + b for a, b in zip(load, series, strict=True)],
            current_soc=0.9,
            allow_battery_export=True,
            allow_grid_charge=False,
        )
        assert result.feasible and result.solver_used == "highs"
        published = efficiency_module.remove_idle_loss_from_result(result, series)
        return optimizer, result, published

    def charge_left_at_sunrise(result, efficiency):
        """Drain the evening's remaining charge as the real battery does."""
        soc = result.schedule.actions[evening - 1].soc
        drain_kw = (load[0] + loss_kw) / efficiency
        return soc - drain_kw * (solar_start - evening) / 12 / capacity

    optimizer, without, untouched = plan(0.0)
    assert untouched is without
    assert charge_left_at_sunrise(without, optimizer.efficiency) < -0.05

    optimizer, solved, published = plan(loss_kw)
    assert charge_left_at_sunrise(solved, optimizer.efficiency) >= -0.005
    # Sales shrink; they do not stop.
    assert 0 < sum(solved.battery_to_grid_w) < sum(without.battery_to_grid_w)

    midnight = evening + 12
    action = published.schedule.actions[midnight]
    assert action.battery_discharge_w == pytest.approx(250.0, abs=1.0)
    assert action.power_w == pytest.approx(250.0, abs=1.0)
    assert action.soc == solved.schedule.actions[midnight].soc
    selling = max(range(evening), key=lambda i: published.battery_to_grid_w[i])
    before, after = (
        plan_.schedule.actions[selling] for plan_ in (solved, published)
    )
    assert after.power_w == before.power_w
    assert before.battery_discharge_w - after.battery_discharge_w == pytest.approx(
        loss_kw * 1000, abs=0.2
    )
    for index, action in enumerate(published.schedule.actions):
        balance_w = (
            published.grid_import_w[index]
            - published.grid_export_w[index]
            + solar[index] * 1000
            + action.battery_discharge_w
            - action.battery_charge_w
            - load[index] * 1000
        )
        assert balance_w == pytest.approx(0.0, abs=2.0)
