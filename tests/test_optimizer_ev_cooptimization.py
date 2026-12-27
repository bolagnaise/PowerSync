"""End-to-end LP tests for EV charging co-optimized with the home battery.

Scenario throughout: a tight site import limit that the battery alone would
happily saturate. Before the EV was modeled, the LP planned battery charge
against the whole limit and the car silently ate into it at runtime.
"""

from __future__ import annotations

import importlib
import importlib.util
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
)


@pytest.fixture()
def optimizer_module():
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
    module = importlib.import_module("power_sync.optimization.battery_optimizer")
    try:
        yield module
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


# 16.1 kW site import limit, 14.7 kW battery charge capability: the battery
# alone can nearly saturate the connection.
def _optimizer(module, *, max_grid_import_w=16_100):
    return module.BatteryOptimizer(
        capacity_wh=40_000,
        max_charge_w=14_700,
        max_discharge_w=10_000,
        max_grid_import_w=max_grid_import_w,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=8,
    )


def _ev_plan(module, **overrides):
    kwargs = {
        "vehicle_id": "car",
        # Plugged in for the whole horizon, 7 kW charger.
        "max_power_kw": (7.0,) * 8,
        "energy_needed_kwh": 14.0,
        "charge_efficiency": 1.0,
        "min_power_kw": 1.4,
    }
    kwargs.update(overrides)
    return module.EVChargePlan(**kwargs)


def _kwargs(n=8, *, cheap_slots=(0, 1, 2, 3)):
    start = datetime(2026, 8, 19, 22, 0, tzinfo=timezone.utc)
    # Cheap overnight window then expensive daytime.
    import_prices = [0.10 if idx in cheap_slots else 0.45 for idx in range(n)]
    return {
        "import_prices": import_prices,
        "export_prices": [0.05] * n,
        "solar_forecast": [0.0] * n,
        "load_forecast": [0.5] * n,
        "current_soc": 0.10,
        "schedule_timestamps": [start + timedelta(hours=i) for i in range(n)],
        "allow_grid_charge": True,
    }


def _flows(result, dt_hours=1.0):
    """Return per-slot (battery_charge_kw, ev_charge_kw) from a solved plan."""
    return [
        (action.battery_charge_w / 1000.0, action.ev_charge_w / 1000.0)
        for action in result.schedule.actions
    ]


@pytest.mark.parametrize("initially_charging", [False, True])
def test_ev_start_remains_exact_without_redundant_integer_columns(
    optimizer_module, monkeypatch, initially_charging,
):
    import inspect

    module = optimizer_module
    real_solve = module._solve_lp_highs
    checked = []

    def inspect_solution(*args, **kwargs):
        scope = inspect.currentframe().f_back.f_locals
        result = real_solve(*args, **kwargs)
        if not result.success:
            return result
        n = scope["p_n"]
        on = scope["ev_on_binary_offset"]
        start = scope["ev_start_binary_offset"]
        integers = set(kwargs.get("integer_indices", ()))
        assert all(on+t in integers for t in range(n))
        assert all(start+t not in integers for t in range(n))
        for t in range(n):
            previous = result.x[on+t-1] if t else float(initially_charging)
            expected = max(0.0, result.x[on+t]-previous)
            assert result.x[start+t] == pytest.approx(expected, abs=1e-6)
        checked.append(n)
        return result

    monkeypatch.setattr(module, "_solve_lp_highs", inspect_solution)
    result = _optimizer(module).optimize(
        **_kwargs(), ev_plan=_ev_plan(module, initially_charging=initially_charging),
    )
    assert result.solver_used == "highs"
    assert result.feasible
    assert checked


def test_battery_and_ev_together_respect_the_site_import_limit(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(optimizer_module),
    )

    assert result.feasible
    for battery_kw, ev_kw in _flows(result):
        # 0.5 kW house load shares the same 16.1 kW connection.
        assert battery_kw + ev_kw + 0.5 <= 16.1 + 1e-6


@pytest.mark.parametrize('solver', ['lp', 'greedy'])
def test_fixed_tesla_schedule_reserves_site_headroom_with_another_managed_car(
    optimizer_module, solver,
):
    """Native demand stays in the load in both normal and fallback solves."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    fixed_tesla_kw = [7.2, 7.2] + [0.0] * 6
    kwargs['load_forecast'] = [0.5 + value for value in fixed_tesla_kw]
    other = _ev_plan(optimizer_module, vehicle_id='other',
                     max_power_kw=(3.6, 3.6) + (0.0,) * 6,
                     energy_needed_kwh=7.2)
    if solver == 'lp':
        result = optimizer.optimize(**kwargs, ev_plan=other)
    else:
        result = optimizer._solve_greedy(
            8, kwargs['import_prices'], kwargs['export_prices'],
            kwargs['solar_forecast'], kwargs['load_forecast'], kwargs['current_soc'],
            'cost', schedule_timestamps=kwargs['schedule_timestamps'], ev_plan=other,
        )
    assert sum(action.ev_charge_w for action in result.schedule.actions) / 1000 == pytest.approx(7.2, abs=0.05)
    for index, action in enumerate(result.schedule.actions):
        grid_kw = (0.5 + fixed_tesla_kw[index] + action.ev_charge_w / 1000
                   + action.battery_charge_w / 1000 - action.battery_discharge_w / 1000)
        assert grid_kw <= 16.1 + 1e-6


def test_ev_energy_is_delivered_within_its_window(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(optimizer_module),
    )

    delivered_kwh = sum(ev_kw for _battery_kw, ev_kw in _flows(result))
    assert delivered_kwh == pytest.approx(14.0, abs=0.05)


def test_ev_charging_lands_in_the_cheapest_slots(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(cheap_slots=(4, 5, 6, 7)),
        ev_plan=_ev_plan(optimizer_module),
    )

    flows = _flows(result)
    cheap_ev_kwh = sum(ev_kw for _b, ev_kw in flows[4:])
    expensive_ev_kwh = sum(ev_kw for _b, ev_kw in flows[:4])
    assert cheap_ev_kwh > expensive_ev_kwh


def test_equal_price_window_starts_in_its_earliest_executable_slots(
    optimizer_module,
):
    """A 10:00 free window must not drift to its equally free 13:00 tail."""
    optimizer = _optimizer(optimizer_module)
    scenario = _kwargs(cheap_slots=tuple(range(8)))
    scenario["import_prices"] = [0.0] * 8
    scenario["export_prices"] = [0.0] * 8

    result = optimizer.optimize(
        **scenario,
        ev_plan=_ev_plan(optimizer_module),
    )

    ev_kw = [ev_kw for _battery_kw, ev_kw in _flows(result)]
    assert ev_kw[:2] == pytest.approx([7.0, 7.0], abs=0.05)
    assert max(ev_kw[2:]) < 0.05


def test_solar_only_ev_cannot_be_moved_to_a_cheaper_grid_slot(optimizer_module):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs(cheap_slots=(0, 1, 3, 4, 5, 6, 7))
    kwargs["solar_forecast"] = [0.0, 0.0, 7.5, 0.0, 0.0, 0.0, 0.0, 0.0]
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(False,) * 8,
        allow_solar=(True,) * 8,
        allow_battery=(False,) * 8,
        window_source=("solar_surplus",) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    assert sum(ev_kw) == pytest.approx(7.0, abs=0.05)
    assert ev_kw[2] == pytest.approx(7.0, abs=0.05)
    assert max(result.ev_source_by_vehicle_w["car"]["grid"]) < 1.0
    assert sum(result.ev_source_by_vehicle_w["car"]["solar"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )


def test_consume_battery_stop_at_floor_blocks_grid_fallback_at_floor(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.30
    kwargs["allow_grid_charge"] = False
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(True,) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    assert sum(action.ev_charge_w for action in result.schedule.actions) < 1.0


def test_consume_battery_floor_with_grid_fallback_preserves_the_floor(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.30
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(False,) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    assert sum(action.ev_charge_w for action in result.schedule.actions) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )
    assert max(result.ev_source_by_vehicle_w["car"]["battery"]) < 1.0
    assert min(
        action.soc
        for action in result.schedule.actions
        if action.ev_charge_w > 1.0
    ) >= 0.30 - 1e-6


def test_consume_battery_grid_fallback_remains_feasible_below_the_floor(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["allow_grid_charge"] = False
    result = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=7.0,
            allow_grid=(True,) * 8,
            allow_battery=(True,) * 8,
            battery_floor_soc=(0.30,) * 8,
            stop_at_battery_floor=(False,) * 8,
        ),
    )

    assert result.feasible
    assert sum(result.ev_source_by_vehicle_w["car"]["grid"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )
    assert max(result.ev_source_by_vehicle_w["car"]["battery"]) < 1.0


def test_limit_grid_import_uses_battery_then_grid_after_its_floor(
    optimizer_module,
):
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(False,) * 8,
        limit_grid_import=(True,) * 8,
    )
    above_kwargs = _kwargs()
    above_kwargs["current_soc"] = 0.50
    above = _optimizer(optimizer_module).optimize(**above_kwargs, ev_plan=plan)
    below_kwargs = _kwargs()
    below_kwargs["current_soc"] = 0.20
    below = _optimizer(optimizer_module).optimize(**below_kwargs, ev_plan=plan)

    assert sum(above.ev_source_by_vehicle_w["car"]["grid"]) < 1.0
    assert sum(above.ev_source_by_vehicle_w["car"]["battery"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )
    assert sum(below.ev_source_by_vehicle_w["car"]["grid"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )


def test_no_grid_fallback_car_takes_only_battery_energy_above_its_floor(
    optimizer_module,
):
    """Live 2026-11-29: Limit grid import + stop at 30% floor, 70% target.

    The LP grid-charged the home battery overnight and emptied it into the car
    past the floor to meet the target. With no grid fallback the car may take
    only the home battery's energy above its floor; the rest stays unmet.
    """
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.50
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=14.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(True,) * 8,
        limit_grid_import=(True,) * 8,
    )
    result = _optimizer(optimizer_module).optimize(**kwargs, ev_plan=plan)

    assert result.feasible
    sources = result.ev_source_by_vehicle_w["car"]
    battery_kwh = sum(sources["battery"]) / 1000.0
    above_floor_kwh = (0.50 - 0.30) * 40.0
    assert sum(sources["grid"]) < 1.0
    assert 0.0 < battery_kwh <= above_floor_kwh + 0.05
    # Cheap-window battery charging for the house is still allowed, but it
    # cannot raise the car's allowance above the opening energy over its floor.
    ev_slots = [
        index for index, action in enumerate(result.schedule.actions)
        if action.ev_charge_w > 1.0
    ]
    assert min(result.schedule.actions[i].soc for i in ev_slots) >= 0.30 - 1e-6


def test_strict_solar_can_start_below_minimum_only_after_battery_reserve(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["solar_forecast"] = [8.0] + [0.0] * 7
    policy = dict(
        energy_needed_kwh=2.0,
        max_power_kw=(2.0,) + (0.0,) * 7,
        allow_grid=(False,) * 8,
        allow_solar=(True,) * 8,
        allow_battery=(False,) * 8,
        min_start_soc=(0.30,) * 8,
        solar_battery_reserve_kw=(5.0,) * 8,
    )
    blocked = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(optimizer_module, **policy),
    )
    allowed = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            **policy,
            allow_min_start_solar_exception=(True,) * 8,
        ),
    )

    assert sum(action.ev_charge_w for action in blocked.schedule.actions) < 1.0
    assert sum(action.ev_charge_w for action in allowed.schedule.actions) / 1000.0 == pytest.approx(
        2.0, abs=0.05
    )


def test_low_level_solar_start_exception_cannot_be_supplied_by_grid(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["allow_grid_charge"] = False
    result = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=7.0,
            allow_grid=(True,) * 8,
            allow_solar=(True,) * 8,
            min_start_soc=(0.30,) * 8,
            allow_min_start_solar_exception=(True,) * 8,
        ),
    )

    assert sum(action.ev_charge_w for action in result.schedule.actions) < 1.0


def test_preserve_home_battery_prevents_discharge_while_ev_is_on(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.90
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(False,) * 8,
        preserve_home_battery=(True,) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    for action in result.schedule.actions:
        if action.ev_charge_w > 1.0:
            assert action.battery_discharge_w < 1.0


def test_minimum_home_battery_soc_blocks_only_a_new_ev_session(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["allow_grid_charge"] = False
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        min_start_soc=(0.30,) * 8,
    )

    blocked = _optimizer(optimizer_module).optimize(**kwargs, ev_plan=plan)
    continuing = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=7.0,
            min_start_soc=(0.30,) * 8,
            initially_charging=True,
        ),
    )

    assert sum(action.ev_charge_w for action in blocked.schedule.actions) < 1.0
    continuing_kwh = (
        sum(action.ev_charge_w for action in continuing.schedule.actions)
        / 1000.0
    )
    assert continuing_kwh == pytest.approx(7.0, abs=0.05)


def test_ev_charger_minimum_power_is_not_relaxed_by_the_lp(optimizer_module):
    result = _optimizer(optimizer_module).optimize(
        **_kwargs(),
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=0.5,
            min_power_kw=1.4,
        ),
    )

    active_power_kw = [
        action.ev_charge_w / 1000.0
        for action in result.schedule.actions
        if action.ev_charge_w > 1.0
    ]
    assert active_power_kw
    assert min(active_power_kw) >= 1.4 - 0.01


def test_battery_plan_shrinks_when_the_car_needs_the_same_headroom(
    optimizer_module,
):
    # The regression this whole change exists for. The car is plugged in only
    # across the two cheap slots and needs every one of its 7 kW there, so the
    # battery genuinely cannot have the whole connection any more.
    scenario = _kwargs(cheap_slots=(0, 1))
    without_ev = _optimizer(optimizer_module).optimize(**scenario)
    with_ev = _optimizer(optimizer_module).optimize(
        **scenario,
        ev_plan=_ev_plan(
            optimizer_module,
            max_power_kw=(7.0, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            energy_needed_kwh=14.0,
        ),
    )

    peak_without = max(battery_kw for battery_kw, _ev in _flows(without_ev))
    peak_with = max(battery_kw for battery_kw, _ev in _flows(with_ev))
    # 16.1 kW limit less 0.5 kW house less the car's 7 kW leaves 8.6 kW.
    assert peak_without == pytest.approx(14.7, abs=0.1)
    assert peak_with == pytest.approx(8.6, abs=0.1)


def test_no_ev_plan_leaves_the_model_unchanged(optimizer_module):
    baseline = _optimizer(optimizer_module).optimize(**_kwargs())
    with_empty_plan = _optimizer(optimizer_module).optimize(
        **_kwargs(),
        ev_plan=_ev_plan(optimizer_module, energy_needed_kwh=0.0),
    )

    assert _flows(baseline) == _flows(with_empty_plan)
    assert all(action.ev_charge_w == 0 for action in baseline.schedule.actions)


def test_impossible_ev_demand_stays_feasible_and_charges_what_it_can(
    optimizer_module,
):
    # A hard delivery constraint would make the whole solve infeasible and drop
    # every user to the greedy fallback over one unreachable car target.
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(
            optimizer_module,
            max_power_kw=(7.0, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            energy_needed_kwh=90.0,
        ),
    )

    assert result.feasible
    delivered_kwh = sum(ev_kw for _b, ev_kw in _flows(result))
    # Fills the two available slots at full rate rather than giving up.
    assert delivered_kwh == pytest.approx(14.0, abs=0.05)


def test_ev_only_charges_inside_its_plugged_in_window(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(
            optimizer_module,
            max_power_kw=(0.0, 0.0, 0.0, 0.0, 7.0, 7.0, 7.0, 7.0),
            energy_needed_kwh=14.0,
        ),
    )

    flows = _flows(result)
    assert all(ev_kw == pytest.approx(0.0) for _b, ev_kw in flows[:4])
    assert sum(ev_kw for _b, ev_kw in flows[4:]) == pytest.approx(14.0, abs=0.05)


def test_greedy_fallback_accounts_for_the_car_as_known_load(optimizer_module):
    # The greedy heuristic cannot co-optimize, but it must not plan battery
    # charge against import headroom the car is going to occupy. It takes the
    # car as known load, which is visible in the charge ceiling it works to.
    optimizer = _optimizer(optimizer_module)

    without_ev_kw = optimizer._charge_limit_kw(0.5, 0.0, True)
    with_ev_kw = optimizer._charge_limit_kw(0.5 + 7.0, 0.0, True)

    assert without_ev_kw == pytest.approx(14.7)
    assert with_ev_kw == pytest.approx(8.6, abs=0.01)


def test_greedy_fallback_reports_the_ev_draw_it_assumed(optimizer_module):
    optimizer = _optimizer(optimizer_module)
    scenario = _kwargs()

    greedy = optimizer._solve_greedy(
        8,
        scenario["import_prices"],
        scenario["export_prices"],
        [0.0] * 8,
        [0.5] * 8,
        0.10,
        "cost",
        ev_plan=_ev_plan(optimizer_module),
    )

    ev_kwh = sum(
        action.ev_charge_w / 1000.0 for action in greedy.schedule.actions
    )
    assert ev_kwh == pytest.approx(14.0, abs=0.05)


def test_overlay_and_decision_variable_are_mutually_exclusive():
    # Regression: the coordinator has always folded planned EV load into the
    # load forecast. Adding the ev_charge decision variable without disabling
    # that overlay counts the car twice and understates import headroom.
    source = (
        Path(__file__).resolve().parents[1]
        / "custom_components" / "power_sync" / "optimization" / "coordinator.py"
    ).read_text()

    assert 'self._pending_ev_charge_plan = self._build_ev_charge_plan(' in source
    assert "self._build_ev_charge_plan(" in source
    assert "self._price_timestamps(n_ev)" in source
    assert "suppressed_loadpoint_ids" in source
    # The solve must consume the plan decided at overlay time, not rebuild it
    # after the overlay has already been applied to load.
    assert 'ev_charge_plan = getattr(self, "_pending_ev_charge_plan", None)' in source


def test_double_counting_would_halve_the_battery_plan(optimizer_module):
    # Guards the arithmetic the exclusivity protects: if the car were counted
    # in load *and* as a decision variable, the battery would be squeezed by
    # twice the car's draw.
    scenario = _kwargs(cheap_slots=(0, 1))
    plan = _ev_plan(
        optimizer_module,
        max_power_kw=(7.0, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        energy_needed_kwh=14.0,
    )
    correct = _optimizer(optimizer_module).optimize(**scenario, ev_plan=plan)

    doubled = dict(scenario)
    doubled["load_forecast"] = [0.5 + 7.0, 0.5 + 7.0] + [0.5] * 6
    wrong = _optimizer(optimizer_module).optimize(**doubled, ev_plan=plan)

    peak_correct = max(b for b, _ev in _flows(correct))
    peak_wrong = max(b for b, _ev in _flows(wrong))
    assert peak_correct == pytest.approx(8.6, abs=0.1)
    assert peak_wrong < peak_correct - 5.0


# --------------------------------------------------------------------------
# #371: the coordinator's hand-off of EV demand into the LP.
#
# _regenerate_plan() stamps ChargingPlan.target_time from an HA-local *naive*
# clock. _build_ev_charge_plan() parsed it back naive and compared it against
# an aware dt_util.now(), raising TypeError into its own broad guard -- so
# every Smart Schedule vehicle with a departure time silently got no LP
# co-optimization at all, and its planner-chosen windows were handed to the
# solve as fixed load instead.
#
# Source-extracted (AGENTS.md pattern) so the published method body runs.
# --------------------------------------------------------------------------

_PERTH = timezone(timedelta(hours=8))
_NOW = datetime(2026, 8, 20, 6, 25, tzinfo=_PERTH)


def _extract_build_ev_charge_plan():
    import ast

    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "_build_ev_charge_plan"
        ):
            return ast.get_source_segment(source, node)
    raise AssertionError("_build_ev_charge_plan not found in coordinator.py")


@pytest.fixture()
def build_ev_charge_plan():
    """The real _build_ev_charge_plan, plus the log lines it swallows."""
    names = _STUBS + (
        "power_sync.automations",
        "power_sync.automations.ev_charging_planner",
        "power_sync.const",
        "power_sync.solar_surplus_config",
        "power_sync.optimization._ev_plan_probe",
    )
    saved = {name: sys.modules.get(name, _SENTINEL) for name in names}
    for name in names:
        sys.modules.pop(name, None)

    ha = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.now = lambda: _NOW
    dt.utcnow = lambda: _NOW.astimezone(timezone.utc)
    dt.UTC = timezone.utc
    dt.DEFAULT_TIME_ZONE = _PERTH
    dt.parse_datetime = lambda value: datetime.fromisoformat(value)
    util.dt = dt
    ha.util = util
    sys.modules.update(
        {"homeassistant": ha, "homeassistant.util": util, "homeassistant.util.dt": dt}
    )

    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    automations = types.ModuleType("power_sync.automations")
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    holder: dict = {
        "executor": None,
        "solar_config": {
            "allow_parallel_charging": False,
            "max_battery_charge_rate_kw": 5.0,
        },
    }
    planner.get_auto_schedule_executor = lambda: holder["executor"]
    planner.is_smart_schedule_grid_price_allowed = (
        lambda *, source, price_cents, max_grid_price_cents, priority: (
            not str(source).startswith("grid")
            or str(getattr(priority, "value", priority) or "").lower()
            == "time_critical"
            or max_grid_price_cents is None
            or price_cents is None
            or float(price_cents) <= float(max_grid_price_cents)
        )
    )
    const = types.ModuleType("power_sync.const")
    const.DOMAIN = "power_sync"
    solar_config = types.ModuleType("power_sync.solar_surplus_config")
    solar_config.get_stored_solar_surplus_config = (
        lambda _entry: holder["solar_config"]
    )
    real_spec = importlib.util.spec_from_file_location(
        "_real_solar_surplus_config", COMPONENT_ROOT / "solar_surplus_config.py"
    )
    real_solar_config = importlib.util.module_from_spec(real_spec)
    real_spec.loader.exec_module(real_solar_config)
    solar_config.get_parallel_charge_rate_kw = real_solar_config.get_parallel_charge_rate_kw
    sys.modules.update(
        {
            "power_sync": package,
            "power_sync.optimization": optimization,
            "power_sync.automations": automations,
            "power_sync.automations.ev_charging_planner": planner,
            "power_sync.const": const,
            "power_sync.solar_surplus_config": solar_config,
        }
    )

    warnings: list[str] = []
    probe = types.ModuleType("power_sync.optimization._ev_plan_probe")
    probe.__package__ = "power_sync.optimization"
    probe.dt_util = dt
    probe.timedelta = timedelta
    probe.Any = object
    probe._LOGGER = types.SimpleNamespace(
        debug=lambda *args, **kwargs: None,
        info=lambda *args, **kwargs: None,
        warning=lambda message, *args: warnings.append(str(message) % args),
        error=lambda *args, **kwargs: None,
    )
    sys.modules["power_sync.optimization._ev_plan_probe"] = probe
    body = _extract_build_ev_charge_plan().splitlines()
    wrapped = "def _outer():\n" + "\n".join(f"    {line}" for line in body)
    wrapped += "\n    return _build_ev_charge_plan\n"
    exec(compile(wrapped, "<extracted>", "exec"), probe.__dict__)
    method = probe.__dict__["_outer"]()

    try:
        yield method, holder, warnings
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


_ENTRY = types.SimpleNamespace(entry_id="entry-1")


def _ev_executor(target_time):
    plan = types.SimpleNamespace(
        target_time=target_time,
        energy_needed_kwh=13.75,
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=46,
        voltage=240,
        phases=1,
        min_charge_amps=6,
    )
    return types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={"veh-1": types.SimpleNamespace(current_plan=plan)},
        _settings={"veh-1": settings},
    )


def _solve_timestamps(count=48):
    return [_NOW + timedelta(minutes=30 * index) for index in range(count)]


@pytest.mark.parametrize(
    "target_time",
    [
        None,
        "2026-08-20T15:00:00",           # HA-local naive: what is really stored
        "2026-08-20T15:00:00+08:00",     # aware control
    ],
    ids=["no-deadline", "naive-deadline", "aware-deadline"],
)
def test_a_stored_departure_time_still_reaches_the_solver(
    build_ev_charge_plan, target_time
):
    method, holder, warnings = build_ev_charge_plan
    holder["executor"] = _ev_executor(target_time)

    plans = method(
        types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), _solve_timestamps()
    )

    assert plans is not None, warnings
    # One managed vehicle -> a one-entry per-vehicle list.
    assert len(plans) == 1
    plan = plans[0]
    assert plan.energy_needed_kwh == pytest.approx(13.75)
    assert max(plan.max_power_kw) == pytest.approx(11.04, abs=0.01)
    assert warnings == []


def test_a_naive_deadline_bounds_the_window_like_an_aware_one(
    build_ev_charge_plan,
):
    method, holder, _ = build_ev_charge_plan
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    timestamps = _solve_timestamps()

    holder["executor"] = _ev_executor("2026-08-20T15:00:00")
    naive = method(coordinator, timestamps)[0]
    holder["executor"] = _ev_executor("2026-08-20T15:00:00+08:00")
    aware = method(coordinator, timestamps)[0]

    assert naive.max_power_kw == aware.max_power_kw
    # 06:25 -> 15:00 on 30-minute slots: the car is unavailable after that.
    assert naive.max_power_kw[-1] == 0.0


def test_a_deadline_already_past_is_still_skipped(build_ev_charge_plan):
    method, holder, _ = build_ev_charge_plan
    holder["executor"] = _ev_executor("2026-08-20T05:00:00")

    assert (
        method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), _solve_timestamps())
        == []
    )


@pytest.mark.parametrize(
    ("window_start", "first_slot_kw"),
    [
        (_NOW - timedelta(seconds=9), 3.45),
        (_NOW + timedelta(seconds=9), 0.0),
    ],
    ids=["already-open", "still-future"],
)
def test_rolling_solve_uses_live_time_for_in_progress_ev_slot(
    build_ev_charge_plan, window_start, first_slot_kw,
):
    method, holder, warnings = build_ev_charge_plan
    executor = _ev_executor(None)
    state = executor._state["veh-1"]
    state.is_charging = True
    state.current_plan.windows = [
        types.SimpleNamespace(
            start_time=window_start.isoformat(),
            end_time=(_NOW + timedelta(minutes=9)).isoformat(),
            source="grid_offpeak",
            price_cents_kwh=0.0,
            estimated_power_kw=3.45,
        ),
    ]
    executor._settings["veh-1"].max_charge_amps = 15
    executor._settings["veh-1"].voltage = 230
    holder["executor"] = executor
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    slot_start = _NOW - timedelta(seconds=12)
    timestamps = [slot_start + timedelta(minutes=5 * index) for index in range(3)]

    plan = method(coordinator, timestamps)[0]

    assert warnings == []
    assert plan.max_power_kw == (first_slot_kw, 3.45, 0.0)
    assert plan.allow_grid == (bool(first_slot_kw), True, False)


def test_joint_plan_uses_vehicle_policy_and_live_electrical_limits(build_ev_charge_plan):
    method, holder, warnings = build_ev_charge_plan
    executor = _ev_executor("2026-08-21T07:00:00+08:00")
    holder["executor"] = executor
    plan = executor._state["veh-1"].current_plan
    start = _NOW.replace(hour=23, minute=30)
    plan.windows = [types.SimpleNamespace(
        start_time=start.isoformat(), end_time=(start + timedelta(minutes=30)).isoformat(),
        source="grid_peak", estimated_power_kw=1.9, price_cents_kwh=30,
    )]
    plan.charger_power_kw = 2.3  # Verified 10 A single-phase EVSE
    plan.charging_power_step_kw = 0.23
    cfg = executor._settings["veh-1"]
    cfg.max_charge_amps = 32
    cfg.phases = 3
    cfg.min_charge_amps = 5
    # Must reach by departure: the 30c window passes the 25c limit.
    cfg.priority = "time_critical"
    cfg.max_grid_price_cents = 25.0
    cfg.preserve_home_battery = True
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    jobs = method(coordinator, [start])

    assert warnings == []
    assert len(jobs) == 1
    assert jobs[0].max_power_kw == pytest.approx((2.3,))
    assert jobs[0].min_power_kw == pytest.approx(1.15)
    assert jobs[0].preserve_home_battery == (True,)


@pytest.mark.parametrize("priority, expected_kw, grid", [
    ("time_critical", 7.36, True),
    ("cost_optimized", 2.3, False),
])
def test_must_reach_solar_hour_counts_its_grid_top_up(
    build_ev_charge_plan, priority, expected_kw, grid,
):
    method, holder, warnings = build_ev_charge_plan
    executor = _ev_executor("2026-08-21T07:00:00+08:00")
    holder["executor"] = executor
    start = _NOW.replace(hour=23, minute=30)
    window = {
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(minutes=30)).isoformat(),
    }
    executor._state["veh-1"].current_plan.windows = [
        types.SimpleNamespace(
            source="solar_surplus", estimated_power_kw=2.3, price_cents_kwh=0, **window
        ),
        types.SimpleNamespace(
            source="grid_peak", estimated_power_kw=5.06, price_cents_kwh=31, **window
        ),
    ]
    cfg = executor._settings["veh-1"]
    cfg.max_charge_amps, cfg.voltage = 32, 230
    cfg.priority = priority
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)

    job = method(coordinator, [start])[0]

    assert warnings == []
    assert job.max_power_kw == pytest.approx((expected_kw,))
    assert job.allow_grid == (grid,)


def test_optimizer_plan_uses_smart_schedule_windows_and_policy(
    build_ev_charge_plan,
):
    method, holder, warnings = build_ev_charge_plan
    windows = [
        types.SimpleNamespace(
            start_time="2026-08-20T08:00:00+08:00",
            end_time="2026-08-20T09:00:00+08:00",
            source="grid_offpeak",
            estimated_power_kw=7.0,
        ),
        types.SimpleNamespace(
            start_time="2026-08-20T12:00:00+08:00",
            end_time="2026-08-20T13:00:00+08:00",
            source="solar_surplus",
            estimated_power_kw=5.0,
        ),
    ]
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=13.75,
        windows=windows,
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=46,
        voltage=240,
        phases=1,
        min_charge_amps=6,
        consume_battery_level=30,
        stop_at_battery_floor=True,
        preserve_home_battery=False,
        limit_grid_import=True,
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
            )
        },
        _settings={"veh-1": settings},
    )

    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    plan = method(coordinator, _solve_timestamps())[0]

    assert warnings == []
    assert plan.charge_efficiency == 1.0
    assert plan.energy_needed_kwh == pytest.approx(13.75)
    grid_slots = [
        index
        for index, source in enumerate(plan.window_source)
        if source == "grid_offpeak"
    ]
    solar_slots = [
        index
        for index, source in enumerate(plan.window_source)
        if source == "solar_surplus"
    ]
    assert grid_slots and solar_slots
    assert all(
        plan.max_power_kw[index] == pytest.approx(11.04)
        for index in grid_slots
    )
    assert all(
        plan.max_power_kw[index] == pytest.approx(5.0)
        for index in solar_slots
    )
    assert all(plan.allow_grid[index] for index in grid_slots)
    assert all(plan.allow_battery[index] for index in grid_slots)
    assert all(plan.battery_floor_soc[index] == pytest.approx(0.30) for index in grid_slots)
    assert all(not plan.allow_grid[index] for index in solar_slots)
    assert all(not plan.allow_battery[index] for index in solar_slots)
    # Smart Schedule has no minimum to start.
    assert not any(plan.min_start_soc) and not any(plan.allow_min_start_solar_exception)
    assert all(plan.limit_grid_import[index] for index in grid_slots + solar_slots)
    policy_segments = coordinator._last_ev_optimizer_policy["veh-1"]["segments"]
    assert {segment["window_source"] for segment in policy_segments} >= {
        "grid_offpeak",
        "solar_surplus",
    }
    assert all(
        plan.max_power_kw[index] == 0.0
        for index, source in enumerate(plan.window_source)
        if not source
    )


def test_optimizer_rejects_a_stale_grid_window_above_current_price_cap(
    build_ev_charge_plan,
):
    method, holder, warnings = build_ev_charge_plan
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=7.0,
        priority="cost_optimized",
        max_grid_price_cents=40.0,
        windows=[
            types.SimpleNamespace(
                start_time="2026-08-20T06:00:00+08:00",
                end_time="2026-08-20T10:00:00+08:00",
                source="grid_offpeak",
                estimated_power_kw=7.0,
                price_cents_kwh=30.0,
            )
        ],
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=240,
        phases=1,
        min_charge_amps=6,
        max_grid_price_cents=25.0,
        priority="cost_optimized",
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
            )
        },
        _settings={"veh-1": settings},
    )

    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    plans = method(coordinator, _solve_timestamps())

    assert plans == []
    assert warnings == []
    assert any(
        segment["constraint_reason"] == "price_blocked"
        for segment in coordinator._last_ev_optimizer_policy["veh-1"][
            "segments"
        ]
    )


def test_home_battery_window_allows_battery_not_grid_under_zero_price_cap(
    build_ev_charge_plan,
):
    """Charge from solar + home battery: a 0c grid cap must not block it."""
    method, holder, warnings = build_ev_charge_plan
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=7.0,
        priority="cost_optimized",
        max_grid_price_cents=0.0,
        windows=[
            types.SimpleNamespace(
                start_time="2026-08-20T06:00:00+08:00",
                end_time="2026-08-20T10:00:00+08:00",
                source="home_battery",
                estimated_power_kw=4.83,
                price_cents_kwh=0.0,
            )
        ],
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=240,
        phases=1,
        min_charge_amps=6,
        max_grid_price_cents=0.0,
        priority="cost_optimized",
        consume_battery_level=30,
        limit_grid_import=True,
        preserve_home_battery=False,
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
            )
        },
        _settings={"veh-1": settings},
    )

    plan = method(
        types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True),
        _solve_timestamps(),
    )[0]

    battery_slots = [
        index
        for index, source in enumerate(plan.window_source)
        if source == "home_battery"
    ]
    assert warnings == []
    assert battery_slots
    assert all(plan.max_power_kw[index] > 0 for index in battery_slots)
    assert all(plan.allow_battery[index] for index in battery_slots)
    assert not any(plan.allow_grid[index] for index in battery_slots)


@pytest.mark.parametrize("decision", ["away", "unplugged"])
def test_unavailable_vehicle_keeps_future_demand_but_zeros_current_slot(
    build_ev_charge_plan,
    decision,
):
    method, holder, warnings = build_ev_charge_plan
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=7.0,
        windows=[
            types.SimpleNamespace(
                start_time="2026-08-20T06:00:00+08:00",
                end_time="2026-08-20T10:00:00+08:00",
                source="grid_offpeak",
                estimated_power_kw=7.0,
            )
        ],
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=240,
        phases=1,
        min_charge_amps=6,
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
                last_decision=decision,
            )
        },
        _settings={"veh-1": settings},
    )

    plan = method(
        types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), _solve_timestamps()
    )[0]

    assert warnings == []
    assert plan.max_power_kw[0] == 0.0
    assert plan.max_power_kw[1] > 0.0
    assert plan.window_source[0] == "unavailable_now"


def test_reconciliation_keeps_the_planned_ev_draw(optimizer_module):
    """The published schedule is the reconciled one, so it must keep the car.

    ``reconcile_result_with_schedule`` restamps every action so the emitted
    plan matches physical dispatch, and the coordinator publishes *that*
    schedule. Rebuilding ``ScheduleAction`` there without ``ev_charge_w``
    zeroed the draw the LP had just solved. Since the load overlay is
    deliberately blanked whenever the LP co-optimizes the car, the plan was
    then left with no EV load from either source.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    result = optimizer.optimize(**kwargs, ev_plan=_ev_plan(optimizer_module))
    solved_ev_kwh = sum(ev_kw for _battery_kw, ev_kw in _flows(result))
    assert solved_ev_kwh > 1.0, "LP did not plan any EV charging to begin with"

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    reconciled_ev_kwh = sum(
        (action.ev_charge_w or 0.0) / 1000.0
        for action in reconciled.schedule.actions
    )
    assert reconciled_ev_kwh == pytest.approx(solved_ev_kwh, abs=0.05)
    reconciled_source_kwh = sum(
        sum(series)
        for series in reconciled.ev_source_by_vehicle_w["car"].values()
    ) / 1000.0
    assert reconciled_source_kwh == pytest.approx(reconciled_ev_kwh, abs=0.05)


def test_the_infeasible_hold_still_plans_for_the_car(optimizer_module):
    """The self-consumption fallback must not lose the EV the way the LP path did.

    The coordinator blanks its EV load overlay whenever it passes an
    ``ev_plan``, so a fallback that ignores the plan emits a schedule with no
    EV demand at all — the same blind spot, reached by a different route. The
    hold has no ``ev_charge`` variable, so it takes the greedy path's
    conservative assumption instead: the car's as-soon-as-possible draw.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    plan = _ev_plan(optimizer_module)

    hold = optimizer._solve_self_consumption_hold(
        len(kwargs["import_prices"]),
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        ev_plan=plan,
    )

    planned_ev_kwh = sum(
        (action.ev_charge_w or 0.0) / 1000.0
        for action in hold.schedule.actions
    )
    assert planned_ev_kwh == pytest.approx(plan.energy_needed_kwh, abs=0.05)
    assert sum(hold.ev_charge_by_vehicle_w["car"]) / 1000.0 == pytest.approx(
        plan.energy_needed_kwh, abs=0.05
    )
    source_kwh = sum(
        sum(series)
        for series in hold.ev_source_by_vehicle_w["car"].values()
    ) / 1000.0
    assert source_kwh == pytest.approx(plan.energy_needed_kwh, abs=0.05)


@pytest.mark.parametrize("fallback", ["hold", "greedy"])
def test_fallback_source_reporting_never_uses_a_policy_blocked_source(
    optimizer_module,
    fallback,
):
    """Fallback diagnostics retain the policy allocation, even with surplus."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["solar_forecast"] = [8.0] * 8
    plan = _ev_plan(
        optimizer_module,
        allow_grid=(True,) * 8,
        allow_solar=(False,) * 8,
        allow_battery=(False,) * 8,
    )
    method = (
        optimizer._solve_self_consumption_hold
        if fallback == "hold"
        else optimizer._solve_greedy
    )

    result = method(
        len(kwargs["import_prices"]),
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        ev_plan=plan,
    )

    result = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    assert sum(result.ev_charge_by_vehicle_w["car"]) / 1000.0 == pytest.approx(
        plan.energy_needed_kwh,
        abs=0.05,
    )
    assert max(result.ev_source_by_vehicle_w["car"]["solar"]) < 1.0
    assert max(result.ev_source_by_vehicle_w["car"]["battery"]) < 1.0
    assert sum(result.ev_source_by_vehicle_w["car"]["grid"]) / 1000.0 == pytest.approx(
        plan.energy_needed_kwh,
        abs=0.05,
    )


def test_fallback_honours_minimum_start_soc_for_new_but_not_active_session(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20

    def _hold(initially_charging):
        return optimizer._solve_self_consumption_hold(
            len(kwargs["import_prices"]),
            kwargs["import_prices"],
            kwargs["export_prices"],
            kwargs["solar_forecast"],
            kwargs["load_forecast"],
            kwargs["current_soc"],
            "cost",
            schedule_timestamps=kwargs["schedule_timestamps"],
            ev_plan=_ev_plan(
                optimizer_module,
                min_start_soc=(0.30,) * 8,
                initially_charging=initially_charging,
            ),
        )

    blocked = _hold(False)
    continuing = _hold(True)

    assert sum(action.ev_charge_w for action in blocked.schedule.actions) < 1.0
    assert sum(action.ev_charge_w for action in continuing.schedule.actions) / 1000.0 == pytest.approx(
        14.0, abs=0.05
    )


def test_the_infeasible_hold_is_unchanged_without_a_car(optimizer_module):
    """No EV plan must leave the fallback's dispatch exactly as it was."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    hold = optimizer._solve_self_consumption_hold(
        len(kwargs["import_prices"]),
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
    )

    assert all(
        (action.ev_charge_w or 0.0) == 0.0 for action in hold.schedule.actions
    )


def _staged_plans(module, n):
    """Two cars: one leaving early, one with no deadline at all.

    Modeled on a real two-Tesla site — a car due at 06:00 and a second car
    with no departure time, on a tariff whose free window opens at 10:00.
    """
    from power_sync.optimization.ev_load_plan import combine_ev_charge_plans

    leaves_early = module.EVChargePlan(
        vehicle_id="leaves_at_slot_10",
        max_power_kw=tuple(7.36 if i <= 10 else 0.0 for i in range(n)),
        energy_needed_kwh=32.9,
        charge_efficiency=0.9,
    )
    stays_all_day = module.EVChargePlan(
        vehicle_id="no_deadline",
        max_power_kw=(7.36,) * n,
        energy_needed_kwh=7.6,
        charge_efficiency=0.9,
    )
    return combine_ev_charge_plans([leaves_early, stays_all_day], n)


def _staged_kwargs(n=24):
    """Overnight at 31c to slot 10, a free window at slots 15-18, 51c otherwise."""
    start = datetime(2026, 8, 20, 19, 0, tzinfo=timezone.utc)
    prices = [
        0.31 if i <= 10 else (0.0 if 15 <= i <= 18 else 0.51)
        for i in range(n)
    ]
    return {
        "import_prices": prices,
        "export_prices": [0.05] * n,
        "solar_forecast": [0.0] * n,
        "load_forecast": [0.5] * n,
        "current_soc": 0.50,
        "schedule_timestamps": [start + timedelta(hours=i) for i in range(n)],
        "allow_grid_charge": True,
    }


def _staged_optimizer(module, n):
    return module.BatteryOptimizer(
        capacity_wh=40_000,
        max_charge_w=14_700,
        max_discharge_w=10_000,
        max_grid_import_w=16_100,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=n,
    )


def test_combining_vehicles_keeps_each_ones_deadline(optimizer_module):
    """Summing two cars into one energy figure must not erase the earlier one.

    The aggregate is one block against one import limit, but the earlier car's
    deadline is a real constraint on *when* part of that block has to land.
    Without staging, the solver satisfied the whole 40.5 kWh total by parking
    most of it in the free window — which the 06:00 car cannot reach — and the
    plan showed it charging in a window it would already have left.
    """
    n = 24
    optimizer = _staged_optimizer(optimizer_module, n)

    result = optimizer.optimize(
        **_staged_kwargs(n),
        ev_plan=_staged_plans(optimizer_module, n),
    )

    assert result.feasible
    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    # Grid-side kWh, so compare against the early car's need grossed up for
    # charge efficiency: 32.9 / 0.9.
    before_deadline_kwh = sum(ev_kw[:11])
    assert before_deadline_kwh >= 32.9 / 0.9 - 0.05

    # The car with no deadline should still take the free window rather than
    # buying its energy at 31c overnight alongside the other one.
    free_window_kwh = sum(ev_kw[15:19])
    assert free_window_kwh >= 7.6 / 0.9 - 0.05


def test_a_single_vehicle_still_gets_exactly_one_stage(optimizer_module):
    """One car must produce the pre-staging model unchanged."""
    plan = _ev_plan(optimizer_module)

    assert plan.staged_requirements == ((7, 14.0),)


def test_combined_stages_are_cumulative(optimizer_module):
    """Each stage carries everything owed by then, not just that car's share."""
    combined = _staged_plans(optimizer_module, 24)

    assert combined.staged_requirements == ((10, 32.9), (23, 40.5))


def _conservation_errors(result, kwargs, n):
    """Per-slot power-balance error of the published plan, in kW.

    grid_import - grid_export must equal (house load + EV draw) - solar
    + battery_charge - battery_discharge. The LP enforces exactly this
    balance, so any residual is introduced by post-solve rewriting.
    """
    errors = []
    actions = result.schedule.actions
    grid_import = [w / 1000.0 for w in (result.grid_import_w or [0] * n)]
    grid_export = [w / 1000.0 for w in (result.grid_export_w or [0] * n)]
    for t in range(n):
        action = actions[t]
        lhs = grid_import[t] - grid_export[t]
        rhs = (
            kwargs["load_forecast"][t]
            + action.ev_charge_w / 1000.0
            - kwargs["solar_forecast"][t]
            + action.battery_charge_w / 1000.0
            - action.battery_discharge_w / 1000.0
        )
        errors.append(lhs - rhs)
    return errors


def test_published_flows_conserve_energy_with_the_car(optimizer_module):
    """The reconciled plan must balance with the EV it says it planned.

    Post-solve passes recomputed grid flows, SOC and costs from
    (solar, load) alone while the car's draw sat on the very actions they
    were rewriting — so the published plan described a house with no car:
    grid import missing the EV, and a battery serving the car clipped back
    to house-only discharge with a flat SOC.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    result = optimizer.optimize(**kwargs, ev_plan=_ev_plan(optimizer_module))
    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    ev_kwh = sum(
        a.ev_charge_w / 1000.0 for a in reconciled.schedule.actions
    )
    assert ev_kwh > 1.0, "no EV draw survived reconciliation"
    errors = _conservation_errors(reconciled, kwargs, 8)
    worst = max(abs(e) for e in errors)
    assert worst < 0.05, f"power balance broken by {worst:.2f} kW: {errors}"


def test_battery_serving_the_car_keeps_its_discharge_and_soc(optimizer_module):
    """A battery discharging into the car must not be clipped to house load.

    Expensive grid all horizon and a nearly full battery: the LP serves the
    car from the pack. In self-consumption the inverter physically does
    exactly that — the car is home load. Reconciliation capped natural
    discharge at (house - solar), erasing the car's share and restamping a
    flat SOC over a battery that will really be draining hard.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs(cheap_slots=())          # every slot expensive
    plan = _ev_plan(optimizer_module, energy_needed_kwh=10.0)

    result = optimizer.optimize(**kwargs, ev_plan=plan)
    # Re-solve context: battery starts high so discharge is the cheap source.
    kwargs["current_soc"] = 0.90
    result = optimizer.optimize(**kwargs, ev_plan=plan)
    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    actions = reconciled.schedule.actions
    ev_kwh = sum(a.ev_charge_w / 1000.0 for a in actions)
    assert ev_kwh > 1.0
    supplied_kwh = sum(
        a.battery_discharge_w / 1000.0 for a in actions
    ) + sum((w or 0.0) / 1000.0 for w in (reconciled.grid_import_w or []))
    house_kwh = sum(kwargs["load_forecast"])
    # Whoever supplies it, the car's energy has to come from somewhere.
    assert supplied_kwh >= house_kwh + ev_kwh - 0.1
    # And the SOC trajectory must reflect the drain, not a house-only hold.
    socs = [a.soc for a in actions if a.soc is not None]
    discharged_kwh = sum(a.battery_discharge_w / 1000.0 for a in actions)
    if discharged_kwh > 1.0:
        expected_drop = discharged_kwh / 0.95 / 40.0
        assert socs[0] - socs[-1] >= expected_drop * 0.8


def _fallback_conservation(result, kwargs, n):
    """Conservation check for fallback paths, from the result's own flows."""
    errors = []
    actions = result.schedule.actions
    for t in range(n):
        action = actions[t]
        lhs = (result.grid_import_w[t] - result.grid_export_w[t]) / 1000.0
        rhs = (
            kwargs["load_forecast"][t]
            + action.ev_charge_w / 1000.0
            - kwargs["solar_forecast"][t]
            + action.battery_charge_w / 1000.0
            - action.battery_discharge_w / 1000.0
        )
        errors.append(lhs - rhs)
    return errors


def test_the_greedy_fallback_balances_and_does_not_double_count(
    optimizer_module,
):
    """Greedy folds the car into its placement load AND stamps ev_charge_w.

    Once downstream physics re-adds the stamped draw, greedy must hand those
    passes house-only load — otherwise the car is counted twice and the
    fallback's grid flows inflate by the whole EV draw.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    result = optimizer._solve_greedy(
        8,
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        allow_grid_charge=True,
        ev_plan=_ev_plan(optimizer_module),
    )

    assert sum(a.ev_charge_w for a in result.schedule.actions) > 0
    errors = _fallback_conservation(result, kwargs, 8)
    worst = max(abs(e) for e in errors)
    assert worst < 0.05, f"greedy balance broken by {worst:.2f} kW: {errors}"


def test_the_hold_fallback_balances_with_the_car(optimizer_module):
    """Same invariant for the infeasible-solve hold."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    hold = optimizer._solve_self_consumption_hold(
        8,
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        ev_plan=_ev_plan(optimizer_module),
    )

    assert sum(a.ev_charge_w for a in hold.schedule.actions) > 0
    errors = _fallback_conservation(hold, kwargs, 8)
    worst = max(abs(e) for e in errors)
    assert worst < 0.05, f"hold balance broken by {worst:.2f} kW: {errors}"


def test_per_vehicle_plans_cannot_stack_one_cars_slot_to_double_rate(
    optimizer_module,
):
    """The dashboard showed 14.7 kW EV charging — two chargers' capability
    stacked into slots where only one car would really draw.

    An aggregate block summed both cars' 7.36 kW envelopes, so the solver
    could place 14.72 kW overnight: TESSY charging toward its deadline plus
    W3's energy pushed through a second charger the runtime would never
    start (its own plan holds it for the free window). Per-vehicle variables
    cap each car at its own charger and pin each car's energy to its own
    series.
    """
    n = 24
    optimizer = _staged_optimizer(optimizer_module, n)
    kwargs = _staged_kwargs(n)

    tessy = optimizer_module.EVChargePlan(
        vehicle_id="TESSY",
        max_power_kw=tuple(7.36 if i <= 10 else 0.0 for i in range(n)),
        energy_needed_kwh=32.9,
        charge_efficiency=0.9,
    )
    w3 = optimizer_module.EVChargePlan(
        vehicle_id="W3RT1E",
        max_power_kw=(7.36,) * n,
        energy_needed_kwh=7.6,
        charge_efficiency=0.9,
    )

    result = optimizer.optimize(**kwargs, ev_plan=[tessy, w3])
    assert result.feasible

    by_vehicle = result.ev_charge_by_vehicle_w
    assert set(by_vehicle) == {"TESSY", "W3RT1E"}

    # Each car is capped at its own charger, every slot.
    for vehicle_id, series in by_vehicle.items():
        assert max(series) <= 7.36 * 1000 + 1, f"{vehicle_id} over its charger"

    # TESSY's own charger delivers TESSY's own energy before its deadline.
    tessy_kwh = sum(by_vehicle["TESSY"][:11]) / 1000.0 * 0.9
    assert tessy_kwh == pytest.approx(32.9, abs=0.1)
    assert max(by_vehicle["TESSY"][11:], default=0.0) == 0.0

    # W3 takes the free window instead of riding TESSY's overnight slots at
    # 31c — so overnight never exceeds one charger. This is the 14 kW fix.
    total = [
        (by_vehicle["TESSY"][i] + by_vehicle["W3RT1E"][i]) / 1000.0
        for i in range(n)
    ]
    assert max(total[:11]) <= 7.36 + 0.01, f"overnight stacked: {total[:11]}"
    w3_free_kwh = sum(by_vehicle["W3RT1E"][15:19]) / 1000.0 * 0.9
    assert w3_free_kwh == pytest.approx(7.6, abs=0.1)

    # The stamped total still matches the per-vehicle sum.
    stamped = [a.ev_charge_w for a in result.schedule.actions]
    for i in range(n):
        assert stamped[i] == pytest.approx(
            by_vehicle["TESSY"][i] + by_vehicle["W3RT1E"][i], abs=1.0
        )


def test_schedule_api_serializes_ev_load_before_flow_derivations(
    optimizer_module,
):
    schedule = optimizer_module.OptimizationSchedule(
        actions=[
            optimizer_module.ScheduleAction(
                timestamp=datetime(2026, 8, 21, 1, 30, tzinfo=timezone.utc),
                action="self_consumption",
                power_w=375.0,
                battery_discharge_w=375.0,
                ev_charge_w=7360.0,
            )
        ],
        predicted_cost=0.0,
        predicted_savings=0.0,
    )

    assert schedule.to_api_response()["ev_charging_w"] == [7360.0]


@pytest.mark.parametrize('solver', ['lp','greedy'])
def test_native_zero_import_limit_is_not_user_zero_as_unset(optimizer_module,solver):
    optimizer=_optimizer(optimizer_module)
    optimizer.update_config(max_grid_import_w=0, strict_grid_import_limit=True)
    assert optimizer.max_grid_import_w==0
    assert optimizer.max_grid_import_kw==0
    kwargs=_kwargs()
    kwargs['load_forecast']=[0]*8
    if solver=='lp':
        result=optimizer.optimize(**kwargs)
    else:
        result=optimizer._solve_greedy(8,kwargs['import_prices'],kwargs['export_prices'],
            kwargs['solar_forecast'],kwargs['load_forecast'],kwargs['current_soc'],
            'cost',schedule_timestamps=kwargs['schedule_timestamps'])
    assert result.feasible
    assert all(a.battery_charge_w==0 for a in result.schedule.actions)
    optimizer.update_config(max_grid_import_w=0)
    assert optimizer.max_grid_import_w is None


def test_disabling_ev_integration_excludes_cached_smart_schedule_demand(
    build_ev_charge_plan,
):
    method, holder, warnings = build_ev_charge_plan
    holder["executor"] = _ev_executor("2026-08-20T15:00:00")
    coordinator = types.SimpleNamespace(
        config_entry=_ENTRY, _ev_integration_enabled=True,
    )
    timestamps = _solve_timestamps()

    assert len(method(coordinator, timestamps)) == 1
    coordinator._ev_integration_enabled = False
    assert method(coordinator, timestamps) is None
    # Turning battery-plan inclusion off must leave the EV's own plan intact.
    assert holder["executor"]._state["veh-1"].current_plan.energy_needed_kwh == 13.75
    coordinator._ev_integration_enabled = True
    assert len(method(coordinator, timestamps)) == 1
    assert warnings == []


@pytest.mark.parametrize('later_cheap,preserve', [(False, False), (True, False), (False, True)])
def test_historical_commute_reaches_real_handoff_and_economic_solver(
    optimizer_module, build_ev_charge_plan, later_cheap, preserve,
):
    import importlib.util
    path = COMPONENT_ROOT / 'optimization/ev_history.py'
    spec = importlib.util.spec_from_file_location('commute_history_probe', path)
    history = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = history
    spec.loader.exec_module(history)
    now = _NOW.replace(hour=10, minute=0)
    observations = []
    for week in (1, 2, 3):
        day = now - timedelta(weeks=week)
        observations.extend([
            history.EVHistoryPoint(day.replace(hour=8), 75, False),
            history.EVHistoryPoint(day.replace(hour=16), 60, True),
        ])
    forecast = history.forecast_arrival(observations, now=now, current_soc=75, home=False)
    assert forecast.soc == 60
    method, holder, warnings = build_ev_charge_plan
    executor = _ev_executor(now.replace(hour=23, minute=59).isoformat())
    holder['executor'] = executor
    executor._state['veh-1'].last_decision = 'away'
    executor._settings['veh-1'].preserve_home_battery = preserve
    start = forecast.arrival
    deadline = now.replace(hour=23, minute=59)
    ac_kwh = (80 - forecast.soc) / 100 * 45 / .9
    projected = types.SimpleNamespace(
        target_time=deadline.isoformat(), energy_needed_kwh=ac_kwh,
        windows=[types.SimpleNamespace(start_time=start.isoformat(), end_time=deadline.isoformat(),
            source='grid_offpeak', estimated_power_kw=7.2, price_cents_kwh=45)],
    )
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True,
        _use_historical_ev_data=True, _historical_ev_plans={'veh-1': projected})
    times = [now + timedelta(minutes=30*i) for i in range(28)]
    plans = method(coordinator, times)
    assert warnings == []
    assert len(plans) == 1 and plans[0].forecast_only
    assert plans[0].energy_needed_kwh == pytest.approx(10)
    assert plans[0].max_power_kw[:12] == (0,) * 12
    assert executor._state['veh-1'].current_plan.energy_needed_kwh == 13.75
    optimizer = optimizer_module.BatteryOptimizer(capacity_wh=15000,
        max_charge_w=5000, max_discharge_w=5000, max_grid_import_w=12000,
        backup_reserve=.05, interval_minutes=30, horizon_hours=14)
    prices = [.08 if stamp.hour < 14 else .05 if later_cheap and stamp.hour >= 22 else .45
              for stamp in times]
    result = optimizer.optimize(import_prices=prices, export_prices=[0]*28,
        solar_forecast=[0]*28, load_forecast=[0]*28, current_soc=.05,
        schedule_timestamps=times, ev_plan=plans)
    assert result.feasible
    ev = result.ev_charge_by_vehicle_w['veh-1']
    assert sum(ev[:12]) == pytest.approx(0, abs=.001)
    assert sum(ev) * .5 / 1000 == pytest.approx(10, abs=.01)
    early_charge = sum(a.battery_charge_w for a in result.schedule.actions[:8]) * .5 / 1000
    if not later_cheap and not preserve:
        assert early_charge > 9
    elif later_cheap:
        assert early_charge < .01
    else:
        # Terminal inventory valuation may still buy energy for later house
        # use; Preserve Home Battery must prevent its use by the EV.
        assert sum(result.ev_source_by_vehicle_w["veh-1"]["battery"]) < .01
    # A return retires the estimate. Rebuilding from the unchanged live state
    # must immediately recover the actual demand and executable provenance.
    coordinator._historical_ev_plans = {}
    live = method(coordinator, times)
    assert not live[0].forecast_only
    assert live[0].energy_needed_kwh == 13.75


def test_away_car_with_no_expected_return_adds_no_home_demand(build_ev_charge_plan):
    """2026-11-28: a car hours away kept its whole plan in tonight's battery plan."""
    ev_return = importlib.import_module("power_sync.optimization.ev_return")
    method, holder, warnings = build_ev_charge_plan
    deadline = _NOW + timedelta(hours=13)
    executor = _ev_executor(deadline.isoformat())
    holder["executor"] = executor
    times = _solve_timestamps(28)
    away = ev_return.EVReturnDecision(True, False, "no_return_evidence", "away")
    coordinator = types.SimpleNamespace(
        config_entry=_ENTRY, _ev_integration_enabled=True,
        _ev_return_decisions={"veh-1": away})
    assert not method(coordinator, times)

    # Navigating home: demand comes from the detached return plan only.
    arrival = _NOW + timedelta(hours=3)
    nav = ev_return.EVReturnDecision(
        True, True, "navigation", "home",
        arrival=ev_return.EVReturnArrival(arrival, 40.0, "navigation"))
    returning = types.SimpleNamespace(
        target_time=deadline.isoformat(), energy_needed_kwh=20.0,
        windows=[types.SimpleNamespace(start_time=arrival.isoformat(),
                                       end_time=deadline.isoformat(), source="grid_offpeak",
                                       estimated_power_kw=7.2, price_cents_kwh=20)])
    coordinator._ev_return_decisions = {"veh-1": nav}
    coordinator._ev_return_plans = {"veh-1": returning}
    plans = method(coordinator, times)
    assert warnings == []
    assert len(plans) == 1 and plans[0].forecast_only
    assert plans[0].energy_needed_kwh == pytest.approx(20.0)
    assert plans[0].max_power_kw[:6] == (0,) * 6

    # Home again (no decision): the live plan is back and executable.
    coordinator._ev_return_decisions = {}
    live = method(coordinator, times)
    assert len(live) == 1 and not live[0].forecast_only
    assert live[0].energy_needed_kwh == pytest.approx(13.75)


# --- The plan must count the drain the home battery really takes -------------
#
# Live 2026-12-03 (GloBird, 55.9 kWh Powerwall): TESSY's Smart Schedule grid
# window at 02:45-05:00 was planned grid-only because the car had no battery
# floor, no grid limit and no Preserve Home Battery. Nothing stopped the
# Powerwall discharging into the car, so the plan counted ~16 kWh the car would
# take as spare. It exported that at 8c in the evening and the battery ran empty
# under the car overnight, buying it back at 31c. Every battery goal did this.


@pytest.mark.parametrize("preserve", [False, True])
def test_grid_window_lets_battery_serve_car_unless_preserved(
    build_ev_charge_plan, preserve,
):
    method, holder, warnings = build_ev_charge_plan
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=7.0,
        priority="time_critical",
        max_grid_price_cents=31.0,
        windows=[
            types.SimpleNamespace(
                start_time="2026-08-20T06:00:00+08:00",
                end_time="2026-08-20T10:00:00+08:00",
                source="grid_peak",
                estimated_power_kw=7.36,
                price_cents_kwh=31.0,
            )
        ],
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=230,
        phases=1,
        min_charge_amps=1,
        max_grid_price_cents=31.0,
        priority="time_critical",
        consume_battery_level=0,
        limit_grid_import=False,
        preserve_home_battery=preserve,
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan, is_charging=False,
            )
        },
        _settings={"veh-1": settings},
    )

    plan = method(
        types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True),
        _solve_timestamps(),
    )[0]

    grid_slots = [
        index for index, source in enumerate(plan.window_source)
        if source == "grid_peak"
    ]
    assert grid_slots
    assert all(plan.allow_grid[index] for index in grid_slots)
    assert all(plan.allow_battery[index] is (not preserve) for index in grid_slots)


_BRISBANE = timezone(timedelta(hours=10))


def _evening_case(
    optimizer_module, *, battery_serves_car, goal, calibration, with_stats=False,
):
    """Thursday 16:00 -> Friday 16:00, hourly, at 100% before the 8c export."""
    n = 24
    start = datetime(2026, 12, 3, 16, 0, tzinfo=_BRISBANE)
    timestamps = [start + timedelta(hours=i) for i in range(n)]

    def buy(hour):
        if hour < 10:
            return 0.31
        if hour < 14:
            return 0.0
        if hour < 18:
            return 0.31
        if hour < 21:
            return 0.51
        return 0.31

    import_prices = [buy(t.hour) for t in timestamps]
    export_prices = [0.08 if 16 <= t.hour < 23 else 0.0 for t in timestamps]
    solar = [
        (2.0 if t.hour == 16 else 0.8 if t.hour == 17 else 0.0)
        if t.day == 3 else (12.0 if 8 <= t.hour < 16 else 0.0)
        for t in timestamps
    ]
    house = [1.8] * n
    # TESSY's grid window 02:00-05:00 Friday.
    window = tuple(t.day == 4 and 2 <= t.hour < 5 for t in timestamps)
    car = optimizer_module.EVChargePlan(
        vehicle_id="TESSY",
        max_power_kw=tuple(7.36 if w else 0.0 for w in window),
        energy_needed_kwh=16.5,
        charge_efficiency=1.0,
        allow_grid=window,
        allow_solar=window,
        allow_battery=tuple(w and battery_serves_car for w in window),
        window_source=tuple("grid_peak" if w else "" for w in window),
    )
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=55_900,
        max_charge_w=15_700,
        max_discharge_w=13_273,
        backup_reserve=0.10,
        interval_minutes=60,
        horizon_hours=n,
    )
    kwargs = dict(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=solar,
        load_forecast=house,
        current_soc=1.0,
        allow_battery_export=[price > 0 for price in export_prices],
        schedule_timestamps=timestamps,
        ev_plan=car,
    )
    if calibration:
        ceiling = [None] * n
        ceiling[12] = 0.10  # end of 04:00-05:00 Friday
        floor = [None] * n
        floor[21] = 1.0  # full by 14:00 Friday
        kwargs.update(soc_ceiling_slots=ceiling, soc_floor_slots=floor)
    if goal == "cost_neutral":
        day_ids = [t.date().isoformat() for t in timestamps]
        days = sorted(set(day_ids))
        # Thursday carries a large morning import still to recover.
        caps = {days[0]: 15.8, days[1]: 6.0}
        kwargs["cost_neutral_plan"] = optimizer_module.CostNeutralPlan(
            day_ids=day_ids,
            earnings_caps_by_day=caps,
            forecast_import_costs_by_day={day: 0.0 for day in days},
            fixed_cost_allowances_by_day=dict(caps),
            current_day=days[0],
            timezone="Australia/Brisbane",
            settlement_import_prices=list(import_prices),
            settlement_export_prices=list(export_prices),
            forecast_natural_export_earnings_by_day={day: 0.0 for day in days},
        )
    elif goal == "profit_max":
        kwargs["profit_max_solar_export_slots"] = [
            solar[i] > house[i] and export_prices[i] > 0 for i in range(n)
        ]
    result = optimizer.optimize(**kwargs)
    assert result.feasible
    thursday = [i for i, t in enumerate(timestamps) if t.day == 3]
    before_free = [i for i, t in enumerate(timestamps) if t.day == 4 and t.hour < 10]
    exported_kwh = sum(result.battery_to_grid_w[i] for i in thursday) / 1000
    bought_back_kwh = sum(result.grid_import_w[i] for i in before_free) / 1000
    if with_stats:
        return exported_kwh, bought_back_kwh, result.lp_stats
    return exported_kwh, bought_back_kwh


@pytest.mark.parametrize("calibration", [False, True])
@pytest.mark.parametrize("goal", ["standard", "cost_neutral", "profit_max"])
def test_battery_never_exports_at_8c_what_the_car_buys_back_at_31c(
    optimizer_module, goal, calibration,
):
    exported, bought_back = _evening_case(
        optimizer_module, battery_serves_car=True, goal=goal, calibration=calibration,
    )
    # The battery covers the house and the car overnight; anything it exports
    # in the evening is genuinely spare, so nothing is bought back at 31c.
    assert bought_back < 0.5, (exported, bought_back)

    old_exported, old_bought_back = _evening_case(
        optimizer_module, battery_serves_car=False, goal=goal, calibration=calibration,
    )
    # The old grid-only model sold the car's energy at 8c and bought it back.
    assert old_bought_back > 10.0
    assert old_exported > exported + 10.0


def test_plan_flags_battery_export_it_buys_back(optimizer_module):
    """The post-solve check names the grid-only mismatch and is quiet once fixed."""
    _, _, old_stats = _evening_case(
        optimizer_module, battery_serves_car=False, goal="standard",
        calibration=False, with_stats=True,
    )
    _, _, new_stats = _evening_case(
        optimizer_module, battery_serves_car=True, goal="standard",
        calibration=False, with_stats=True,
    )
    assert old_stats["export_bought_back_kwh"] > 10.0
    assert old_stats["export_bought_back_cost"] > 2.0
    assert new_stats["export_bought_back_kwh"] < 0.5


# --- The optimiser decides whether the battery feeds a grid-charging car -----
#
# Ticket 477 (GoodWe, Nord Pool): the car's cheap night grid window drained the
# home battery, which the house then needed in the dearer morning. The plan now
# holds the battery while the car charges when its energy is worth more later,
# and otherwise lets it serve the car first, as self-consumption really does.

_CET = timezone(timedelta(hours=1))


def _night_window_case(
    optimizer_module,
    prices,
    *,
    disable_idle=False,
    preserve=False,
    soc=0.8,
    max_grid_import_w=None,
):
    n = len(prices)
    start = datetime(2026, 12, 5, 0, 0, tzinfo=_CET)
    timestamps = [start + timedelta(hours=i) for i in range(n)]
    window = tuple(i < 4 for i in range(n))
    car = optimizer_module.EVChargePlan(
        vehicle_id="car",
        max_power_kw=tuple(7.0 if w else 0.0 for w in window),
        energy_needed_kwh=20.0,
        charge_efficiency=1.0,
        allow_grid=window,
        allow_solar=window,
        allow_battery=tuple(w and not preserve for w in window),
        preserve_home_battery=tuple(w and preserve for w in window),
        window_source=tuple("grid_cheapest" if w else "" for w in window),
    )
    extra = {}
    if max_grid_import_w is not None:
        extra["max_grid_import_w"] = max_grid_import_w
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        backup_reserve=0.10,
        interval_minutes=60,
        horizon_hours=n,
        **extra,
    )
    result = optimizer.optimize(
        import_prices=prices,
        export_prices=[0.0] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[1.0] * n,
        current_soc=soc,
        schedule_timestamps=timestamps,
        ev_plan=car,
        disable_idle=disable_idle,
    )
    assert result.feasible
    return result


def _held(result, optimizer_module, slots):
    return [
        result.schedule.actions[i].action == "idle"
        and result.schedule.actions[i].reason
        == optimizer_module.EV_GRID_BATTERY_HOLD_REASON
        for i in slots
    ]


_NIGHT_THEN_DEAR_MORNING = [0.05] * 4 + [0.20] * 2 + [0.40] * 6 + [0.20] * 12


def test_cheap_window_holds_battery_for_dearer_morning(optimizer_module):
    result = _night_window_case(optimizer_module, _NIGHT_THEN_DEAR_MORNING)
    window = range(4)
    actions = [(a.action, a.reason) for a in result.schedule.actions[:6]]
    held = _held(result, optimizer_module, window)
    # Every window slot keeps the battery for later: held, or even topped up
    # from the 5c grid. None lets it feed the car.
    assert all(
        held[i] or result.schedule.actions[i].action == "charge" for i in window
    ), actions
    assert sum(held) >= 2, actions
    sources = result.ev_source_by_vehicle_w["car"]
    assert sum(sources["battery"][i] for i in window) < 1.0
    assert sum(sources["grid"][i] for i in window) / 1000 > 19.0
    # The energy kept overnight serves the 40c morning instead.
    morning = range(6, 12)
    assert sum(result.schedule.actions[i].battery_discharge_w for i in morning) / 1000 > 4.0
    assert result.schedule.actions[2].soc >= 0.79


def test_flat_prices_let_battery_help_the_car(optimizer_module):
    result = _night_window_case(optimizer_module, [0.30] * 24)
    window = range(4)
    assert not any(_held(result, optimizer_module, window))
    sources = result.ev_source_by_vehicle_w["car"]
    # Without a hold the battery runs in self-consumption: it spends its
    # usable 7 kWh on the house and the car during the window.
    assert sum(sources["battery"][i] for i in window) / 1000 > 3.0
    discharged = sum(result.schedule.actions[i].battery_discharge_w for i in window)
    assert discharged / 1000 > 6.0


def test_brands_without_a_hold_keep_the_free_source_choice(optimizer_module):
    result = _night_window_case(
        optimizer_module, _NIGHT_THEN_DEAR_MORNING, disable_idle=True
    )
    assert not any(_held(result, optimizer_module, range(24)))


def test_preserve_home_battery_stays_the_hard_never(optimizer_module):
    result = _night_window_case(
        optimizer_module, [0.30] * 24, preserve=True
    )
    assert not any(_held(result, optimizer_module, range(24)))
    sources = result.ev_source_by_vehicle_w["car"]
    assert sum(sources["battery"]) < 1.0


def test_hold_respects_the_site_import_limit(optimizer_module):
    result = _night_window_case(
        optimizer_module, _NIGHT_THEN_DEAR_MORNING, max_grid_import_w=7_500
    )
    assert max(result.grid_import_w) <= 7_500 + 1.0


def test_must_reach_car_uses_home_battery_down_to_reserve_then_grid(optimizer_module):
    """Live 2026-12-27, 7:00 AM: a must-reach car due at 11:00 AM at 31c.

    Solar and the home battery (38%, 20% reserve) supply the car first; paid
    grid fills in only once the battery is at its reserve. Grid is free from
    10:00, when the battery charges instead.
    """
    n = 48
    start = datetime(2026, 12, 27, 7, 0, tzinfo=timezone(timedelta(hours=10)))
    hours = [(7 + i * 0.5) % 24 for i in range(n)]
    window = tuple(i < 8 for i in range(n))
    prices = [0.0 if 10 <= h < 14 else 0.51 if 18 <= h < 21 else 0.31 for h in hours]
    car = optimizer_module.EVChargePlan(
        vehicle_id="car",
        max_power_kw=tuple(7.4 if w else 0.0 for w in window),
        energy_needed_kwh=29.5,
        charge_efficiency=1.0,
        allow_grid=window,
        allow_solar=window,
        allow_battery=window,
        window_source=tuple("grid_peak" if w else "" for w in window),
    )
    result = optimizer_module.BatteryOptimizer(
        capacity_wh=54_000,
        max_charge_w=15_000,
        max_discharge_w=8_100,
        backup_reserve=0.20,
        interval_minutes=30,
        horizon_hours=24,
        max_grid_import_w=14_500,
    ).optimize(
        import_prices=prices,
        export_prices=[0.0] * n,
        solar_forecast=[1.0 if 7 <= h < 17 else 0.0 for h in hours],
        load_forecast=[0.8] * n,
        current_soc=0.38,
        schedule_timestamps=[start + timedelta(minutes=30 * i) for i in range(n)],
        ev_plan=car,
    )
    assert result.feasible
    sources = result.ev_source_by_vehicle_w["car"]
    paid = range(6)
    power = [sum(sources[name][i] for name in sources) for i in paid]
    assert min(power) > 7_000
    soc_before = [0.38] + [a.soc for a in result.schedule.actions]
    for i in paid:
        if sources["grid"][i] > 50:
            # Paid grid only in or after the slot that reaches the reserve.
            assert result.schedule.actions[i].soc <= 0.21, (i, soc_before)
    assert sum(sources["battery"][i] for i in paid) * 0.5 / 1000 > 7.0
    assert min(soc_before[:7]) >= 0.199
