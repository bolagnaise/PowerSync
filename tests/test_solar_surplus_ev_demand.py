"""Plugged-in Solar Surplus cars appear in the optimiser's battery plan.

Synthetic scenario throughout: a 40 kWh home battery at 20 %, a midday solar
peak, and one car plugged in under standalone Solar Surplus (no Smart
Schedule, no ready-by time). Before this demand was modelled the optimiser
graph showed no EV charging and the battery plan assumed the solar would
charge the battery or be exported.
"""

from __future__ import annotations

import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
_SENTINEL = object()
_STUBS = (
    "homeassistant",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.optimization",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.ev_load_plan",
    "power_sync.optimization.schedule_reader",
    "power_sync.optimization.solar_surplus_demand",
    "power_sync.optimization.ev_mode_demand",
)


@pytest.fixture()
def modules():
    saved = {name: sys.modules.get(name, _SENTINEL) for name in _STUBS}
    for name in _STUBS:
        sys.modules.pop(name, None)
    ha = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.now = lambda: datetime(2026, 8, 19, tzinfo=timezone.utc)
    dt.utcnow = dt.now
    dt.UTC = timezone.utc
    util.dt = dt
    ha.util = util
    sys.modules.update(
        {"homeassistant": ha, "homeassistant.util": util, "homeassistant.util.dt": dt}
    )
    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync"] = package
    sys.modules["power_sync.optimization"] = optimization
    try:
        yield types.SimpleNamespace(
            optimizer=importlib.import_module("power_sync.optimization.battery_optimizer"),
            demand=importlib.import_module("power_sync.optimization.solar_surplus_demand"),
        )
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


N = 12
# 06:00 to 18:00 hourly. Solar peaks at 9 kW around midday.
SOLAR_KW = [0.0, 0.5, 2.0, 5.0, 8.0, 9.0, 9.0, 8.0, 5.0, 2.0, 0.5, 0.0]
LOAD_KW = [0.8] * N


def _vehicle(demand, **overrides):
    values = dict(
        vehicle_id="car-a",
        soc_pct=50.0,
        target_soc_pct=80.0,
        capacity_kwh=60.0,
        max_power_kw=7.2,
        min_power_kw=1.44,
    )
    values.update(overrides)
    return demand.SolarSurplusVehicle(**values)


def _policy(demand, **overrides):
    values = dict(min_battery_soc_pct=80.0, household_buffer_kw=0.0)
    values.update(overrides)
    return demand.SolarSurplusPolicy(**values)


def test_plan_follows_forecast_surplus_and_solar_only_rules(modules):
    demand = modules.demand
    [plan] = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand), solar_kw=SOLAR_KW, load_kw=LOAD_KW,
    )

    # 30 % of 60 kWh, measured at the pack.
    assert plan.energy_needed_kwh == pytest.approx(18.0)
    assert plan.charge_efficiency == pytest.approx(0.9)
    # No surplus at dawn/dusk, below the charger minimum early, capped at
    # the charger's 7.2 kW at midday.
    assert plan.max_power_kw[0] == 0.0
    assert plan.max_power_kw[1] == 0.0
    assert plan.max_power_kw[2] == 0.0  # 1.2 kW is below the 1.44 kW minimum
    assert plan.max_power_kw[3] == pytest.approx(4.2)
    assert plan.max_power_kw[5] == pytest.approx(7.2)
    assert plan.max_power_kw[-1] == 0.0
    assert not any(plan.allow_grid)
    assert not any(plan.allow_battery)
    assert all(plan.allow_solar)
    assert set(plan.min_start_soc) == {0.8}
    assert not any(plan.allow_min_start_solar_exception)
    # A running session stops below the controller's pause level (80 - 10).
    assert all(value == pytest.approx(0.7) for value in plan.battery_floor_soc)
    assert all(plan.stop_at_battery_floor)
    # The live controller owns the charger: forecast only, never a directive.
    assert plan.forecast_only is True


def test_export_price_ceiling_household_buffer_and_parallel_mode(modules):
    demand = modules.demand
    export_cents = [5.0] * N
    export_cents[5] = 40.0  # The controller leaves this hour's solar to export.
    [plan] = demand.solar_surplus_ev_plans(
        [_vehicle(demand)],
        _policy(
            demand,
            household_buffer_kw=0.5,
            max_export_price_cents=15.0,
            allow_parallel=True,
            battery_reserve_kw=3.0,
        ),
        solar_kw=SOLAR_KW,
        load_kw=LOAD_KW,
        export_prices_cents=export_cents,
    )

    assert plan.max_power_kw[5] == 0.0
    assert plan.max_power_kw[3] == pytest.approx(3.7)
    assert all(plan.allow_min_start_solar_exception)
    assert set(plan.solar_battery_reserve_kw) == {3.0}
    # Parallel sessions have no pause floor.
    assert set(plan.battery_floor_soc) == {0.0}
    assert not any(plan.stop_at_battery_floor)


def test_full_or_powerless_cars_add_nothing_and_priority_orders_plans(modules):
    demand = modules.demand
    plans = demand.solar_surplus_ev_plans(
        [
            _vehicle(demand, vehicle_id="full", soc_pct=80.0),
            _vehicle(demand, vehicle_id="second", priority=2),
            _vehicle(demand, vehicle_id="first", priority=1),
            _vehicle(demand, vehicle_id="no-charger", max_power_kw=0.0),
        ],
        _policy(demand, allow_parallel=True),
        solar_kw=SOLAR_KW,
        load_kw=LOAD_KW,
    )
    assert [plan.vehicle_id for plan in plans] == ["first", "second"]
    # Without parallel charging the controller runs one car: the one already
    # charging, else the first by priority.
    cars = [
        _vehicle(demand, vehicle_id="second", priority=2),
        _vehicle(demand, vehicle_id="first", priority=1),
    ]
    single = demand.solar_surplus_ev_plans(cars, _policy(demand), solar_kw=SOLAR_KW, load_kw=LOAD_KW)
    assert [plan.vehicle_id for plan in single] == ["first"]
    cars[0] = _vehicle(demand, vehicle_id="second", priority=2, charging=True)
    single = demand.solar_surplus_ev_plans(cars, _policy(demand), solar_kw=SOLAR_KW, load_kw=LOAD_KW)
    assert [plan.vehicle_id for plan in single] == ["second"]
    assert demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand), solar_kw=[0.0] * N, load_kw=LOAD_KW,
    ) == []


def _solve(modules, *, ev_plan=None, current_soc=0.20, import_price=0.30):
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=40_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        max_grid_import_w=20_000,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=N,
    )
    start = datetime(2026, 8, 19, 6, 0, tzinfo=timezone.utc)
    return optimizer.optimize(
        import_prices=[import_price] * N,
        export_prices=[0.05] * N,
        solar_forecast=list(SOLAR_KW),
        load_forecast=list(LOAD_KW),
        current_soc=current_soc,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(N)],
        allow_grid_charge=True,
        ev_plan=ev_plan,
    )


def test_optimiser_plans_the_car_on_solar_after_the_battery_minimum(modules):
    demand = modules.demand
    plans = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand, min_battery_soc_pct=60.0),
        solar_kw=SOLAR_KW, load_kw=LOAD_KW,
    )
    with_car = _solve(modules, ev_plan=plans)
    without_car = _solve(modules)

    ev_kw = [action.ev_charge_w / 1000.0 for action in with_car.schedule.actions]
    soc = [action.soc for action in with_car.schedule.actions]
    delivered = sum(ev_kw)
    assert delivered > 5.0, ev_kw
    for index, power in enumerate(ev_kw):
        if power <= 1e-3:
            continue
        # Only on forecast surplus, never on grid or home battery.
        assert power <= max(0.0, SOLAR_KW[index] - LOAD_KW[index]) + 1e-3
    first = next(index for index, power in enumerate(ev_kw) if power > 1e-3)
    # The battery reaches its Solar Surplus minimum before the car starts.
    opening_soc = 0.20 if first == 0 else soc[first - 1]
    assert opening_soc >= 0.60 - 1e-3
    # The battery plan accounts for the car: less solar is left for export.
    exported_with = sum(with_car.grid_export_w or [0.0])
    exported_without = sum(without_car.grid_export_w or [0.0])
    assert exported_with < exported_without

    # The car never makes the plan buy grid energy, here or to unlock its start.
    assert sum(with_car.grid_import_w or [0.0]) <= sum(without_car.grid_import_w or [0.0]) + 1.0


def test_spare_solar_value_sits_between_export_and_cheapest_import(modules):
    from power_sync.optimization import ev_load_plan

    assert ev_load_plan.opportunistic_solar_value_per_kwh([0.05, 0.08], [0.30]) == pytest.approx(0.13)
    # Cheap overnight import caps it; when export beats import the import
    # ceiling still wins, so grid energy is never bought for the car.
    assert ev_load_plan.opportunistic_solar_value_per_kwh([0.05], [0.09]) == pytest.approx(0.07)
    assert ev_load_plan.opportunistic_solar_value_per_kwh([0.05], [0.02]) == pytest.approx(0.02)
    assert ev_load_plan.opportunistic_solar_value_per_kwh([0.0], [-0.05]) == 0.0
    demand = modules.demand
    [plan] = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand), solar_kw=SOLAR_KW, load_kw=LOAD_KW,
    )
    assert ev_load_plan.is_opportunistic_solar_plan(plan)
    # A Smart Schedule forecast keeps the deadline penalty.
    import dataclasses

    smart = dataclasses.replace(plan, window_source=("solar_surplus",) * N)
    assert not ev_load_plan.is_opportunistic_solar_plan(smart)
    assert not ev_load_plan.is_opportunistic_solar_plan(
        dataclasses.replace(plan, forecast_only=False)
    )


def _extract_method(name):
    import ast

    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"{name} not found")


def test_cars_owned_by_smart_schedule_or_price_level_are_not_counted_twice(modules):
    import textwrap

    namespace = {"__package__": "power_sync.optimization", "_LOGGER": types.SimpleNamespace(
        warning=lambda *args: (_ for _ in ()).throw(AssertionError(args)))}
    exec(textwrap.dedent(_extract_method("_with_solar_surplus_ev_plans")), namespace)
    method = namespace["_with_solar_surplus_ev_plans"]
    demand = modules.demand
    coordinator = types.SimpleNamespace(
        _solar_surplus_ev_inputs=(
            _policy(demand),
            (
                _vehicle(demand, vehicle_id="ble_car-a"),
                _vehicle(demand, vehicle_id="car-b"),
                _vehicle(demand, vehicle_id="car-c"),
            ),
        ),
        # BLE and Fleet aliases of one car share one loadpoint.
        _canonical_ev_loadpoint_ids=lambda ids: {
            key: key.removeprefix("ble_") for key in ids
        },
        _include_solar_surplus_circuit_wiring=lambda *_args: None,
    )
    smart_plan = types.SimpleNamespace(vehicle_id="car-a")
    coordinator._solar_surplus_forecast_inputs = (
        [value * 1000 for value in SOLAR_KW], [value * 1000 for value in LOAD_KW], [0.05] * N,
    )
    plans = method(
        coordinator,
        [smart_plan],
        n_slots=N,
        price_level_loadpoints={"car-c": (0.0, 3000.0), "car-b": (0.0, 0.0)},
    )
    assert plans[0] is smart_plan
    assert [plan.vehicle_id for plan in plans[1:]] == ["car-b"]
    # No Smart Schedule plan at all (None) still gains the Solar Surplus car.
    coordinator._solar_surplus_ev_inputs = (_policy(demand), (_vehicle(demand),))
    coordinator._solar_surplus_forecast_inputs = (
        [value * 1000 for value in SOLAR_KW], [value * 1000 for value in LOAD_KW], None,
    )
    assert [plan.vehicle_id for plan in method(coordinator, None, n_slots=N)] == ["car-a"]
    # Without a solar forecast nothing is added.
    coordinator._solar_surplus_forecast_inputs = None
    assert method(coordinator, None, n_slots=N) is None
    # A running manual session (vehicle, power, expiry) takes its car out of
    # Solar Surplus and reaches the mode plans without breaking the merge.
    coordinator._solar_surplus_forecast_inputs = (
        [value * 1000 for value in SOLAR_KW], [value * 1000 for value in LOAD_KW], None,
    )
    coordinator._solar_surplus_ev_inputs = (_policy(demand), (_vehicle(demand, vehicle_id="car-b"),))
    manual_car = _vehicle(demand, vehicle_id="car-m")
    coordinator._ev_mode_inputs = (None, (), ((manual_car, 7.2, None),))
    seen = []
    coordinator._ev_mode_plans = lambda inputs, *_args: seen.append(inputs) or [
        types.SimpleNamespace(vehicle_id="car-m")]
    ids = [plan.vehicle_id for plan in method(coordinator, None, n_slots=N)]
    assert sorted(ids) == ["car-b", "car-m"] and seen


def test_charging_loss_does_not_make_export_beat_the_car(modules):
    # Import barely above export: the value still beats exporting after the
    # car's 10 % charging loss, so a full battery's surplus goes to the car.
    demand = modules.demand
    plans = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand, min_battery_soc_pct=20.0),
        solar_kw=SOLAR_KW, load_kw=LOAD_KW,
    )
    result = _solve(modules, ev_plan=plans, current_soc=1.0, import_price=0.06)
    assert sum(action.ev_charge_w for action in result.schedule.actions) / 1000.0 > 10.0


def test_grid_is_never_bought_to_reach_the_start_threshold(modules):
    # Battery a sliver under the Solar Surplus minimum with grid charging on:
    # a tiny grid top-up must not unlock the car's solar session.
    demand = modules.demand
    surplus = [9.0] * N
    plans = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand, min_battery_soc_pct=60.0),
        solar_kw=surplus, load_kw=[0.0] * N,
    )
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=0.05, interval_minutes=60,
        horizon_hours=N,
    )
    start = datetime(2026, 8, 19, 6, 0, tzinfo=timezone.utc)

    def solve(ev_plan):
        return optimizer.optimize(
            import_prices=[0.30] * N, export_prices=[0.05] * N,
            solar_forecast=list(surplus), load_forecast=[0.0] * N,
            current_soc=0.599,
            schedule_timestamps=[start + timedelta(hours=i) for i in range(N)],
            allow_grid_charge=True, ev_plan=ev_plan,
        )

    with_car, without_car = solve(plans), solve(None)
    assert sum(with_car.grid_import_w or [0.0]) <= sum(without_car.grid_import_w or [0.0]) + 1.0
    assert all(action.ev_charge_w <= 1.0 for action in with_car.schedule.actions[:1])


def test_surplus_chargers_join_the_shared_circuit_conversion(modules):
    import textwrap

    namespace = {}
    exec(textwrap.dedent(_extract_method("_include_solar_surplus_circuit_wiring")), namespace)
    method = namespace["_include_solar_surplus_circuit_wiring"]
    demand = modules.demand
    optimizer = types.SimpleNamespace(ev_shared_circuit_kw=None)
    # A three-phase Smart Schedule charger sets 0.72 kW/A; a single-phase
    # surplus charger on the same 32 A circuit lowers it to 0.24 kW/A.
    coordinator = types.SimpleNamespace(_ev_circuit_kw_per_amp=0.72, _optimizer=optimizer)
    coordinator._ev_shared_circuit_kw = lambda: 32 * coordinator._ev_circuit_kw_per_amp
    single = _vehicle(demand, vehicle_id="car-b")
    single = type(single)(**{**single.__dict__, "kw_per_amp": 0.24})
    unplanned = type(single)(**{**single.__dict__, "vehicle_id": "car-c", "kw_per_amp": 0.1})
    method(coordinator, [single, unplanned], [types.SimpleNamespace(vehicle_id="car-b")])
    assert coordinator._ev_circuit_kw_per_amp == pytest.approx(0.24)
    assert optimizer.ev_shared_circuit_kw == pytest.approx(7.68)


def test_cheap_import_outside_the_cars_slots_does_not_zero_its_value(modules):
    from power_sync.optimization import ev_load_plan

    demand = modules.demand
    [plan] = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand, min_battery_soc_pct=20.0),
        solar_kw=SOLAR_KW, load_kw=LOAD_KW,
    )
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=0.05, interval_minutes=60,
        horizon_hours=N,
    )
    start = datetime(2026, 8, 19, 6, 0, tzinfo=timezone.utc)
    # Free import in the first (sunless) hour only; battery already full.
    result = optimizer.optimize(
        import_prices=[0.0] + [0.30] * (N - 1), export_prices=[0.05] * N,
        solar_forecast=list(SOLAR_KW), load_forecast=list(LOAD_KW), current_soc=1.0,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(N)],
        allow_grid_charge=True, ev_plan=[plan],
    )
    assert sum(action.ev_charge_w for action in result.schedule.actions) / 1000.0 > 10.0


def test_paid_grid_gate_is_slack_when_the_car_is_not_starting(modules):
    # Battery grid-charged by day, then needed: a car that never starts must
    # not stop the battery being used.
    demand = modules.demand
    solar = [1.0] * N
    load = [0.5] * 4 + [6.0] * (N - 4)
    plans = demand.solar_surplus_ev_plans(
        [_vehicle(demand)], _policy(demand, min_battery_soc_pct=80.0),
        solar_kw=[9.0] * N, load_kw=[0.0] * N,
    )
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=0.05, interval_minutes=60,
        horizon_hours=N,
    )
    start = datetime(2026, 8, 19, 6, 0, tzinfo=timezone.utc)

    def solve(ev_plan):
        return optimizer.optimize(
            import_prices=[0.05] * 4 + [0.60] * (N - 4), export_prices=[0.0] * N,
            solar_forecast=solar, load_forecast=load, current_soc=0.1,
            schedule_timestamps=[start + timedelta(hours=i) for i in range(N)],
            allow_grid_charge=True, ev_plan=ev_plan,
        )

    with_car, without_car = solve(plans), solve(None)
    # Same battery use either way: the gate costs nothing when the car is off.
    def peak(result):
        return sum((result.grid_import_w or [0.0] * N)[4:])

    assert peak(with_car) <= peak(without_car) + 50.0


def test_parallel_reserve_holds_while_the_battery_is_below_its_minimum(modules):
    # Parallel charging, battery far below the 90 % minimum all day: every
    # charging slot must leave the reserve for the battery, not only the start.
    demand = modules.demand
    surplus = [6.0] * N
    plans = demand.solar_surplus_ev_plans(
        [_vehicle(demand, max_power_kw=7.2, min_power_kw=1.4)],
        _policy(demand, min_battery_soc_pct=90.0, allow_parallel=True, battery_reserve_kw=3.0),
        solar_kw=surplus, load_kw=[0.0] * N,
    )
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=400_000, max_charge_w=10_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=0.05, interval_minutes=60,
        horizon_hours=N,
    )
    start = datetime(2026, 8, 19, 6, 0, tzinfo=timezone.utc)
    result = optimizer.optimize(
        import_prices=[0.30] * N, export_prices=[0.05] * N,
        solar_forecast=surplus, load_forecast=[0.0] * N, current_soc=0.2,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(N)],
        allow_grid_charge=False, ev_plan=plans,
    )
    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    assert sum(ev_kw) > 5.0, ev_kw
    assert all(power <= 6.0 - 3.0 + 1e-3 for power in ev_kw), ev_kw


def test_scheduled_charging_plans_its_window_at_or_below_the_price_ceiling(modules):
    modes = importlib.import_module("power_sync.optimization.ev_mode_demand")
    demand = modules.demand
    start = datetime(2026, 8, 19, 22, 0, tzinfo=timezone.utc)
    stamps = [start + timedelta(hours=i) for i in range(N)]  # 22:00 to 09:00
    prices = [20.0] * N
    prices[3] = 45.0  # 01:00 above the 30c ceiling
    prices[4] = None  # unknown price: the executor never starts on it
    prices[6] = 5.0  # a cheaper later hour must not pull the charging later
    plan = modes.scheduled_charging_ev_plan(
        _vehicle(demand), modes.ScheduledChargingPolicy(start_time="23:00", end_time="06:00"),
        timestamps=stamps, import_prices_cents=prices, interval_minutes=60,
    )
    # The executor charges at full rate from the first allowed hour: 18 kWh
    # at 7.2 kW x 0.9 takes 23:00, 00:00 and part of 02:00.
    open_slots = [power > 0 for power in plan.max_power_kw]
    assert open_slots == [False, True, True, False, False, True] + [False] * (N - 6)
    assert plan.max_power_kw[5] == pytest.approx((18.0 - 2 * 6.48) / 0.9)
    assert [slot for slot, _ in plan.deadline_requirements] == [1, 2, 5]
    assert plan.deadline_requirements[-1][1] == pytest.approx(18.0)
    assert plan.forecast_only and all(plan.allow_grid) and all(plan.allow_battery)
    assert plan.energy_needed_kwh == pytest.approx(18.0)
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=0.05, interval_minutes=60, horizon_hours=N)
    result = optimizer.optimize(
        import_prices=[(price or 20.0) / 100.0 for price in prices], export_prices=[0.05] * N,
        solar_forecast=[0.0] * N, load_forecast=[0.5] * N, current_soc=0.5,
        schedule_timestamps=stamps, allow_grid_charge=True, ev_plan=[plan],
    )
    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    assert ev_kw[1] == pytest.approx(7.2, rel=0.02) and ev_kw[2] == pytest.approx(7.2, rel=0.02)
    assert ev_kw[6] == pytest.approx(0.0, abs=1e-3)
    preserved = modes.scheduled_charging_ev_plan(
        _vehicle(demand), modes.ScheduledChargingPolicy(
            start_time="23:00", end_time="06:00", preserve_home_battery=True),
        timestamps=stamps, import_prices_cents=prices,
    )
    assert not any(preserved.allow_battery) and all(preserved.preserve_home_battery)
    # No grid import: the live controller runs the car on solar and the home
    # battery, so the LP picks the rate; never grid.
    no_grid = modes.scheduled_charging_ev_plan(
        _vehicle(demand), modes.ScheduledChargingPolicy(
            start_time="23:00", end_time="06:00", no_grid_import=True),
        timestamps=stamps, import_prices_cents=prices, interval_minutes=60,
    )
    assert not any(no_grid.allow_grid) and all(no_grid.allow_battery)
    assert no_grid.deadline_requirements == ()
    assert max(no_grid.max_power_kw) == pytest.approx(7.2)
    # A free window stays open at a 0c ceiling even with a solver stand-in.
    free = modes.scheduled_charging_ev_plan(
        _vehicle(demand), modes.ScheduledChargingPolicy(start_time="23:00", end_time="06:00", max_price_cents=0),
        timestamps=stamps, import_prices_cents=[0.0001] * N, interval_minutes=60,
    )
    assert free is not None and free.max_power_kw[1] > 0
    # A window inside one 30-minute slot still charges for its 20 minutes.
    short = modes.scheduled_charging_ev_plan(
        _vehicle(demand), modes.ScheduledChargingPolicy(start_time="00:05", end_time="00:25"),
        timestamps=[datetime(2026, 8, 20, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=30 * i) for i in range(4)],
        import_prices_cents=[20.0] * 4, interval_minutes=30,
    )
    assert short.max_power_kw == pytest.approx((7.2 * 20 / 30, 0, 0, 0))
    assert modes.scheduled_charging_ev_plan(
        _vehicle(demand, soc_pct=80.0), modes.ScheduledChargingPolicy(),
        timestamps=stamps, import_prices_cents=prices,
    ) is None


def test_manual_session_runs_at_its_rate_until_the_car_is_full(modules):
    modes = importlib.import_module("power_sync.optimization.ev_mode_demand")
    demand = modules.demand
    plan = modes.manual_session_ev_plan(
        _vehicle(demand), power_kw=7.2, n_slots=N, interval_minutes=60,
    )
    # 18 kWh at 7.2 kW x 0.9 = 6.48 kWh per hour: two full hours and a part.
    assert [power > 0 for power in plan.max_power_kw] == [True] * 3 + [False] * (N - 3)
    assert plan.max_power_kw[2] == pytest.approx((18.0 - 2 * 6.48) / 0.9)
    assert plan.min_power_kw == 0.0
    # A timed quick charge that stops 90 minutes from now plans only that.
    timed = modes.manual_session_ev_plan(
        _vehicle(demand), power_kw=7.2, n_slots=N, interval_minutes=60, stop_slots=1.5,
    )
    assert timed.max_power_kw[:3] == pytest.approx((7.2, 3.6, 0.0))
    assert timed.energy_needed_kwh == pytest.approx(1.5 * 6.48)
    assert plan.forecast_only and plan.window_source[0] == "manual_session"
    # Ticket 492: a manual Start that keeps the home battery for the house
    # plans the car without the home battery, like Scheduled Charging.
    assert any(plan.allow_battery) and not any(plan.preserve_home_battery)
    kept = modes.manual_session_ev_plan(
        _vehicle(demand), power_kw=7.2, n_slots=N, interval_minutes=60, preserve=True,
    )
    assert not any(kept.allow_battery) and all(kept.preserve_home_battery)
    assert kept.max_power_kw == plan.max_power_kw
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=0.05, interval_minutes=60, horizon_hours=N)
    start = datetime(2026, 8, 19, 18, 0, tzinfo=timezone.utc)
    result = optimizer.optimize(
        import_prices=[0.40] * 3 + [0.10] * (N - 3), export_prices=[0.05] * N,
        solar_forecast=[0.0] * N, load_forecast=[0.5] * N, current_soc=0.5,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(N)],
        allow_grid_charge=True, ev_plan=[plan],
    )
    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    # The plan shows the car charging now, even though later power is cheaper.
    assert sum(ev_kw[:3]) == pytest.approx(18.0 / 0.9, rel=0.02)
