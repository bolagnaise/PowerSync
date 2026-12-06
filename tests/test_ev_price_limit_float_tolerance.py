"""A tariff exactly at the Smart Schedule price limit is grid-eligible (ticket 150).

The site's tariff is 0.066 $/kWh from 12:00 to 17:00.  Scaled to cents that is
6.6000000000000005c, so the inclusive 6.6c limit excluded every afternoon slot
and the card showed "Can reach 66% by 16:00" with no charging planned.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from test_ev_price_level_ownership import VIN, _FakeConfigEntry, _FakeHass, ev_planner


def test_dollar_tariff_equal_to_limit_is_allowed():
    price = 0.066 * 100.0
    assert price > 6.6  # the float noise the planner receives
    assert ev_planner.is_smart_schedule_grid_price_allowed(
        source="grid_offpeak", price_cents=price, max_grid_price_cents=6.6, priority="cost_optimized",
    )
    assert not ev_planner.is_smart_schedule_grid_price_allowed(
        source="grid_offpeak", price_cents=6.61, max_grid_price_cents=6.6, priority="cost_optimized",
    )
    assert ev_planner.price_within_limit_cents(price, 6.6)
    assert not ev_planner.price_within_limit_cents(6.7, 6.6)


def test_cheapest_plan_uses_afternoon_tariff_equal_to_limit(monkeypatch):
    tz = timezone(timedelta(hours=11))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 12, 3, 11, 30, tzinfo=tz))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda v: v.astimezone(tz), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_battery_schedule = None
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 15.0)

    base = datetime(2026, 12, 3, 11, 0)
    prices = []
    for hour in range(12):
        at = base + timedelta(hours=hour)
        cheap = 12 <= at.hour < 17
        prices.append(ev_planner.PriceForecast(
            hour=at.isoformat(), import_cents=(0.066 if cheap else 0.2402) * 100.0,
            export_cents=2.0, period="offpeak" if cheap else "shoulder",
        ))
    no_solar = [
        ev_planner.SurplusForecast(hour=p.hour, solar_kw=0, load_kw=0, surplus_kw=0, confidence=0.5)
        for p in prices
    ]
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=50, target_soc=80, target_time=datetime(2026, 12, 3, 16, 0),
        energy_needed_kwh=20.0, charger_power_kw=7.0, surplus_forecast=no_solar,
        price_forecast=prices, max_grid_price_cents=6.6,
    ))

    assert plan.windows, "an afternoon priced exactly at the limit must be planned"
    assert all("2026-12-03T12:00:00" <= w.start_time < "2026-12-03T16:00:00" for w in plan.windows)
    assert all(abs(w.price_cents_kwh - 6.6) < 1e-6 for w in plan.windows)


def _afternoon_solar_plan(monkeypatch, *, import_dollars=0.066, max_grid_price_cents=6.6):
    """YF88 at 14:30: spare solar below the charger rate, tariff at the 6.6c limit."""
    tz = timezone(timedelta(hours=11))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 12, 6, 14, 0, tzinfo=tz))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda v: v.astimezone(tz), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_battery_schedule = None
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 15.0)

    base = datetime(2026, 12, 6, 14, 0)
    prices = [
        ev_planner.PriceForecast(
            hour=(base + timedelta(hours=h)).isoformat(), import_cents=import_dollars * 100.0,
            export_cents=2.0, period="offpeak",
        )
        for h in range(2)
    ]
    solar = [
        ev_planner.SurplusForecast(hour=p.hour, solar_kw=8.0, load_kw=1.5, surplus_kw=6.5, confidence=0.7)
        for p in prices
    ]
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=34, target_soc=80, target_time=datetime(2026, 12, 6, 16, 0),
        energy_needed_kwh=31.3, charger_power_kw=11.0, surplus_forecast=solar,
        price_forecast=prices, max_grid_price_cents=max_grid_price_cents,
    ))
    return plan


def test_cheapest_tops_up_solar_interval_from_grid_at_limit(monkeypatch):
    """Ticket 150 rev 108: solar claimed each interval and the grid top-up was dropped."""
    plan = _afternoon_solar_plan(monkeypatch)

    solar = [w for w in plan.windows if w.source == "solar_surplus"]
    grid = [w for w in plan.windows if w.source.startswith("grid")]
    assert solar, "spare solar is still used first"
    assert grid, "grid at or below the price limit must make up the difference"
    assert plan.estimated_grid_kwh > 0
    # Per interval, solar plus the grid top-up never exceeds the charger.
    for start in {w.start_time for w in plan.windows}:
        assert sum(w.estimated_power_kw for w in plan.windows if w.start_time == start) <= 11.0 + 1e-6


def test_cheapest_keeps_solar_only_above_price_limit(monkeypatch):
    plan = _afternoon_solar_plan(monkeypatch, import_dollars=0.2402)

    assert plan.windows
    assert all(w.source == "solar_surplus" for w in plan.windows)
    assert plan.estimated_grid_kwh == 0


import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock


@pytest.mark.parametrize(
    ("price", "no_grid", "expected_source"),
    [
        (0.066 * 100.0, False, "grid_offpeak"),  # at the limit: top up from grid
        (24.02, False, "solar_surplus"),  # live price now above the limit
        (None, False, "solar_surplus"),  # live price unknown
        (0.066 * 100.0, True, "solar_surplus"),  # grid import limited
    ],
)
def test_concurrent_solar_and_grid_window_runs_grid_within_limit(
    monkeypatch, price, no_grid, expected_source,
):
    now = datetime(2026, 12, 6, 3, 30, tzinfo=timezone.utc)  # 14:30 +11
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    start, end = "2026-12-06T03:00:00+00:00", "2026-12-06T04:00:00+00:00"
    windows = [
        ev_planner.PlannedChargingWindow(
            start_time=start, end_time=end, source="solar_surplus",
            estimated_power_kw=6.5, estimated_energy_kwh=6.5, price_cents_kwh=2.0,
            reason="cost_optimized",
        ),
        ev_planner.PlannedChargingWindow(
            start_time=start, end_time=end, source="grid_offpeak",
            estimated_power_kw=4.5, estimated_energy_kwh=4.5, price_cents_kwh=6.6,
            reason="cost_optimized",
        ),
    ]
    plan = SimpleNamespace(windows=windows, target_time=None, max_grid_price_cents=6.6)

    should_charge, _reason, source = asyncio.run(planner.should_charge_now(
        vehicle_id=VIN, plan=plan, current_surplus_kw=6.5, current_price_cents=price,
        current_export_price_cents=0, battery_soc=100, no_grid=no_grid,
    ))

    assert should_charge is True
    assert source == expected_source


def _one_interval_plan(monkeypatch, *, import_cents, export_cents, surplus_kw, charger_kw, grid_cap_kw):
    tz = timezone(timedelta(hours=11))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 12, 6, 14, 0, tzinfo=tz))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda v: v.astimezone(tz), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_battery_schedule = None
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: grid_cap_kw)
    monkeypatch.setattr(
        planner, "_get_solar_surplus_config", AsyncMock(return_value={}), raising=False,
    )
    monkeypatch.setattr(ev_planner, "solar_surplus_price_allows_charging", lambda *a, **k: True)
    hour = datetime(2026, 12, 6, 14, 0).isoformat()
    prices = [ev_planner.PriceForecast(
        hour=hour, import_cents=import_cents, export_cents=export_cents, period="offpeak",
    )]
    solar = [ev_planner.SurplusForecast(
        hour=hour, solar_kw=surplus_kw, load_kw=0, surplus_kw=surplus_kw, confidence=0.7,
    )]
    return asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=20, target_soc=90, target_time=datetime(2026, 12, 6, 15, 0),
        energy_needed_kwh=50.0, charger_power_kw=charger_kw, surplus_forecast=solar,
        price_forecast=prices, max_grid_price_cents=6.6,
    ))


def test_free_grid_after_negative_export_solar_stays_within_charger(monkeypatch):
    plan = _one_interval_plan(
        monkeypatch, import_cents=0.0, export_cents=-5.0, surplus_kw=5.0, charger_kw=7.0, grid_cap_kw=20.0,
    )
    assert sum(w.estimated_power_kw for w in plan.windows) <= 7.0 + 1e-6
    assert plan.estimated_solar_kwh + plan.estimated_grid_kwh <= 7.0 + 1e-6


def test_paid_top_up_stays_within_site_import_budget(monkeypatch):
    plan = _one_interval_plan(
        monkeypatch, import_cents=6.6, export_cents=2.0, surplus_kw=2.0, charger_kw=7.4, grid_cap_kw=4.6,
    )
    solar = sum(w.estimated_power_kw for w in plan.windows if w.source == "solar_surplus")
    grid = sum(w.estimated_power_kw for w in plan.windows if w.source.startswith("grid"))
    assert solar > 0 and grid > 0
    assert solar + grid <= 7.4 + 1e-6
    assert grid <= 4.6 + 1e-6, "the top-up must not plan more grid import than the site allows"


def test_other_car_solar_and_grid_top_up_reservations_add(monkeypatch):
    now = datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    start, end = "2026-12-06T03:00:00+00:00", "2026-12-06T04:00:00+00:00"
    plan = SimpleNamespace(windows=[
        SimpleNamespace(start_time=start, end_time=end, source="solar_surplus", estimated_power_kw=3.0),
        SimpleNamespace(start_time=start, end_time=end, source="grid_offpeak", estimated_power_kw=4.0),
        # A legacy same-family overlap is still one draw.
        SimpleNamespace(start_time=start, end_time=end, source="grid_offpeak", estimated_power_kw=2.0),
    ])
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._state = {"OTHER": SimpleNamespace(last_decision="charging", current_plan=plan)}
    executor._settings = {"OTHER": SimpleNamespace(enabled=True)}
    reservations = executor._other_planned_ev_power_schedule(VIN)
    assert max(reservations.powers_kw) == 7.0
