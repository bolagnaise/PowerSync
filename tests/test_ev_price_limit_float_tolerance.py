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
