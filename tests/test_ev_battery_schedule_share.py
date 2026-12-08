"""A full home battery leaves free-grid hours to the car (owner site, 2026-11-30).

The optimizer's 10:00-14:00 free-grid "charge" block carries its 15.7 kW command
power on every row, but the battery is full by 11:35 and takes nothing after.
The EV planner read the command power, saw the 12 kW site limit as used for the
whole block and planned no charging in the free window.

The hour the battery fills in is averaged over time (owner site, 2026-12-08):
counting its peak for the whole hour hid the free 1:15-2:00 PM grid.
"""

import asyncio

import pytest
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
    # The battery fills at 11:35: 35 of the 11 o'clock hour's 60 minutes.
    assert battery == pytest.approx({"2026-12-01T10:00:00": 15.7, "2026-12-01T11:00:00": 15.7 * 35 / 60})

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
        ("2026-12-01T11:35:00", "2026-12-01T12:00:00"),
        ("2026-12-01T12:00:00", "2026-12-01T13:00:00"),
        ("2026-12-01T13:00:00", "2026-12-01T14:00:00"),
    ]
    assert all(w.price_cents_kwh == 0 for w in plan.windows)
    # Only the 25 free minutes count, at the charger's rate.
    assert plan.windows[0].estimated_energy_kwh == pytest.approx(7.36 * 25 / 60)


def _planner_with_schedule(monkeypatch, actions):
    tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 12, 8, 12, 30, tzinfo=tz))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda v: v.astimezone(tz), raising=False)
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner._get_battery_schedule = lambda: actions
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 12.0)
    return planner, tz


def test_battery_filling_mid_hour_counts_only_its_charging_minutes(monkeypatch):
    """Battery at 15.7 kW to 1 PM, 14.5 kW to 1:15, full after, home use from 2 PM."""
    tz = timezone(timedelta(hours=10))
    start = datetime(2026, 12, 8, 12, 30, tzinfo=tz)
    actions = []
    for step in range(30):
        at = start + timedelta(minutes=5 * step)
        charge_w = 15700 if at.hour < 13 else 14500 if at.minute < 15 and at.hour == 13 else 0.0
        actions.append({
            "timestamp": at.isoformat(),
            "action": "charge" if at.hour < 14 else "self_consumption",
            "power_w": 15700,
            "battery_charge_w": charge_w,
        })
    planner, _ = _planner_with_schedule(monkeypatch, actions)

    battery = asyncio.run(planner._get_battery_power_schedule(24))

    # The current hour is averaged over the planned part only (12:30-1 PM).
    # 1 PM: 15 minutes at 14.5 kW, then nothing.
    assert battery == pytest.approx({"2026-12-08T12:00:00": 15.7, "2026-12-08T13:00:00": 14.5 / 4})
    # The battery owns the 12 kW limit until 1:15: the car's share starts then.
    power = planner._get_available_ev_power("2026-12-08T13:00:00", 7.36, battery)
    assert power == pytest.approx(7.36)
    assert power.start == datetime(2026, 12, 8, 13, 15)
    # A window that ends while the battery still owns the limit has nothing.
    assert planner._get_available_ev_power(
        "2026-12-08T13:00:00", 7.36, battery,
        interval_start=datetime(2026, 12, 8, 13, 0), interval_end=datetime(2026, 12, 8, 13, 15),
    ) == 0
    assert planner._get_available_ev_power(
        "2026-12-08T12:00:00", 7.36, battery,
    ) == 0


def test_battery_charge_below_site_limit_keeps_its_average(monkeypatch):
    tz = timezone(timedelta(hours=10))
    start = datetime(2026, 12, 8, 10, 0, tzinfo=tz)
    actions = [
        {"timestamp": (start + timedelta(minutes=30 * step)).isoformat(),
         "action": "charge" if step == 0 else "idle",
         "power_w": 6000, "battery_charge_w": 6000}
        for step in range(4)
    ]
    planner, _ = _planner_with_schedule(monkeypatch, actions)

    battery = asyncio.run(planner._get_battery_power_schedule(24))

    assert battery == pytest.approx({"2026-12-08T10:00:00": 3.0})


def _fill_at_quarter_past_one():
    tz = timezone(timedelta(hours=10))
    start = datetime(2026, 12, 8, 12, 30, tzinfo=tz)
    return [
        {"timestamp": (start + timedelta(minutes=5 * step)).isoformat(), "action": "charge",
         "power_w": 15700, "battery_charge_w": 15700 if step < 9 else 0.0}
        for step in range(18)
    ]


def _free_until_two(now, aware=False):
    prices = []
    for hour in range(6):
        at = now.replace(minute=0) + timedelta(hours=hour)
        stamp = at.replace(tzinfo=timezone(timedelta(hours=10))) if aware else at
        prices.append(ev_planner.PriceForecast(
            hour=stamp.isoformat(), import_cents=0.0 if at.hour < 14 else 31.0, export_cents=0.0,
            period="super_off_peak" if at.hour < 14 else "peak",
            end_time=(stamp + timedelta(hours=1)).isoformat() if aware else None,
        ))
    return prices


@pytest.mark.parametrize("aware", [False, True])
@pytest.mark.parametrize("deadline", [None, datetime(2026, 12, 8, 13, 15)])
def test_small_need_is_never_planned_into_minutes_the_battery_owns(monkeypatch, deadline, aware):
    planner, _ = _planner_with_schedule(monkeypatch, _fill_at_quarter_past_one())
    now = datetime(2026, 12, 8, 13, 0)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now)
    battery = asyncio.run(planner._get_battery_power_schedule(24))
    prices = _free_until_two(now, aware)
    no_solar = [
        ev_planner.SurplusForecast(hour=p.hour, solar_kw=0, load_kw=0, surplus_kw=0, confidence=0.5)
        for p in prices
    ]

    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=65, target_soc=66, target_time=deadline,
        energy_needed_kwh=1.0, charger_power_kw=7.36, surplus_forecast=no_solar,
        price_forecast=prices, max_grid_price_cents=0, battery_power_schedule=battery,
    ))

    if deadline is not None:
        assert plan.windows == []
        return
    assert len(plan.windows) == 1
    assert _as_local_naive(plan.windows[0].start_time) == datetime(2026, 12, 8, 13, 15)
    assert plan.windows[0].estimated_energy_kwh == pytest.approx(1.0)


def _as_local_naive(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(timezone(timedelta(hours=10))).replace(tzinfo=None)


def test_battery_adjusted_start_keeps_an_aware_interval_aware(monkeypatch):
    planner, tz = _planner_with_schedule(monkeypatch, _fill_at_quarter_past_one())
    battery = asyncio.run(planner._get_battery_power_schedule(24))
    start = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)  # 13:00 local

    power = planner._get_available_ev_power(
        "2026-12-08T13:00:00", 7.36, battery,
        interval_start=start, interval_end=start + timedelta(hours=1),
    )

    assert power == pytest.approx(7.36)
    assert power.start == datetime(2026, 12, 8, 3, 15, tzinfo=timezone.utc)
    assert power.start > start
