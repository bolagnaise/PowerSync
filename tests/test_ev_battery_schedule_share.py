"""A full home battery leaves free-grid hours to the car (owner site, 2026-11-30).

The optimizer's 10:00-14:00 free-grid "charge" block carries its 15.7 kW command
power on every row, but the battery is full by 11:35 and takes nothing after.
The EV planner read the command power, saw the 12 kW site limit as used for the
whole block and planned no charging in the free window.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from test_ev_price_level_ownership import VIN, _FakeConfigEntry, _FakeHass, ev_planner


def test_full_battery_inside_charge_block_leaves_free_grid_to_the_car(monkeypatch):
    tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 11, 30, 21, 46, tzinfo=tz))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda v: v.astimezone(tz), raising=False)
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner._get_battery_schedule = None
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 12.0)

    start = datetime(2026, 12, 1, 10, 0, tzinfo=tz)
    actions = [
        SimpleNamespace(
            timestamp=start + timedelta(minutes=5 * step),
            action="charge",
            power_w=15700,
            battery_charge_w=15700 if step < 19 else 0.0,
        )
        for step in range(48)
    ]
    schedule = SimpleNamespace(actions=actions, to_executor_schedule=lambda: [
        {"timestamp": a.timestamp.isoformat(), "action": a.action, "power_w": a.power_w} for a in actions
    ])
    hass.data.setdefault(ev_planner.DOMAIN, {})[entry.entry_id] = {
        "optimization_coordinator": SimpleNamespace(current_schedule=schedule),
    }

    battery = asyncio.run(planner._get_battery_power_schedule(24))
    assert battery == {"2026-12-01T10:00:00": 15.7, "2026-12-01T11:00:00": 15.7}

    base = datetime(2026, 11, 30, 21, 0)
    prices = []
    for hour in range(24):
        at = base + timedelta(hours=hour)
        free = 10 <= at.hour < 14
        prices.append(ev_planner.PriceForecast(
            hour=at.isoformat(), import_cents=0.0 if free else 31.0, export_cents=0.0,
            period="super_off_peak" if free else "partial_peak",
        ))
    no_solar = [
        ev_planner.SurplusForecast(hour=p.hour, solar_kw=0, load_kw=0, surplus_kw=0, confidence=0.5)
        for p in prices
    ]
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=45, target_soc=70, target_time=None,
        energy_needed_kwh=23.9, charger_power_kw=7.36, surplus_forecast=no_solar,
        price_forecast=prices, max_grid_price_cents=0, battery_power_schedule=battery,
    ))

    assert [(w.start_time, w.end_time) for w in plan.windows] == [
        ("2026-12-01T12:00:00", "2026-12-01T13:00:00"),
        ("2026-12-01T13:00:00", "2026-12-01T14:00:00"),
    ]
    assert all(w.price_cents_kwh == 0 for w in plan.windows)
