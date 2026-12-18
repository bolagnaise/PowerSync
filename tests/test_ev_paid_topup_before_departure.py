"""Paid grid top-ups sit just before the departure, not now (TESSY, 2026-12-19).

GloBird FOUR4FREE: 0c from 10:00 to 14:00 every day, 31c for most other hours.
On Saturday at 07:00 the car needs a little more than the free windows before
Monday's 05:00 departure can hold. Picking the earliest 31c hour started the
car straight away, fed by a Powerwall at 17%, and the next replan dropped the
window again. The paid remainder belongs in the last hours before departure,
so the free windows run first.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from test_ev_price_level_ownership import VIN, _FakeConfigEntry, _FakeHass, ev_planner

TZ = timezone(timedelta(hours=10))
NOW = datetime(2026, 12, 19, 7, 0)
DEPARTURE = datetime(2026, 12, 21, 5, 0)


def _planner(monkeypatch):
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: NOW.replace(tzinfo=TZ))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda v: v.astimezone(TZ), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_battery_schedule = None
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 15.0)
    return planner


def _four4free_prices(hours):
    prices = []
    for hour in range(hours):
        at = NOW + timedelta(hours=hour)
        free = 10 <= at.hour < 14
        prices.append(ev_planner.PriceForecast(
            hour=at.isoformat(),
            import_cents=0.0 if free else 31.0,
            export_cents=0.0,
            period="offpeak" if free else "peak",
        ))
    return prices


def _plan(planner, prices, *, target_time, energy_kwh):
    no_solar = [
        ev_planner.SurplusForecast(hour=p.hour, solar_kw=0, load_kw=0, surplus_kw=0, confidence=0.5)
        for p in prices
    ]
    return asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=44, target_soc=80, target_time=target_time,
        energy_needed_kwh=energy_kwh, charger_power_kw=3.68, surplus_forecast=no_solar,
        price_forecast=prices, max_grid_price_cents=31.0,
    ))


def test_paid_topup_waits_for_the_hours_before_departure(monkeypatch):
    planner = _planner(monkeypatch)
    # Two free 4 h windows at 3.68 kW hold about 29.4 kWh; the car needs 32.
    plan = _plan(planner, _four4free_prices(46), target_time=DEPARTURE, energy_kwh=32.0)

    paid = [w for w in plan.windows if w.price_cents_kwh > 0]
    free = [w for w in plan.windows if w.price_cents_kwh <= 0]
    assert sum(w.estimated_energy_kwh for w in free) > 29.0
    assert paid, "the shortfall is still planned from the grid"
    for window in paid:
        start = datetime.fromisoformat(window.start_time).replace(tzinfo=None)
        assert start >= datetime(2026, 12, 21, 4, 0), window.start_time
    assert not any(
        datetime.fromisoformat(w.start_time).replace(tzinfo=None) < datetime(2026, 12, 19, 10, 0)
        for w in plan.windows
    ), "nothing charges at 31c on Saturday morning"
    assert plan.can_meet_target


def test_without_departure_paid_grid_still_runs_earliest_first(monkeypatch):
    planner = _planner(monkeypatch)
    plan = _plan(planner, _four4free_prices(24), target_time=None, energy_kwh=16.0)

    paid = sorted(
        datetime.fromisoformat(w.start_time).replace(tzinfo=None)
        for w in plan.windows if w.price_cents_kwh > 0
    )
    assert paid and paid[0] == NOW
