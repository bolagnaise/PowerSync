"""Regressions for optimizer-reserve versus hardware-reserve semantics.

Natural self-consumption may use stored energy down to the known hardware
reserve.  The software optimizer reserve remains the floor for intentional
battery-to-grid export.  These tests deliberately use one-hour slots,
10 kWh capacity, unit efficiency, and no terminal value so the expected
energy and cost arithmetic is exact.
"""

from __future__ import annotations

import importlib
import sys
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
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.schedule_reader",
)


def _install_stubs() -> None:
    ha_root = types.ModuleType("homeassistant")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")
    fixed_now = datetime(2026, 7, 13, 0, 0, tzinfo=timezone.utc)
    ha_dt.now = lambda *args, **kwargs: fixed_now
    ha_dt.utcnow = lambda *args, **kwargs: fixed_now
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
        name: sys.modules.get(name, _SENTINEL) for name in _STUB_MODULE_NAMES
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


def _optimizer(
    module,
    *,
    backup_reserve: float = 0.20,
    hardware_reserve: float | None = 0.10,
    max_charge_w: float = 10_000,
    horizon_hours: int = 4,
):
    return module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=max_charge_w,
        max_discharge_w=10_000,
        efficiency=1.0,
        backup_reserve=backup_reserve,
        hardware_reserve=hardware_reserve,
        interval_minutes=60,
        horizon_hours=horizon_hours,
        terminal_weight=0.0,
    )


def _select_backend(module, monkeypatch, backend: str) -> None:
    if backend == "highs":
        if not module.HIGHS_AVAILABLE:
            pytest.skip("requires HiGHS")
        monkeypatch.setattr(module, "HIGHS_AVAILABLE", True)
    else:
        monkeypatch.setattr(module, "HIGHS_AVAILABLE", False)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_known_hardware_floor_models_natural_self_consumption_below_optimizer_reserve(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Three kWh of load may drain 40% SOC to the 10% hardware floor."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(module, horizon_hours=3)

    result = optimizer.optimize(
        import_prices=[0.50, 0.50, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 1.0, 1.0],
        current_soc=0.40,
        allow_battery_export=[False, False, False],
    )

    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "self_consumption",
        "self_consumption",
    ]
    assert sum(action.battery_discharge_w for action in result.schedule.actions) == pytest.approx(
        3000.0,
        abs=0.1,
    )
    assert result.schedule.actions[-1].soc == pytest.approx(0.10, abs=1e-6)
    assert sum(result.grid_import_w) == pytest.approx(0.0, abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(0.0, abs=0.01)


def test_known_hardware_floor_is_the_lp_energy_bound_even_when_export_is_permitted(
    battery_optimizer_module,
    monkeypatch,
):
    """An export permission mask must not become a global 20% SOC floor."""
    module = battery_optimizer_module
    if not module.HIGHS_AVAILABLE:
        pytest.skip("requires HiGHS")
    captured = {}

    def fake_solve(c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit):
        captured["bounds"] = bounds
        return module._HighsResult(
            x=[0.0] * len(c),
            success=True,
            message="Optimal",
            status=0,
            fun=0.0,
        )

    monkeypatch.setattr(module, "HIGHS_AVAILABLE", True)
    monkeypatch.setattr(module, "_solve_lp_highs", fake_solve)
    optimizer = _optimizer(module, horizon_hours=3)

    result = optimizer.optimize(
        import_prices=[0.50, 0.50, 0.50],
        export_prices=[0.05, 0.05, 0.05],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 1.0, 1.0],
        current_soc=0.40,
        allow_battery_export=[True, True, True],
    )

    period_count = result.lp_stats["period_count"]
    energy_bounds = captured["bounds"][-(period_count + 1) :]
    assert energy_bounds[0] == pytest.approx((4.0, 4.0))
    assert all(lower == pytest.approx(1.0) for lower, _upper in energy_bounds[1:])


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_manual_export_is_fixed_to_hardware_floor_and_later_slots_reoptimize(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Manual export bypasses the optimizer floor, then the horizon stays free."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(module, horizon_hours=3)

    result = optimizer.optimize(
        import_prices=[0.50, 0.10, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 1.0],
        current_soc=0.40,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        manual_control={
            "mode_slots": ["export", None, None],
            "required_charge_kw": [0.0, 0.0, 0.0],
            "required_discharge_kw": [3.0, 0.0, 0.0],
        },
    )

    first = result.schedule.actions[0]
    assert first.action == "export"
    assert first.battery_discharge_w == pytest.approx(3000.0, abs=0.1)
    assert first.soc == pytest.approx(0.10, abs=1e-6)
    assert result.schedule.actions[1].action == "charge"
    assert result.schedule.actions[2].battery_discharge_w == pytest.approx(
        1000.0,
        abs=0.1,
    )


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_manual_charge_is_fixed_when_optimizer_grid_charge_is_disabled(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """An accepted manual charge is modeled even when LP grid charge is off."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        horizon_hours=2,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.50],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False],
        allow_grid_charge=False,
        manual_control={
            "mode_slots": ["charge", None],
            "required_charge_kw": [2.0, 0.0],
            "required_discharge_kw": [0.0, 0.0],
        },
    )

    first = result.schedule.actions[0]
    assert first.action == "charge"
    assert first.battery_charge_w == pytest.approx(2000.0, abs=0.1)
    assert first.soc == pytest.approx(0.30, abs=1e-6)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_intentional_export_stops_at_optimizer_reserve_then_home_reaches_hardware_floor(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Export eight kWh to 20%, then let one kWh of home load reach 10%."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(module, horizon_hours=2)

    result = optimizer.optimize(
        import_prices=[0.40, 0.40],
        export_prices=[0.60, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 1.0],
        current_soc=1.0,
        allow_battery_export=[True, False],
        block_battery_charge=[True, False],
        priority_export_slots=[True, False],
        priority_export_enabled=True,
    )

    assert result.schedule.actions[0].action == "export"
    assert result.grid_export_w[0] == pytest.approx(8000.0, abs=0.1)
    assert result.schedule.actions[0].soc == pytest.approx(0.20, abs=1e-6)
    assert result.schedule.actions[1].action == "self_consumption"
    assert result.schedule.actions[1].battery_discharge_w == pytest.approx(
        1000.0,
        abs=0.1,
    )
    assert result.schedule.actions[1].soc == pytest.approx(0.10, abs=1e-6)
    assert result.schedule.predicted_cost == pytest.approx(-4.80, abs=0.01)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_uneconomic_top_up_is_not_scheduled(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Buying at 55c to avoid later 50c imports must remain uneconomic."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.55, 0.50, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 1.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
    )

    assert all(action.action != "charge" for action in result.schedule.actions)
    assert sum(action.battery_charge_w for action in result.schedule.actions) == pytest.approx(
        0.0,
        abs=0.1,
    )
    assert sum(result.grid_import_w) == pytest.approx(2000.0, abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(1.0, abs=0.01)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_economic_top_up_uses_configured_max_charge_rate(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """One cheap hour at a 1 kW limit adds exactly one kWh, never more."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=1000,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.10, 0.50, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 1.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
    )

    charge_kwh = sum(
        action.battery_charge_w / 1000.0 for action in result.schedule.actions
    )
    assert charge_kwh == pytest.approx(1.0, abs=1e-6)
    assert max(action.battery_charge_w for action in result.schedule.actions) <= 1000.0
    assert result.schedule.actions[0].action == "charge"
    assert sum(result.grid_import_w) == pytest.approx(2000.0, abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(0.60, abs=0.01)


@pytest.mark.parametrize(
    ("backend", "charge_price", "expected_charge_kwh"),
    [
        ("highs", 0.10, 1.0),
        ("greedy", 0.10, 1.0),
        ("highs", 0.55, 0.0),
        ("greedy", 0.55, 0.0),
    ],
)
def test_post_export_top_up_is_an_economic_choice(
    battery_optimizer_module,
    monkeypatch,
    backend,
    charge_price,
    expected_charge_kwh,
):
    """Happy Hour depletion never creates a mandatory recovery charge."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=1000,
        horizon_hours=4,
    )

    result = optimizer.optimize(
        import_prices=[0.70, charge_price, 0.50, 0.50],
        export_prices=[0.60, 0.0, 0.0, 0.0],
        solar_forecast=[0.0] * 4,
        load_forecast=[0.0, 0.0, 1.0, 1.0],
        current_soc=1.0,
        acquisition_cost_kwh=0.10,
        allow_battery_export=[True, False, False, False],
        block_battery_charge=[True, False, False, False],
        priority_export_slots=[True, False, False, False],
        priority_export_enabled=True,
    )

    assert result.schedule.actions[0].action == "export"
    assert result.schedule.actions[0].soc == pytest.approx(0.10, abs=1e-6)
    charge_kwh = sum(
        action.battery_charge_w / 1000.0
        for action in result.schedule.actions
    )
    assert charge_kwh == pytest.approx(expected_charge_kwh, abs=1e-6)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_priority_window_does_not_override_uneconomic_acquisition_cost(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Provider priority is permission, not a synthetic export subsidy."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(module, horizon_hours=2)

    result = optimizer.optimize(
        import_prices=[0.70, 0.70],
        export_prices=[0.60, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 1.0],
        current_soc=1.0,
        acquisition_cost_kwh=0.65,
        allow_battery_export=[True, False],
        block_battery_charge=[True, False],
        priority_export_slots=[True, False],
        priority_export_enabled=True,
    )

    assert result.schedule.actions[0].action != "export"
    assert result.grid_export_w[0] == pytest.approx(0.0, abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_below_acquisition_priority_export_is_paired_to_reachable_recharge(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """One future charge kWh may authorize only one paired export kWh."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=1_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.10, 0.50],
        export_prices=[0.20, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 0.0],
        current_soc=1.0,
        acquisition_cost_kwh=0.50,
        allow_battery_export=[True, False, False],
        block_battery_charge=[True, False, False],
        allow_grid_charge=True,
        priority_export_slots=[True, False, False],
        priority_export_enabled=True,
    )

    assert result.grid_export_w[0] == pytest.approx(1000.0, abs=0.1)
    assert result.schedule.actions[1].battery_charge_w == pytest.approx(
        1000.0, abs=0.1
    )
    assert result.schedule.actions[-1].soc == pytest.approx(1.0, abs=1e-6)
    assert result.schedule.predicted_cost == pytest.approx(-0.10, abs=0.01)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_capped_future_rebate_cannot_fund_unlimited_priority_export(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """A one-kWh future rebate remains quantity-limited in both backends."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=10_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.50, 0.50],
        export_prices=[0.40, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 9.0],
        current_soc=1.0,
        acquisition_cost_kwh=0.50,
        allow_battery_export=[True, False, False],
        block_battery_charge=[True, False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.0, 0.50, 0.0],
        import_bonus_cap_kwh=1.0,
        priority_export_slots=[True, False, False],
        priority_export_enabled=True,
    )

    assert result.grid_export_w[0] == pytest.approx(1000.0, abs=0.1)
    assert result.schedule.actions[1].battery_charge_w == pytest.approx(
        1000.0, abs=0.1
    )
    assert result.grid_import_w[2] == pytest.approx(0.0, abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(-0.40, abs=0.01)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_paired_recharge_obeys_grid_charge_soc_cap(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """No grid-charge headroom means no below-acquisition paired export."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.50,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.10],
        export_prices=[0.20, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 0.0],
        current_soc=1.0,
        acquisition_cost_kwh=0.50,
        allow_battery_export=[True, False],
        block_battery_charge=[True, False],
        allow_grid_charge=True,
        priority_export_slots=[True, False],
        priority_export_enabled=True,
    )

    assert result.grid_export_w[0] == pytest.approx(0.0, abs=0.1)
    assert sum(action.battery_charge_w for action in result.schedule.actions) == (
        pytest.approx(0.0, abs=0.1)
    )


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_unknown_hardware_reserve_falls_back_to_optimizer_reserve(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Without a known hardware floor, 20% remains the conservative floor."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.20,
        hardware_reserve=None,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.50, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 1.0, 1.0],
        current_soc=0.40,
        allow_battery_export=[False, False, False],
    )

    assert min(action.soc for action in result.schedule.actions) >= 0.20 - 1e-6
    assert result.schedule.actions[-1].soc == pytest.approx(0.20, abs=1e-6)
    assert sum(action.battery_discharge_w for action in result.schedule.actions) == pytest.approx(
        2000.0,
        abs=0.1,
    )
    assert sum(result.grid_import_w) == pytest.approx(1000.0, abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(0.50, abs=0.01)


def test_disable_idle_is_modeled_before_future_export(
    battery_optimizer_module,
    monkeypatch,
):
    """No Idle consumes naturally and reduces the later feasible export."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")

    def _solve(disable_idle: bool):
        optimizer = _optimizer(
            module,
            backup_reserve=0.10,
            hardware_reserve=0.10,
            horizon_hours=2,
        )
        return optimizer.optimize(
            import_prices=[0.20, 0.20],
            export_prices=[0.0, 0.80],
            solar_forecast=[0.0, 0.0],
            load_forecast=[1.0, 0.0],
            current_soc=0.30,
            allow_battery_export=[False, True],
            block_battery_charge=[False, True],
            allow_grid_charge=False,
            disable_idle=disable_idle,
        )

    idle_allowed = _solve(False)
    no_idle = _solve(True)

    assert idle_allowed.schedule.actions[0].action == "idle"
    assert idle_allowed.grid_import_w[0] == pytest.approx(1000.0, abs=0.1)
    assert idle_allowed.grid_export_w[1] == pytest.approx(2000.0, abs=0.1)

    assert no_idle.schedule.actions[0].action == "self_consumption"
    assert no_idle.grid_import_w[0] == pytest.approx(0.0, abs=0.1)
    assert no_idle.grid_export_w[1] == pytest.approx(1000.0, abs=0.1)
    assert no_idle.schedule.actions[-1].soc == pytest.approx(0.10, abs=1e-6)
    assert no_idle.schedule.predicted_cost == pytest.approx(-0.80, abs=0.01)
    graph_data = no_idle.schedule.to_api_response()
    assert graph_data["battery_consume_w"][0] == pytest.approx(1000.0, abs=0.1)
    assert graph_data["battery_export_w"][0] == pytest.approx(0.0, abs=0.1)


def test_disable_idle_stays_self_consumption_at_hardware_floor_before_recovery(
    battery_optimizer_module,
    monkeypatch,
):
    """A future charge must not turn floor-bound No Idle slots back into IDLE."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        max_charge_w=5000,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.10, 0.50],
        export_prices=[0.0, 0.0, 1.00],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 0.0, 0.0],
        current_soc=0.05,
        allow_battery_export=[False, False, True],
        block_battery_charge=[False, False, True],
        allow_grid_charge=True,
        grid_charge_allowed=[False, True, False],
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].soc == pytest.approx(0.05, abs=1e-6)
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(0.0)
    assert any(action.action == "charge" for action in result.schedule.actions[1:])


def test_reconcile_result_updates_cost_and_grid_flows_after_final_schedule(
    battery_optimizer_module,
    monkeypatch,
):
    """Post-solve physical schedules have one authoritative flow/cost projection."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(module, horizon_hours=1)
    result = optimizer.optimize(
        import_prices=[0.50],
        export_prices=[0.0],
        solar_forecast=[0.0],
        load_forecast=[1.0],
        current_soc=0.20,
        allow_battery_export=[False],
    )
    action = result.schedule.actions[0]
    action.action = "self_consumption"
    action.battery_discharge_w = 1000.0
    action.battery_charge_w = 0.0
    action.power_w = 1000.0

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[0.50],
        export_prices=[0.0],
        solar=[0.0],
        load=[1.0],
    )

    assert reconciled.grid_import_w == pytest.approx([0.0], abs=0.1)
    assert reconciled.grid_export_w == pytest.approx([0.0], abs=0.1)
    assert reconciled.schedule.predicted_cost == pytest.approx(0.0, abs=0.01)


def test_48_hour_mode_alignment_converges_without_fallback(
    battery_optimizer_module,
    monkeypatch,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=13_500,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=48,
    )
    n = 576

    result = optimizer.optimize(
        import_prices=[0.28] * n,
        export_prices=[0.08] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.7] * n,
        current_soc=0.55,
        allow_battery_export=[False] * n,
    )

    assert result.solver_used == "highs"
    assert result.lp_stats["mode_converged"] is True


def test_mode_projection_matcher_compares_self_use_energy_per_run(
    battery_optimizer_module,
):
    """Projection equivalence uses bounded energy, never raw power samples."""
    module = battery_optimizer_module
    modes = ["self_use", "self_use", "idle", "self_use"]
    slot_hours = 5 / 60

    assert module.BatteryOptimizer._mode_constraints_match(
        modes,
        [1.0, 1.0, 0.0, 1.0],
        modes,
        [1.05, 1.05, 0.0, 1.0],
        slot_hours,
    )
    # Ticket #234's 503-slot self-use run drifted by 17.3 Wh while all command
    # modes remained identical. Reproduce that run shape so the physically
    # equivalent projection converges instead of exhausting the iteration loop.
    ticket_modes = ["self_use"] * 503
    ticket_left = [1.0] * 503
    ticket_right = ticket_left.copy()
    ticket_right[-1] += 0.0173 / slot_hours
    assert module.BatteryOptimizer._mode_constraints_match(
        ticket_modes,
        ticket_left,
        ticket_modes,
        ticket_right,
        slot_hours,
    )
    assert not module.BatteryOptimizer._mode_constraints_match(
        modes,
        [1.0, 1.0, 0.0, 1.0],
        modes,
        [1.13, 1.13, 0.0, 1.0],
        slot_hours,
    )
    assert not module.BatteryOptimizer._mode_constraints_match(
        modes,
        [1.0, 1.0, 0.0, 1.0],
        ["self_use", "idle", "idle", "self_use"],
        [1.0, 1.0, 0.0, 1.0],
        slot_hours,
    )
    # Opposite differences in distinct runs must not cancel horizon-wide.
    assert not module.BatteryOptimizer._mode_constraints_match(
        modes,
        [1.0, 1.0, 0.0, 1.0],
        modes,
        [1.13, 1.13, 0.0, 0.74],
        slot_hours,
    )


def test_two_powerwall_flat_price_hold_survives_mode_projection(
    battery_optimizer_module,
    monkeypatch,
):
    """A true LP hold must remain idle across recurring projected solves."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    n = 144
    optimizer = module.BatteryOptimizer(
        # Aggregate topology matching two Powerwalls from the reported run.
        capacity_wh=27_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=12,
        terminal_weight=0.30,
    )
    kwargs = {
        "import_prices": [0.0885] * 72 + [0.40] * 72,
        "export_prices": [0.0885] * 72 + [0.05] * 72,
        "solar_forecast": [0.0] * n,
        "load_forecast": [0.701] * n,
        "current_soc": 0.50,
        "allow_battery_export": [False] * n,
        "allow_grid_charge": True,
        "disable_idle": False,
    }

    projected_runs = []
    for _ in range(3):
        result = optimizer.optimize(**kwargs)
        projected_runs.append(result)
        actions = result.schedule.actions

        assert result.lp_stats["mode_converged"] is True
        assert result.lp_stats["mode_iterations"] <= module.MODE_PROJECTION_MAX_ITERATIONS
        assert all(action.action == "idle" for action in actions[:54])
        assert all(
            action.battery_discharge_w == pytest.approx(0.0)
            for action in actions[:54]
        )
        assert result.grid_import_w[:54] == pytest.approx(
            [701.0] * 54,
            abs=0.1,
        )
        assert any(action.action == "charge" for action in actions[54:72])

    assert [
        (action.action, action.battery_charge_w, action.battery_discharge_w)
        for action in projected_runs[0].schedule.actions[:72]
    ] == [
        (action.action, action.battery_charge_w, action.battery_discharge_w)
        for action in projected_runs[-1].schedule.actions[:72]
    ]


def test_zero_fit_hold_survives_mode_projection_before_same_price_recharge(
    battery_optimizer_module,
    monkeypatch,
):
    """A zero-FIT hold must not become a lossy natural-use cycle on projection."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=13_500,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=60,
        horizon_hours=12,
        terminal_weight=0.30,
    )

    result = optimizer.optimize(
        import_prices=[0.082] * 4 + [0.33] * 8,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[1.0] * 12,
        current_soc=0.50,
        allow_battery_export=[False] * 12,
        allow_grid_charge=True,
        disable_idle=False,
    )

    actions = result.schedule.actions
    assert result.lp_stats["mode_converged"] is True
    assert [action.action for action in actions[:2]] == ["idle", "idle"]
    assert [action.battery_discharge_w for action in actions[:2]] == pytest.approx(
        [0.0, 0.0]
    )
    assert any(action.action == "charge" for action in actions[2:4])


def test_modest_nonparity_premium_keeps_self_consumption_before_recharge(
    battery_optimizer_module,
):
    """A small import/export spread keeps the existing natural-use mapping."""
    module = battery_optimizer_module
    optimizer = _optimizer(
        module,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        horizon_hours=2,
    )

    schedule = optimizer._build_schedule(
        n=2,
        grid_import=[0.7, 1.7],
        grid_export=[0.0, 0.0],
        battery_charge=[0.0, 1.0],
        battery_discharge=[0.0, 0.0],
        solar=[0.0, 0.0],
        load=[0.7, 0.7],
        soc_0=0.50,
        import_prices=[0.10, 0.10],
        export_prices=[0.11, 0.11],
        allow_grid_charge=True,
        grid_charge_allowed=[True, True],
        disable_idle=False,
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].battery_discharge_w == pytest.approx(700.0)
    assert schedule.actions[1].action == "charge"


def test_parity_hold_ignores_future_free_solar_only_recharge(
    battery_optimizer_module,
):
    """No grid charge means a future free solar charge cannot justify Idle."""
    module = battery_optimizer_module
    optimizer = _optimizer(
        module,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        horizon_hours=2,
    )

    schedule = optimizer._build_schedule(
        n=2,
        grid_import=[0.7, 0.0],
        grid_export=[0.0, 0.0],
        battery_charge=[0.0, 1.3],
        battery_discharge=[0.0, 0.0],
        solar=[0.0, 2.0],
        load=[0.7, 0.7],
        soc_0=0.50,
        import_prices=[0.10, 0.0],
        export_prices=[0.10, 0.0],
        allow_grid_charge=False,
        grid_charge_allowed=[False, False],
        disable_idle=False,
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].battery_discharge_w == pytest.approx(700.0)
    assert schedule.actions[1].action == "self_consumption"
    assert schedule.actions[1].battery_charge_w == pytest.approx(1300.0)


def test_flat_price_charge_timing_is_stable_across_reserve_margin(
    battery_optimizer_module,
    monkeypatch,
):
    """A rolling solve must not reverse solely at reserve plus two percent."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    n = 576
    first_actions = []
    first_discharge_w = []
    first_charge_slots = []
    total_charge_kwh = []
    predicted_costs = []

    for current_soc in (0.0401, 0.0400, 0.0399, 0.0190):
        optimizer = module.BatteryOptimizer(
            capacity_wh=32_000,
            max_charge_w=10_000,
            max_discharge_w=19_200,
            max_grid_import_w=20_000,
            max_grid_export_w=20_000,
            efficiency=0.95,
            backup_reserve=0.02,
            hardware_reserve=0.0,
            interval_minutes=5,
            horizon_hours=48,
            terminal_weight=0.30,
        )
        result = optimizer.optimize(
            import_prices=[0.142 if idx < 84 else 0.302 for idx in range(n)],
            export_prices=[0.093] * n,
            solar_forecast=[0.0] * n,
            load_forecast=[1.2] * n,
            current_soc=current_soc,
            allow_battery_export=[False] * n,
            block_battery_charge=[False] * n,
            allow_grid_charge=True,
            grid_charge_allowed=[True] * n,
            priority_export_slots=[False] * n,
            priority_export_enabled=False,
            disable_idle=False,
        )
        actions = result.schedule.actions
        first_actions.append(actions[0].action)
        first_discharge_w.append(actions[0].battery_discharge_w)
        first_charge_slots.append(
            next(idx for idx, action in enumerate(actions) if action.action == "charge")
        )
        total_charge_kwh.append(
            sum(action.battery_charge_w for action in actions) / 1000.0 * (5 / 60)
        )
        predicted_costs.append(result.schedule.predicted_cost)
        assert all(0.0 <= action.soc <= 1.0 for action in actions)
        assert all(action.battery_charge_w <= 10_000.1 for action in actions)

    # A later household peak now retains the LP's intentional hold, including
    # either side of the reserve margin. The flat-price timing must still be
    # stable; spending the held energy would force an avoidable recharge.
    assert first_actions[:3] == ["idle"] * 3
    assert first_discharge_w[:3] == pytest.approx([0.0] * 3)
    assert first_actions[3] != "charge"
    assert len(set(first_charge_slots[:3])) == 1
    assert all(slot < 84 for slot in first_charge_slots)
    assert total_charge_kwh[:3] == pytest.approx(
        [total_charge_kwh[0]] * 3,
        abs=0.02,
    )
    assert predicted_costs[:3] == pytest.approx(
        [predicted_costs[0]] * 3,
        abs=0.01,
    )


def test_flat_price_pre_window_deadline_still_prefers_earlier_charge(
    battery_optimizer_module,
    monkeypatch,
):
    """A genuine SOC deadline retains the explicit prefer-earlier tie-break."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=2_000,
        max_discharge_w=2_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.05,
        interval_minutes=60,
        horizon_hours=4,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 3
    optimizer.pre_window_soc_target = 0.70

    result = optimizer.optimize(
        import_prices=[0.10, 0.10, 0.10, 0.50],
        export_prices=[0.0] * 4,
        solar_forecast=[0.0] * 4,
        load_forecast=[0.0] * 4,
        current_soc=0.30,
        allow_battery_export=[False] * 4,
        allow_grid_charge=True,
    )

    assert result.schedule.actions[0].action == "charge"
    assert result.schedule.actions[2].soc >= 0.695
    assert max(action.battery_charge_w for action in result.schedule.actions) <= 2000.1


def test_export_clipped_by_reserve_with_concurrent_home_load_reclassifies_to_self_use(
    battery_optimizer_module,
):
    """A clipped export command must not survive when no energy reaches grid."""
    module = battery_optimizer_module
    optimizer = _optimizer(module, horizon_hours=1)
    timestamp = datetime(2026, 7, 13, 17, 30, tzinfo=timezone.utc)
    action = module.ScheduleAction(
        timestamp=timestamp,
        action="export",
        power_w=1000.0,
        soc=0.10,
        battery_charge_w=0.0,
        battery_discharge_w=2000.0,
    )
    schedule = module.OptimizationSchedule(
        actions=[action],
        predicted_cost=0.0,
        predicted_savings=0.0,
        last_updated=timestamp,
    )
    result = module.OptimizerResult(
        schedule=schedule,
        feasible=True,
        grid_import_w=[0.0],
        grid_export_w=[1000.0],
    )

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        schedule,
        import_prices=[0.50],
        export_prices=[0.60],
        solar=[0.0],
        load=[1.0],
        initial_soc=0.30,
    )

    final = reconciled.schedule.actions[0]
    assert reconciled.grid_export_w == pytest.approx([0.0], abs=0.1)
    assert final.action == "self_consumption"
    assert final.power_w == pytest.approx(1000.0, abs=0.1)
    assert final.battery_discharge_w == pytest.approx(1000.0, abs=0.1)
    assert final.soc == pytest.approx(0.20, abs=1e-6)


def test_disable_idle_keeps_charge_by_time_deadline_feasible(
    battery_optimizer_module,
    monkeypatch,
):
    """No Idle must not consume or block energy needed by an explicit deadline."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=2000,
        horizon_hours=3,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 0.50

    result = optimizer.optimize(
        import_prices=[0.10, 0.10, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 1.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.feasible is True
    assert result.lp_stats["mode_converged"] is True
    assert result.schedule.actions[1].soc >= 0.495
    # The LP deliberately leaves its standard 0.5% reachability buffer rather
    # than making a numerically tight deadline row infeasible.
    assert sum(
        action.battery_charge_w / 1000.0
        for action in result.schedule.actions[:2]
    ) == pytest.approx(3.95, abs=0.01)


def test_disable_idle_preserves_already_satisfied_charge_by_time_constraint(
    battery_optimizer_module,
    monkeypatch,
):
    """Disable Idle must not certify an idle-dependent deadline."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=2000,
        horizon_hours=3,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 0.60

    result = optimizer.optimize(
        import_prices=[0.30, 0.30, 0.30],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 1.0, 1.0],
        current_soc=0.60,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        grid_charge_allowed=[True, True, True],
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.feasible is False
    assert result.lp_stats["mode_converged"] is False
    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "self_consumption",
        "self_consumption",
    ]
    assert result.lp_stats["deadline_unmet_after_mode_projection"] is True
    assert all(
        action.battery_charge_w == pytest.approx(0.0)
        for action in result.schedule.actions
    )


def test_disable_idle_uses_future_charge_headroom_before_deadline(
    battery_optimizer_module,
    monkeypatch,
):
    """A deadline hold is unnecessary when a later charge slot has headroom."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=3000,
        horizon_hours=3,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 0.60

    result = optimizer.optimize(
        import_prices=[0.10, 0.50, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 0.0, 0.0],
        current_soc=0.40,
        allow_battery_export=[False, False, False],
        block_battery_charge=[True, False, False],
        allow_grid_charge=True,
        grid_charge_allowed=[False, True, False],
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.feasible is True
    assert result.lp_stats["mode_converged"] is True
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(1000.0)
    assert result.schedule.actions[1].action == "charge"
    assert result.schedule.actions[1].battery_charge_w == pytest.approx(3000.0)
    assert result.schedule.actions[1].soc >= 0.595


def test_disable_idle_deadline_reachability_respects_grid_charge_soc_cap(
    battery_optimizer_module,
    monkeypatch,
):
    """No Idle still protects the reachable portion of an unreachable target."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=3000,
        horizon_hours=3,
    )
    optimizer.grid_charge_soc_cap = 0.50
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 0.60

    result = optimizer.optimize(
        import_prices=[0.10, 0.50, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 0.0, 0.0],
        current_soc=0.40,
        allow_battery_export=[False, False, False],
        block_battery_charge=[True, False, False],
        allow_grid_charge=True,
        grid_charge_allowed=[False, True, False],
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.feasible is True
    assert result.lp_stats["mode_converged"] is True
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(1000.0)
    assert result.schedule.actions[1].soc <= 0.5001


def test_disable_idle_reports_deadline_missed_after_last_charge(
    battery_optimizer_module,
    monkeypatch,
    caplog,
):
    """No Idle reports a deadline missed after its last permitted charge slot."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=2000,
        horizon_hours=3,
    )
    optimizer.pre_window_slot = 3
    optimizer.pre_window_soc_target = 0.60

    result = optimizer.optimize(
        import_prices=[0.10, 0.40, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 1.0],
        current_soc=0.40,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        grid_charge_allowed=[True, False, False],
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.feasible is False
    assert result.lp_stats["mode_converged"] is False
    assert result.schedule.actions[0].action == "charge"
    assert result.schedule.actions[2].action == "self_consumption"
    assert result.schedule.actions[2].battery_discharge_w == pytest.approx(1000.0)
    assert result.schedule.actions[2].soc == pytest.approx(0.50, abs=1e-6)
    assert result.grid_import_w[2] == pytest.approx(0.0)
    assert any(
        "using the previous physically projected HiGHS plan" in message
        for message in caplog.messages
    )
    assert not any(
        message.startswith("LP solver status: Infeasible")
        or message.startswith("LP infeasible — holding in self-consumption")
        for message in caplog.messages
    )


@pytest.mark.parametrize("retry_fails", [False, True])
def test_live_disable_idle_keeps_plan_when_full_deadline_is_unreachable(
    battery_optimizer_module,
    monkeypatch,
    retry_fails,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = _optimizer(
        module,
        backup_reserve=0.28,
        hardware_reserve=0.10,
        max_charge_w=4000,
        horizon_hours=4,
    )
    optimizer.allow_greedy_fallback = False
    optimizer.pre_window_slot = 3
    optimizer.pre_window_soc_target = 0.60

    if retry_fails:
        solve = module._solve_lp_highs
        calls = 0

        def fail_recovery(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                return module._HighsResult(None, False, "Infeasible", 8, None)
            return solve(*args, **kwargs)

        monkeypatch.setattr(module, "_solve_lp_highs", fail_recovery)

    result = optimizer.optimize(
        import_prices=[0.10, 0.40, 0.50, 0.55],
        export_prices=[0.0, 0.0, 0.0, 0.60],
        solar_forecast=[0.0] * 4,
        load_forecast=[0.0, 0.0, 1.0, 0.0],
        current_soc=0.20,
        allow_battery_export=[False, False, False, True],
        allow_grid_charge=True,
        grid_charge_allowed=[True, False, False, False],
        disable_idle=True,
    )

    if retry_fails:
        assert calls == 3
        assert result.solver_used == "self_consumption_hold"
        assert result.degraded and not result.feasible
        assert all(action.action == "self_consumption" for action in result.schedule.actions)
        return

    assert result.solver_used == "highs"
    assert result.feasible and not result.degraded
    assert result.lp_stats["deadline_unmet_after_mode_projection"] is True
    assert result.lp_stats["pre_window_requested_effective_target"] > 0.59
    first, _, household, export = result.schedule.actions
    assert first.action == "charge"
    assert household.action == "self_consumption"
    assert household.battery_discharge_w == pytest.approx(1000)
    assert household.soc == pytest.approx(0.50, abs=0.001)
    assert export.action == "export"
    assert export.soc >= 0.28 - 0.0001
    assert all(action.action != "idle" for action in result.schedule.actions)
    assert all(action.battery_charge_w == 0 for action in result.schedule.actions[1:])


def test_charge_by_time_keeps_plan_when_command_modes_miss_deadline_without_disable_idle(
    battery_optimizer_module,
    monkeypatch,
):
    """Charge By Time alone must not discard the plan for a self-use hold.

    The first HiGHS pass reaches the deadline target, but its executable
    command modes project less energy at the deadline, so the mode-locked
    pass is infeasible. Disable Idle is off, yet the optimiser must still
    re-validate the deadline at the projected SOC and keep the export plan.
    """
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=2_000,
        max_discharge_w=4_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=60,
        horizon_hours=5,
        terminal_weight=0.0,
    )
    optimizer.allow_greedy_fallback = False
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 0.60

    result = optimizer.optimize(
        import_prices=[0.10, 0.45, 0.10, 0.45, 0.10],
        export_prices=[0.28, 0.03, 0.03, 0.03, 0.60],
        solar_forecast=[0.0, 2.0, 0.0, 0.0, 4.0],
        load_forecast=[2.0, 1.0, 0.0, 1.0, 0.3],
        current_soc=0.50,
        allow_battery_export=[False, True, False, False, True],
        allow_grid_charge=True,
        grid_charge_allowed=[False, True, False, False, False],
        disable_idle=False,
    )

    assert result.solver_used == "highs"
    assert result.feasible and not result.degraded
    assert result.lp_stats.get("fallback_reason") is None
    assert result.lp_stats["deadline_unmet_after_mode_projection"] is True
    assert result.lp_stats["pre_window_requested_effective_target"] == pytest.approx(
        0.60, abs=0.01
    )
    actions = result.schedule.actions
    assert any(action.battery_charge_w > 0 for action in actions[:4])
    assert actions[3].soc >= result.lp_stats["pre_window_effective_target"] - 0.0001
    assert actions[-1].action == "export"
    assert actions[-1].battery_discharge_w > 0


@pytest.mark.parametrize("converges", [True, False])
def test_disable_idle_deadline_retry_keeps_projected_plan_when_base_slots_drift(
    battery_optimizer_module,
    monkeypatch,
    converges,
):
    """Ticket #198: a converged reduced-deadline retry must not become a hold.

    Pass 1 projects ~81% at the 17:00 Charge By Time deadline instead of 98%.
    HiGHS accepts that reduced limit under the No Idle command modes, but the
    5-minute projection lands a fraction of a percent below the period-level
    limit. Discarding the plan for a hold dropped every grid-charge window.

    Ticket #213: the same drift while the retry's command modes keep cycling
    until the pass limit must keep the plan too, rather than hold.
    """
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    import math

    n = 24 * 12
    hours = [(23.25 + idx / 12.0) % 24.0 for idx in range(n)]

    def solar(hour):
        if hour < 6.0 or hour > 19.5:
            return 0.0
        return 2.5 * max(0.0, math.sin(math.pi * (hour - 6.0) / 13.5)) ** 1.5

    def load(hour):
        return (
            1.0
            + (1.6 if 17.0 <= hour < 22.0 else 0.0)
            + (0.6 if 6.0 <= hour < 9.0 else 0.0)
            - (0.3 if hour < 6.0 else 0.0)
        )

    optimizer = module.BatteryOptimizer(
        capacity_wh=54_000,
        max_charge_w=20_000,
        max_discharge_w=20_000,
        efficiency=0.92,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=24,
        terminal_weight=0.0,
    )
    optimizer.allow_greedy_fallback = False
    if not converges:
        monkeypatch.setattr(
            module.BatteryOptimizer,
            "_mode_constraints_match",
            staticmethod(lambda *_args: False),
        )
    deadline = 213  # 17:00, with grid charging blocked from 15:00 to 21:00
    optimizer.pre_window_slot = deadline
    optimizer.pre_window_soc_target = 0.98

    passes = []
    solve_inner = optimizer._solve_lp_inner

    def record(*args, **kwargs):
        result = solve_inner(*args, **kwargs)
        passes.append(
            (
                kwargs.get("projected_deadline_soc_limit"),
                result.solver_used,
                result.schedule.actions[deadline - 1].soc,
            )
        )
        return result

    monkeypatch.setattr(optimizer, "_solve_lp_inner", record)

    result = optimizer.optimize(
        import_prices=[
            0.16 + (0.03 if 17 <= h < 21 else 0.0) - (0.015 if 10 <= h < 15 else 0.0)
            for h in hours
        ],
        export_prices=[0.10 + (0.05 if 17 <= h < 21 else 0.0) for h in hours],
        solar_forecast=[solar(h) for h in hours],
        load_forecast=[load(h) for h in hours],
        current_soc=0.30,
        allow_battery_export=[True] * n,
        allow_grid_charge=True,
        grid_charge_allowed=[not (15 <= h < 21) for h in hours],
        disable_idle=True,
        export_reserve_floor=0.15,
    )

    # The reported variant: the reduced-limit retry solved and converged, yet
    # its base-slot deadline SOC fell just below that limit.
    limit = next(limit for limit, _, _ in passes if limit is not None)
    retry_socs = [soc for lim, solver, soc in passes if lim is not None]
    assert all(solver == "highs" for lim, solver, _ in passes if lim is not None)
    assert retry_socs[-1] < limit - module.MODE_PROJECTION_DEADLINE_TOLERANCE_SOC
    assert len(passes) <= module.MODE_PROJECTION_MAX_ITERATIONS
    assert (len(passes) == module.MODE_PROJECTION_MAX_ITERATIONS) is not converges

    assert result.solver_used == "highs"
    assert result.feasible and not result.degraded
    assert result.lp_stats["fallback_reason"] == (
        "mode_projection_deadline_retry_projected_highs"
    )
    assert result.lp_stats["deadline_unmet_after_mode_projection"] is True
    assert result.lp_stats["pre_window_requested_effective_target"] > 0.97
    actions = result.schedule.actions
    assert any(action.action == "charge" for action in actions[:deadline])
    assert all(action.action != "idle" for action in actions)
    assert actions[deadline - 1].soc >= limit - 1e-9
    assert actions[deadline - 1].soc > 0.75
    assert min(action.soc for action in actions) >= 0.05 - 1e-6
    assert all(
        action.soc >= 0.15 - 1e-6
        for action in actions
        if action.action == "export"
    )


def test_non_converged_projection_keeps_plan_that_drifts_below_deadline(
    battery_optimizer_module,
    monkeypatch,
):
    """Ticket #206: a cycling projection that lands just under Charge By Time.

    Every command-mode pass is a feasible HiGHS solve, but the passes never
    settle and the projected plan reaches 99.48% at the deadline against the
    99.5% effective target. That projection drift discarded the whole plan for
    a self-consumption hold, which cancelled an active export and never
    grid-charges toward the deadline. A converged plan with the same drift is
    kept, so the non-converged plan must be kept too.
    """
    import random

    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    monkeypatch.setattr(
        module.BatteryOptimizer,
        "_mode_constraints_match",
        staticmethod(lambda *_args: False),
    )
    optimizer = module.BatteryOptimizer(
        capacity_wh=13_500,
        max_charge_w=5_000,
        max_discharge_w=9_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=24,
        terminal_weight=0.0,
    )
    optimizer.allow_greedy_fallback = False
    deadline = 17 * 12
    optimizer.pre_window_slot = deadline
    optimizer.pre_window_soc_target = 1.0

    def five_minute(hourly):
        return [value for value in hourly for _ in range(12)]

    grid_charge_allowed = five_minute([
        False, True, True, False, False, False, False, True, False, True,
        False, True, True, True, True, False, False, False, False, True,
        False, False, False, True,
    ])
    # No grid charging in the two hours before the deadline.
    grid_charge_allowed[deadline - 24:deadline] = [False] * 24
    rng = random.Random(0)
    load = [round(rng.uniform(0.3, 2.5), 2) for _ in range(24 * 12)]

    result = optimizer.optimize(
        import_prices=five_minute([
            0.456, 0.089, 0.391, 0.274, 0.322, 0.421, 0.283, 0.442, 0.265,
            0.223, 0.219, 0.189, 0.252, 0.393, 0.388, 0.185, 0.264, 0.161,
            0.148, 0.347, 0.292, 0.243, 0.419, 0.297,
        ]),
        export_prices=five_minute([
            0.099, 0.287, 0.2, 0.032, 0.022, 0.29, 0.14, 0.086, 0.019, 0.061,
            0.287, 0.024, 0.109, 0.255, 0.1, 0.091, 0.036, 0.277, 0.115,
            0.017, 0.065, 0.204, 0.217, 0.143,
        ]),
        solar_forecast=five_minute([
            0.0, 0.15, 0.0, 0.88, 0.62, 0.0, 0.0, 0.0, 1.69, 0.0, 0.0, 3.53,
            1.45, 3.94, 1.08, 1.24, 0.0, 1.68, 0.0, 2.2, 0.0, 2.43, 1.59, 2.07,
        ]),
        load_forecast=load,
        current_soc=0.47,
        allow_battery_export=[True] * (24 * 12),
        allow_grid_charge=True,
        grid_charge_allowed=grid_charge_allowed,
        disable_idle=False,
    )

    target = result.lp_stats["pre_window_effective_target"]
    actions = result.schedule.actions
    # The reported variant: the projection misses the deadline by a fraction.
    assert target == pytest.approx(0.995)
    assert target - 0.01 < actions[deadline - 1].soc < (
        target - module.MODE_PROJECTION_DEADLINE_TOLERANCE_SOC
    )
    assert result.solver_used == "highs"
    assert result.feasible and not result.degraded
    assert result.lp_stats["mode_iterations"] == module.MODE_PROJECTION_MAX_ITERATIONS
    assert result.lp_stats["mode_converged"] is False
    assert result.lp_stats["fallback_reason"] == "mode_non_convergence_projected_highs"
    assert result.lp_stats["deadline_unmet_after_mode_projection"] is True
    assert any(action.action == "charge" for action in actions[:deadline])
    assert any(action.action == "export" for action in actions)


@pytest.mark.parametrize("cost_neutral_enabled", [False, True])
def test_disable_idle_deadline_projection_uses_effective_runtime_action(
    battery_optimizer_module,
    monkeypatch,
    cost_neutral_enabled,
):
    """The reported five-minute deadline variant must not retain an idle hold."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=24_180,
        max_charge_w=12_600,
        max_discharge_w=14_400,
        efficiency=0.95,
        backup_reserve=0.05,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=2 / 12,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 1.0

    result = optimizer.optimize(
        import_prices=[0.10, 0.10],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[1.49, 1.49],
        current_soc=1.0,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        disable_idle=True,
        cost_neutral_earnings_cap=(3.7987 if cost_neutral_enabled else None),
        cost_neutral_slots=[cost_neutral_enabled] * 2,
    )

    assert result.solver_used == "highs"
    assert result.feasible is False
    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "self_consumption",
    ]
    assert result.lp_stats["deadline_unmet_after_mode_projection"] is True
    assert result.schedule.actions[-1].soc < 0.995


def test_primary_infeasible_solve_still_logs_selected_safe_hold(
    battery_optimizer_module,
    monkeypatch,
    caplog,
):
    """A primary infeasible solve must retain its user-visible safety warning."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    monkeypatch.setattr(
        module,
        "_solve_lp_highs",
        lambda *args, **kwargs: types.SimpleNamespace(
            success=False,
            message="Infeasible",
            status=8,
        ),
    )
    optimizer = _optimizer(module, horizon_hours=1)

    result = optimizer.optimize(
        import_prices=[0.50],
        export_prices=[0.0],
        solar_forecast=[0.0],
        load_forecast=[1.0],
        current_soc=0.40,
        allow_battery_export=[False],
    )

    assert result.feasible is False
    assert result.lp_stats["fallback_reason"] == "infeasible_self_consumption_hold"
    assert "LP solver status: Infeasible" in caplog.messages
    assert any(
        message.startswith("LP infeasible — holding in self-consumption")
        for message in caplog.messages
    )
    assert not any(
        "using the previous physically projected HiGHS plan" in message
        for message in caplog.messages
    )


def test_disable_idle_does_not_hold_for_export_capped_at_reserve(
    battery_optimizer_module,
):
    """A capped future export must not create a false deadline shortfall."""
    module = battery_optimizer_module
    optimizer = _optimizer(
        module,
        backup_reserve=0.76,
        hardware_reserve=0.05,
        horizon_hours=4,
    )
    optimizer.pre_window_slot = 4
    optimizer.pre_window_soc_target = 1.0
    optimizer.export_reserve_floor = 0.76
    start = datetime(2026, 7, 14, 6, 40, tzinfo=timezone.utc)

    schedule = optimizer._build_schedule(
        n=4,
        grid_import=[1.0, 0.0, 0.0, 0.0],
        grid_export=[0.0, 2.4, 0.0, 0.0],
        battery_charge=[0.0, 0.0, 2.4, 0.0],
        battery_discharge=[0.0, 2.4, 0.0, 0.0],
        solar=[0.0, 0.0, 2.4, 0.0],
        load=[1.0, 0.0, 0.0, 0.0],
        soc_0=1.0,
        import_prices=[0.50, 0.50, 0.10, 0.10],
        export_prices=[0.0, 0.45, 0.0, 0.0],
        block_battery_charge=[False] * 4,
        schedule_timestamps=[start + timedelta(hours=slot) for slot in range(4)],
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 4,
        priority_export_slots=[False, True, False, False],
        disable_idle=True,
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[0].battery_discharge_w == pytest.approx(1000.0)
    assert schedule.actions[1].action == "export"
    assert schedule.actions[1].battery_discharge_w == pytest.approx(1400.0)
    assert schedule.actions[1].soc == pytest.approx(0.76)
    assert schedule.actions[2].soc == pytest.approx(1.0)


def test_greedy_charges_when_cheap_energy_can_fund_profitable_export(
    battery_optimizer_module,
    monkeypatch,
):
    """Fallback charging must value a later export, not only future home load."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.10, 0.50],
        export_prices=[0.0, 0.60],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 0.0],
        current_soc=0.10,
        allow_battery_export=[False, True],
        block_battery_charge=[False, True],
        allow_grid_charge=True,
    )

    assert result.solver_used == "greedy"
    assert result.schedule.actions[0].action == "charge"
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(5000.0)
    assert result.schedule.actions[1].action == "export"
    assert result.grid_export_w[1] == pytest.approx(5000.0, abs=0.1)
    assert result.schedule.actions[-1].soc == pytest.approx(0.10, abs=1e-6)
    assert result.schedule.predicted_cost == pytest.approx(-2.50, abs=0.01)


def test_greedy_future_import_bonus_prevents_uneconomic_earlier_charge(
    battery_optimizer_module,
    monkeypatch,
):
    """A future fully rebated import must not be valued at its raw retail rate."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        horizon_hours=2,
    )

    result = optimizer.optimize(
        import_prices=[0.20, 0.50],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.0, 0.50],
        import_bonus_cap_kwh=1.0,
    )

    assert result.solver_used == "greedy"
    assert all(action.action != "charge" for action in result.schedule.actions)
    assert sum(
        action.battery_charge_w for action in result.schedule.actions
    ) == pytest.approx(0.0, abs=0.1)
    assert result.grid_import_w == pytest.approx([0.0, 1000.0], abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(0.0, abs=0.01)


def test_greedy_import_bonus_cap_applies_only_to_marginal_charge_kwh(
    battery_optimizer_module,
    monkeypatch,
):
    """A 1 kWh credit cannot make all 5 kWh of charging appear free."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=5000,
        horizon_hours=2,
    )

    result = optimizer.optimize(
        import_prices=[0.60, 0.40],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 5.0],
        current_soc=0.10,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.60, 0.0],
        import_bonus_cap_kwh=1.0,
    )

    assert result.schedule.actions[0].battery_charge_w == pytest.approx(1000.0)
    assert result.grid_import_w == pytest.approx([1000.0, 4000.0], abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(1.60, abs=0.01)


def test_greedy_import_bonus_is_consumed_by_concurrent_home_load_first(
    battery_optimizer_module,
    monkeypatch,
):
    """Battery charging cannot reuse a credit already settling home import."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        horizon_hours=2,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.40],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[1.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.50, 0.0],
        import_bonus_cap_kwh=1.0,
    )

    assert all(action.action != "charge" for action in result.schedule.actions)
    assert result.grid_import_w == pytest.approx([1000.0, 1000.0], abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(0.40, abs=0.01)


def test_greedy_reallocates_charge_after_chronological_export_headroom(
    battery_optimizer_module,
    monkeypatch,
):
    """A full battery must use the cheap slot after export, not a clipped one before."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=5000,
        horizon_hours=5,
    )

    result = optimizer.optimize(
        import_prices=[0.10, 0.50, 0.50, 0.10, 0.50],
        export_prices=[0.0, 0.0, 0.60, 0.0, 0.0],
        solar_forecast=[0.0] * 5,
        load_forecast=[0.0, 0.0, 0.0, 0.0, 5.0],
        current_soc=1.0,
        allow_battery_export=[False, False, True, False, False],
        block_battery_charge=[False, False, True, False, False],
        allow_grid_charge=True,
        priority_export_slots=[False, False, True, False, False],
        priority_export_enabled=True,
    )

    assert result.schedule.actions[0].battery_charge_w == pytest.approx(0.0, abs=0.1)
    assert result.schedule.actions[2].action == "export"
    assert result.schedule.actions[3].battery_charge_w == pytest.approx(5000.0)
    assert result.grid_import_w[4] == pytest.approx(0.0, abs=0.1)
    assert result.schedule.predicted_cost == pytest.approx(-4.90, abs=0.01)


def test_greedy_import_bonus_is_allocated_chronologically(
    battery_optimizer_module,
    monkeypatch,
):
    """Earlier battery import may consume a cap before later household import."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=1000,
        horizon_hours=3,
    )

    result = optimizer.optimize(
        import_prices=[1.20, 0.40, 0.40],
        export_prices=[0.0, 0.0, 1.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 1.0, 0.0],
        current_soc=0.10,
        allow_battery_export=[False, False, True],
        block_battery_charge=[False, True, True],
        allow_grid_charge=True,
        import_bonus_prices=[1.20, 0.40, 0.0],
        import_bonus_cap_kwh=1.0,
        priority_export_slots=[False, False, True],
        priority_export_enabled=True,
    )

    assert result.schedule.actions[0].battery_charge_w == pytest.approx(1000.0)
    assert result.schedule.actions[2].action == "export"
    assert result.schedule.predicted_cost == pytest.approx(-0.60, abs=0.01)


@pytest.mark.parametrize(
    ("load_kw", "export_price", "expected_cost"),
    [(5.0, 0.0, 0.30), (0.0, 0.50, -2.20)],
)
def test_greedy_adds_newly_funded_output_to_existing_discharge(
    battery_optimizer_module,
    monkeypatch,
    load_kw,
    export_price,
    expected_cost,
):
    """Initial battery energy and newly charged energy must both be emitted."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "greedy")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.10, 0.50 if load_kw > 0 else 0.70],
        export_prices=[0.0, export_price],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, load_kw],
        current_soc=0.30,
        acquisition_cost_kwh=0.10 if export_price > 0 else 0.0,
        allow_battery_export=[False, export_price > 0],
        block_battery_charge=[False, export_price > 0],
        allow_grid_charge=True,
        priority_export_slots=[False, export_price > 0],
        priority_export_enabled=export_price > 0,
    )

    assert result.schedule.actions[0].battery_charge_w == pytest.approx(3000.0)
    assert result.schedule.actions[1].battery_discharge_w == pytest.approx(5000.0)
    assert result.schedule.actions[-1].soc == pytest.approx(0.10, abs=1e-6)
    assert result.schedule.predicted_cost == pytest.approx(expected_cost, abs=0.01)


def test_finalizer_uses_solve_local_optimizer_reserve(
    battery_optimizer_module,
):
    """A concurrent config update must not change the floor of an in-flight solve."""
    module = battery_optimizer_module
    optimizer = _optimizer(module, backup_reserve=0.20, horizon_hours=1)
    timestamp = datetime(2026, 7, 13, 17, 30, tzinfo=timezone.utc)
    action = module.ScheduleAction(
        timestamp=timestamp,
        action="export",
        power_w=2000.0,
        soc=0.10,
        battery_charge_w=0.0,
        battery_discharge_w=2000.0,
    )
    schedule = module.OptimizationSchedule(
        actions=[action],
        predicted_cost=0.0,
        predicted_savings=0.0,
        last_updated=timestamp,
    )
    result = module.OptimizerResult(
        schedule=schedule,
        feasible=True,
        grid_import_w=[0.0],
        grid_export_w=[2000.0],
    )
    # Simulate a settings update landing after the solve but before its final
    # schedule is reconciled and published.
    optimizer.update_config(backup_reserve=0.05)

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        schedule,
        import_prices=[0.50],
        export_prices=[0.60],
        solar=[0.0],
        load=[0.0],
        initial_soc=0.30,
        optimizer_reserve=0.20,
    )

    final = reconciled.schedule.actions[0]
    assert final.battery_discharge_w == pytest.approx(1000.0, abs=0.1)
    assert final.soc == pytest.approx(0.20, abs=1e-6)
    assert reconciled.grid_export_w == pytest.approx([1000.0], abs=0.1)


def test_off_grid_final_schedule_reports_zero_grid_flows(
    battery_optimizer_module,
):
    """An islanded overlay cannot report either grid import or grid export."""
    module = battery_optimizer_module
    optimizer = _optimizer(module, horizon_hours=1)
    timestamp = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
    action = module.ScheduleAction(
        timestamp=timestamp,
        action="off_grid",
        power_w=0.0,
        soc=0.10,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
    )
    schedule = module.OptimizationSchedule(
        actions=[action],
        predicted_cost=0.0,
        predicted_savings=0.0,
        last_updated=timestamp,
    )
    result = module.OptimizerResult(
        schedule=schedule,
        feasible=True,
        grid_import_w=[1000.0],
        grid_export_w=[0.0],
    )

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        schedule,
        import_prices=[0.50],
        export_prices=[-0.10],
        solar=[0.0],
        load=[1.0],
        initial_soc=0.10,
    )

    assert reconciled.schedule.actions[0].action == "off_grid"
    assert reconciled.grid_import_w == pytest.approx([0.0], abs=0.1)
    assert reconciled.grid_export_w == pytest.approx([0.0], abs=0.1)
    assert reconciled.schedule.predicted_cost == pytest.approx(0.0, abs=0.01)


def test_off_grid_finalizer_accounts_for_local_load_in_soc(
    battery_optimizer_module,
):
    """Islanding must serve local load from the battery, not erase the energy."""
    module = battery_optimizer_module
    optimizer = _optimizer(module, horizon_hours=1)
    timestamp = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
    action = module.ScheduleAction(
        timestamp=timestamp,
        action="off_grid",
        power_w=0.0,
        soc=0.80,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
    )
    schedule = module.OptimizationSchedule(
        actions=[action],
        predicted_cost=0.0,
        predicted_savings=0.0,
        last_updated=timestamp,
    )
    result = module.OptimizerResult(schedule=schedule)

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        schedule,
        import_prices=[0.50],
        export_prices=[-0.10],
        solar=[0.0],
        load=[1.0],
        initial_soc=0.80,
    )

    final = reconciled.schedule.actions[0]
    assert final.battery_discharge_w == pytest.approx(1000.0, abs=0.1)
    assert final.soc == pytest.approx(0.70, abs=1e-6)
    assert reconciled.grid_import_w == pytest.approx([0.0], abs=0.1)


def test_finalizer_caps_battery_export_to_remaining_site_headroom(
    battery_optimizer_module,
):
    """The final command and grid flow must share the configured site cap."""
    module = battery_optimizer_module
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        max_grid_export_w=1_000,
        efficiency=1.0,
        backup_reserve=0.20,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )
    timestamp = datetime(2026, 7, 13, 17, 30, tzinfo=timezone.utc)
    action = module.ScheduleAction(
        timestamp=timestamp,
        action="export",
        power_w=5000.0,
        soc=0.30,
        battery_charge_w=0.0,
        battery_discharge_w=5000.0,
    )
    schedule = module.OptimizationSchedule(
        actions=[action],
        predicted_cost=0.0,
        predicted_savings=0.0,
        last_updated=timestamp,
    )

    reconciled = optimizer.reconcile_result_with_schedule(
        module.OptimizerResult(schedule=schedule),
        schedule,
        import_prices=[0.50],
        export_prices=[0.60],
        solar=[0.0],
        load=[1.0],
        initial_soc=0.80,
    )

    final = reconciled.schedule.actions[0]
    assert final.action == "export"
    assert final.power_w == pytest.approx(1000.0, abs=0.1)
    assert final.battery_discharge_w == pytest.approx(2000.0, abs=0.1)
    assert reconciled.grid_export_w == pytest.approx([1000.0], abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_full_battery_free_import_keeps_full_slot_charge_command(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """A free-import command persists even when no battery energy can be accepted."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        horizon_hours=1,
    )
    result = optimizer.optimize(
        import_prices=[0.0],
        export_prices=[0.0],
        solar_forecast=[0.0],
        load_forecast=[0.0],
        current_soc=1.0,
        allow_battery_export=[False],
        allow_grid_charge=True,
    )

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[0.0],
        export_prices=[0.0],
        solar=[0.0],
        load=[0.0],
        initial_soc=1.0,
    )

    final = reconciled.schedule.actions[0]
    assert final.action == "charge"
    assert final.power_w == pytest.approx(10_000.0, abs=0.1)
    assert final.battery_charge_w == pytest.approx(0.0, abs=0.1)
    assert final.battery_discharge_w == pytest.approx(0.0, abs=0.1)
    assert final.soc == pytest.approx(1.0, abs=1e-6)
    assert reconciled.grid_import_w == pytest.approx([0.0], abs=0.1)
    assert reconciled.grid_export_w == pytest.approx([0.0], abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize("target_charge_power_supported", [False, True])
def test_capped_bonus_free_import_keeps_full_slot_charge_command(
    battery_optimizer_module,
    monkeypatch,
    backend,
    target_charge_power_supported,
):
    """A capped tariff credit must preserve the same free-slot command mode."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
        target_charge_power_supported=target_charge_power_supported,
    )

    result = optimizer.optimize(
        import_prices=[0.3517, 0.3517, 0.3517],
        export_prices=[0.05, 0.05, 0.05],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.7, 0.7, 0.7],
        current_soc=0.25,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517, 0.3517, 0.3517],
        import_bonus_cap_kwh=50.0,
    )

    assert [action.action for action in result.schedule.actions] == [
        "charge",
        "charge",
        "charge",
    ]
    assert [action.power_w for action in result.schedule.actions] == pytest.approx(
        [5_000.0, 5_000.0, 5_000.0],
        abs=0.1,
    )
    assert all(
        action.battery_charge_w == pytest.approx(5_000.0, abs=0.1)
        for action in result.schedule.actions
    )

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[0.3517, 0.3517, 0.3517],
        export_prices=[0.05, 0.05, 0.05],
        solar=[0.0, 0.0, 0.0],
        load=[0.7, 0.7, 0.7],
        import_bonus_prices=[0.3517, 0.3517, 0.3517],
        import_bonus_cap_kwh=50.0,
        initial_soc=0.25,
    )
    assert [action.action for action in reconciled.schedule.actions] == [
        "charge",
        "charge",
        "charge",
    ]
    assert all(
        action.battery_charge_w == pytest.approx(5_000.0, abs=0.1)
        for action in reconciled.schedule.actions
    )
    assert reconciled.grid_import_w == pytest.approx(
        [5_700.0, 5_700.0, 5_700.0],
        abs=0.1,
    )


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_capped_bonus_free_import_requires_quota_for_the_whole_window(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """A partial window credit cannot authorize an unbounded charge command."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.98,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.3517, 0.3517, 0.3517],
        export_prices=[0.05, 0.05, 0.05],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.7, 0.7, 0.7],
        current_soc=0.98,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517, 0.3517, 0.3517],
        import_bonus_cap_kwh=5.7,
    )

    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "self_consumption",
        "self_consumption",
    ]


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_fixed_power_system_blocks_partial_quota_grid_charge(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """A bounded LP charge cannot reach an actuator that only charges at full rate."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.98,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=1.0,
        target_charge_power_supported=False,
    )

    result = optimizer.optimize(
        import_prices=[0.3517, 0.3517, 0.3517],
        export_prices=[0.05, 0.05, 0.05],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.7, 0.7, 0.7],
        current_soc=0.20,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517, 0.3517, 0.3517],
        import_bonus_cap_kwh=3.0,
    )

    assert result.free_import_command_slots == [False, False, False]
    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "self_consumption",
        "self_consumption",
    ]
    assert all(
        action.battery_charge_w == pytest.approx(0.0, abs=0.1)
        for action in result.schedule.actions
    )
    assert sum(result.grid_import_w) / 1000.0 <= 2.1


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_fixed_power_covau_quota_keeps_safe_prefix_charge(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Ticket #234: a partial free window must retain quota-safe whole slots."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    group_ids = (
        ["2026-08-15"] * 23
        + ["2026-08-16"] * 36
        + ["2026-08-17"] * 13
    )
    interval_count = len(group_ids)
    optimizer = module.BatteryOptimizer(
        capacity_wh=30_400,
        max_charge_w=10_600,
        max_discharge_w=10_600,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.10,
        grid_charge_soc_cap=1.0,
        interval_minutes=5,
        horizon_hours=6,
        terminal_weight=0.0,
        target_charge_power_supported=False,
    )
    optimizer.set_quota_bonus_groups(
        import_group_ids=group_ids,
        import_caps_by_group={
            "2026-08-15": 38.28,
            "2026-08-16": 50.0,
            "2026-08-17": 50.0,
        },
        export_group_ids=None,
        export_caps_by_group=None,
    )

    result = optimizer.optimize(
        import_prices=[0.27478] * interval_count,
        export_prices=[0.05] * interval_count,
        solar_forecast=[0.0] * interval_count,
        load_forecast=[10.5] * interval_count,
        current_soc=0.557,
        allow_battery_export=[False] * interval_count,
        allow_grid_charge=True,
        import_bonus_prices=[0.27478] * interval_count,
        import_bonus_cap_kwh=138.28,
    )

    assert result.free_import_command_slots == (
        [True] * 20
        + [False] * 3
        + [True] * 20
        + [False] * 16
        + [True] * 13
    )
    assert result.schedule.actions[0].action == "charge"
    for day, quota_kwh in (
        ("2026-08-15", 38.28),
        ("2026-08-16", 50.0),
        ("2026-08-17", 50.0),
    ):
        modeled_import_kwh = sum(
            10.5 + (10.6 if command_slot else 0.0)
            for command_slot, group in zip(
                result.free_import_command_slots,
                group_ids,
                strict=True,
            )
            if group == day
        ) / 12
        assert modeled_import_kwh <= quota_kwh


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize(
    (
        "solar_kw",
        "target_charge_power_supported",
        "expected_free_command",
    ),
    (
        (0.0, False, False),
        (3.0, False, True),
        (0.0, True, True),
        (3.0, True, True),
    ),
)
def test_quota_command_mask_matches_hardware_charge_capability(
    battery_optimizer_module,
    monkeypatch,
    backend,
    solar_kw,
    target_charge_power_supported,
    expected_free_command,
):
    """Forecast solar can offset a fixed full-rate command under the site cap."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_import_w=3_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.98,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=1.0,
        target_charge_power_supported=target_charge_power_supported,
    )

    result = optimizer.optimize(
        import_prices=[0.3517, 0.3517, 0.3517],
        export_prices=[0.05, 0.05, 0.05],
        solar_forecast=[solar_kw, solar_kw, solar_kw],
        load_forecast=[0.7, 0.7, 0.7],
        current_soc=0.20,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517, 0.3517, 0.3517],
        import_bonus_cap_kwh=9.0,
    )

    assert result.free_import_command_slots == [expected_free_command] * 3
    expected_action = "charge" if expected_free_command else "self_consumption"
    assert [action.action for action in result.schedule.actions] == [
        expected_action,
        expected_action,
        expected_action,
    ]


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_ticket_234_charge_by_time_uses_solar_offset_for_fixed_power(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """CovaU solar must leave fixed-rate free slots available to a SOC deadline."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    interval_count = 36
    optimizer = module.BatteryOptimizer(
        capacity_wh=30_400,
        max_charge_w=10_600,
        max_discharge_w=10_600,
        max_grid_import_w=10_600,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.10,
        grid_charge_soc_cap=1.0,
        interval_minutes=5,
        horizon_hours=3,
        terminal_weight=0.0,
        target_charge_power_supported=False,
    )
    optimizer.pre_window_slot = 34
    optimizer.pre_window_soc_target = 1.0
    optimizer.set_quota_bonus_groups(
        import_group_ids=["2026-08-18"] * interval_count,
        import_caps_by_group={"2026-08-18": 50.0},
        export_group_ids=None,
        export_caps_by_group=None,
    )

    result = optimizer.optimize(
        import_prices=[0.27478] * interval_count,
        export_prices=[0.05] * interval_count,
        solar_forecast=[5.4] * interval_count,
        load_forecast=[1.8] * interval_count,
        current_soc=0.234,
        allow_battery_export=[False] * interval_count,
        allow_grid_charge=True,
        import_bonus_prices=[0.27478] * interval_count,
        import_bonus_cap_kwh=50.0,
    )

    assert result.feasible is True
    assert result.free_import_command_slots == [True] * interval_count
    assert result.schedule.actions[0].action == "charge"
    assert result.schedule.actions[33].soc >= 0.995


def test_target_power_system_can_use_partial_quota_grid_charge(
    battery_optimizer_module,
    monkeypatch,
):
    """Power-controllable batteries retain the bounded partial-credit dispatch."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.98,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=1.0,
        target_charge_power_supported=True,
    )

    result = optimizer.optimize(
        import_prices=[0.3517, 0.3517, 0.3517],
        export_prices=[0.05, 0.05, 0.05],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.7, 0.7, 0.7],
        current_soc=0.20,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517, 0.3517, 0.3517],
        import_bonus_cap_kwh=3.0,
    )

    assert result.free_import_command_slots == [False, False, False]
    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "charge",
        "self_consumption",
    ]
    assert result.schedule.actions[1].power_w == pytest.approx(2300.0, abs=0.1)
    assert sum(result.grid_import_w) / 1000.0 == pytest.approx(3.0, abs=0.001)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize(
    ("target_charge_power_supported", "expected_first_action"),
    ((False, "self_consumption"), (True, "charge")),
)
def test_discounted_partial_quota_respects_charge_power_capability(
    battery_optimizer_module,
    monkeypatch,
    backend,
    target_charge_power_supported,
    expected_first_action,
):
    """A capped discount cannot create a bounded command on fixed-power hardware."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
        target_charge_power_supported=target_charge_power_supported,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.40],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.20, 0.0],
        import_bonus_cap_kwh=1.0,
    )

    assert result.free_import_command_slots == [False, False]
    assert result.schedule.actions[0].action == expected_first_action
    if target_charge_power_supported:
        assert result.schedule.actions[0].power_w == pytest.approx(1000.0, abs=0.1)
    else:
        assert result.schedule.actions[0].battery_charge_w == pytest.approx(
            0.0,
            abs=0.1,
        )


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_fixed_power_quota_budget_keeps_later_full_free_command(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Blocked discounted charge budgets home import before a full-free command."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
        target_charge_power_supported=False,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.3517],
        export_prices=[0.0, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.7, 0.7],
        current_soc=0.10,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.20, 0.3517],
        import_bonus_cap_kwh=6.4,
    )

    assert result.free_import_command_slots == [False, True]
    assert [action.action for action in result.schedule.actions] == [
        "self_consumption",
        "charge",
    ]
    assert result.schedule.actions[1].power_w == pytest.approx(5000.0, abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize(
    ("bonus_price", "quota_kwh"),
    ((0.3517, 0.0), (0.20, 50.0)),
)
def test_nonfree_capped_bonus_does_not_own_charge_mode(
    battery_optimizer_module,
    monkeypatch,
    backend,
    bonus_price,
    quota_kwh,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.98,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.3517],
        export_prices=[0.05],
        solar_forecast=[0.0],
        load_forecast=[0.7],
        current_soc=0.98,
        allow_battery_export=[False],
        allow_grid_charge=True,
        import_bonus_prices=[bonus_price],
        import_bonus_cap_kwh=quota_kwh,
    )

    assert result.schedule.actions[0].action == "self_consumption"


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_capped_bonus_free_import_resets_for_next_tariff_day(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
    )
    optimizer.set_quota_bonus_groups(
        import_group_ids=["2026-07-28", "2026-07-29"],
        import_caps_by_group={
            "2026-07-28": 5.7,
            "2026-07-29": 5.7,
        },
        export_group_ids=None,
        export_caps_by_group=None,
    )

    result = optimizer.optimize(
        import_prices=[0.3517, 0.3517],
        export_prices=[0.05, 0.05],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.7, 0.7],
        current_soc=1.0,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517, 0.3517],
        import_bonus_cap_kwh=11.4,
    )

    assert [action.action for action in result.schedule.actions] == [
        "charge",
        "charge",
    ]


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_partial_bonus_consumes_quota_before_later_free_bonus_slot(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.98,
        interval_minutes=60,
        horizon_hours=2,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.50, 0.3517],
        export_prices=[0.05, 0.05],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.7, 0.7],
        current_soc=0.98,
        allow_battery_export=[False, False],
        allow_grid_charge=True,
        import_bonus_prices=[0.20, 0.3517],
        import_bonus_cap_kwh=5.7,
    )

    assert result.free_import_command_slots == [False, False]
    imported_kwh = sum(result.grid_import_w) / 1000.0 * optimizer.dt_hours
    assert imported_kwh <= 5.701


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize("target_charge_power_supported", [False, True])
def test_raw_zero_price_remains_free_with_exhausted_optional_bonus(
    battery_optimizer_module,
    monkeypatch,
    backend,
    target_charge_power_supported,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
        target_charge_power_supported=target_charge_power_supported,
    )

    result = optimizer.optimize(
        import_prices=[0.0],
        export_prices=[0.05],
        solar_forecast=[0.0],
        load_forecast=[0.7],
        current_soc=1.0,
        allow_battery_export=[False],
        allow_grid_charge=True,
        import_bonus_prices=[0.10],
        import_bonus_cap_kwh=0.0,
    )

    assert result.free_import_command_slots == [True]
    assert result.schedule.actions[0].action == "charge"


def test_charge_by_time_reachability_uses_quota_backed_free_command_mask(
    battery_optimizer_module,
):
    module = battery_optimizer_module
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=2_000,
        max_discharge_w=2_000,
        efficiency=1.0,
        backup_reserve=0.40,
        hardware_reserve=0.40,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = 0.50

    schedule = optimizer._build_schedule(
        3,
        grid_import=[1.0, 0.0, 0.0],
        grid_export=[0.0, 0.0, 0.0],
        battery_charge=[0.0, 0.0, 0.0],
        battery_discharge=[0.0, 0.0, 0.0],
        solar=[0.0, 0.0, 0.0],
        load=[1.0, 0.0, 0.0],
        soc_0=0.40,
        import_prices=[0.3517, 0.3517, 0.50],
        export_prices=[0.0, 0.0, 0.0],
        allow_grid_charge=True,
        grid_charge_allowed=[False, True, False],
        free_import_command_slots=[False, True, False],
    )

    assert schedule.actions[0].action == "self_consumption"
    assert schedule.actions[1].action == "charge"


def test_infeasible_hold_propagates_quota_backed_free_command_mask(
    battery_optimizer_module,
):
    module = battery_optimizer_module
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=1.0,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer._solve_self_consumption_hold(
        n=1,
        import_prices=[0.3517],
        export_prices=[0.05],
        solar=[0.0],
        load=[0.7],
        soc_0=1.0,
        cost_function="cost",
        allow_battery_export=[False],
        block_battery_charge=[False],
        allow_grid_charge=True,
        grid_charge_allowed=[True],
        export_bonus_prices=[0.0],
        export_bonus_cap_kwh=0.0,
        import_bonus_prices=[0.3517],
        import_bonus_cap_kwh=50.0,
    )

    assert result.feasible is False
    assert result.free_import_command_slots == [True]
    assert result.schedule.actions[0].action == "charge"


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_free_import_emission_obeys_grid_charge_soc_cap(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """The free-import override cannot bypass the modeled grid-charge cap."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_import_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.40,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[-0.10],
        export_prices=[0.0],
        solar_forecast=[0.0],
        load_forecast=[0.0],
        current_soc=0.10,
        allow_battery_export=[False],
        allow_grid_charge=True,
    )

    action = result.schedule.actions[0]
    assert action.action == "charge"
    assert action.power_w == pytest.approx(3000.0, abs=0.1)
    assert action.battery_charge_w == pytest.approx(3000.0, abs=0.1)
    assert action.soc == pytest.approx(0.40, abs=1e-6)
    assert result.grid_import_w == pytest.approx([3000.0], abs=0.1)

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[-0.10],
        export_prices=[0.0],
        solar=[0.0],
        load=[0.0],
        initial_soc=0.10,
    )
    action = reconciled.schedule.actions[0]
    assert action.action == "charge"
    assert action.power_w == pytest.approx(3000.0, abs=0.1)
    assert action.battery_charge_w == pytest.approx(3000.0, abs=0.1)
    assert action.soc == pytest.approx(0.40, abs=1e-6)
    assert reconciled.grid_import_w == pytest.approx([3000.0], abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize(
    ("target_charge_power_supported", "expected_action"),
    ((False, "self_consumption"), (True, "charge")),
)
def test_near_cap_partial_charge_requires_target_power_control(
    battery_optimizer_module,
    monkeypatch,
    backend,
    target_charge_power_supported,
    expected_action,
):
    """Ticket #319: fixed-rate hardware must not receive a partial cap top-up."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.20,
        grid_charge_soc_cap=0.98,
        interval_minutes=5,
        horizon_hours=1,
        terminal_weight=1.0,
        target_charge_power_supported=target_charge_power_supported,
    )

    result = optimizer.optimize(
        import_prices=[0.0] * 12,
        export_prices=[0.05] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.7] * 12,
        current_soc=0.979,
        allow_battery_export=[False] * 12,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 12,
        disable_idle=True,
    )

    action = result.schedule.actions[0]
    assert action.action == expected_action
    if target_charge_power_supported:
        assert 0.0 < action.power_w < 5_000.0
    else:
        assert action.power_w == pytest.approx(0.0, abs=0.1)
        assert action.battery_charge_w == pytest.approx(0.0, abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_default_grid_soc_cap_preserves_targetless_charge_command(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """The fixed-rate guard must not change historical default-cap charging."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.20,
        interval_minutes=5,
        horizon_hours=1,
        terminal_weight=1.0,
        target_charge_power_supported=False,
    )

    result = optimizer.optimize(
        import_prices=[0.0] * 12,
        export_prices=[0.05] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[0.7] * 12,
        current_soc=0.979,
        allow_battery_export=[False] * 12,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * 12,
        disable_idle=True,
    )

    action = result.schedule.actions[0]
    assert action.action == "charge"
    assert action.power_w > 0.0
    assert action.battery_charge_w > 0.0


@pytest.mark.parametrize("backend", ["highs", "greedy"])
@pytest.mark.parametrize("load_kw", [0.0, 1.0])
def test_free_import_at_grid_soc_cap_stops_charge_command(
    battery_optimizer_module,
    monkeypatch,
    backend,
    load_kw,
):
    """A free-price slot must not command grid charge at the configured cap."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_import_w=6_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.40,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.0],
        export_prices=[0.0],
        solar_forecast=[0.0],
        load_forecast=[load_kw],
        current_soc=0.40,
        allow_battery_export=[False],
        allow_grid_charge=True,
    )

    emitted = result.schedule.actions[0]
    assert emitted.action == "self_consumption"
    assert emitted.power_w == pytest.approx(0.0, abs=0.1)
    assert emitted.battery_charge_w == pytest.approx(0.0, abs=0.1)
    assert emitted.battery_discharge_w == pytest.approx(0.0, abs=0.1)
    assert emitted.soc == pytest.approx(0.40, abs=1e-6)

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[0.0],
        export_prices=[0.0],
        solar=[0.0],
        load=[load_kw],
        initial_soc=0.40,
    )
    final = reconciled.schedule.actions[0]
    assert final.action == "self_consumption"
    assert final.power_w == pytest.approx(0.0, abs=0.1)
    assert final.battery_charge_w == pytest.approx(0.0, abs=0.1)
    assert final.battery_discharge_w == pytest.approx(0.0, abs=0.1)
    assert final.soc == pytest.approx(0.40, abs=1e-6)
    assert reconciled.grid_import_w == pytest.approx([load_kw * 1000.0], abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_bonus_backed_free_import_stops_at_grid_soc_cap(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """A positive raw price made free by a tariff credit still obeys the cap."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.40,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[0.3517],
        export_prices=[0.05],
        solar_forecast=[0.0],
        load_forecast=[0.7],
        current_soc=0.40,
        allow_battery_export=[False],
        allow_grid_charge=True,
        import_bonus_prices=[0.3517],
        import_bonus_cap_kwh=50.0,
    )

    assert result.free_import_command_slots == [True]
    assert result.schedule.actions[0].action == "self_consumption"
    assert result.schedule.actions[0].power_w == pytest.approx(0.0, abs=0.1)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_free_import_command_stops_after_cap_headroom_is_exhausted(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Later free intervals stop charging mode once cap headroom is exhausted."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_import_w=6_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.40,
        interval_minutes=60,
        horizon_hours=3,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[-0.10, -0.10, -0.10],
        export_prices=[0.0, 0.0, 0.0],
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[1.0, 1.0, 1.0],
        current_soc=0.30,
        allow_battery_export=[False, False, False],
        allow_grid_charge=True,
    )
    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[-0.10, -0.10, -0.10],
        export_prices=[0.0, 0.0, 0.0],
        solar=[0.0, 0.0, 0.0],
        load=[1.0, 1.0, 1.0],
        initial_soc=0.30,
    )

    assert [action.action for action in reconciled.schedule.actions] == [
        "charge",
        "self_consumption",
        "self_consumption",
    ]
    assert [action.power_w for action in reconciled.schedule.actions] == pytest.approx(
        [1000.0, 0.0, 0.0], abs=0.1
    )
    assert [
        action.battery_charge_w for action in reconciled.schedule.actions
    ] == pytest.approx([1000.0, 0.0, 0.0], abs=0.1)
    assert [action.soc for action in reconciled.schedule.actions] == pytest.approx(
        [0.40, 0.40, 0.40], abs=1e-6
    )
    assert reconciled.grid_import_w == pytest.approx(
        [2000.0, 1000.0, 1000.0], abs=0.1
    )
    assert reconciled.grid_export_w == pytest.approx([0.0, 0.0, 0.0], abs=0.1)
    assert reconciled.schedule.predicted_cost == pytest.approx(-0.40, abs=0.01)
    assert reconciled.schedule.predicted_savings == pytest.approx(0.10, abs=0.01)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_solar_only_charge_above_grid_soc_cap_uses_self_consumption(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    """Solar remains physical flow without forced grid charge above the cap."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_import_w=5_000,
        efficiency=1.0,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        grid_charge_soc_cap=0.40,
        interval_minutes=60,
        horizon_hours=1,
        terminal_weight=0.0,
    )

    result = optimizer.optimize(
        import_prices=[-0.10],
        export_prices=[0.0],
        solar_forecast=[3.0],
        load_forecast=[0.0],
        current_soc=0.50,
        allow_battery_export=[False],
        allow_grid_charge=True,
    )
    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=[-0.10],
        export_prices=[0.0],
        solar=[3.0],
        load=[0.0],
        initial_soc=0.50,
    )

    action = reconciled.schedule.actions[0]
    assert action.action == "self_consumption"
    assert action.power_w == pytest.approx(3000.0, abs=0.1)
    assert action.battery_charge_w == pytest.approx(3000.0, abs=0.1)
    assert action.soc == pytest.approx(0.80, abs=1e-6)
    assert reconciled.grid_import_w == pytest.approx([0.0], abs=0.1)


def test_non_free_clipped_charge_still_returns_to_self_consumption(
    battery_optimizer_module,
):
    """The full-slot command exception stops immediately above the free threshold."""
    module = battery_optimizer_module
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=5000,
        horizon_hours=1,
    )
    timestamp = datetime(2026, 7, 13, 0, 0, tzinfo=timezone.utc)
    schedule = module.OptimizationSchedule(
        actions=[
            module.ScheduleAction(
                timestamp=timestamp,
                action="charge",
                power_w=5000.0,
                soc=1.0,
                battery_charge_w=5000.0,
                battery_discharge_w=0.0,
            )
        ],
        predicted_cost=0.0,
        predicted_savings=0.0,
        last_updated=timestamp,
    )

    reconciled = optimizer.reconcile_result_with_schedule(
        module.OptimizerResult(schedule=schedule),
        schedule,
        import_prices=[0.0011],
        export_prices=[0.0],
        solar=[0.0],
        load=[0.0],
        initial_soc=1.0,
    )

    final = reconciled.schedule.actions[0]
    assert final.action == "self_consumption"
    assert final.power_w == pytest.approx(0.0, abs=0.1)
    assert final.battery_charge_w == pytest.approx(0.0, abs=0.1)
    assert final.battery_discharge_w == pytest.approx(0.0, abs=0.1)
    assert final.soc == pytest.approx(1.0, abs=1e-6)


def test_realistic_48_hour_flow_power_shape_does_not_collapse_to_greedy(
    battery_optimizer_module,
    monkeypatch,
):
    """Two Happy Hours plus cheap import and solar must converge under HiGHS."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    n = 576
    import_prices = [0.35] * n
    export_prices = [0.05] * n
    solar = [0.0] * n
    load = [0.8] * n
    allow_export = [False] * n
    block_charge = [False] * n
    priority_export = [False] * n

    for start, end, price in ((20, 44, 0.50), (400, 424, 0.60)):
        for idx in range(start, end):
            export_prices[idx] = price
            allow_export[idx] = True
            block_charge[idx] = True
            priority_export[idx] = True
    for idx in range(80, 104):
        import_prices[idx] = 0.10
    for idx in range(200, 236):
        solar[idx] = 4.0

    optimizer = module.BatteryOptimizer(
        capacity_wh=13_500,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_import_w=7_000,
        max_grid_export_w=5_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=48,
        terminal_weight=0.30,
    )

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=solar,
        load_forecast=load,
        current_soc=0.80,
        allow_battery_export=allow_export,
        block_battery_charge=block_charge,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * n,
        priority_export_slots=priority_export,
        priority_export_enabled=True,
        disable_idle=False,
    )

    assert result.solver_used == "highs"
    assert result.lp_stats["mode_converged"] is True
    assert result.lp_stats["mode_iterations"] <= module.MODE_PROJECTION_MAX_ITERATIONS
    assert any(action.action == "charge" for action in result.schedule.actions)
    assert any(action.action == "export" for action in result.schedule.actions)
    assert max(result.grid_export_w) > 100.0
    assert result.lp_stats["mode_iterations"] <= module.MODE_PROJECTION_MAX_ITERATIONS
    assert len(result.schedule.actions) == n


def test_no_idle_two_day_plan_projects_after_draining_to_floor(
    battery_optimizer_module,
    monkeypatch,
):
    """A No-Idle two-day plan that reaches the floor keeps its projection."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    n = 576
    import_prices = [0.25] * n
    export_prices = [0.05] * n
    solar = [0.0] * n
    load = [1.2] * n
    allow_export = [False] * n
    block_charge = [False] * n
    priority_export = [False] * n
    for start, end, price in ((42, 66, 0.70), (380, 410, 0.55)):
        for idx in range(start, end):
            export_prices[idx] = price
            allow_export[idx] = True
            block_charge[idx] = True
            priority_export[idx] = True
    cheap = [
        0.15, 0.10, 0.15, 0.15, 0.10, 0.15, 0.15, 0.15,
        0.10, 0.10, 0.15, 0.05, 0.05, 0.15, 0.10, 0.10,
        0.15, 0.05, 0.10, 0.05, 0.05, 0.15, 0.15, 0.10,
    ]
    solar_shape = [
        4.0, 4.0, 6.0, 6.0, 4.0, 4.0, 4.0, 2.5,
        2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 4.0,
        6.0, 2.5, 2.5, 6.0, 4.0, 4.0, 4.0, 4.0,
    ]
    import_prices[81:105] = cheap
    solar[212:236] = solar_shape
    optimizer = module.BatteryOptimizer(
        capacity_wh=27_000,
        max_charge_w=7_000,
        max_discharge_w=3_000,
        max_grid_import_w=7_000,
        max_grid_export_w=5_000,
        efficiency=0.95,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=48,
        terminal_weight=0.30,
    )

    result = optimizer.optimize(
        import_prices=import_prices,
        export_prices=export_prices,
        solar_forecast=solar,
        load_forecast=load,
        current_soc=0.3327574593,
        allow_battery_export=allow_export,
        block_battery_charge=block_charge,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * n,
        priority_export_slots=priority_export,
        priority_export_enabled=True,
        disable_idle=True,
    )

    assert result.solver_used == "highs"
    assert result.feasible is True
    # This plan empties the battery to the hardware floor. The later pass was
    # infeasible until the floor slot's required discharge got slack (ticket
    # 410); retention after a failed pass is covered in the export guard tests.
    assert result.lp_stats.get("fallback_reason") is None
    assert result.lp_stats["mode_converged"] is True
    assert any(action.action == "charge" for action in result.schedule.actions)


@pytest.mark.parametrize("backend", ["highs", "greedy"])
def test_negative_import_does_not_create_same_slot_charge_export_loop(
    battery_optimizer_module,
    monkeypatch,
    backend,
):
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, backend)
    optimizer = _optimizer(
        module,
        backup_reserve=0.10,
        hardware_reserve=0.10,
        max_charge_w=1000,
        horizon_hours=2,
    )

    result = optimizer.optimize(
        import_prices=[-0.10, 0.50],
        export_prices=[0.20, 0.0],
        solar_forecast=[0.0, 0.0],
        load_forecast=[0.0, 1.0],
        current_soc=0.10,
        allow_battery_export=[True, False],
    )

    first = result.schedule.actions[0]
    assert first.action == "charge"
    assert first.battery_charge_w == pytest.approx(1000.0, abs=0.1)
    assert first.battery_discharge_w == pytest.approx(0.0, abs=0.1)
    assert result.grid_export_w[0] == pytest.approx(0.0, abs=0.1)


def test_zero_fit_hold_survives_projection_just_above_the_reserve_floor(
    battery_optimizer_module,
    monkeypatch,
):
    """Ticket #391: the zero-FIT RTE hold must work near the reserve too.

    The guard used to inherit the ``backup_reserve + 0.05`` band, so it was
    inert exactly where the reporter saw the battery drain to its floor and
    then buy the same energy back inside the same price window.
    """
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=27_000,
        max_charge_w=10_000,
        max_discharge_w=10_000,
        efficiency=0.92,
        backup_reserve=0.20,
        hardware_reserve=0.20,
        interval_minutes=60,
        horizon_hours=12,
        terminal_weight=0.30,
    )

    result = optimizer.optimize(
        import_prices=[0.081] * 4 + [0.55] * 8,
        export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12,
        load_forecast=[1.0] * 12,
        current_soc=0.22,
        allow_battery_export=[False] * 12,
        allow_grid_charge=True,
        disable_idle=False,
    )

    actions = result.schedule.actions
    assert result.lp_stats["mode_converged"] is True
    assert actions[0].action == "idle"
    assert actions[0].battery_discharge_w == pytest.approx(0.0)
    assert actions[0].reason == module.RTE_ECONOMIC_HOLD_REASON
    # The later grid charge in the same window is still planned; only the
    # avoidable drain to the floor ahead of it is gone.
    assert any(action.action == "charge" for action in actions[1:4])


def test_zero_fit_hold_does_not_flip_on_a_hairline_soc_difference(
    battery_optimizer_module,
    monkeypatch,
):
    """Ticket #391: emitted action must not flip across ``reserve + 0.05``."""
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")

    def _slot_zero(current_soc):
        optimizer = module.BatteryOptimizer(
            capacity_wh=27_000,
            max_charge_w=10_000,
            max_discharge_w=10_000,
            efficiency=0.92,
            backup_reserve=0.20,
            hardware_reserve=0.20,
            interval_minutes=60,
            horizon_hours=12,
            terminal_weight=0.30,
        )
        result = optimizer.optimize(
            import_prices=[0.081] * 4 + [0.55] * 8,
            export_prices=[0.0] * 12,
            solar_forecast=[0.0] * 12,
            load_forecast=[1.0] * 12,
            current_soc=current_soc,
            allow_battery_export=[False] * 12,
            allow_grid_charge=True,
            disable_idle=False,
        )
        return result.schedule.actions[0]

    above_band = _slot_zero(0.2501)
    inside_band = _slot_zero(0.2500)

    assert above_band.action == inside_band.action == "idle"
    assert above_band.battery_discharge_w == pytest.approx(0.0)
    assert inside_band.battery_discharge_w == pytest.approx(0.0)


def test_hold_at_the_reserve_floor_still_uses_self_consumption(
    battery_optimizer_module,
):
    """At or below the optimizer reserve the natural-use mapping is unchanged."""
    module = battery_optimizer_module
    optimizer = _optimizer(
        module,
        backup_reserve=0.20,
        hardware_reserve=0.05,
        horizon_hours=2,
    )

    schedule = optimizer._build_schedule(
        n=2,
        grid_import=[0.7, 1.7],
        grid_export=[0.0, 0.0],
        battery_charge=[0.0, 1.0],
        battery_discharge=[0.0, 0.0],
        solar=[0.0, 0.0],
        load=[0.7, 0.7],
        soc_0=0.20,
        import_prices=[0.10, 0.10],
        export_prices=[0.0, 0.0],
        allow_grid_charge=True,
        grid_charge_allowed=[True, True],
        disable_idle=False,
    )

    assert schedule.actions[0].action == "self_consumption"


@pytest.mark.parametrize(
    ("load_kw", "current_soc"),
    [(2.0, 0.1777), (1.5, 0.1777), (3.33337, 0.15), (2.11117, 0.1777)],
)
def test_self_use_drain_to_floor_keeps_mode_projection_feasible(
    battery_optimizer_module,
    monkeypatch,
    load_kw,
    current_soc,
):
    """Ticket 410: a plan that empties the battery must not fail projection.

    The slot that reaches the floor discharges only what is left. Requiring
    that exact amount again made the next command-mode pass infeasible, so
    the previous plan was retained with a warning on every solve.
    """
    module = battery_optimizer_module
    _select_backend(module, monkeypatch, "highs")
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000,
        max_charge_w=5_000,
        max_discharge_w=5_000,
        max_grid_export_w=5_000,
        backup_reserve=0.05,
        hardware_reserve=0.05,
        interval_minutes=5,
        horizon_hours=4,
        allow_greedy_fallback=False,
    )
    n = 48
    start = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)

    result = optimizer.optimize(
        import_prices=[0.3] * n,
        export_prices=[0.09] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[load_kw] * n,
        current_soc=current_soc,
        allow_battery_export=True,
        schedule_timestamps=[start + timedelta(minutes=5 * i) for i in range(n)],
    )

    assert result.feasible and result.solver_used == "highs"
    assert result.lp_stats.get("fallback_reason") is None
    assert result.lp_stats["mode_converged"] is True
    # The battery still runs down to the floor while covering the home.
    assert min(action.soc for action in result.schedule.actions) == pytest.approx(
        0.05, abs=1e-3
    )
