"""Grid tops up weak solar hours when a must-reach plan would fall short.

Live 2026-12-27: a car due at 100% by 11:00 was planned at about 93%. The
05:00 to 08:00 hours counted only their forecast solar, 8.5 kWh where the
charger could deliver 22 kWh, although must-reach plans may use the grid.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from test_ev_price_level_ownership import VIN, _FakeConfigEntry, _FakeHass, ev_planner

CHARGER_KW = 7.36


def _planner(monkeypatch, now):
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util, "now", lambda: now.replace(tzinfo=timezone.utc)
    )
    return ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())


def _plan(planner, need_kwh):
    """04:00 to 08:00 with 2.3 kW of spare solar from 05:00 to 07:00."""
    hours = [f"2026-12-27T{hour:02d}:00:00" for hour in range(4, 9)]
    return asyncio.run(planner._plan_time_critical(
        VIN, 50, 100, datetime(2026, 12, 27, 8, 0), need_kwh, CHARGER_KW,
        [
            ev_planner.SurplusForecast(
                hour, 3.0, 0.7, 2.3 if hour[11:13] in ("05", "06") else 0.0, 0.8
            )
            for hour in hours
        ],
        [ev_planner.PriceForecast(hour, 31.0, 0.0, "peak") for hour in hours],
        charging_power_step_kw=0.23,
    ))


def _rows(plan):
    return [
        (w.start_time[11:16], w.source, round(w.estimated_power_kw, 2))
        for w in plan.windows
    ]


def test_grid_fills_solar_hours_only_when_the_target_needs_it(monkeypatch):
    planner = _planner(monkeypatch, datetime(2026, 12, 27, 4, 0))

    # Two full grid hours and two solar hours cover it: solar stays free.
    plan = _plan(planner, 2 * CHARGER_KW + 4.6)
    assert _rows(plan) == [
        ("04:00", "grid_peak", 7.36),
        ("05:00", "solar_surplus", 2.3),
        ("06:00", "solar_surplus", 2.3),
        ("07:00", "grid_peak", 7.36),
    ]

    # Needing every hour, the solar hours run at the full charger rate.
    plan = _plan(planner, 4 * CHARGER_KW)
    assert _rows(plan) == [
        ("04:00", "grid_peak", 7.36),
        ("05:00", "solar_surplus", 2.3),
        ("05:00", "grid_peak", 5.06),
        ("06:00", "solar_surplus", 2.3),
        ("06:00", "grid_peak", 5.06),
        ("07:00", "grid_peak", 7.36),
    ]
    assert plan.estimated_solar_kwh == pytest.approx(4.6)
    assert plan.estimated_grid_kwh == pytest.approx(4 * CHARGER_KW - 4.6)
    assert plan.can_meet_target


def test_a_demand_window_still_blocks_the_top_up(monkeypatch):
    planner = _planner(monkeypatch, datetime(2026, 12, 27, 4, 0))
    monkeypatch.setattr(
        planner, "_is_grid_charging_blocked_at", lambda at: at.hour == 5
    )
    rows = _rows(_plan(planner, 4 * CHARGER_KW))
    assert ("05:00", "grid_peak", 5.06) not in rows
    assert ("06:00", "grid_peak", 5.06) in rows


@pytest.mark.parametrize("must_reach, expected", [
    (True, "grid_peak"), (False, "solar_surplus"),
])
def test_only_a_must_reach_car_tops_up_above_its_price_limit(
    monkeypatch, must_reach, expected,
):
    planner = _planner(monkeypatch, datetime(2026, 12, 27, 4, 0))
    plan = _plan(planner, 4 * CHARGER_KW)
    plan.max_grid_price_cents = 0.0
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    monkeypatch.setattr(
        ev_planner, "_ha_local_now_naive", lambda: datetime(2026, 12, 27, 5, 30)
    )
    monkeypatch.setattr(
        ev_planner.dt_util, "now",
        lambda: datetime(2026, 12, 27, 5, 30, tzinfo=timezone.utc),
    )
    should_charge, _reason, source = asyncio.run(planner.should_charge_now(
        vehicle_id=VIN, plan=plan, current_surplus_kw=2.3, current_price_cents=31.0,
        current_export_price_cents=0.0, battery_soc=40, is_time_critical=must_reach,
    ))
    assert should_charge is True
    assert source == expected
