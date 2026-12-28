"""Energy of unknown origin held in the reserve must not cancel an export."""

from __future__ import annotations

import importlib
import sys

import pytest

from test_battery_export_allowed_slots import (
    _provenance_coordinator,
    opt_module as _opt_module_fixture,
)

opt_module = _opt_module_fixture

CAPACITY_WH = 54_000
# The stored energy of a Powerwall site at 19:28 while it exported at 8c.
SOLAR, GRID, GRID_COST, UNKNOWN = 5.408147, 19.653669, 0.011828, 9.030038
IMPORT = 0.31
EXPORT = 0.08


def _site(opt_module, *, unknown=UNKNOWN, reserve=0.20, applied=0.38):
    coordinator = _provenance_coordinator(opt_module)
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = reserve
    coordinator._config.backup_reserve = applied
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = SOLAR
    coordinator._battery_provenance_grid_kwh = GRID
    coordinator._battery_provenance_grid_cost = GRID_COST
    coordinator._battery_provenance_unknown_kwh = unknown
    return coordinator


def _cost(coordinator, soc=0.632):
    return coordinator._acquisition_cost_for_run(
        import_prices=[IMPORT], current_soc=soc, capacity_wh=CAPACITY_WH,
    )


def _optimizer_module(monkeypatch):
    for name in ("battery_optimizer", "schedule_reader"):
        monkeypatch.delitem(
            sys.modules, f"power_sync.optimization.{name}", raising=False
        )
    return importlib.import_module("power_sync.optimization.battery_optimizer")


def _evening_export_kwh(module, cost):
    """Export planned before a free window that refills the battery."""
    n = 24  # hourly from 19:00; 8c export to 23:00, free import 10:00-14:00
    hours = [(19 + idx) % 24 for idx in range(n)]
    optimizer = module.BatteryOptimizer(
        capacity_wh=CAPACITY_WH, max_charge_w=15_700, max_discharge_w=21_000,
        backup_reserve=0.36, hardware_reserve=0.0, efficiency=0.903,
        interval_minutes=60, horizon_hours=n,
        max_grid_import_w=14_500, max_grid_export_w=10_000,
    )
    result = optimizer.optimize(
        import_prices=[
            0.0 if 10 <= hour < 14 else 0.51 if 18 <= hour < 21 else IMPORT
            for hour in hours
        ],
        export_prices=[EXPORT if 16 <= hour < 23 else 0.0 for hour in hours],
        solar_forecast=[0.0] * n,
        load_forecast=[1.0] * n,
        current_soc=0.632,
        acquisition_cost_kwh=cost,
        allow_grid_charge=True,
        allow_battery_export=[16 <= hour < 23 for hour in hours],
    )
    assert result.feasible
    return sum(result.battery_to_grid_w[:4]) / 1000


def test_unknown_energy_inside_the_reserve_keeps_the_evening_export(
    opt_module, monkeypatch,
):
    blended = (GRID_COST + UNKNOWN * IMPORT) / (SOLAR + GRID + UNKNOWN)
    assert blended > EXPORT  # the average that cancelled the export
    cost = _cost(_site(opt_module))
    assert cost == pytest.approx(GRID_COST / (SOLAR + GRID))

    module = _optimizer_module(monkeypatch)
    assert _evening_export_kwh(module, blended) == pytest.approx(0.0, abs=0.01)
    assert _evening_export_kwh(module, cost) > 5.0


def test_cost_does_not_climb_while_exporting_to_the_floor(opt_module):
    coordinator = _site(opt_module)
    soc = 34.091854 / 54
    while soc > 0.40:
        assert _cost(coordinator, soc) < 0.01
        soc -= 1.0 / 54
        coordinator._record_battery_provenance_interval(
            solar_charge_kwh=0.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
            discharge_kwh=1.0, battery_export_kwh=0.85,
            current_soc=soc, capacity_wh=CAPACITY_WH, telemetry_gap=False,
        )


def test_unknown_energy_above_the_reserve_is_still_priced(opt_module):
    # 20% of 54 kWh holds 10.8 kWh; the other 9.2 kWh could be exported.
    cost = _cost(_site(opt_module, unknown=20.0))
    assert cost == pytest.approx(
        (GRID_COST + 9.2 * IMPORT) / (SOLAR + GRID + 9.2)
    )


def test_eased_floors_use_the_manual_minimum_not_the_applied_reserve(opt_module):
    coordinator = _site(opt_module, unknown=20.0)
    assert coordinator._acquisition_reserve_ratio() == pytest.approx(0.20)
    coordinator._calibration_reserve_override = 0.05
    assert coordinator._acquisition_reserve_ratio() == pytest.approx(0.05)
    coordinator._calibration_reserve_override = None
    coordinator._auto_apply_reserve_enabled = False
    assert coordinator._acquisition_reserve_ratio() == pytest.approx(0.38)


def test_battery_of_only_unknown_energy_keeps_the_import_price(opt_module):
    coordinator = _site(opt_module, unknown=5.0)
    coordinator._battery_provenance_solar_kwh = 0.0
    coordinator._battery_provenance_grid_kwh = 0.0
    coordinator._battery_provenance_grid_cost = 0.0
    assert _cost(coordinator, soc=5 / 54) == pytest.approx(IMPORT)
    assert coordinator._last_acquisition_cost_known_zero is False


@pytest.mark.parametrize("export_share", [0.0, 0.001, 0.85, 1.0])
def test_stepped_soc_never_adds_unknown_energy_while_discharging(
    opt_module, export_share,
):
    """SOC arrives in steps behind the meter; the gap is not new energy."""
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 20.0
    coordinator._battery_provenance_grid_kwh = 20.0
    coordinator._battery_provenance_unknown_kwh = 1.0
    energy = 41.0
    coordinator._reconcile_battery_provenance(
        energy / 54, CAPACITY_WH, reason="startup"
    )
    previous = coordinator._battery_provenance_unknown_kwh
    for _ in range(300):
        energy -= 10 / 120  # 10 kW for 30 seconds
        shown = min(41.0, (int(energy / 0.27) + 1) * 0.27)  # 0.5% SOC steps
        coordinator._record_battery_provenance_interval(
            solar_charge_kwh=0.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
            discharge_kwh=10 / 120, battery_export_kwh=export_share * 10 / 120,
            current_soc=shown / 54, capacity_wh=CAPACITY_WH, telemetry_gap=False,
        )
        # Scaling back to a lagging SOC may restore part of the opening mix,
        # but never more than was there before the discharge.
        assert coordinator._battery_provenance_unknown_kwh <= 1.0 + 1e-9
        assert coordinator._battery_provenance_total_kwh() <= shown + 0.3
    assert coordinator._battery_provenance_unknown_kwh <= previous
    # 25 kWh out: exported solar is gone first, the rest is proportional.
    if export_share == 1.0:
        assert coordinator._battery_provenance_solar_kwh == pytest.approx(0.0, abs=0.01)


@pytest.mark.parametrize("metered_home_use", [10.0, 5.0])
def test_export_after_home_use_does_not_bring_back_used_solar(
    opt_module, metered_home_use,
):
    """10 kWh feeds the home, then the last 5 kWh of solar is exported.

    The battery level is right even when the meter misses part of the use.
    """
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 10.0
    coordinator._battery_provenance_grid_kwh = 10.0
    coordinator._battery_provenance_grid_cost = 5.0
    for discharge, export, left in (
        (metered_home_use, 0.0, 10.0), (5.0, 5.0, 5.0),
    ):
        coordinator._record_battery_provenance_interval(
            solar_charge_kwh=0.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
            discharge_kwh=discharge, battery_export_kwh=export,
            current_soc=left / 54, capacity_wh=CAPACITY_WH, telemetry_gap=False,
        )
    assert coordinator._battery_provenance_solar_kwh == pytest.approx(0.0)
    assert coordinator._battery_provenance_grid_kwh == pytest.approx(5.0)
    assert coordinator._battery_provenance_grid_cost == pytest.approx(2.5)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.0)
