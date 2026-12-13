"""A running deadline charge is not stopped for a few-minute gap to its window.

Live 2026-12-14: the car started in its planned 04:14 grid window, a replan
moved the window start to 04:20, and at 04:19 Smart Schedule stopped the car
for "Waiting for planned deadline window at 04:20 (0.0h)". Every restart was
then refused and the overnight charge was lost.
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_price_level_ownership import VIN, _FakeConfigEntry, _FakeHass, ev_planner


def _plan(start_utc, end_utc, *, source="grid_peak", price=31.0):
    window = ev_planner.PlannedChargingWindow(
        start_time=start_utc, end_time=end_utc, source=source,
        estimated_power_kw=7.5, estimated_energy_kwh=7.5, price_cents_kwh=price,
        reason="deadline",
    )
    return SimpleNamespace(
        windows=[window], target_time="2026-12-14T07:30:00", can_meet_target=True,
        max_grid_price_cents=None,
    )


def _decide(monkeypatch, plan, *, charging_now, price=31.0, no_grid=False):
    now = datetime(2026, 12, 13, 18, 19, tzinfo=timezone.utc)  # 04:19 +10
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    return asyncio.run(planner.should_charge_now(
        vehicle_id=VIN, plan=plan, current_surplus_kw=0.0, current_price_cents=price,
        current_export_price_cents=0.0, battery_soc=13, is_time_critical=True,
        no_grid=no_grid, charging_now=charging_now,
    ))


def test_running_charge_continues_into_window_starting_in_a_minute(monkeypatch):
    plan = _plan("2026-12-13T18:20:00+00:00", "2026-12-13T21:00:00+00:00")
    should_charge, reason, source = _decide(monkeypatch, plan, charging_now=True)
    assert should_charge is True
    assert source == "grid_peak"
    assert "Continuing into planned grid_peak window" in reason


def test_idle_car_still_waits_for_the_window(monkeypatch):
    plan = _plan("2026-12-13T18:20:00+00:00", "2026-12-13T21:00:00+00:00")
    should_charge, reason, _source = _decide(monkeypatch, plan, charging_now=False)
    assert should_charge is False
    assert reason.startswith("Waiting for planned deadline window")


@pytest.mark.parametrize(
    "start, price, window_price, no_grid",
    [
        ("2026-12-13T18:40:00+00:00", 31.0, 31.0, False),  # gap longer than the bridge
        ("2026-12-13T18:20:00+00:00", 45.0, 31.0, False),  # live price dearer than the window
        ("2026-12-13T18:20:00+00:00", 31.0, 31.0, True),   # grid not allowed now
    ],
)
def test_bridge_limits(monkeypatch, start, price, window_price, no_grid):
    plan = _plan(start, "2026-12-13T21:00:00+00:00", price=window_price)
    should_charge, _reason, _source = _decide(
        monkeypatch, plan, charging_now=True, price=price, no_grid=no_grid,
    )
    assert should_charge is False


def test_solar_window_is_not_bridged_on_grid(monkeypatch):
    plan = _plan("2026-12-13T18:20:00+00:00", "2026-12-13T21:00:00+00:00", source="solar_surplus", price=0.0)
    should_charge, _reason, _source = _decide(monkeypatch, plan, charging_now=True, price=0.0)
    # 0c live price would otherwise be "free grid"; make sure the bridge is not why.
    assert _reason is not None
    assert "Continuing into planned" not in _reason


def test_free_grid_keeps_its_own_decision(monkeypatch):
    plan = _plan("2026-12-13T18:20:00+00:00", "2026-12-13T21:00:00+00:00", price=31.0)
    should_charge, reason, source = _decide(monkeypatch, plan, charging_now=True, price=0.0)
    assert should_charge is True
    assert source == "grid_free"
    assert "Continuing into planned" not in reason


def test_nearest_window_wins(monkeypatch):
    plan = _plan("2026-12-13T18:30:00+00:00", "2026-12-13T21:00:00+00:00")
    near = ev_planner.PlannedChargingWindow(
        start_time="2026-12-13T18:21:00+00:00", end_time="2026-12-13T18:30:00+00:00",
        source="grid_offpeak", estimated_power_kw=7.5, estimated_energy_kwh=1.0,
        price_cents_kwh=31.0, reason="deadline",
    )
    plan.windows.append(near)
    should_charge, reason, source = _decide(monkeypatch, plan, charging_now=True)
    assert should_charge is True
    assert source == "grid_offpeak"
