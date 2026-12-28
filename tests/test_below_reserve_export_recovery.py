"""A battery below its reserve must still plan export once it has recharged."""

from __future__ import annotations

import pytest

from test_greedy_priority_export import (
    battery_optimizer_module as _battery_optimizer_module_fixture,
)

battery_optimizer_module = _battery_optimizer_module_fixture

N = 24  # hourly from 09:00
EVENING = range(8, 12)  # 17:00-21:00
CAPACITY_KWH = 50.0


def _plan(module, *, cost, soc=0.10, solar_kw=10.0, midday_export=0.01):
    optimizer = module.BatteryOptimizer(
        capacity_wh=CAPACITY_KWH * 1000, max_charge_w=16_000,
        max_discharge_w=16_000, max_grid_export_w=5_000,
        backup_reserve=0.15, hardware_reserve=0.0,
        interval_minutes=60, horizon_hours=N,
    )
    result = optimizer.optimize(
        import_prices=[0.60 if t in EVENING else 0.10 for t in range(N)],
        export_prices=[
            0.40 if t in EVENING else midday_export for t in range(N)
        ],
        solar_forecast=[solar_kw if t < 8 else 0.0 for t in range(N)],
        load_forecast=[1.0] * N,
        current_soc=soc,
        acquisition_cost_kwh=cost,
        allow_battery_export=[True] * N,
        allow_grid_charge=False,
        priority_export_slots=[t in EVENING for t in range(N)],
        priority_export_enabled=True,
    )
    assert result.feasible
    assert result.solver_used == "highs"
    return result


def _evening_export_kwh(result):
    return sum(result.battery_to_grid_w[t] if result.battery_to_grid_w
               else result.grid_export_w[t] for t in EVENING) / 1000


# Solar-filled batteries cost a fraction of a cent per kWh. Below the lowest
# feed-in price every daytime slot looks profitable to export from.
@pytest.mark.parametrize("cost", (0.0006, 0.009, 0.011, 0.05))
def test_solar_recharge_restores_the_evening_export(battery_optimizer_module, cost):
    assert _evening_export_kwh(_plan(battery_optimizer_module, cost=cost)) > 15.0


def test_plan_matches_the_one_made_just_above_the_reserve(battery_optimizer_module):
    below = _evening_export_kwh(_plan(battery_optimizer_module, cost=0.0006, soc=0.149))
    above = _evening_export_kwh(_plan(battery_optimizer_module, cost=0.0006, soc=0.151))
    assert below == pytest.approx(above, abs=0.2)


def test_no_export_when_nothing_can_refill_the_battery(battery_optimizer_module):
    result = _plan(battery_optimizer_module, cost=0.0006, solar_kw=0.0)
    assert _evening_export_kwh(result) == pytest.approx(0.0, abs=0.01)


def test_export_still_waits_until_the_reserve_is_reached(battery_optimizer_module):
    # High feed-in all day must not sell energy from below the reserve.
    result = _plan(battery_optimizer_module, cost=0.0006, midday_export=0.30)
    for action in result.schedule.actions:
        if action.action == "export":
            assert action.soc >= 0.15 - 1e-6
