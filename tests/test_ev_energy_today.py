"""Ticket476: EV energy charged since local midnight for the Today so far card."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import pinned_sys_modules


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
TZ = timezone(timedelta(hours=10))
NOW = datetime(2026, 11, 29, 14, 0, tzinfo=TZ)
MIDNIGHT = datetime(2026, 11, 29, 0, 0, tzinfo=TZ)

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
_dt = types.ModuleType("homeassistant.util.dt")
_dt.DEFAULT_TIME_ZONE = TZ
_dt.now = lambda: NOW
_dt.utcnow = lambda: NOW.astimezone(timezone.utc)
_util = types.ModuleType("homeassistant.util")
_util.dt = _dt
_ha = types.ModuleType("homeassistant")
_ha.util = _util

_MODULES = {
    "power_sync": _ps,
    "power_sync.automations": _automations,
    "homeassistant": _ha,
    "homeassistant.util": _util,
    "homeassistant.util.dt": _dt,
}
_NAME = "power_sync.automations.ev_charging_session"


@pytest.fixture()
def evs():
    with pinned_sys_modules(_MODULES):
        sys.modules.pop(_NAME, None)
        yield importlib.import_module(_NAME)
        sys.modules.pop(_NAME, None)


def _at(hour, minute=0, day=29):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ).isoformat()


def _completed(evs, sid, start, end, kwh, solar=0.0, grid=None):
    grid = kwh - solar if grid is None else grid
    return evs.ChargingSession(
        id=sid, vehicle_id="car", start_time=start, end_time=end, completed=True,
        total_energy_kwh=kwh, solar_energy_kwh=solar, grid_energy_kwh=grid,
        segments=[evs.ChargingSegment(
            start_time=start, end_time=end, energy_kwh=kwh,
            solar_power_kwh=solar, grid_power_kwh=grid,
        )],
    )


def test_counts_only_energy_charged_after_midnight(evs):
    sessions = [
        # Yesterday only: excluded.
        _completed(evs, "y", _at(18, day=28), _at(20, day=28), 12.0),
        # 22:00 -> 02:00 crossing midnight: half of 8 kWh is today.
        _completed(evs, "x", _at(22, day=28), _at(2), 8.0),
        # Today entirely, partly solar.
        _completed(evs, "t", _at(10), _at(12), 10.0, solar=6.0),
    ]
    out = evs.energy_in_window(sessions, MIDNIGHT, NOW)
    assert out["energy_kwh"] == pytest.approx(14.0)
    assert out["solar_energy_kwh"] == pytest.approx(6.0)
    assert out["grid_energy_kwh"] == pytest.approx(8.0)
    assert out["sessions"] == 2


def test_active_readings_count_by_timestamp_and_metered_owner_is_skipped(evs):
    active = evs.ChargingSession(id="a", vehicle_id="car", start_time=_at(23, 50, day=28),
                                 total_energy_kwh=3.0, grid_energy_kwh=3.0)
    active._current_segment_start = active.start_time
    active._current_segment_readings = [
        {"timestamp": _at(23, 55, day=28), "energy_kwh": 1.0, "solar_kwh": 0.0, "grid_kwh": 1.0},
        {"timestamp": _at(0, 5), "energy_kwh": 2.0, "solar_kwh": 0.0, "grid_kwh": 2.0},
    ]
    owner = evs.ChargingSession(id="o", vehicle_id="tesla", start_time=_at(9), end_time=_at(10),
                                completed=True, metered_by_session_id="ocpp-1")
    out = evs.energy_in_window([active, owner], MIDNIGHT, NOW)
    assert out["energy_kwh"] == pytest.approx(2.0)
    assert out["sessions"] == 1


def test_legacy_session_without_segments_is_prorated(evs):
    legacy = evs.ChargingSession(id="l", vehicle_id="car", start_time=_at(23, day=28),
                                 end_time=_at(1), completed=True, total_energy_kwh=6.0)
    out = evs.energy_in_window([legacy], MIDNIGHT, NOW)
    assert out["energy_kwh"] == pytest.approx(3.0)


def test_manager_today_includes_completed_and_active_sessions(evs, tmp_path):
    hass = SimpleNamespace(
        config=SimpleNamespace(config_dir=str(tmp_path)),
        async_add_executor_job=lambda fn, *a: asyncio.sleep(0, fn(*a)),
    )
    manager = evs.ChargingSessionManager(hass, storage_path=tmp_path / "sessions.json")
    manager._cache_loaded = True
    manager._sessions_cache = [
        _completed(evs, "done", _at(8), _at(9), 5.0),
        # A legacy UTC end timestamp on the previous UTC date is still today.
        _completed(evs, "utc", "2026-11-28T20:00:00Z", "2026-11-28T21:00:00Z", 4.0),
    ]
    live = evs.ChargingSession(id="live", vehicle_id="car2", start_time=_at(13),
                               total_energy_kwh=1.5)
    live._current_segment_readings = [
        {"timestamp": _at(13, 30), "energy_kwh": 1.5, "solar_kwh": 1.5, "grid_kwh": 0.0},
    ]
    manager.active_sessions["car2"] = live

    out = asyncio.run(manager.get_energy_today())

    assert out["energy_kwh"] == pytest.approx(10.5)
    assert out["solar_energy_kwh"] == pytest.approx(1.5)
    assert out["sessions"] == 3
    assert out["since"] == MIDNIGHT.isoformat()


def test_sensor_is_created_only_with_ev_charging_and_reports_a_daily_total():
    import ast

    tree = ast.parse((ROOT / "sensor.py").read_text())
    ev_blocks = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "has_ev"
    ]
    assert any("EVEnergyTodaySensor(entry)" in ast.unparse(node) for node in ev_blocks)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EVEnergyTodaySensor")
    source = ast.unparse(cls)
    assert "SensorStateClass.TOTAL" in source and "TOTAL_INCREASING" not in source
    assert "def last_reset" in source and "get_energy_today" in source
    assert "power_sync_{SENSOR_TYPE_EV_ENERGY_TODAY}" in source
