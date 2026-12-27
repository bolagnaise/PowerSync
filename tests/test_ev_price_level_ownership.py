"""Tests for price-level EV charging ownership guards."""

from __future__ import annotations

import asyncio
import time
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from conftest import pinned_sys_modules


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
)
_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_exceptions = sys.modules.setdefault(
    "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
)
_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_storage = sys.modules.setdefault(
    "homeassistant.helpers.storage", types.ModuleType("homeassistant.helpers.storage")
)
_ha_update = sys.modules.setdefault(
    "homeassistant.helpers.update_coordinator",
    types.ModuleType("homeassistant.helpers.update_coordinator"),
)
_ha_er = sys.modules.setdefault(
    "homeassistant.helpers.entity_registry",
    types.ModuleType("homeassistant.helpers.entity_registry"),
)
_ha_dr = sys.modules.setdefault(
    "homeassistant.helpers.device_registry",
    types.ModuleType("homeassistant.helpers.device_registry"),
)
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
)
_ha_aiohttp_client = sys.modules.setdefault(
    "homeassistant.helpers.aiohttp_client",
    types.ModuleType("homeassistant.helpers.aiohttp_client"),
)
_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_core.HomeAssistant = type("HomeAssistant", (), {})
_ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
_ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
_ha_er.async_get = lambda hass: getattr(hass, "entity_registry", SimpleNamespace(entities={}))
_ha_dr.async_get = lambda hass: SimpleNamespace(devices={})
_ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
_ha_update.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "__init__": lambda self, *args, **kwargs: None,
    },
)
_ha_event.async_track_time_interval = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_point_in_time = lambda *args, **kwargs: (lambda: None)
_ha_dt.now = getattr(_ha_dt, "now", lambda *args, **kwargs: None)
_ha_dt.utcnow = getattr(_ha_dt, "utcnow", lambda *args, **kwargs: None)
_ha_helpers.entity_registry = _ha_er
_ha_helpers.device_registry = _ha_dr
_ha_helpers.storage = _ha_storage
_ha_helpers.update_coordinator = _ha_update
_ha_helpers.event = _ha_event
_ha_helpers.aiohttp_client = _ha_aiohttp_client
_ha_root.helpers = _ha_helpers
_ha_util.dt = _ha_dt
_ha_root.util = _ha_util

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_optimization = types.ModuleType("power_sync.optimization")
_optimization.__path__ = [str(ROOT / "optimization")]
sys.modules["power_sync.optimization"] = _optimization

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

if not hasattr(sys.modules.get("power_sync.const"), "TESLA_INTEGRATIONS"):
    sys.modules.pop("power_sync.const", None)

ev_planner = importlib.import_module("power_sync.automations.ev_charging_planner")

# Captured after this module's stub tree is live.  Product code imports some
# helpers lazily inside a function, resolving sys.modules at call time, so a
# later test file replacing an entry would otherwise hand these tests a foreign
# stub -- an aiohttp_client whose session getter this file never patched.
_OWNED_STUB_MODULES = {
    name: module
    for name, module in sys.modules.items()
    if name.startswith("homeassistant")
}


@pytest.fixture(autouse=True)
def _pin_owned_stub_modules():
    with pinned_sys_modules(_OWNED_STUB_MODULES):
        yield
ev_pricing = importlib.import_module("power_sync.automations.ev_pricing")
ev_capacity = importlib.import_module("power_sync.automations.ev_vehicle_capacity")


VIN = "5YJTEST0000000001"


@pytest.mark.parametrize(
    "price,window_source,expected",
    [
        # Live spare solar starts the car without any import price.
        (None, None, (True, "solar_surplus")),
        (None, "grid_offpeak", (True, "grid_offpeak")),
        (None, "solar_surplus", (True, "solar_surplus")),
        (-5, None, (True, "grid_free")),
        (0, None, (True, "grid_free")),
    ],
)
def test_missing_import_price_preserves_independent_eligibility(
    monkeypatch, price, window_source, expected,
):
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    windows = []
    if window_source:
        windows.append(SimpleNamespace(
            start_time="2026-09-17T11:00:00", end_time="2026-09-17T13:00:00",
            source=window_source, price_cents_kwh=10,
        ))
    result = asyncio.run(planner.should_charge_now(
        vehicle_id=VIN, plan=SimpleNamespace(windows=windows, target_time=None),
        current_surplus_kw=5, current_price_cents=price,
        current_export_price_cents=0, battery_soc=100,
    ))
    assert (result[0], result[2]) == expected
    if not expected[0]:
        assert result[1] == "Current retail price unavailable"


@pytest.mark.parametrize("stop_succeeds", [False, True])
def test_missing_import_price_owned_stop_status_and_retry(
    monkeypatch, stop_succeeds,
):
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._get_vehicle_soc = AsyncMock(return_value=54)
    executor._get_current_price = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock()
    executor._restore_curtailment = AsyncMock()
    guarded_stop = AsyncMock(return_value=stop_succeeds)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", guarded_stop)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80)
    state = executor.get_state(VIN)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = now.replace(tzinfo=None)
    state.is_charging = True
    state.started_at = now
    state.curtailment_override_active = True
    live = {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000}

    asyncio.run(executor._evaluate_vehicle(VIN, settings, live, None))

    executor._start_charging.assert_not_awaited()
    guarded_stop.assert_awaited_once()
    assert guarded_stop.await_args.kwargs["vehicle_vin"] == VIN
    assert guarded_stop.await_args.kwargs["expected_owner_mode"] == "smart_schedule"
    assert guarded_stop.await_args.kwargs["stop_untracked"] is False
    assert state.is_charging is not stop_succeeds
    assert state.last_decision == ("stopped" if stop_succeeds else "charging")
    assert "Current retail price unavailable" in state.last_decision_reason
    if stop_succeeds:
        assert state.started_at is None
        executor._restore_curtailment.assert_awaited_once_with(state)
    else:
        assert "stop unconfirmed" in state.last_decision_reason
        assert state.started_at == now
        executor._restore_curtailment.assert_not_awaited()
        asyncio.run(executor._evaluate_vehicle(VIN, settings, live, None))
        assert guarded_stop.await_count == 2


def test_auto_schedule_runtime_applies_the_current_price_policy_to_a_cached_plan(
    monkeypatch,
):
    """Must-reach overrides the price limit; a changed limit beats a cached plan."""
    now = datetime(2026, 10, 4, 23, 46, tzinfo=timezone.utc)  # Sunday
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    captured = {}

    class _Planner:
        def _is_grid_charging_blocked_at(self, _now):
            return False

        async def should_charge_now(self, **kwargs):
            captured.update(kwargs)
            return True, "planned deadline window", "grid_peak"

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=_Planner(),
    )
    executor._get_vehicle_soc = AsyncMock(return_value=50)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock(return_value=False)

    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=80,
        must_reach_by_departure=True,
        max_grid_price_cents=25.0,
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=50,
        target_soc=80,
        target_time="2026-10-05T02:30:00",
        energy_needed_kwh=20.0,
        priority=ev_planner.ChargingPriority.TIME_CRITICAL.value,
        max_grid_price_cents=25.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-10-04T23:00:00",
                end_time="2026-10-05T03:00:00",
                source="grid_peak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=20.0,
                price_cents_kwh=31.0,
                reason="target_deadline",
            )
        ],
    )
    state.last_plan_update = now.replace(tzinfo=None)

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000},
            current_price_cents=31.0,
        )
    )

    assert captured["is_time_critical"] is True
    assert executor._start_charging.await_args.args[3] == "grid_peak"
    assert executor._start_charging.await_args.kwargs["force_max_rate"] is True
    assert "Grid price" not in state.last_decision_reason
    # Editing the ceiling takes effect even when the cached plan still
    # carries 25 cents. A price of zero exceeds a negative ceiling.
    executor._settings[VIN] = settings
    executor.update_settings(VIN, {"must_reach_by_departure": False, "max_grid_price_cents": -2.0})
    executor._start_charging.reset_mock()
    live = {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000}
    asyncio.run(executor._evaluate_vehicle(VIN, settings, live, current_price_cents=0))
    executor._start_charging.assert_not_awaited()
    assert "Grid price" in state.last_decision_reason
    executor._get_current_price = AsyncMock(return_value=None)
    for unavailable in (None, True, float("-inf"), float("nan")):
        asyncio.run(executor._evaluate_vehicle(VIN, settings, live, current_price_cents=unavailable))
        executor._start_charging.assert_not_awaited()
        assert state.last_decision_reason == "Current grid price unavailable"
    asyncio.run(executor._evaluate_vehicle(VIN, settings, live, current_price_cents=-2))
    executor._start_charging.assert_awaited_once()



def test_auto_schedule_rearms_after_dynamic_solar_owner_cleanup(monkeypatch):
    """A released dynamic controller must not leave Smart Schedule latched."""
    now = datetime(2026, 10, 11, 9, 47, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    class _SolarPlanner:
        def _is_grid_charging_blocked_at(self, _now):
            return False

        async def should_charge_now(self, **kwargs):
            return True, "solar window eligible", "solar_surplus"

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=_SolarPlanner())
    executor._get_vehicle_soc = AsyncMock(return_value=53)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)

    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=85,
        charge_from="solar_only",
    )
    state = executor.get_state(VIN)
    state.current_plan = SimpleNamespace(
        windows=[
            SimpleNamespace(
                start_time="2026-10-11T09:00:00",
                end_time="2026-10-11T10:00:00",
                source="solar_surplus",
                estimated_power_kw=2.0,
            )
        ],
        target_time="2026-10-11T13:15:00",
    )
    state.last_plan_update = now.replace(tzinfo=None)
    state.is_charging = True
    state.curtailment_override_active = True

    async def rearm(*_args, **_kwargs):
        state.is_charging = True
        return True

    executor._start_charging = AsyncMock(side_effect=rearm)
    executor._restore_curtailment = AsyncMock()

    from power_sync.automations import ev_ownership

    monkeypatch.setattr(ev_ownership, "get_active_ev_owner_mode", lambda *args: None)

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 53,
                "solar_power": 8000,
                "load_power": 700,
                "grid_power": -2300,
            },
            current_price_cents=25.6,
        )
    )

    executor._restore_curtailment.assert_awaited_once_with(state)
    executor._start_charging.assert_awaited_once()
    assert state.is_charging is True



def test_auto_schedule_rearms_a_grid_window_after_another_owner_ended(monkeypatch):
    """Live 2026-12-01: a Boost replaced W3RT1E's free-grid session, then ended.

    Smart Schedule kept its own charging flag and never restarted the car in
    its 12:00-14:00 free window. Any source rearms once no controller owns it.
    """
    now = datetime(2026, 10, 11, 9, 47, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    class _SolarPlanner:
        def _is_grid_charging_blocked_at(self, _now):
            return False

        async def should_charge_now(self, **kwargs):
            return True, "In planned grid_offpeak window (0c)", "grid_offpeak"

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=_SolarPlanner())
    executor._get_vehicle_soc = AsyncMock(return_value=53)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)

    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=85,
        charge_from="cheapest",
        max_grid_price_cents=0,
    )
    state = executor.get_state(VIN)
    state.current_plan = SimpleNamespace(
        windows=[
            SimpleNamespace(
                start_time="2026-10-11T09:00:00",
                end_time="2026-10-11T10:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.0,
            )
        ],
        target_time="2026-10-11T13:15:00",
    )
    state.last_plan_update = now.replace(tzinfo=None)
    state.is_charging = True

    async def rearm(*_args, **_kwargs):
        state.is_charging = True
        return True

    executor._start_charging = AsyncMock(side_effect=rearm)
    executor._restore_curtailment = AsyncMock()

    from power_sync.automations import ev_ownership

    monkeypatch.setattr(ev_ownership, "get_active_ev_owner_mode", lambda *args: None)

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 53,
                "solar_power": 8000,
                "load_power": 700,
                "grid_power": -2300,
            },
            current_price_cents=0.0,
        )
    )

    executor._start_charging.assert_awaited_once()
    assert state.is_charging is True


def test_price_log_value_formats_unknown_without_cents_suffix():
    assert ev_planner._format_price_log_value(None) == "unknown"
    assert ev_planner._format_price_log_value(12) == "12.0c"


def test_free_deadline_window_keeps_battery_target_control():
    free_window = ev_planner.PlannedChargingWindow(
        start_time="2026-07-31T10:00:00",
        end_time="2026-07-31T11:00:00",
        source="grid_super_off_peak",
        estimated_power_kw=7.36,
        estimated_energy_kwh=5.2,
        price_cents_kwh=0.001,
        reason="target_deadline_free_grid",
    )
    paid_window = ev_planner.PlannedChargingWindow(
        start_time="2026-08-01T04:00:00",
        end_time="2026-08-01T05:00:00",
        source="grid_peak",
        estimated_power_kw=7.36,
        estimated_energy_kwh=5.2,
        price_cents_kwh=51.0,
        reason="target_deadline",
    )

    assert not ev_planner._should_force_deadline_max_rate(
        is_time_critical=True,
        source=free_window.source,
        limit_grid_import=False,
        current_window=free_window,
    )
    assert ev_planner._should_force_deadline_max_rate(
        is_time_critical=True,
        source=paid_window.source,
        limit_grid_import=False,
        current_window=paid_window,
    )
    assert not ev_planner._should_force_deadline_max_rate(
        is_time_critical=True,
        source="grid_free",
        limit_grid_import=False,
        current_window=None,
    )


def test_time_critical_uses_partial_free_period_before_paid_deadline(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 15, 13, 18, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    paid_window = ev_planner.PlannedChargingWindow(
        start_time="2026-08-16T01:26:00",
        end_time="2026-08-16T05:00:00",
        source="grid_peak",
        estimated_power_kw=2.3,
        estimated_energy_kwh=7.8,
        price_cents_kwh=31.0,
        reason="target_deadline",
    )
    plan = SimpleNamespace(
        windows=[paid_window],
        target_time="2026-08-16T05:00:00",
        can_meet_target=True,
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=0.0,
            battery_soc=82.0,
            is_time_critical=True,
        )
    )

    assert should_charge is True
    assert reason == "Free grid power (0.0c/kWh)"
    assert source == "grid_free"


def test_time_critical_does_not_use_free_period_after_departure(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 16, 5, 1, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[],
        target_time="2026-08-16T05:00:00",
        can_meet_target=True,
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=0.0,
            battery_soc=82.0,
            is_time_critical=True,
        )
    )

    assert should_charge is False
    assert reason == "No current deadline charging window"
    assert source == "waiting"


def test_cost_optimized_waits_for_planned_free_window(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 1, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T10:00:00",
                end_time="2026-08-18T14:00:00",
                source="grid_free",
                estimated_power_kw=2.3,
                estimated_energy_kwh=9.2,
                price_cents_kwh=0.0,
                reason="lowest_cost",
            )
        ]
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=15.0,
            battery_soc=72.0,
            is_time_critical=False,
        )
    )

    assert should_charge is False
    assert reason == "Waiting for 10:00 (9.0h, 0c)"
    assert source == "waiting"


@pytest.mark.parametrize("must_reach", [False, True])
def test_live_spare_solar_starts_the_car_outside_planned_windows(monkeypatch, must_reach):
    """Spare solar beats exporting it for every Charge from option (owner
    2026-11-30): it starts the car even before the next planned window,
    including with Must reach target by departure."""
    expected_should_charge, expected_source = True, "solar_surplus"
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T10:00:00",
                end_time="2026-08-18T14:00:00",
                source="grid_free",
                estimated_power_kw=7.36,
                estimated_energy_kwh=29.44,
                price_cents_kwh=0.0,
                reason="lowest_cost",
            )
        ],
        target_time="2026-08-18T17:00:00",
        can_meet_target=True,
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=8.0,
            is_time_critical=must_reach,
            battery_soc=80.0,
        )
    )

    assert should_charge is expected_should_charge
    assert source == expected_source


def test_solar_only_live_decision_blocks_high_value_export(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "solar_surplus_config"
    ] = {"max_export_price_cents": 15.0}
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=SimpleNamespace(windows=[]),
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=20.0,
            battery_soc=80.0,
        )
    )

    assert should_charge is False
    assert reason == "Export value 20.0c/kWh exceeds Solar Surplus limit 15.0c/kWh"
    assert source == "waiting"


def test_time_critical_live_decision_can_override_high_export_value(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T09:00:00",
                end_time="2026-08-18T10:00:00",
                source="solar_surplus",
                estimated_power_kw=3.5,
                estimated_energy_kwh=3.5,
                price_cents_kwh=20.0,
                reason="target_deadline",
            )
        ],
        target_time="2026-08-18T10:00:00",
        can_meet_target=True,
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=20.0,
            battery_soc=80.0,
            is_time_critical=True,
        )
    )

    assert should_charge is True
    assert source == "solar_surplus"


def test_cost_optimized_still_executes_a_planned_solar_window(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 10, 30, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T10:00:00",
                end_time="2026-08-18T11:00:00",
                source="solar_surplus",
                estimated_power_kw=3.5,
                estimated_energy_kwh=3.5,
                price_cents_kwh=0.0,
                reason="cost_optimized",
            )
        ]
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=8.0,
            battery_soc=80.0,
        )
    )

    assert should_charge is True
    assert reason == "In planned solar_surplus window (0c)"
    assert source == "solar_surplus"


def test_active_smart_schedule_solar_session_delegates_low_surplus_stop():
    assert not ev_planner._should_block_smart_schedule_solar_start(
        current_surplus_kw=3.0,
        min_surplus_kw=3.5,
        owner_mode="smart_schedule_solar_surplus",
    )


@pytest.mark.parametrize("owner_mode", (None, "solar_surplus", "smart_schedule"))
def test_inactive_smart_schedule_solar_start_keeps_minimum_gate(owner_mode):
    assert ev_planner._should_block_smart_schedule_solar_start(
        current_surplus_kw=3.0,
        min_surplus_kw=3.5,
        owner_mode=owner_mode,
    )


def test_amber_forecast_utc_start_times_normalize_to_ha_local(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 7, 3, 19, 20, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={
            "forecast": [
                {
                    "startTime": "2026-07-03T10:00:00Z",
                    "channelType": "general",
                    "perKwh": 18.0,
                },
                {
                    "startTime": "2026-07-03T10:00:00Z",
                    "channelType": "feedIn",
                    "perKwh": 5.0,
                },
            ]
        }
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecaster = ev_planner.PriceForecaster(hass, config_entry)

    forecast = asyncio.run(forecaster._get_amber_forecast(1))

    assert forecast is not None
    assert forecast[0].hour == "2026-07-03T20:00:00"
    assert forecast[0].import_cents == 18.0
    # Amber feedIn +5c means paying to export: a negative earning.
    assert forecast[0].export_cents == -5.0


def test_amber_forecast_export_cents_are_earnings_for_solar_ranking(monkeypatch):
    """#463: Amber feedIn is negative when paid; Smart Schedule ranks earnings.

    The raw sign made the hour that paid the most to export (9.5c) look like
    the cheapest solar charge, moving the car's window to the next morning.
    """
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 11, 25, 13, 50, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    rows = []
    for hour, feed_in in (
        ("2026-11-25T05:00:00Z", -2.5),  # 15:00 local, paid 2.5c
        ("2026-11-25T22:00:00Z", -9.5),  # 08:00 next day, paid 9.5c
    ):
        rows.extend((
            {"startTime": hour, "channelType": "general", "perKwh": 9.0},
            {"startTime": hour, "channelType": "feedIn", "perKwh": feed_in},
        ))
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={"forecast": rows}
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecast = asyncio.run(
        ev_planner.PriceForecaster(hass, config_entry)._get_amber_forecast(24)
    )

    assert forecast is not None
    assert [(row.hour, row.export_cents) for row in forecast] == [
        ("2026-11-25T15:00:00", 2.5),
        ("2026-11-26T08:00:00", 9.5),
    ]
    # The planner sorts solar options by this export opportunity cost.
    assert min(forecast, key=lambda row: row.export_cents).hour == (
        "2026-11-25T15:00:00"
    )


def test_amber_forecast_drops_past_hours_before_horizon_limit(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(
            2026, 7, 16, 18, 10, tzinfo=brisbane_tz
        ),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    forecast_rows = []
    for hour, price in (
        ("2026-07-15T22:00:00Z", 12.0),
        ("2026-07-15T23:00:00Z", 13.0),
        ("2026-07-16T08:00:00Z", 37.0),
        ("2026-07-16T09:00:00Z", 20.0),
        ("2026-07-16T10:00:00Z", 8.0),
    ):
        forecast_rows.extend(
            (
                {
                    "startTime": hour,
                    "channelType": "general",
                    "perKwh": price,
                },
                {
                    "startTime": hour,
                    "channelType": "feedIn",
                    "perKwh": 5.0,
                },
            )
        )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={"forecast": forecast_rows}
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecast = asyncio.run(
        ev_planner.PriceForecaster(hass, config_entry)._get_amber_forecast(2)
    )

    assert forecast is not None
    assert [row.hour for row in forecast] == [
        "2026-07-16T18:00:00",
        "2026-07-16T19:00:00",
    ]
    assert [row.import_cents for row in forecast] == [37.0, 20.0]


def test_solar_preferred_excludes_past_and_post_deadline_windows(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 7, 16, 18, 10, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour=hour,
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
        for hour in (
            "2026-07-16T12:00:00",
            "2026-07-17T11:00:00",
            "2026-07-17T16:00:00",
        )
    ]
    price_forecast = [
        ev_planner.PriceForecast(
            hour=hour,
            import_cents=price,
            export_cents=5.0,
            period="shoulder",
        )
        for hour, price in (
            ("2026-07-16T12:00:00", 1.0),
            ("2026-07-17T11:00:00", 20.0),
            ("2026-07-17T13:00:00", 10.0),
            ("2026-07-17T15:00:00", -5.0),
        )
    ]

    plan = asyncio.run(
        planner._plan_solar_preferred(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=datetime(2026, 7, 17, 15, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=8.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert [window.start_time for window in plan.windows] == [
        "2026-07-17T11:00:00",
        "2026-07-17T13:00:00",
    ]
    assert plan.estimated_solar_kwh == pytest.approx(3.0)
    assert plan.estimated_grid_kwh == pytest.approx(5.0)
    assert plan.can_meet_target is True


def test_cost_optimized_matches_solar_to_price_by_local_hour(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 16, 18, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-16T18:00:00",
            import_cents=5.0,
            export_cents=0.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-16T19:00:00",
            import_cents=40.0,
            export_cents=0.0,
            period="peak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-16T19:10:00",
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        ),
        ev_planner.SurplusForecast(
            hour="2026-07-16T18:10:00",
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        ),
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 7, 16, 21, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=3.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].start_time == "2026-07-16T19:00:00"
    assert plan.windows[0].source == "solar_surplus"
    assert plan.estimated_solar_kwh == pytest.approx(3.0)


def test_cost_optimized_values_solar_at_foregone_export_price(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-08-18T09:00:00",
            import_cents=31.0,
            export_cents=20.0,
            period="peak",
        ),
        ev_planner.PriceForecast(
            hour="2026-08-18T10:00:00",
            import_cents=10.0,
            export_cents=5.0,
            period="offpeak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-08-18T09:00:00",
            solar_kw=4.0,
            load_kw=1.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 8, 18, 12, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=3.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].source == "grid_offpeak"
    assert plan.windows[0].price_cents_kwh == 10.0


def test_cost_optimized_prefers_guaranteed_near_zero_grid_over_solar(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 31, 10, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-31T10:00:00",
            import_cents=0.001,
            export_cents=0.0,
            period="super_off_peak",
        )
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-31T10:00:00",
            solar_kw=4.0,
            load_kw=1.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=74,
            target_soc=80,
            target_time=datetime(2026, 8, 1, 5, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=5.2,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].source == "grid_super_off_peak"
    assert plan.windows[0].price_cents_kwh == pytest.approx(0.001)
    assert plan.estimated_grid_kwh == pytest.approx(5.2)
    assert plan.estimated_solar_kwh == 0


def test_no_departure_solar_preferred_uses_free_grid_after_battery_allocation(
    monkeypatch,
):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 13, 7, 0, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    hass = _FakeHass()
    battery_actions = [
        {
            "timestamp": "2026-08-13T10:00:00+10:00",
            "action": "charge",
            "power_w": 6500,
        },
        {
            "timestamp": "2026-08-13T11:00:00+10:00",
            "action": "charge",
            "power_w": 4000,
        },
    ]
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
        SimpleNamespace(
            current_schedule=SimpleNamespace(
                to_executor_schedule=lambda: battery_actions,
            ),
            _config=SimpleNamespace(max_grid_import_w=7400),
        )
    )
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())

    class _SurplusForecaster:
        async def forecast_surplus(self, _hours):
            return [
                ev_planner.SurplusForecast(
                    hour="2026-08-13T08:00:00",
                    solar_kw=4.0,
                    load_kw=1.0,
                    surplus_kw=3.0,
                    confidence=0.7,
                ),
                ev_planner.SurplusForecast(
                    hour="2026-08-13T10:00:00",
                    solar_kw=0.0,
                    load_kw=1.0,
                    surplus_kw=0.0,
                    confidence=0.7,
                ),
                ev_planner.SurplusForecast(
                    hour="2026-08-13T11:00:00",
                    solar_kw=0.0,
                    load_kw=1.0,
                    surplus_kw=0.0,
                    confidence=0.7,
                ),
                ev_planner.SurplusForecast(
                    hour="2026-08-13T12:00:00",
                    solar_kw=0.0,
                    load_kw=1.0,
                    surplus_kw=0.0,
                    confidence=0.7,
                ),
            ]

    class _PriceForecaster:
        async def get_price_forecast(self, _hours):
            return [
                ev_planner.PriceForecast(
                    hour="2026-08-13T08:00:00",
                    import_cents=30.0,
                    export_cents=0.0,
                    period="shoulder",
                ),
                ev_planner.PriceForecast(
                    hour="2026-08-13T10:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                ),
                ev_planner.PriceForecast(
                    hour="2026-08-13T11:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                ),
                ev_planner.PriceForecast(
                    hour="2026-08-13T12:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                ),
            ]

    planner.surplus_forecaster = _SurplusForecaster()
    planner.price_forecaster = _PriceForecaster()
    plan = asyncio.run(
        planner.plan_charging(
            vehicle_id=VIN,
            current_soc=76,
            target_soc=80,
            target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(
                manual_capacity_kwh=86,
            ),
            charger_power_kw=2.3,
            priority=ev_planner.ChargingPriority.SOLAR_PREFERRED,
        )
    )

    assert plan.energy_needed_kwh == pytest.approx(3.44 / 0.9)
    assert [window.start_time for window in plan.windows] == [
        "2026-08-13T11:00:00",
        "2026-08-13T12:00:00",
    ]
    assert all(window.source == "grid_super_off_peak" for window in plan.windows)
    assert all(window.reason == "cost_optimized" for window in plan.windows)
    assert plan.estimated_grid_kwh == pytest.approx(plan.energy_needed_kwh)
    assert plan.estimated_solar_kwh == 0


def test_cost_optimized_respects_max_grid_price_and_waits_for_free_window(
    monkeypatch,
):
    """Reported W3 case: an execution-only cap must not leak into the plan."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 16, 20, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ] = {
        "phase_type": "single",
        "max_grid_import_amps": 67,
        "default_voltage": 240,
    }
    battery_actions = [
        {
            "timestamp": f"2026-08-19T{hour:02d}:00:00+10:00",
            "action": "charge",
            "power_w": 14700,
        }
        for hour in range(10, 14)
    ]
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
        SimpleNamespace(
            current_schedule=SimpleNamespace(
                to_executor_schedule=lambda: battery_actions,
            ),
            _config=SimpleNamespace(max_grid_import_w=16000),
        )
    )
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    planner.surplus_forecaster.forecast_surplus = AsyncMock(
        return_value=[
            ev_planner.SurplusForecast(
                hour=hour,
                solar_kw=0.0,
                load_kw=1.0,
                surplus_kw=0.0,
                confidence=0.8,
            )
            for hour in (
                "2026-08-18T16:00:00",
                "2026-08-19T10:00:00",
                "2026-08-19T11:00:00",
                "2026-08-19T12:00:00",
                "2026-08-19T13:00:00",
            )
        ]
    )
    planner.price_forecaster.get_price_forecast = AsyncMock(
        return_value=[
            ev_planner.PriceForecast(
                hour="2026-08-18T16:00:00",
                import_cents=31.0,
                export_cents=5.0,
                period="peak",
            ),
            *[
                ev_planner.PriceForecast(
                    hour=f"2026-08-19T{hour:02d}:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                )
                for hour in range(10, 14)
            ],
        ]
    )

    plan = asyncio.run(
        planner.plan_charging(
            vehicle_id=VIN,
            current_soc=68,
            target_soc=80,
            target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(
                manual_capacity_kwh=86,
            ),
            charger_power_kw=2.3,
            priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
            max_grid_price_cents=25.0,
            minimum_charging_power_kw=1.15,
            charging_power_step_kw=0.23,
        )
    )

    assert [window.start_time for window in plan.windows] == [
        f"2026-08-19T{hour:02d}:00:00" for hour in range(10, 14)
    ]
    assert all(window.price_cents_kwh == 0 for window in plan.windows)
    assert all(
        window.estimated_power_kw == pytest.approx(1.38)
        for window in plan.windows
    )
    assert plan.estimated_grid_kwh == pytest.approx(5.52)
    assert plan.estimated_cost_cents == 0
    assert plan.can_meet_target is False
    assert "5.5kWh" in plan.warning
    assert "11.5kWh" in plan.warning
    assert plan.priority == "cost_optimized"
    assert plan.max_grid_price_cents == 25.0

    should_charge, _reason, _source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=31.0,
            battery_soc=98.0,
        )
    )
    assert should_charge is False


def _no_grid_plan(monkeypatch, priority, *, saved_spec=None, **policy):
    """Solar + home battery site: 13.5 kWh / 5 kW battery at 80%, 30% floor.

    05:00 is the cheapest grid hour, 10:00-12:00 has 4 kW spare solar and the
    car needs 20 kWh by 17:00.
    """
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util, "now", lambda: datetime(2026, 8, 19, 5, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util, "as_local", lambda value: value.astimezone(brisbane_tz), raising=False,
    )
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    if saved_spec is None:
        hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
            _config=SimpleNamespace(battery_capacity_wh=13500, max_discharge_w=5000, backup_reserve=0.2),
        )
    else:
        # Native optimization provider or Smart Optimization off: no optimizer.
        entry = SimpleNamespace(entry_id="entry-1", data={}, options=saved_spec)
    planner = ev_planner.ChargingPlanner(hass, entry)
    price_fn = policy.pop("price_fn", lambda hour: 5.0 if hour == 5 else 15.0)
    hours = range(5, 17)
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[
        ev_planner.SurplusForecast(
            hour=f"2026-08-19T{hour:02d}:00:00",
            solar_kw=5.0 if hour in (10, 11) else 0.0,
            load_kw=1.0,
            surplus_kw=4.0 if hour in (10, 11) else 0.0,
            confidence=0.8,
        )
        for hour in hours
    ])
    planner.price_forecaster.get_price_forecast = AsyncMock(return_value=[
        ev_planner.PriceForecast(
            hour=f"2026-08-19T{hour:02d}:00:00",
            import_cents=price_fn(hour),
            export_cents=0.0,
            period="offpeak",
        )
        for hour in hours
    ])
    return asyncio.run(planner.plan_charging(
        vehicle_id=VIN,
        current_soc=50,
        target_soc=80,
        target_time=policy.pop("target_time", datetime(2026, 8, 19, 17, 0, tzinfo=brisbane_tz)),
        resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=60),
        charger_power_kw=7.36,
        priority=priority,
        minimum_charging_power_kw=1.15,
        charging_power_step_kw=0.23,
        no_grid=True,
        home_battery_soc=80.0,
        home_battery_floor_pct=30,
        **policy,
    ))


def _energy(windows, source):
    return sum(w.estimated_energy_kwh for w in windows if w.source == source)


@pytest.mark.parametrize("priority", [
    ev_planner.ChargingPriority.TIME_CRITICAL,
    ev_planner.ChargingPriority.COST_OPTIMIZED,
    ev_planner.ChargingPriority.SOLAR_PREFERRED,
])
def test_no_grid_plans_home_battery_above_floor_and_never_grid(monkeypatch, priority):
    """Charge from solar + home battery: no grid for the car, any priority or cap."""
    plan = _no_grid_plan(monkeypatch, priority, max_grid_price_cents=0.0)

    assert {w.source for w in plan.windows} == {"home_battery", "solar_surplus"}
    assert plan.estimated_grid_kwh == 0
    assert plan.estimated_cost_cents == 0
    # (80% - 30%) of 13.5 kWh, at the 5 kW limit stepped to 0.23 kW, as late
    # as possible: the car is ready just before its 17:00 departure (owner
    # 2026-11-30: charge by the deadline, not from now).
    battery = [w for w in plan.windows if w.source == "home_battery"]
    assert _energy(battery, "home_battery") == pytest.approx(6.75)
    assert battery[-1].end_time == "2026-08-19T17:00:00"
    assert battery[0].start_time.startswith("2026-08-19T15:36")
    assert all(w.estimated_power_kw == pytest.approx(4.83) for w in battery)
    assert all(w.price_cents_kwh == 0 for w in battery)
    assert _energy(plan.windows, "solar_surplus") == pytest.approx(7.82)
    assert plan.can_meet_target is False
    assert plan.warning == "Solar and home battery can provide 14.6 of 20.0 kWh needed without grid"
    assert plan.to_dict()["planned_windows"][-1]["source"] == "home_battery"


def test_no_grid_without_a_departure_uses_the_home_battery_now(monkeypatch):
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.COST_OPTIMIZED,
        max_grid_price_cents=0.0, target_time=None,
    )
    battery = [w for w in plan.windows if w.source == "home_battery"]
    assert battery and battery[0].start_time == "2026-08-19T05:00:00"


def test_no_grid_grid_after_floor_uses_grid_only_after_battery_energy(monkeypatch):
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.COST_OPTIMIZED,
        max_grid_price_cents=25.0, grid_after_floor=True,
    )

    battery = [w for w in plan.windows if w.source == "home_battery"]
    grid = [w for w in plan.windows if w.source.startswith("grid")]
    assert _energy(battery, "home_battery") == pytest.approx(6.75)
    assert grid
    # The cheaper 05:00 grid hour is battery time: grid only follows the
    # floor (paid grid before a departure takes the latest equal-price slots).
    assert min(w.start_time for w in grid) >= max(w.end_time for w in battery)
    assert sum(w.estimated_energy_kwh for w in plan.windows) == pytest.approx(plan.energy_needed_kwh)
    assert plan.can_meet_target is True


def test_grid_after_floor_with_a_departure_uses_the_battery_late(monkeypatch):
    """Live 2026-12-01: TESSY (05:00 departure, grid after floor) drained the
    Powerwall into the car from 15:37. The battery covers the car, so it is
    used just before departure, as without grid after the floor."""
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.COST_OPTIMIZED,
        saved_spec={}, max_grid_price_cents=25.0, grid_after_floor=True,
    )

    battery = [w for w in plan.windows if w.source == "home_battery"]
    assert battery and battery[-1].end_time == "2026-08-19T17:00:00"
    assert battery[0].start_time > "2026-08-19T05:00:00"
    assert plan.estimated_grid_kwh == 0


def test_grid_after_floor_leaves_time_for_grid_after_a_late_battery(monkeypatch):
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.COST_OPTIMIZED,
        max_grid_price_cents=25.0, grid_after_floor=True,
    )

    battery = [w for w in plan.windows if w.source == "home_battery"]
    grid = [w for w in plan.windows if w.source.startswith("grid")]
    # 12.2 kWh after solar, 6.75 from the battery: the battery ends with time
    # for the 5.4 kWh grid remainder (plus an hour) before 17:00.
    assert battery[0].start_time > "2026-08-19T12:00:00"
    assert max(w.end_time for w in battery) < "2026-08-19T17:00:00"
    assert min(w.start_time for w in grid) >= max(w.end_time for w in battery)
    assert plan.can_meet_target is True


def test_grid_after_floor_keeps_battery_first_when_late_grid_is_over_the_cap(monkeypatch):
    """Codex P2: grid over the cap after 14:00 must not strand the remainder."""
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.COST_OPTIMIZED,
        max_grid_price_cents=25.0, grid_after_floor=True,
        price_fn=lambda hour: 35.0 if hour >= 14 else (5.0 if hour == 5 else 15.0),
    )

    assert sum(w.estimated_energy_kwh for w in plan.windows) == pytest.approx(plan.energy_needed_kwh)
    assert plan.can_meet_target is True


def test_no_grid_with_preserved_home_battery_plans_spare_solar_only(monkeypatch):
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.TIME_CRITICAL,
        preserve_home_battery=True, grid_after_floor=True,
    )

    assert {w.source for w in plan.windows} == {"solar_surplus"}
    assert plan.warning == "Spare solar can provide 7.8 of 20.0 kWh needed without grid"


@pytest.mark.parametrize(("saved_spec", "battery_kw", "battery_kwh"), [
    # The battery spec saved on the entry: (80% - 30%) of 13.5 kWh at 5 kW.
    ({"optimization_battery_capacity_wh": 13500, "optimization_max_discharge_w": 5000}, 4.83, 6.75),
    # Unknown spec is no bound: the charger rate, for the rest of the need.
    ({}, 7.36, 20.0 - 7.82),
])
def test_no_grid_plans_home_battery_without_the_optimizer(
    monkeypatch, saved_spec, battery_kw, battery_kwh,
):
    plan = _no_grid_plan(
        monkeypatch, ev_planner.ChargingPriority.COST_OPTIMIZED, saved_spec=saved_spec,
    )

    battery = [w for w in plan.windows if w.source == "home_battery"]
    assert battery
    assert all(w.estimated_power_kw == pytest.approx(battery_kw) for w in battery)
    assert _energy(battery, "home_battery") == pytest.approx(battery_kwh)
    assert plan.estimated_grid_kwh == 0


def test_time_critical_feasibility_applies_charging_efficiency_once(monkeypatch):
    """7 kWh at 7.36 kW fits one hour; a second 0.85 factor called it 1.1h."""
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util, "now", lambda: datetime(2026, 8, 19, 5, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util, "as_local", lambda value: value.astimezone(brisbane_tz), raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())

    plan = asyncio.run(planner._plan_time_critical(
        vehicle_id=VIN,
        current_soc=70,
        target_soc=80,
        target_time=datetime(2026, 8, 19, 6, 0, tzinfo=brisbane_tz),
        energy_needed_kwh=7.0,
        charger_power_kw=7.36,
        surplus_forecast=[],
        price_forecast=[ev_planner.PriceForecast(
            hour="2026-08-19T05:00:00", import_cents=40.0, export_cents=0.0, period="peak",
        )],
    ))

    assert plan.can_meet_target is True
    assert plan.warning is None


def test_available_ev_power_uses_vehicle_minimum_and_other_ev_reservations():
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ] = {
        "phase_type": "single",
        "max_grid_import_amps": 67,
        "default_voltage": 240,
    }
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    hour = "2026-08-19T11:00:00"

    assert planner._get_available_ev_power(
        hour,
        2.3,
        {hour: 14.7},
        minimum_charging_power_kw=1.15,
        charging_power_step_kw=0.23,
    ) == pytest.approx(1.38)
    assert planner._get_available_ev_power(
        hour,
        2.3,
        {hour: 14.7},
        reserved_ev_power_schedule={hour: 1.15},
        minimum_charging_power_kw=1.15,
        charging_power_step_kw=0.23,
    ) == 0


def test_solar_only_plan_does_not_label_grid_capacity_as_solar(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 10, 11, 9, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._grid_capacity_kw = 25.2
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    hour = "2026-10-11T09:00:00"

    plan = asyncio.run(
        planner._plan_solar_only(
            vehicle_id=VIN,
            current_soc=53,
            target_soc=85,
            target_time=datetime(2026, 10, 11, 13, 15, tzinfo=brisbane_tz),
            energy_needed_kwh=4.0,
            charger_power_kw=7.36,
            surplus_forecast=[
                ev_planner.SurplusForecast(
                    hour=hour,
                    solar_kw=2.7,
                    load_kw=0.7,
                    surplus_kw=2.0,
                    confidence=1.0,
                )
            ],
            battery_power_schedule={hour: 0.0},
            minimum_charging_power_kw=1.15,
            charging_power_step_kw=0.23,
        )
    )

    assert plan.windows[0].estimated_power_kw == pytest.approx(1.84)
    assert plan.estimated_solar_kwh == pytest.approx(1.84)
    assert plan.estimated_grid_kwh == 0
    assert plan.can_meet_target is False


@pytest.mark.parametrize("strategy", ["solar_preferred", "cost_optimized"])
def test_negative_grid_cap_filters_zero_and_includes_equal_price_forecast(monkeypatch, strategy):
    now = datetime(2026, 10, 11, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = asyncio.run(getattr(planner, f"_plan_{strategy}")(
        vehicle_id=VIN, current_soc=25, target_soc=80, target_time=now + timedelta(hours=2),
        energy_needed_kwh=30, charger_power_kw=3.6, surplus_forecast=[],
        price_forecast=[
            ev_planner.PriceForecast("2026-10-11T09:00:00", 0, 0, "offpeak"),
            ev_planner.PriceForecast("2026-10-11T10:00:00", -2.25, 0, "offpeak"),
        ],
        max_grid_price_cents=-2.25,
    ))
    assert [window.price_cents_kwh for window in plan.windows] == [-2.25]
    assert plan.estimated_grid_kwh > 0 and not plan.can_meet_target


@pytest.mark.parametrize("strategy", ["solar_only", "solar_preferred", "cost_optimized"])
def test_solar_plan_respects_battery_and_other_ev_solar_reservations(
    monkeypatch, strategy,
):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 10, 11, 9, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._grid_capacity_kw = 25.2
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    hour = "2026-10-11T09:00:00"
    kwargs = {
        "vehicle_id": VIN,
        "current_soc": 53,
        "target_soc": 85,
        "target_time": datetime(2026, 10, 11, 13, 15, tzinfo=brisbane_tz),
        "energy_needed_kwh": 4.0,
        "charger_power_kw": 7.36,
        "surplus_forecast": [
            ev_planner.SurplusForecast(
                hour=hour,
                solar_kw=2.7,
                load_kw=0.7,
                surplus_kw=2.0,
                confidence=1.0,
            )
        ],
        "battery_power_schedule": {hour: 0.5},
        "minimum_charging_power_kw": 1.15,
        "charging_power_step_kw": 0.23,
    }

    plan = getattr(planner, "_plan_" + strategy)
    kwargs["price_forecast"] = [ev_planner.PriceForecast(hour, 100, 0, "peak")]
    if strategy != "solar_only":
        kwargs["max_grid_price_cents"] = 25.0
    battery_only = asyncio.run(plan(**kwargs))
    battery_and_other_ev = asyncio.run(
        plan(
            **kwargs,
            reserved_ev_power_schedule={hour: 1.15},
        )
    )

    assert battery_only.windows[0].estimated_power_kw == pytest.approx(1.38)
    assert battery_and_other_ev.windows == []
    assert battery_and_other_ev.estimated_solar_kwh == 0


def test_cost_optimized_trims_partial_window_to_declared_energy(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 16, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=68,
            target_soc=80,
            target_time=None,
            energy_needed_kwh=0.7,
            charger_power_kw=2.3,
            surplus_forecast=[],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour="2026-08-18T16:00:00",
                    import_cents=10.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
            max_grid_price_cents=25.0,
        )
    )

    assert len(plan.windows) == 1
    window = plan.windows[0]
    duration_hours = (
        datetime.fromisoformat(window.end_time)
        - datetime.fromisoformat(window.start_time)
    ).total_seconds() / 3600
    assert window.estimated_power_kw * duration_hours == pytest.approx(
        window.estimated_energy_kwh
    )
    assert window.estimated_energy_kwh == pytest.approx(0.7)


def test_cheapest_uses_home_site_limit_during_concurrent_free_battery_charge(
    monkeypatch,
):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 13, 12, 36, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ] = {
        "phase_type": "three",
        "max_grid_import_amps": 35,
        "default_voltage": 240,
    }
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
        SimpleNamespace(_config=SimpleNamespace(max_grid_import_w=7400))
    )
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    hour = "2026-08-13T12:00:00"

    default_planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    assert default_planner._get_available_ev_power(
        hour,
        11.04,
        {hour: 15.0},
        solar_surplus_kw=5.5,
    ) == 0

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=56,
            target_soc=80,
            target_time=None,
            energy_needed_kwh=4.0,
            charger_power_kw=11.04,
            surplus_forecast=[
                ev_planner.SurplusForecast(
                    hour=hour,
                    solar_kw=10.9,
                    load_kw=5.4,
                    surplus_kw=5.5,
                    confidence=0.8,
                )
            ],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour=hour,
                    import_cents=0.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
            battery_power_schedule={hour: 15.0},
        )
    )

    assert planner._get_grid_capacity_kw() == pytest.approx(25.2)
    assert planner._get_available_ev_power(
        hour,
        11.04,
        {hour: 15.0},
        solar_surplus_kw=5.5,
    ) == pytest.approx(11.04)
    assert len(plan.windows) == 1
    assert plan.windows[0].source == "grid_offpeak"
    assert plan.estimated_grid_kwh == pytest.approx(4.0)
    assert plan.estimated_solar_kwh == 0


def test_time_critical_uses_feasible_free_grid_before_paid_deadline(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 31, 10, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-31T10:00:00",
            import_cents=0.0,
            export_cents=0.0,
            period="super_off_peak",
        ),
        ev_planner.PriceForecast(
            hour="2026-08-01T04:00:00",
            import_cents=51.0,
            export_cents=10.0,
            period="peak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-31T10:00:00",
            solar_kw=4.0,
            load_kw=1.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=74,
            target_soc=80,
            target_time=datetime(2026, 8, 1, 5, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=5.2,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].start_time == "2026-07-31T10:00:00"
    assert plan.windows[0].source == "grid_super_off_peak"
    assert plan.windows[0].reason == "target_deadline_free_grid"
    assert plan.estimated_cost_cents == 0


def test_tariff_forecast_reads_nested_tesla_tou_periods(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 31, 12, 20, tzinfo=brisbane_tz),
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["tariff_schedule"] = {
        "buy_rates": {
            "ON_PEAK": 0.51,
            "PARTIAL_PEAK": 0.31,
            "SUPER_OFF_PEAK": 0,
        },
        "sell_rates": {"ALL": 0},
        "tou_periods": {
            "ON_PEAK": {
                "periods": [
                    {"fromHour": 18, "toHour": 21, "toDayOfWeek": 6}
                ]
            },
            "PARTIAL_PEAK": {
                "periods": [
                    {"toHour": 10, "toDayOfWeek": 6},
                    {"fromHour": 14, "toHour": 18, "toDayOfWeek": 6},
                    {"fromHour": 21, "toDayOfWeek": 6},
                ]
            },
            "SUPER_OFF_PEAK": {
                "periods": [
                    {"fromHour": 10, "toHour": 14, "toDayOfWeek": 6}
                ]
            },
        },
        "current_season": "Summer",
    }
    forecaster = ev_planner.PriceForecaster(hass, _FakeConfigEntry())

    forecast = asyncio.run(forecaster._get_tariff_forecast(hours=3))

    assert forecast is not None
    assert [item.import_cents for item in forecast] == [0, 0, 31]
    assert [item.period for item in forecast] == [
        "offpeak",
        "offpeak",
        "peak",
    ]
    assert [item.hour for item in forecast] == [
        "2026-07-31T12:00:00",
        "2026-07-31T13:00:00",
        "2026-07-31T14:00:00",
    ]


def test_time_critical_matches_grid_price_to_surplus_hour(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 16, 18, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-16T18:10:00",
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        ),
        ev_planner.SurplusForecast(
            hour="2026-07-16T19:10:00",
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        ),
    ]
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-16T19:00:00",
            import_cents=40.0,
            export_cents=0.0,
            period="peak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-16T18:00:00",
            import_cents=5.0,
            export_cents=0.0,
            period="offpeak",
        ),
    ]

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=datetime(2026, 7, 16, 21, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    grid_windows = [window for window in plan.windows if window.source.startswith("grid")]
    assert len(grid_windows) == 1
    assert grid_windows[0].start_time == "2026-07-16T18:00:00"
    assert grid_windows[0].price_cents_kwh == pytest.approx(5.0)


def test_time_critical_keeps_priced_grid_hours_when_solar_horizon_is_short(
    monkeypatch,
):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 16, 18, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-16T19:00:00",
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-16T18:00:00",
            import_cents=5.0,
            export_cents=0.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-16T19:00:00",
            import_cents=40.0,
            export_cents=0.0,
            period="peak",
        ),
    ]

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=datetime(2026, 7, 16, 21, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert [window.start_time for window in plan.windows] == [
        "2026-07-16T18:02:56.086957",
        "2026-07-16T19:00:00",
    ]
    assert plan.estimated_grid_kwh == pytest.approx(7.0)
    assert plan.estimated_solar_kwh == pytest.approx(3.0)
    assert plan.can_meet_target is True


def _live_time_critical_plan(monkeypatch):
    """Build the reported 75 kWh / 57% -> 80% deadline scenario."""
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 24, 1, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[])
    planner.price_forecaster.get_price_forecast = AsyncMock(
        return_value=[
            ev_planner.PriceForecast(
                hour=f"2026-07-24T{hour:02d}:00:00",
                import_cents=50.0,
                export_cents=0.0,
                period="offpeak",
            )
            for hour in (2, 3, 4)
        ]
    )

    plan = asyncio.run(
        planner.plan_charging(
            vehicle_id=VIN,
            current_soc=57,
            target_soc=80,
            target_time=datetime(2026, 7, 24, 5, 0),
            resolved_capacity=ev_planner.resolve_ev_battery_capacity(
                manual_capacity_kwh=75
            ),
            charger_power_kw=7.36,
            priority=ev_planner.ChargingPriority.TIME_CRITICAL,
        )
    )
    return planner, plan, brisbane_tz


def test_time_critical_trims_partial_first_window_for_live_75kwh_case(
    monkeypatch,
):
    _planner, plan, _brisbane_tz = _live_time_critical_plan(monkeypatch)

    assert plan.energy_needed_kwh == pytest.approx(19.1666666667)
    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-07-24T02:23:45", "2026-07-24T03:00:00"),
        ("2026-07-24T03:00:00", "2026-07-24T04:00:00"),
        ("2026-07-24T04:00:00", "2026-07-24T05:00:00"),
    ]
    assert sum(window.estimated_energy_kwh for window in plan.windows) == (
        pytest.approx(plan.energy_needed_kwh)
    )
    for window in plan.windows:
        start = datetime.fromisoformat(window.start_time)
        end = datetime.fromisoformat(window.end_time)
        duration_hours = (end - start).total_seconds() / 3600
        assert window.estimated_energy_kwh == pytest.approx(
            window.estimated_power_kw * duration_hours
        )
    assert (
        plan.to_dict()["planned_windows"][0]["start_time"]
        == "2026-07-24T02:23:45"
    )


@pytest.mark.parametrize(
    ("current_time", "expected_should_charge"),
    (
        (datetime(2026, 7, 24, 1, 57), False),
        (datetime(2026, 7, 24, 2, 23, 44), False),
        (datetime(2026, 7, 24, 2, 23, 45), True),
        (datetime(2026, 7, 24, 2, 23, 46), True),
    ),
)
def test_time_critical_execution_uses_trimmed_window_boundary(
    monkeypatch,
    current_time,
    expected_should_charge,
):
    planner, plan, brisbane_tz = _live_time_critical_plan(monkeypatch)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: current_time.replace(tzinfo=brisbane_tz),
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=50.0,
            battery_soc=80.0,
            is_time_critical=True,
        )
    )

    assert should_charge is expected_should_charge
    assert source == ("grid_offpeak" if expected_should_charge else "waiting")


@pytest.mark.parametrize(
    ("demand_blocked", "expected_should_charge"),
    ((False, True), (True, False)),
)
def test_time_critical_impossible_plan_only_charges_in_permitted_current_window(
    monkeypatch,
    demand_blocked,
    expected_should_charge,
):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 7, 24, 4, 0, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    monkeypatch.setattr(
        planner,
        "_is_grid_charging_blocked_at",
        lambda _when: demand_blocked,
    )
    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=20,
            target_soc=80,
            target_time=datetime(2026, 7, 24, 5, 0),
            energy_needed_kwh=20.0,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour="2026-07-24T04:00:00",
                    import_cents=50.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
        )
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=50.0,
            battery_soc=80.0,
            is_time_critical=True,
        )
    )

    assert plan.can_meet_target is False
    assert should_charge is expected_should_charge
    assert source == ("grid_offpeak" if expected_should_charge else "waiting")


def test_time_critical_keeps_final_minutes_before_deadline(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 5, 55, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=70,
            target_soc=80,
            target_time=datetime(2026, 8, 18, 6, 0),
            energy_needed_kwh=8.67,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour="2026-08-18T05:00:00",
                    import_cents=31.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
        )
    )

    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-08-18T05:55:00", "2026-08-18T06:00:00")
    ]
    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=31.0,
            battery_soc=70.0,
            is_time_critical=True,
        )
    )
    assert should_charge is True
    assert source == "grid_offpeak"


def test_forecast_hour_key_preserves_repeated_dst_hours():
    first = ev_planner._forecast_hour_key("2026-11-01T01:00:00-04:00")
    second = ev_planner._forecast_hour_key("2026-11-01T01:00:00-05:00")

    assert first == "2026-11-01T05:00:00+00:00"
    assert second == "2026-11-01T06:00:00+00:00"
    assert first != second


def test_amber_forecast_preserves_repeated_dst_hours(monkeypatch):
    new_york = ZoneInfo("America/New_York")
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 11, 1, 0, 0, tzinfo=new_york),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(new_york),
        raising=False,
    )
    rows = []
    for hour, price in (
        ("2026-11-01T01:00:00-04:00", 10.0),
        ("2026-11-01T01:00:00-05:00", 20.0),
    ):
        rows.extend(
            (
                {
                    "startTime": hour,
                    "channelType": "general",
                    "perKwh": price,
                },
                {
                    "startTime": hour,
                    "channelType": "feedIn",
                    "perKwh": 5.0,
                },
            )
        )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={"forecast": rows}
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecast = asyncio.run(
        ev_planner.PriceForecaster(hass, config_entry)._get_amber_forecast(2)
    )

    assert forecast is not None
    assert [row.hour for row in forecast] == [
        "2026-11-01T01:00:00-04:00",
        "2026-11-01T01:00:00-05:00",
    ]
    assert [row.import_cents for row in forecast] == [10.0, 20.0]


def test_ev_planners_keep_repeated_dst_hours_distinct(monkeypatch):
    new_york = ZoneInfo("America/New_York")
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 11, 1, 0, 0, tzinfo=new_york),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(new_york),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour=hour,
            import_cents=price,
            export_cents=0.0,
            period="offpeak",
        )
        for hour, price in (
            ("2026-11-01T01:00:00-04:00", 10.0),
            ("2026-11-01T01:00:00-05:00", 20.0),
        )
    ]
    target = datetime(2026, 11, 1, 3, 0, tzinfo=new_york)

    cheapest = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=target,
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=price_forecast,
        )
    )
    deadline = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=target,
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=price_forecast,
        )
    )

    assert [window.start_time for window in cheapest.windows] == [
        "2026-11-01T01:00:00-04:00",
        "2026-11-01T01:00:00-05:00",
    ]
    assert [window.start_time for window in deadline.windows] == [
        "2026-11-01T01:38:28.695652-04:00",
        "2026-11-01T01:00:00-05:00",
    ]
    assert cheapest.can_meet_target is True
    assert deadline.can_meet_target is True


@pytest.mark.parametrize(
    ("current_time", "expected_source"),
    (
        (datetime(2026, 11, 1, 1, 30, tzinfo=timezone(timedelta(hours=-4))), "first"),
        (datetime(2026, 11, 1, 1, 30, tzinfo=timezone(timedelta(hours=-5))), "second"),
    ),
)
def test_should_charge_now_activates_each_repeated_dst_window(
    monkeypatch,
    current_time,
    expected_source,
):
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: current_time)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=60,
        target_soc=80,
        target_time="2026-11-01T03:00:00-05:00",
        energy_needed_kwh=10.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-11-01T01:00:00-04:00",
                end_time="2026-11-01T01:00:00-05:00",
                source="first",
                estimated_power_kw=7.36,
                estimated_energy_kwh=7.36,
                price_cents_kwh=10.0,
                reason="offpeak_rate",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-11-01T01:00:00-05:00",
                end_time="2026-11-01T02:00:00-05:00",
                source="second",
                estimated_power_kw=7.36,
                estimated_energy_kwh=2.64,
                price_cents_kwh=20.0,
                reason="offpeak_rate",
            ),
        ],
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=50.0,
            battery_soc=80.0,
        )
    )

    assert should_charge is True
    assert source == expected_source


def test_cost_optimized_uses_ha_local_clock_for_window_filtering(monkeypatch):
    real_datetime = datetime
    brisbane_tz = timezone(timedelta(hours=10))

    class HostClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            wrong_host_now = real_datetime(2026, 7, 4, 8, 20)
            if tz is not None:
                return wrong_host_now.replace(tzinfo=timezone.utc).astimezone(tz)
            return wrong_host_now

        @classmethod
        def fromisoformat(cls, value):
            return real_datetime.fromisoformat(value)

    monkeypatch.setattr(ev_planner, "datetime", HostClockDatetime)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: real_datetime(2026, 7, 3, 19, 20, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-03T20:00:00",
            import_cents=12.0,
            export_cents=5.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-03T21:00:00",
            import_cents=14.0,
            export_cents=5.0,
            period="offpeak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour=price.hour,
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        )
        for price in price_forecast
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=50,
            target_soc=60,
            target_time=real_datetime(2026, 7, 4, 7, 30, tzinfo=brisbane_tz),
            energy_needed_kwh=8.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert plan.windows
    assert plan.estimated_grid_kwh > 0


def test_cost_optimized_converts_utc_forecast_rows_before_filtering(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 7, 3, 21, 19, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-03T12:00:00+00:00",
            import_cents=16.0,
            export_cents=5.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-03T13:00:00+00:00",
            import_cents=12.0,
            export_cents=5.0,
            period="offpeak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour=price.hour,
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        )
        for price in price_forecast
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=68,
            target_soc=90,
            target_time=datetime(2026, 7, 4, 7, 30, tzinfo=brisbane_tz),
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 2
    assert plan.windows[0].start_time == "2026-07-03T22:00:00"
    assert plan.windows[1].start_time == "2026-07-03T23:00:00"
    assert plan.windows[1].price_cents_kwh == 12.0
    assert plan.estimated_grid_kwh > 0


class _FakeConfigEntry:
    entry_id = "entry-1"
    data = {}
    options = {}


class _FakeHass:
    def __init__(
        self,
        enabled: bool = True,
        price_settings: dict | None = None,
        states: dict[str, str] | None = None,
        entries: list | None = None,
    ) -> None:
        settings = {"enabled": enabled}
        if price_settings:
            settings.update(price_settings)

        self.data = {
            "power_sync": {
                "entry-1": {
                    "automation_store": SimpleNamespace(
                        _data={"price_level_charging": settings}
                    )
                }
            }
        }
        self.entity_registry = SimpleNamespace(entities={})
        self.device_registry = SimpleNamespace(devices={})
        self.states = _FakeStates(states)
        self.config_entries = SimpleNamespace(
            async_entries=lambda domain=None: entries or []
        )
        self.services = SimpleNamespace(async_call=AsyncMock())


class _FakeStates:
    def __init__(self, states: dict[str, str] | None = None) -> None:
        self._states = {
            entity_id: SimpleNamespace(entity_id=entity_id, state=state, attributes={})
            for entity_id, state in (states or {}).items()
        }

    def get(self, entity_id: str):
        return self._states.get(entity_id)

    def async_all(self, domain=None):
        if domain is None:
            return list(self._states.values())
        return [
            state for state in self._states.values()
            if state.entity_id.startswith(f"{domain}.")
        ]

    def async_entity_ids(self, domain: str):
        prefix = f"{domain}."
        return [entity_id for entity_id in self._states if entity_id.startswith(prefix)]


def _set_external_policy(hass, *vehicle_ids: str, policy: str = "yield") -> None:
    store = hass.data["power_sync"]["entry-1"]["automation_store"]
    store._data["vehicle_charging_configs"] = [
        {"vehicle_id": vehicle_id, "external_control_policy": policy}
        for vehicle_id in vehicle_ids
    ]


def _scheduled_price_hass(schedule: dict | None) -> _FakeHass:
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 20,
    }
    if schedule is not None:
        hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
            SimpleNamespace(data={"schedule": schedule})
        )
    return hass


@pytest.mark.parametrize("ev_enabled", [False, True])
@pytest.mark.parametrize("optimizer_enabled", [False, True])
def test_scheduled_charging_mode_matrix_uses_selected_retail_rate(
    monkeypatch, ev_enabled, optimizer_enabled,
):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    start = now.replace(minute=0).isoformat()
    end = now.replace(minute=15).isoformat()
    # A previous battery forecast put the slot above the car's 20-cent limit.
    hass = _scheduled_price_hass({
        "timestamps": [start, end],
        "import_price": [0.9, 0.9],
    } if optimizer_enabled else None)
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime["automation_store"]._data["scheduled_charging"]["enabled"] = ev_enabled
    runtime["epex_coordinator"] = SimpleNamespace(
        last_update_success=True, data={"current": [{
            "channelType": "general", "startTime": start, "endTime": end, "perKwh": 5,
        }]},
    )

    executor = ev_planner.ScheduledChargingExecutor(hass, entry)
    eligible, _, _ = asyncio.run(executor.get_charging_decision(None))
    assert eligible is ev_enabled


def test_scheduled_none_price_uses_timestamp_aligned_optimizer_retail_price(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_pricing.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_planner,
        "get_ev_location",
        AsyncMock(return_value="home"),
    )
    monkeypatch.setattr(
        ev_planner,
        "is_ev_plugged_in",
        AsyncMock(return_value=True),
    )
    schedule = {
        "timestamps": [
            "2026-08-05T11:30:00+00:00",
            "2026-08-05T12:00:00+00:00",
            "2026-08-05T12:30:00+00:00",
        ],
        "import_price": [0.1111, 0.2432, 0.3555],
    }
    executor = ev_planner.ScheduledChargingExecutor(
        _scheduled_price_hass(schedule), _FakeConfigEntry()
    )

    should_charge, reason, _mode = asyncio.run(
        executor.get_charging_decision(None)
    )

    assert should_charge is False
    assert "24.3c" in reason


def test_scheduled_none_price_starts_when_aligned_retail_price_is_under_cap(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_pricing.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    schedule = {
        "timestamps": [
            "2026-08-05T11:30:00+00:00",
            "2026-08-05T12:00:00+00:00",
            "2026-08-05T12:30:00+00:00",
        ],
        "import_price": [0.1111, 0.20, 0.3555],
    }
    executor = ev_planner.ScheduledChargingExecutor(
        _scheduled_price_hass(schedule), _FakeConfigEntry()
    )

    should_charge, _reason, mode = asyncio.run(executor.get_charging_decision(None))

    assert should_charge is True
    assert mode == "scheduled"


def test_scheduled_none_price_rejects_explicitly_stale_optimizer_plan(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass = _scheduled_price_hass(
        {
            "timestamps": [
                "2026-08-05T11:30:00+00:00",
                "2026-08-05T12:00:00+00:00",
                "2026-08-05T12:30:00+00:00",
            ],
            "import_price": [0.1111, 0.10, 0.3555],
        }
    )
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"].data[
        "optimization_status"
    ] = "stale"
    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(None))

    assert should_charge is False
    assert mode == ""
    assert "unavailable" in reason


@pytest.mark.parametrize(
    "schedule",
    (
        None,
        {
            "timestamps": [
                "2026-08-05T11:30:00+00:00",
                "2026-08-05T12:00:00+00:00",
            ],
            "import_price": [0.1111, "not-a-price"],
        },
        {
            "timestamps": [
                "2026-08-05T11:30:00+00:00",
                "2026-08-05T12:00:00+00:00",
            ],
            "import_price": [0.1111, False],
        },
        {
            "timestamps": [
                "2026-08-04T11:30:00+00:00",
                "2026-08-04T12:00:00+00:00",
            ],
            "import_price": [0.1111, 0.20],
        },
    ),
)
def test_scheduled_none_price_fails_closed_without_current_retail_slot(
    monkeypatch,
    schedule,
):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_pricing.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    executor = ev_planner.ScheduledChargingExecutor(
        _scheduled_price_hass(schedule), _FakeConfigEntry()
    )

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(None))

    assert should_charge is False
    assert mode == ""
    assert "price" in reason.lower()


@pytest.mark.parametrize("value,expected", [("NaN", None), ("101", None), ("-1", None), ("0", 0), ("43.2", 43.2)])
def test_managed_ble_vehicle_soc_requires_a_valid_percentage(value, expected):
    hass = _FakeHass(states={"sensor.car_battery_level": value})
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, _FakeConfigEntry(), "ble_car")) == expected


def test_explicit_fleet_schedule_does_not_borrow_multi_ble_soc():
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        },
    )
    hass = _FakeHass(
        states={
            "sensor.tesla_yf88_charge_level": "77",
            "sensor.tesla_flinn_charge_level": "46",
        },
        entries=[entry],
    )
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        entry,
        planner=SimpleNamespace(),
    )

    soc = asyncio.run(executor._get_vehicle_soc("XP7YHCEL7TB811704"))

    assert soc == 50
    assert executor._cached_soc == {}


@pytest.mark.parametrize(
    ("paired", "elapsed_seconds", "has_other_entry", "expected_soc"),
    ((True, 30, False, 65), (True, 120, False, 50), (False, 30, False, 50),
     (True, 30, True, 65)),
)
def test_smart_schedule_uses_only_fresh_soc_from_its_paired_ble_bridge(
    paired, elapsed_seconds, has_other_entry, expected_soc,
):
    vin = "5YJTEST0000000002"
    mapping = f"{vin}=tesla_flinn,{VIN}=tesla_yf88" if paired else ""
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
            "tesla_ble_vehicle_mapping": mapping,
        },
    )
    entries = [entry]
    if has_other_entry:
        entries.append(SimpleNamespace(
            entry_id="entry-2",
            data={},
            options={
                "ev_provider": "both",
                "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
                "tesla_ble_vehicle_mapping": f"{vin}=tesla_yf88,{VIN}=tesla_flinn",
            },
        ))
    hass = _FakeHass(
        states={
            "sensor.tesla_yf88_charge_level": "77",
            "sensor.tesla_flinn_charge_level": "65",
        },
        entries=entries,
    )
    observed_at = datetime.now(timezone.utc) - timedelta(seconds=elapsed_seconds)
    for prefix in ("tesla_yf88", "tesla_flinn"):
        hass.states.get(f"sensor.{prefix}_charge_level").last_reported = observed_at
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())

    assert asyncio.run(executor._get_vehicle_soc(vin)) == expected_soc
    assert bool(executor._cached_soc) is (expected_soc == 65)


@pytest.mark.parametrize(
    ("paired", "elapsed_seconds", "link", "expected_soc"),
    (
        (True, 30, None, 80),
        (True, 120, None, None),
        (False, 30, None, None),
        # A steady level stays current while the bridge's BLE link is up.
        (True, 1800, ("on", 7200), 80),
        (True, 1800, ("on", 60), None),
        (True, 1800, ("off", 7200), None),
    ),
)
def test_price_level_and_dynamic_soc_use_current_soc_from_paired_ble_bridge(
    paired, elapsed_seconds, link, expected_soc,
):
    """Ticket 480: a mapped Both-mode VIN reads its own bridge's battery sensor."""
    vin = "LRWYTEST000003639"
    other_vin = "LRWYTEST000005058"
    mapping = f"{vin}=snoopy_ble,{other_vin}=comet_ble" if paired else ""
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "comet_ble,snoopy_ble",
            "tesla_ble_vehicle_mapping": mapping,
        },
    )
    states = {"sensor.snoopy_ble_battery": "80", "sensor.comet_ble_battery": "55"}
    if link is not None:
        states["binary_sensor.snoopy_ble_ble_status"] = link[0]
    hass = _FakeHass(states=states, entries=[entry])
    now = datetime.now(timezone.utc)
    hass.states.get("sensor.snoopy_ble_battery").last_reported = now - timedelta(
        seconds=elapsed_seconds
    )
    if link is not None:
        hass.states.get("binary_sensor.snoopy_ble_ble_status").last_changed = (
            now - timedelta(seconds=link[1])
        )
    # The other car's fresh reading is never borrowed.
    hass.states.get("sensor.comet_ble_battery").last_reported = now
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)

    assert asyncio.run(price._get_ev_soc(vin)) == expected_soc
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, vin)) == expected_soc


@pytest.mark.parametrize(
    "entity_id",
    ("sensor.snoopy_ble_battery", "sensor.snoopy_ble_charge_level", "sensor.snoopy_ble_battery_level"),
)
def test_dynamic_ble_vehicle_soc_reads_bridge_battery_entities(entity_id):
    """A BLE-only car's SoC comes from the bridge's own battery entity."""
    hass = _FakeHass(states={entity_id: "80"})

    assert asyncio.run(
        ev_planner.get_ev_battery_level(hass, _FakeConfigEntry(), "ble_snoopy_ble")
    ) == 80


def test_ble_discovery_accepts_connection_status_without_optional_node_status():
    """Configured BLE vehicles remain discoverable when ESPHome node status is omitted."""
    hass = _FakeHass(
        states={
            "binary_sensor.tesla_yf88_status": "on",
            "binary_sensor.tesla_yf88_ble_status": "off",
            "binary_sensor.tesla_flinn_ble_status": "off",
            "sensor.tesla_flinn_charging_state": "Unknown",
        }
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88, tesla_flinn",
        },
    )

    vehicles = asyncio.run(ev_planner.discover_all_tesla_vehicles(hass, entry))

    assert [vehicle["vin"] for vehicle in vehicles] == [
        "ble_tesla_yf88",
        "ble_tesla_flinn",
    ]


class _FakeTeslaResponse:
    def __init__(self, status: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status = status
        self._payload = payload or {}
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return self._text


class _FakeTeslaSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return _FakeTeslaResponse(
            payload={
                "response": {
                    "backup_reserve_percent": 42,
                    "components": {"customer_preferred_export_rule": "pv_only"},
                }
            }
        )

    def post(self, url: str, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return _FakeTeslaResponse()


@pytest.fixture
def fake_actions(monkeypatch):
    actions = types.ModuleType("power_sync.automations.actions")
    actions.DEFAULT_VEHICLE_ID = "_default"
    actions._canonical_dynamic_tesla_vehicle_id = lambda h, e, vin: vin
    actions._dynamic_ev_state = {}
    actions._is_vehicle_charge_complete = AsyncMock(return_value=False)
    actions._release_stopped_scheduled_tesla = AsyncMock(return_value=False)
    actions._scheduled_tesla_charge_complete = AsyncMock(return_value=False)

    actions._dynamic_ev_full_soc_reason = AsyncMock(return_value=None)
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions)
    monkeypatch.setattr(
        sys.modules["power_sync.automations"],
        "actions",
        actions,
        raising=False,
    )
    return actions


async def _one_vehicle(*args, **kwargs):
    return [{"vin": VIN, "name": "Model 3"}]


async def _no_vehicles(*args, **kwargs):
    return []


@pytest.mark.parametrize("policy,action,enabled,expected_stop", [
    ("override", None, True, True),
    ("yield", None, True, False),
    ("override", "leave_alone", True, False),
    ("override", "adopt", True, True),
    ("override", "abort", True, True),
    ("override", None, False, False),
])
def test_price_level_untracked_zaptec_obeys_price_and_external_policy(
    monkeypatch, policy, action, enabled, expected_stop
):
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "synthetic",
        "zaptec_charger_id": "charger-1",
    })
    store = hass.data["power_sync"]["entry-1"]["automation_store"]
    store._data["vehicle_charging_configs"] = [{
        "vehicle_id": "zaptec_standalone", "charger_type": "zaptec",
        "external_control_policy": policy, "external_session_policy": action,
    }]
    hass.data["power_sync"]["entry-1"]["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", "total_charge_power_w": 10700,
    }
    hass.data["power_sync"]["entry-1"]["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    reason = "EV 70% >= 40%, price 31.4c > 12c" if enabled else "Price-level charging is disabled"
    executor.get_charging_decision = AsyncMock(return_value=(False, reason, ""))
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    assert executor._stop_charging.await_count == int(expected_stop)


@pytest.mark.parametrize("owner,success", [(None, True), (None, False), ("manual", True), ("scheduled", True)])
def test_price_level_untracked_zaptec_stop_keeps_owner_and_readback_guards(
    monkeypatch, fake_actions, owner, success
):
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "synthetic",
        "zaptec_charger_id": "charger-1",
    })
    data = hass.data["power_sync"]["entry-1"]
    data["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", "total_charge_power_w": 10700,
    }
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    if owner:
        ownership.claim_ev_ownership(hass, entry, "zaptec_standalone", owner_mode=owner)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    clock = [200.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    data["zaptec_state_poll"] = {"started_at": 199.0, "completed_at": 200.0}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=success)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, "Price above threshold", ""))

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    assert fake_actions._action_stop_ev_charging_dynamic.await_count == int(owner is None)
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    assert state.stop_pending is (owner is None and success)
    if owner:
        assert ownership.get_ev_ownership(hass, entry, "zaptec_standalone")[1]["owner_mode"] == owner
    if owner is None and success:
        assert data["scheduled_ev_preserve_state"]["active"] is True
        data["zaptec_cached_state"] = {"charger_operation_mode": "connected_waiting", "total_charge_power_w": 0}
        data["zaptec_state_poll"] = {"started_at": 199.0, "completed_at": 202.0}
        asyncio.run(executor.evaluate_all_vehicles(31.4))
        assert state.stop_pending is True
        clock[0] = 203.0
        data["zaptec_state_poll"] = {"started_at": 203.0, "completed_at": 204.0}
        clock[0] = 205.0
        asyncio.run(executor.evaluate_all_vehicles(31.4))
        assert state.stop_pending is False
        assert data["scheduled_ev_preserve_state"]["active"] is False


@pytest.mark.parametrize("policy", [None, "override", "invalid"])
def test_price_level_stops_unowned_zaptec_above_price_limit(monkeypatch, policy):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = hass.data["power_sync"]["entry-1"]
    entry["zaptec_cached_state"] = {
        "charger_operation_mode": "charging",
        "total_charge_power_w": 10700,
    }
    entry["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    if policy is not None:
        _set_external_policy(hass, "zaptec_standalone", policy=policy)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    executor.get_charging_decision = AsyncMock(
        return_value=(False, "Price above threshold", "")
    )

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    stop.assert_awaited_once()
    assert stop.await_args.kwargs["vehicle_vin"] == "zaptec_standalone"
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    assert state.stop_pending is True
    assert entry["scheduled_ev_preserve_state"]["active"] is True


@pytest.mark.parametrize("should_charge", [False, True])
def test_price_level_yields_unowned_zaptec_session(monkeypatch, should_charge):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = hass.data["power_sync"]["entry-1"]
    entry["zaptec_cached_state"] = {
        "charger_operation_mode": "charging",
        "total_charge_power_w": 10700,
    }
    entry["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    _set_external_policy(hass, "zaptec_standalone", policy="yield")
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    executor.get_charging_decision = AsyncMock(
        return_value=(should_charge, "Price decision", "price_level_opportunity")
    )
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(10 if should_charge else 31.4))

    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()
    assert executor._vehicle_states["zaptec_standalone"].last_decision == "external"
    assert entry["scheduled_ev_preserve_state"]["active"] is False


@pytest.mark.parametrize(
    "enabled,session_policy,poll_age,should_stop",
    [
        (True, "leave_alone", 0, False),
        (True, "abort", 0, True),
        (True, "adopt", 0, True),
        (False, None, 0, False),
        (False, "abort", 0, False),
        (True, None, 120, False),
        (True, "abort", 120, False),
        (True, None, -10, False),
        (True, None, None, False),
    ],
)
def test_price_level_zaptec_external_stop_boundaries(
    monkeypatch, enabled, session_policy, poll_age, should_stop,
):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    hass = _FakeHass(enabled=enabled)
    entry = hass.data["power_sync"]["entry-1"]
    entry["zaptec_cached_state"] = {
        "charger_operation_mode": "charging",
        "total_charge_power_w": 10700,
    }
    if poll_age is not None:
        entry["zaptec_state_poll"] = {
            "started_at": ev_planner.time.monotonic() - poll_age - 1,
            "completed_at": ev_planner.time.monotonic() - poll_age,
        }
    entry["automation_store"]._data["vehicle_charging_configs"] = [{
        "vehicle_id": "zaptec_standalone",
        "charger_type": "zaptec",
        "external_session_policy": session_policy,
    }]
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    reason = "Price above threshold" if enabled else "Price-level charging is disabled"
    executor.get_charging_decision = AsyncMock(return_value=(False, reason, ""))
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    assert executor._stop_charging.await_count == int(should_stop)


@pytest.mark.parametrize("owner", ["manual", "boost", "scheduled"])
def test_price_level_zaptec_external_charge_respects_other_owner(
    monkeypatch, fake_actions, owner,
):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = hass.data["power_sync"]["entry-1"]
    entry["zaptec_cached_state"] = {
        "charger_operation_mode": "charging",
        "total_charge_power_w": 10700,
    }
    entry["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(hass, ZaptecEntry(), "zaptec_standalone", owner_mode=owner)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    executor.get_charging_decision = AsyncMock(return_value=(False, "Price above threshold", ""))

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert ownership.get_active_ev_owner_mode(hass, ZaptecEntry(), "zaptec_standalone") == owner
    assert entry["scheduled_ev_preserve_state"]["active"] is False


@pytest.mark.parametrize(
    "power,extra",
    [
        (None, {}), ("bad", {}), (float("nan"), {}), (-10, {}),
        (0, {"phase_a_current": 5.0}),
    ],
)
def test_zaptec_invalid_stopped_readback_retains_pending_hold(monkeypatch, power, extra):
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = hass.data["power_sync"]["entry-1"]
    entry["zaptec_cached_state"] = {
        "charger_operation_mode": "connected_waiting",
        "total_charge_power_w": power,
        **extra,
    }
    entry["zaptec_state_poll"] = {"started_at": 201, "completed_at": 202}
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 203)
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())

    assert executor._zaptec_cached_readback_after(200) is not False


@pytest.mark.parametrize("command", ["start", "stop"])
def test_zaptec_rejected_commands_enter_bounded_cooldown(fake_actions, command):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    hass = _FakeHass()
    state = ev_planner.PriceLevelChargingState()
    action = AsyncMock(return_value=False)
    setattr(fake_actions, f"_action_{command}_ev_charging_dynamic", action)

    async def run_commands():
        for _ in range(4):
            if command == "start":
                result = await ev_planner._start_coordinated_charging(
                    hass, "power_sync", ZaptecEntry(), owner_mode="price_level_opportunity",
                    reason="Price permitted", vehicle_vin="zaptec_standalone",
                    cooldown_state=state,
                )
            else:
                result = await ev_planner._stop_coordinated_charging(
                    hass, "power_sync", ZaptecEntry(), expected_owner_mode="price_level",
                    reason="Price above threshold", vehicle_vin="zaptec_standalone",
                    stop_untracked=True, cooldown_state=state,
                )
            assert result is False

    asyncio.run(run_commands())

    assert action.await_count == 3
    assert getattr(state, f"consecutive_{command}_failures") == 3
    assert getattr(state, f"{command}_cooldown_until") > ev_planner.time.time()


def test_price_level_keeps_zaptec_pending_and_late_charge_owned(monkeypatch):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    hass.data["power_sync"]["entry-1"]["zaptec_cached_state"] = {
        "charger_operation_mode": "connected_waiting",
        "total_charge_power_w": 0,
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)

    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    state.start_pending = True
    state.zaptec_owned = True
    state.charging_mode = "price_level_opportunity"
    executor.get_charging_decision = AsyncMock(
        return_value=(False, "Price above threshold", "")
    )
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(28))

    executor._stop_charging.assert_awaited_once_with(
        "Price above threshold",
        vehicle_vin="zaptec_standalone",
    )

    executor.apply_preserve_home_battery.assert_awaited_with(
        True,
        "Price above threshold",
    )

    executor._stop_charging.reset_mock()
    hass.data["power_sync"]["entry-1"]["zaptec_cached_state"] = {
        "charger_operation_mode": "charging",
        "total_charge_power_w": 7000,
    }
    hass.data["power_sync"]["entry-1"]["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    state.start_pending = False
    state.is_charging = False
    state.zaptec_owned = True

    asyncio.run(executor.evaluate_all_vehicles(28))

    executor._stop_charging.assert_awaited_once_with(
        "Price above threshold",
        vehicle_vin="zaptec_standalone",
    )


@pytest.mark.parametrize("scenario", ["monitoring", "stale", "yield_pause", "yield_unplug", "disabled_after_decision"])
def test_zaptec_never_adopts_without_current_authority(monkeypatch, scenario):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1", "monitoring_mode": scenario == "monitoring",
    })
    hass = _FakeHass(enabled=scenario != "disabled_after_decision", price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", "total_charge_power_w": 10000,
    }
    now = ev_planner.time.monotonic()
    runtime["zaptec_state_poll"] = {"started_at": now - 1, "completed_at": now}
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    if scenario.startswith("yield_"):
        _set_external_policy(hass, "zaptec_standalone", policy="yield")
        assert ownership.ensure_external_ev_ownership(hass, entry, "zaptec_standalone")
        runtime["zaptec_cached_state"] = {
            "charger_operation_mode": "disconnected" if scenario == "yield_unplug" else "connected_finished",
            "total_charge_power_w": 0,
        }
    elif scenario == "stale":
        runtime["zaptec_state_poll"]["completed_at"] -= 120
        runtime["zaptec_state_poll"]["started_at"] -= 120
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(True, "Cheap price", "price_level_opportunity"))
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(5))

    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()
    assert not runtime.get("scheduled_ev_preserve_state", {}).get("active", False)
    if scenario == "yield_unplug":
        assert ownership.get_active_ev_owner_mode(hass, entry, "zaptec_standalone") is None
    elif scenario == "yield_pause":
        assert ownership.get_active_ev_owner_mode(hass, entry, "zaptec_standalone") == "external"


def test_price_level_zaptec_vin_pending_start_is_not_reissued_and_is_cancellable(
    monkeypatch,
):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True,
        "zaptec_username": "user@example.com", "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {
        "charger_operation_mode": "connected_waiting", "total_charge_power_w": 0,
    }
    runtime["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state(VIN)
    state.start_pending = state.zaptec_owned = True
    state.charging_mode = "price_level_opportunity"
    executor.get_charging_decision_for_vehicle = AsyncMock(
        return_value=(True, "Cheap price", "price_level_opportunity")
    )
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(5))
    executor._start_charging.assert_not_awaited()
    assert runtime["scheduled_ev_preserve_state"]["active"] is True

    executor.get_charging_decision_for_vehicle.return_value = (False, "Price above threshold", "")
    asyncio.run(executor.evaluate_all_vehicles(31.4))
    executor._stop_charging.assert_awaited_once_with("Price above threshold", vehicle_vin=VIN)
    assert runtime["scheduled_ev_preserve_state"]["active"] is True


def test_multiple_unassociated_tesla_vins_cannot_start_one_zaptec(monkeypatch):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[
        {"vin": VIN}, {"vin": "5YJTEST0000000002"},
    ]))
    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    executor.get_charging_decision_for_vehicle = AsyncMock(return_value=(True, "Cheap price", "price_level_opportunity"))
    executor._start_charging = AsyncMock()

    results = asyncio.run(executor.evaluate_all_vehicles(5))

    executor._start_charging.assert_not_awaited()
    assert all(not decision[0] for decision in results.values())


@pytest.mark.parametrize("pending", ["start", "stop"])
def test_zaptec_pending_vin_survives_discovery_loss(monkeypatch, pending):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {"charger_operation_mode": "connected_waiting", "total_charge_power_w": 0}
    runtime["zaptec_state_poll"] = {"started_at": 201, "completed_at": 202}
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 203)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state(VIN)
    state.zaptec_owned = True
    if pending == "start":
        state.start_pending = True
    else:
        state.stop_pending = True
        state.stop_requested_at = 200
    executor.get_charging_decision = AsyncMock(return_value=(False, "Price above threshold", ""))
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    executor._start_charging.assert_not_awaited()
    if pending == "start":
        executor._stop_charging.assert_awaited_once_with("Price above threshold", vehicle_vin=VIN)
        assert runtime["scheduled_ev_preserve_state"]["active"] is True
    else:
        assert state.stop_pending is False
        assert runtime["scheduled_ev_preserve_state"]["active"] is False


@pytest.mark.parametrize("protected", [None, "manual", "yield", "leave_alone"])
def test_ambiguous_zaptec_vins_can_only_enforce_shared_stop_policy(monkeypatch, protected):
    other = "5YJTEST0000000002"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {"charger_operation_mode": "charging", "total_charge_power_w": 10000}
    now = ev_planner.time.monotonic()
    runtime["zaptec_state_poll"] = {"started_at": now - 1, "completed_at": now}
    runtime["automation_store"]._data["vehicle_charging_configs"] = [
        {"vehicle_id": vin, "charger_type": "zaptec", "external_control_policy":
         "yield" if vin == other and protected == "yield" else "override",
         "external_session_policy": "leave_alone" if vin == other and protected == "leave_alone" else None}
        for vin in (VIN, other)
    ]
    if protected == "manual":
        ownership = importlib.import_module("power_sync.automations.ev_ownership")
        ownership.claim_ev_ownership(hass, entry, other, owner_mode="manual")
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": VIN}, {"vin": other}]))
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision_for_vehicle = AsyncMock(return_value=(False, "Price above threshold", ""))
    executor._start_charging = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    assert stop.await_count == int(protected is None)
    executor._start_charging.assert_not_awaited()


def test_lost_zaptec_vin_retains_failed_cancel_until_post_stop_poll(monkeypatch):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {"charger_operation_mode": "connected_waiting", "total_charge_power_w": 0}
    runtime["zaptec_state_poll"] = {"started_at": 201, "completed_at": 202}
    clock = [203]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    stop = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state(VIN)
    state.start_pending = state.zaptec_owned = True
    state.charging_mode = "price_level_opportunity"
    executor.get_charging_decision = AsyncMock(return_value=(False, "Price above threshold", ""))

    asyncio.run(executor.evaluate_all_vehicles(31.4))
    assert state.start_pending is True
    assert runtime["scheduled_ev_preserve_state"]["active"] is True
    clock[0] = 204
    asyncio.run(executor.evaluate_all_vehicles(31.4))
    assert state.stop_pending is True
    assert runtime["scheduled_ev_preserve_state"]["active"] is True
    clock[0] = 207
    runtime["zaptec_state_poll"] = {"started_at": 205, "completed_at": 206}
    asyncio.run(executor.evaluate_all_vehicles(31.4))
    assert state.stop_pending is False
    assert runtime["scheduled_ev_preserve_state"]["active"] is False
    assert stop.await_count == 2
    assert all(call.kwargs["vehicle_vin"] == VIN for call in stop.await_args_list)


@pytest.mark.parametrize("policy,expected_stop", [("override", True), ("yield", False)])
def test_zaptec_external_alias_lease_follows_current_policy(monkeypatch, policy, expected_stop):
    other = "5YJTEST0000000002"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass()
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {"charger_operation_mode": "charging", "total_charge_power_w": 10000}
    now = ev_planner.time.monotonic()
    runtime["zaptec_state_poll"] = {"started_at": now - 1, "completed_at": now}
    runtime["automation_store"]._data.update({
        "vehicle_charging_configs": [{
            "vehicle_id": other, "charger_type": "zaptec", "external_control_policy": policy,
        }],
    })
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(hass, entry, other, owner="external", owner_mode="external")
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision_for_vehicle = AsyncMock(return_value=(False, "Price above threshold", ""))

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    assert stop.await_count == int(expected_stop)


@pytest.mark.parametrize("poll_started,power,confirmed", [
    (199, 10000, False), (201, 10000, True), (201, 0, False),
    (float("nan"), 10000, False),
])
def test_zaptec_pending_start_requires_post_command_charging_poll(monkeypatch, poll_started, power, confirmed):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {"charger_operation_mode": "charging", "total_charge_power_w": power}
    runtime["zaptec_state_poll"] = {"started_at": poll_started, "completed_at": 202}
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 203)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    state.start_pending = state.zaptec_owned = True
    state.start_requested_at = 200
    executor.get_charging_decision = AsyncMock(return_value=(True, "Cheap price", "price_level_opportunity"))
    executor._start_charging = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(5))

    assert state.is_charging is confirmed
    assert state.start_pending is not confirmed
    assert runtime["scheduled_ev_preserve_state"]["active"] is True
    executor._start_charging.assert_not_awaited()


@pytest.mark.parametrize("mode", ["connected_finished", "connected_waiting", "disconnected"])
def test_zaptec_completed_owned_session_releases_hold_without_restarting(monkeypatch, mode):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {
        "charger_operation_mode": mode, "total_charge_power_w": 0,
    }
    runtime["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    state.is_charging = state.zaptec_owned = True
    state.charging_mode = "price_level_opportunity"
    executor._set_preserve_home_battery_intent("Charging")
    executor.get_charging_decision = AsyncMock(return_value=(True, "Cheap price", "price_level_opportunity"))
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()

    for _ in range(2):
        asyncio.run(executor.evaluate_all_vehicles(5))
        assert runtime["scheduled_ev_preserve_state"]["active"] is False
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()
    assert state.is_charging is True  # Logical control remains armed, as for generic chargers.
    assert executor.get_state()["vehicle_states"]["zaptec_standalone"]["is_charging"] is False


def test_price_level_zaptec_stop_requires_fresh_post_command_poll(monkeypatch):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    clock = [200.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry_data = hass.data["power_sync"]["entry-1"]
    entry_data["zaptec_cached_state"] = {
        "charger_operation_mode": "connected_waiting",
        "total_charge_power_w": 0,
    }
    # This response completed after the stop, but the poll began before it.
    entry_data["zaptec_state_poll"] = {
        "started_at": 199.0,
        "completed_at": 202.0,
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(
        ev_planner,
        "_stop_coordinated_charging",
        AsyncMock(return_value=True),
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    state.start_pending = True
    state.zaptec_owned = True
    state.charging_mode = "price_level_opportunity"
    executor.get_charging_decision = AsyncMock(
        return_value=(False, "Price above threshold", "")
    )

    assert asyncio.run(
        executor._stop_charging(
            "Price above threshold",
            vehicle_vin="zaptec_standalone",
        )
    ) is True
    assert state.stop_pending is True
    assert state.stop_requested_at == 200.0
    assert entry_data["scheduled_ev_preserve_state"]["active"] is True

    asyncio.run(executor.evaluate_all_vehicles(28))

    assert state.stop_pending is True
    assert state.zaptec_owned is True
    assert state.last_decision == "stopping"
    assert entry_data["scheduled_ev_preserve_state"]["active"] is True

    clock[0] = 203.0
    entry_data["zaptec_state_poll"] = {
        "started_at": 203.0,
        "completed_at": 204.0,
    }
    clock[0] = 205.0
    asyncio.run(executor.evaluate_all_vehicles(28))

    assert state.stop_pending is False
    assert state.stop_requested_at == 0.0
    assert state.zaptec_owned is False
    assert entry_data["scheduled_ev_preserve_state"]["active"] is False


def test_price_level_zaptec_stop_failure_keeps_pending_attribution(monkeypatch):
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(),
        ZaptecEntry(),
    )
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    state.start_pending = True
    state.charging_mode = "price_level_opportunity"
    guarded_stop = AsyncMock(return_value=False)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", guarded_stop)

    result = asyncio.run(
        executor._stop_charging(
            "Price above threshold",
            vehicle_vin="zaptec_standalone",
        )
    )

    assert result is False
    assert state.start_pending is True
    assert state.stop_pending is False
    assert guarded_stop.await_args.kwargs["zaptec_pending_start"] is True


def test_auto_schedule_tesla_helpers_use_powersync_proxy_base(monkeypatch):
    const = importlib.import_module("power_sync.const")
    fake_session = _FakeTeslaSession()
    hass = _FakeHass()
    hass.session = fake_session
    current_export_rule = ["pv_only"]
    get = fake_session.get

    def site_info_readback(url, **kwargs):
        response = get(url, **kwargs)
        response._payload["response"]["components"]["customer_preferred_export_rule"] = current_export_rule[0]
        return response

    fake_session.get = site_info_readback

    async def canonical_service(domain, service, data, *, blocking, return_response):
        assert (domain, blocking, return_response) == ("power_sync", True, True)
        assert data["entry_id"] == "entry-1"
        if service == "set_backup_reserve":
            assert data == {"percent": 35, "entry_id": "entry-1", "source": "automation_preserve_charge"}
        else:
            assert service == "set_grid_export"
            assert data == {"rule": "battery_ok", "entry_id": "entry-1", "_ev_curtailment": True}
            current_export_rule[0] = data["rule"]
        return {"success": True, "settings_confirmed": True, "physical_effect_confirmed": False}

    hass.services.async_call.side_effect = canonical_service

    class PowerSyncEntry(_FakeConfigEntry):
        data = {
            const.CONF_TESLA_ENERGY_SITE_ID: "site-1",
            const.CONF_FLEET_API_BASE_URL: "https://fleet.example.test",
        }

    monkeypatch.setattr(
        sys.modules["power_sync"],
        "get_tesla_api_token",
        lambda hass, entry: ("psync_test", const.TESLA_PROVIDER_POWERSYNC),
        raising=False,
    )
    monkeypatch.setattr(
        _ha_aiohttp_client,
        "async_get_clientsession",
        lambda hass: hass.session,
        raising=False,
    )
    monkeypatch.setattr(
        ev_planner.aiohttp,
        "ClientTimeout",
        lambda **kwargs: SimpleNamespace(**kwargs),
        raising=False,
    )

    async def run_helpers():
        executor = ev_planner.AutoScheduleExecutor(
            hass,
            PowerSyncEntry(),
            planner=SimpleNamespace(),
        )
        reserve = await executor._get_tesla_backup_reserve()
        reserve_set = await executor._set_tesla_backup_reserve(35)
        export_rule = await executor._get_current_export_rule()
        export_set = await executor._set_export_rule("battery_ok")
        return reserve, reserve_set, export_rule, export_set

    reserve, reserve_set, export_rule, export_set = asyncio.run(run_helpers())
    assert (reserve, export_rule) == (42, "pv_only")
    assert reserve_set is True and export_set is True
    assert [call.args[1] for call in hass.services.async_call.await_args_list] == [
        "set_backup_reserve", "set_grid_export",
    ]
    # The export helper independently confirms the canonical service response
    # through the same provider proxy used for the original setting reads.
    assert [call[0] for call in fake_session.calls] == ["GET", "GET", "GET"]
    assert all(
        url.startswith(f"{const.POWERSYNC_API_BASE_URL}/api/1/energy_sites/site-1/")
        for _method, url, _kwargs in fake_session.calls
    )
    assert not any("fleet.example.test" in url for _method, url, _kwargs in fake_session.calls)
    assert all(
        kwargs["headers"]["Authorization"] == "Bearer psync_test"
        for _method, _url, kwargs in fake_session.calls
    )


@pytest.mark.parametrize("owner_mode,applies", [
    ("price_level_opportunity", True),
    ("price_level_recovery", True),
    ("solar_surplus", False),
])
def test_price_level_applies_limit_grid_import_to_running_session(
    monkeypatch, fake_actions, owner_mode, applies,
):
    """Ticket 410: turning on Limit grid import mid-session kept importing."""
    params = {"owner_mode": owner_mode, "dynamic_mode": "battery_target"}
    fake_actions._dynamic_ev_state = {
        "entry-1": {VIN: {"active": True, "params": params}},
    }

    async def cheap_decision(self, vehicle_vin, current_price_cents):
        return True, "Opportunity: EV 73%, price 2.6c <= 5c", "price_level_opportunity"

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("a running session must not be restarted")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        cheap_decision,
    )
    hass = _FakeHass(price_settings={
        "preserve_home_battery": False, "no_grid_import": True,
    })
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    executor._start_charging = fail_if_called
    executor._stop_charging = fail_if_called
    executor.apply_preserve_home_battery = AsyncMock()
    executor._get_or_create_vehicle_state(VIN).is_charging = True

    asyncio.run(executor.evaluate_all_vehicles(2.6))
    assert params.get("no_grid_import", False) is applies

    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "price_level_charging"
    ]["no_grid_import"] = False
    params["no_grid_import"] = True
    asyncio.run(executor.evaluate_all_vehicles(2.6))
    assert params.get("no_grid_import", False) is (not applies)


def _price_crossing_executor(monkeypatch, fake_actions, *, spare_kw=3.0, solar_w=8800,
                             battery_soc=100, surplus_enabled=True):
    """A Price-Level Tesla session charging at 16A, with Solar Surplus configured."""
    fake_actions._dynamic_ev_state = {"entry-1": {VIN: {
        "active": True, "current_amps": 16,
        "params": {"owner_mode": "price_level_opportunity", "charger_type": "tesla",
                   "min_charge_amps": 5, "voltage": 240, "phases": 1},
    }}}
    fake_actions._calculate_solar_surplus = lambda *_args, **_kwargs: spare_kw
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    clock = [1000.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    hass = _FakeHass(price_settings={
        "opportunity_price_cents": 5, "recovery_soc": 40, "home_battery_minimum": 0,
    })
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["automation_store"]._data["solar_surplus_config"] = {
        "enabled": surplus_enabled, "home_battery_minimum": 10,
    }
    runtime["ev_ownership"] = {
        VIN: {"owner": "powersync", "owner_mode": "price_level_opportunity"}
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    executor.live_status = {
        "grid_power": 0, "solar_power": solar_w, "battery_power": 0,
        "battery_soc": battery_soc, "ev_power": 3840,
    }
    executor._get_ev_soc = AsyncMock(return_value=81)
    executor.apply_preserve_home_battery = AsyncMock()
    state = executor._get_or_create_vehicle_state(VIN)
    state.is_charging, state.charging_mode = True, "price_level_opportunity"

    async def stop(reason, vehicle_vin=None):
        state.is_charging = False
        fake_actions._dynamic_ev_state.clear()
        runtime["ev_ownership"].clear()
        return True

    async def start(mode, reason, vehicle_vin=None):
        state.is_charging = True
        return True

    executor._stop_charging = AsyncMock(side_effect=stop)
    executor._start_charging = AsyncMock(side_effect=start)
    return executor, runtime, state, clock


def test_price_rise_hands_a_solar_powered_charge_to_solar_surplus(monkeypatch, fake_actions):
    """Ticket 410: 2.7c -> 11.0c -> 2.7c stopped and restarted a car running on solar."""
    executor, runtime, state, _clock = _price_crossing_executor(monkeypatch, fake_actions)

    asyncio.run(executor.evaluate_all_vehicles(11.0))
    assert runtime.pop("price_level_solar_handover") == {VIN}
    executor._stop_charging.assert_not_awaited()

    # Solar Surplus took the session over; the price then falls again.
    runtime["ev_ownership"][VIN] = {"owner": "powersync", "owner_mode": "solar_surplus"}
    asyncio.run(executor.evaluate_all_vehicles(11.0))
    executor._stop_charging.assert_not_awaited()
    assert state.is_charging is False

    asyncio.run(executor.evaluate_all_vehicles(2.7))
    executor._start_charging.assert_awaited_once()


@pytest.mark.parametrize("owner", [None, "boost", "smart_schedule"])
def test_price_level_releases_a_handed_over_charge_that_moved_on(monkeypatch, fake_actions, owner):
    executor, runtime, _state, _clock = _price_crossing_executor(monkeypatch, fake_actions)
    asyncio.run(executor.evaluate_all_vehicles(11.0))
    fake_actions._dynamic_ev_state.clear()
    runtime["ev_ownership"].clear()
    if owner:
        runtime["ev_ownership"][VIN] = {"owner": "powersync", "owner_mode": owner}
    asyncio.run(executor.evaluate_all_vehicles(2.7))
    executor._stop_charging.assert_not_awaited()
    executor._start_charging.assert_awaited_once()


def test_failed_handover_check_still_stops(monkeypatch, fake_actions):
    executor, _runtime, _state, _clock = _price_crossing_executor(monkeypatch, fake_actions)

    def bad_reading(*_args, **_kwargs):
        raise ValueError("bad reading")

    fake_actions._calculate_solar_surplus = bad_reading
    asyncio.run(executor.evaluate_all_vehicles(11.0))
    executor._stop_charging.assert_awaited_once()


def test_price_level_stops_when_solar_surplus_does_not_take_the_charge(monkeypatch, fake_actions):
    executor, runtime, _state, _clock = _price_crossing_executor(monkeypatch, fake_actions)

    asyncio.run(executor.evaluate_all_vehicles(11.0))
    executor._stop_charging.assert_not_awaited()
    runtime.pop("price_level_solar_handover")
    asyncio.run(executor.evaluate_all_vehicles(11.0))
    executor._stop_charging.assert_awaited_once()
    assert "price_level_solar_handover" not in runtime


@pytest.mark.parametrize("site", [
    {"spare_kw": 0.5}, {"solar_w": 0}, {"battery_soc": 5}, {"battery_soc": None},
    {"surplus_enabled": False},
])
def test_price_level_stops_at_once_without_spare_solar(monkeypatch, fake_actions, site):
    executor, runtime, _state, _clock = _price_crossing_executor(
        monkeypatch, fake_actions, **site)

    asyncio.run(executor.evaluate_all_vehicles(11.0))

    executor._stop_charging.assert_awaited_once()
    assert "price_level_solar_handover" not in runtime


def test_non_price_stop_is_not_offered_to_solar_surplus(monkeypatch, fake_actions):
    executor, runtime, _state, _clock = _price_crossing_executor(monkeypatch, fake_actions)
    executor._is_grid_charging_blocked_now = lambda: True

    asyncio.run(executor.evaluate_all_vehicles(11.0))

    executor._stop_charging.assert_awaited_once()
    assert "price_level_solar_handover" not in runtime


def test_bouncing_price_does_not_keep_restarting_the_car(monkeypatch, fake_actions):
    """Ticket 410: at night every crossing of the limit stopped and started the car."""
    executor, _runtime, state, clock = _price_crossing_executor(
        monkeypatch, fake_actions, solar_w=0)

    def check(price, seconds=300):
        clock[0] += seconds
        asyncio.run(executor.evaluate_all_vehicles(price))
        return executor._start_charging.await_count

    assert check(11.0) == 0
    assert check(2.7) == 0
    assert "for the price to settle" in state.last_decision_reason
    assert check(11.0) == 0
    assert check(2.7) == 0
    assert check(2.7) == 1  # ten minutes at or below the limit
    assert executor._stop_charging.await_count == 1


@pytest.mark.parametrize("high_seconds,price", [(3600, 2.7), (300, 0)])
def test_settled_or_free_price_restarts_without_waiting(
    monkeypatch, fake_actions, high_seconds, price,
):
    executor, _runtime, _state, clock = _price_crossing_executor(
        monkeypatch, fake_actions, solar_w=0)
    asyncio.run(executor.evaluate_all_vehicles(11.0))
    clock[0] += high_seconds
    asyncio.run(executor.evaluate_all_vehicles(11.0))
    clock[0] += 30
    asyncio.run(executor.evaluate_all_vehicles(price))
    executor._start_charging.assert_awaited_once()


def test_price_level_leaves_solar_surplus_owned_session_alone(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "params": {"dynamic_mode": "solar_surplus"},
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not probe or stop another owned session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert "solar_surplus mode owns" in state.last_decision_reason


def _suspended_solar_surplus_hass(state: dict) -> "_FakeHass":
    """Return a hass whose lease and dynamic state match a live surplus session."""
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {"owner": "powersync", "owner_mode": "solar_surplus"}
    }
    return hass


def test_price_level_stops_charge_a_suspended_surplus_owner_no_longer_controls(
    monkeypatch, fake_actions
):
    """Ticket #350: an adopted external start must not mask price-level policy.

    Solar Surplus opens a session that commands nothing, then sets
    external_manual_override for the car's own plug-in auto-start. It governs
    nothing from that point, so price level must still enforce the user's
    high-price policy.
    """
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 0,
                "charging_started": False,
                "external_manual_override": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "EV 94% >= 40%, price 33.3c > 5c", ""

    async def actively_charging(*args, **kwargs):
        return True

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", actively_charging)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
    )
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(33.3))

    executor._stop_charging.assert_awaited_once()


def test_price_level_still_defers_to_a_surplus_session_awaiting_sustained_surplus(
    monkeypatch, fake_actions
):
    """A surplus session that has not yet allocated amps still owns the loadpoint."""
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 0,
                "charging_started": False,
                "external_manual_override": False,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "EV 94% >= 40%, price 33.3c > 5c", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not probe or stop another owned session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
    )
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(33.3))

    executor._stop_charging.assert_not_awaited()
    state = executor._get_or_create_vehicle_state(VIN)
    assert "solar_surplus mode owns" in state.last_decision_reason


def test_stop_gate_allows_the_stop_when_the_surplus_owner_suspended_control(fake_actions):
    """The lease-backed ownership read must not swallow the resulting stop."""
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 0,
                "charging_started": False,
                "external_manual_override": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    allowed = ev_planner._can_stop_loadpoint_for_mode(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
        VIN,
        expected_owner_mode="price_level",
        command="stop",
        allow_unowned=True,
    )

    assert allowed is True


def test_stop_gate_still_blocks_a_rate_controlling_surplus_owner(fake_actions):
    """A surplus session that is actually rate-controlling keeps the loadpoint."""
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 10,
                "charging_started": True,
                "external_manual_override": False,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    allowed = ev_planner._can_stop_loadpoint_for_mode(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
        VIN,
        expected_owner_mode="price_level",
        command="stop",
        allow_unowned=True,
    )

    assert allowed is False


def test_price_level_leaves_manual_session_alone(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "params": {"dynamic_mode": "manual"},
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not stop a manual session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert "manual mode owns" in state.last_decision_reason


def test_stop_guard_blocks_other_owner_family():
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="manual")

    allowed = ev_planner._can_stop_owned_loadpoint(
        hass,
        entry,
        VIN,
        expected_owner_mode="price_level_recovery",
    )

    assert allowed is False
    last_command = ev_ownership.get_ev_last_commands(hass, entry)[VIN]
    assert last_command["command"] == "stop"
    assert last_command["success"] is False
    assert "manual" in last_command["reason"]


def test_stop_blocked_by_smart_schedule_owner_does_not_raise_stop_alert():
    """Ticket #477: a stop that was deliberately not sent is not a failed stop.

    Smart Schedule owned the generic charger, so another mode's stop was
    correctly refused. That refusal must stay in diagnostics without raising
    the "EV stop needs attention" warning or the stop-failed event.
    """
    from unittest.mock import Mock

    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    hass.bus = types.SimpleNamespace(async_fire=Mock())
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="smart_schedule")

    allowed = ev_planner._can_stop_loadpoint_for_mode(
        hass,
        entry,
        VIN,
        expected_owner_mode="scheduled",
        command="stop",
    )

    assert allowed is False
    last_command = ev_ownership.get_ev_last_commands(hass, entry)[VIN]
    assert last_command["success"] is False
    assert last_command["reason"] == "smart_schedule owns this loadpoint"
    assert hass.data["power_sync"]["entry-1"].get("ev_stop_alerts", {}) == {}
    events = [c.args for c in hass.bus.async_fire.call_args_list]
    assert not [e for e in events if e[0] == "power_sync_ev_stop_failed"]
    published = [e[1] for e in events if e[0] == "power_sync_ev_command"]
    assert published and published[-1]["record_type"] == "refusal"


def test_stop_guard_allows_same_owner_family():
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="price_level_recovery")

    allowed = ev_planner._can_stop_owned_loadpoint(
        hass,
        entry,
        VIN,
        expected_owner_mode="price_level_opportunity",
    )

    assert allowed is True


def test_price_level_stop_allows_unowned_high_price_stop(fake_actions):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    result = asyncio.run(executor._stop_charging("Price above threshold", vehicle_vin=VIN))

    assert result is True
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == VIN
    assert params["vehicle_vin"] == VIN
    assert params["stop_untracked"] is True
    assert params["stop_reason"] == "Price above threshold"


def test_price_level_start_uses_vehicle_charger_config(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "generic_ev",
        "charger_type": "generic",
        "charger_switch_entity": "switch.garage_ev",
        "charger_amps_entity": "number.garage_ev_current",
        "charger_status_entity": "sensor.garage_ev_status",
        "min_amps": 6,
        "max_amps": 24,
        "voltage": 240,
        "phases": 3,
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(
        executor._start_charging(
            "price_level_recovery",
            "Cheap price",
            vehicle_vin="generic_ev",
        )
    )

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["charger_amps_entity"] == "number.garage_ev_current"
    assert params["charger_status_entity"] == "sensor.garage_ev_status"
    assert params["max_charge_amps"] == 24
    assert params["phases"] == 3
    assert params["allow_ownership_takeover"] is True


def test_price_level_transport_recovery_is_pending_in_api_without_restarting(
    monkeypatch, fake_actions, caplog,
):
    """An armed Tesla recovery controller is not a confirmed physical start."""
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    pending = {
        "active": True,
        "charging_started": False,
        "transport_recovery_pending": True,
        "params": {"owner_mode": "price_level_recovery"},
    }
    hass.data["power_sync"][entry.entry_id]["dynamic_ev_state"] = {VIN: pending}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    caplog.set_level("INFO")

    assert asyncio.run(executor._start_charging(
        "price_level_recovery", "Cheap price", vehicle_vin=VIN,
    )) is True

    view = executor.get_state()["vehicle_states"][VIN]
    assert view["is_charging"] is False
    assert view["start_pending"] is True
    assert view["last_decision"] == "starting"
    assert "transport recovery" in view["last_decision_reason"]
    assert not any("Price-level charging: Started" in r.message for r in caplog.records)

    # The controller remains managed, so the next eligible evaluation must
    # neither replace its recovery session nor send another start/stop.
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(
        return_value=[{"vin": VIN, "name": "Test car"}],
    ))
    monkeypatch.setattr(executor, "get_charging_decision_for_vehicle", AsyncMock(
        return_value=(True, "Cheap price", "price_level_recovery"),
    ))
    asyncio.run(executor.evaluate_all_vehicles(10))
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()

    executor._stop_charging = AsyncMock(return_value=True)
    executor.get_charging_decision_for_vehicle.return_value = (False, "Price too high", "")
    asyncio.run(executor.evaluate_all_vehicles(40))
    executor._stop_charging.assert_awaited_once_with("Price too high", vehicle_vin=VIN)

    pending["transport_recovery_pending"] = False
    pending["charging_started"] = True
    view = executor.get_state()["vehicle_states"][VIN]
    assert view["is_charging"] is True
    assert view["start_pending"] is False


@pytest.mark.parametrize("case", ["other_vehicle", "other_mode", "inactive"])
def test_price_level_recovery_status_does_not_borrow_another_session(fake_actions, case):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state(VIN)
    state.is_charging = True
    state.charging_mode = "price_level_recovery"
    state.last_decision = "started"
    pending = {
        "active": case != "inactive",
        "transport_recovery_pending": True,
        "params": {"owner_mode": "solar_surplus" if case == "other_mode" else state.charging_mode},
    }
    vehicle = "5YJOTHER0000000A1" if case == "other_vehicle" else VIN
    hass.data["power_sync"][entry.entry_id]["dynamic_ev_state"] = {vehicle: pending}
    view = executor.get_state()["vehicle_states"][VIN]
    assert view["is_charging"] is True
    assert view["start_pending"] is False
    assert view["last_decision"] == "started"


def test_price_level_does_not_start_a_fleet_vehicle_reporting_complete(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._is_vehicle_charge_complete = AsyncMock(return_value=True)
    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())

    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price is eligible",
            vehicle_vin=VIN,
        )
    ) is False
    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert state.last_decision_reason == "vehicle reports charge complete"
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


def test_price_level_unconfirmed_tesla_start_stays_idle_and_uses_backoff(
    monkeypatch,
    fake_actions,
    caplog,
):
    """A Tesla command acknowledgement is not a physical Price Level start."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    clock = [1_000.0]
    monkeypatch.setattr(ev_planner.time, "time", lambda: clock[0])

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())

    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price 4.1c/kWh is at or below 5.0c/kWh threshold",
            vehicle_vin=VIN,
        )
    ) is False

    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    state = executor._get_or_create_vehicle_state(VIN)
    assert params["require_physical_start_confirmation"] is True
    assert state.is_charging is False
    assert state.charging_mode == ""
    assert state.consecutive_start_failures == 1
    assert state.start_cooldown_until == clock[0] + 30
    assert "charging control was not established" in state.last_decision_reason.lower()

    caplog.clear()
    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price remains eligible",
            vehicle_vin=VIN,
        )
    ) is False
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    assert "retrying in 30s" in state.last_decision_reason
    assert not any("Failed to start" in record.message for record in caplog.records)

    clock[0] += 31
    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price remains eligible after cooldown",
            vehicle_vin=VIN,
        )
    ) is False
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 2
    assert state.consecutive_start_failures == 2
    assert state.start_cooldown_until == clock[0] + 60


def test_price_level_zaptec_cooldown_is_not_labeled_as_tesla_confirmation(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(
        side_effect=RuntimeError("Zaptec API unavailable")
    )
    clock = [1_000.0]
    monkeypatch.setattr(ev_planner.time, "time", lambda: clock[0])

    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), ZaptecEntry())
    for _ in range(3):
        assert asyncio.run(
            executor._start_charging(
                "price_level_opportunity",
                "Cheap price",
                vehicle_vin="zaptec_standalone",
            )
        ) is False

    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    assert state.start_cooldown_until == clock[0] + 300
    assert "charger start cooling down" in state.last_decision_reason
    assert "Tesla" not in state.last_decision_reason


def test_vehicle_charger_params_accept_app_charge_amp_aliases(fake_actions):
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "tesla",
        "min_charge_amps": 6,
        "max_charge_amps": 15,
        "voltage": 240,
        "phases": 1,
    }]

    params = ev_planner._get_vehicle_charger_params(
        hass,
        "power_sync",
        _FakeConfigEntry(),
        VIN,
    )

    assert params["min_charge_amps"] == 6
    assert params["max_charge_amps"] == 15
    assert params["voltage"] == 240
    assert params["phases"] == 1


def test_ble_only_multi_bridge_charger_lookup_ignores_stale_vin_fallback(
    fake_actions,
):
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "ocpp",
        "max_charge_amps": 16,
    }]

    params = ev_planner._get_vehicle_charger_params(
        hass,
        "power_sync",
        BleOnlyEntry(),
        "ble_tesla_yf88",
    )

    assert params == {
        "min_charge_amps": 5,
        "max_charge_amps": 32,
        "voltage": 230,
        "phases": 1,
    }


def test_price_level_sigenergy_start_uses_zero_battery_target(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=10500, max_discharge_w=9900)
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, SigenergyEntry())
    result = asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Cheap price",
            vehicle_vin="sigenergy_charger",
        )
    )

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.10"
    assert params["target_battery_charge_kw"] == 0
    assert params["max_inverter_kw"] == 9.9
    assert params["max_battery_charge_rate_kw"] == 10.5


def test_generic_price_level_start_uses_generic_loadpoint_id(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class GenericEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.garage_ev",
            "generic_charger_amps_entity": "number.garage_ev_current",
        }

    async def wants_charge(self, current_price_cents, **_kwargs):
        return True, "Cheap price", "price_level_opportunity"

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision",
        wants_charge,
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "tesla",
        "min_amps": 5,
        "max_amps": 32,
        "voltage": 230,
        "phases": 1,
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, GenericEntry())
    results = asyncio.run(executor.evaluate_all_vehicles(5))

    assert results["generic_ev"] == (True, "Cheap price", "price_level_opportunity")
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["allow_ownership_takeover"] is True


def test_price_level_generic_stop_ignores_stale_tesla_vehicle_config(fake_actions):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    class GenericEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.garage_ev",
            "generic_charger_amps_entity": "number.garage_ev_current",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "tesla",
        "min_amps": 5,
        "max_amps": 32,
        "voltage": 230,
        "phases": 1,
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, GenericEntry())
    result = asyncio.run(executor._stop_charging("Price above threshold", "generic_ev"))

    assert result is True
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"


def test_scheduled_generic_start_uses_generic_loadpoint_id(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class GenericEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.garage_ev",
            "generic_charger_amps_entity": "number.garage_ev_current",
        }

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), GenericEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["allow_ownership_takeover"] is True


def test_scheduled_ocpp_start_uses_ocpp_loadpoint_id(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class OcppEntry(_FakeConfigEntry):
        options = {
            "ocpp_enabled": True,
            "ocpp_charger_id": "evse_1",
        }

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), OcppEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "ocpp_evse_1"
    assert params["vehicle_vin"] == "ocpp_evse_1"
    assert params["charger_type"] == "ocpp"
    assert params["ocpp_charger_id"] == "evse_1"
    assert params["allow_ownership_takeover"] is True


def test_scheduled_sigenergy_start_uses_sigenergy_charger_loadpoint(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "5YJTEST0000000001",
        "charger_type": "tesla",
        "min_amps": 5,
        "max_amps": 32,
        "voltage": 230,
        "phases": 1,
    }]

    executor = ev_planner.ScheduledChargingExecutor(hass, SigenergyEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.10"
    assert params["sigenergy_charger_slave_id"] == 1
    assert params["allow_ownership_takeover"] is True


def test_solar_surplus_config_falls_back_to_sigenergy_entry_charger():
    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        SigenergyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert len(configs) == 1
    config = configs[0]
    assert config["vehicle_id"] == "sigenergy_charger"
    assert config["display_name"] == "Sigenergy charger"
    assert config["charger_type"] == "sigenergy"
    assert config["sigenergy_charger_host"] == "192.0.2.10"
    assert config["sigenergy_charger_port"] == 502
    assert config["sigenergy_charger_slave_id"] == 1
    assert config["sigenergy_charger_type"] == "evac"
    assert config["supports_rate_control"] is True
    assert config["control_strategy"] == "dynamic_rate"


def test_provider_capacity_profile_keeps_entry_charger_fallback():
    """A saved BYD/Geely capacity profile is metadata, not a loadpoint."""
    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        SigenergyEntry(),
        {
            "solar_surplus_config": {"enabled": True},
            "vehicle_charging_configs": [{
                "vehicle_id": "geely_dev-1",
                "charger_type": "geely",
                "provider_only": True,
                "battery_capacity_kwh": 60.2,
                "solar_charging_enabled": False,
            }],
        },
    )

    assert [config["vehicle_id"] for config in configs] == ["sigenergy_charger"]


def test_solar_surplus_config_marks_sigenergy_evdc_native_handoff():
    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.11",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        SigenergyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert len(configs) == 1
    config = configs[0]
    assert config["sigenergy_charger_type"] == "evdc"
    assert config["supports_rate_control"] is False
    assert config["supports_restart_while_plugged"] is False
    assert config["control_strategy"] == "one_shot"
    assert config["solar_control_strategy"] == "native_handoff"


def test_scheduled_preserve_home_battery_sets_optimizer_intent(fake_actions, monkeypatch):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {"preserve_home_battery": True}

    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["mode"] == "no_discharge_charge_allowed"

    result = asyncio.run(executor._stop_charging("Outside schedule"))

    assert result is True
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False


def test_scheduled_charge_complete_car_does_not_pulse_preserve(fake_actions, monkeypatch):
    """Ticket 206: a Complete car made every cycle request then clear preserve."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._scheduled_tesla_charge_complete = AsyncMock(return_value=True)

    hass = _FakeHass()
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["automation_store"]._data["scheduled_charging"] = {"preserve_home_battery": True}
    published = []
    state = runtime.setdefault("scheduled_ev_preserve_state", {})
    runtime["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: published.append(bool(state.get("active"))),
    )
    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    for _ in range(3):
        assert asyncio.run(executor._start_charging("Scheduled window")) is False

    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert published == []
    assert state.get("active") is False


def test_scheduled_complete_reading_expiring_between_starts_does_not_pulse_preserve(
    fake_actions, monkeypatch,
):
    """Ticket 480: the failed Start refreshed Complete, which forgot the failure."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    # Complete is stale, the Start refreshes it, then it goes stale again.
    fake_actions._scheduled_tesla_charge_complete = AsyncMock(side_effect=[False, True, True] * 3)

    hass = _FakeHass()
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["automation_store"]._data["scheduled_charging"] = {"preserve_home_battery": True}
    published = []
    state = runtime.setdefault("scheduled_ev_preserve_state", {})
    runtime["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: published.append(bool(state.get("active"))),
    )
    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    for _ in range(9):
        assert asyncio.run(executor._start_charging("Scheduled window")) is False

    assert fake_actions._action_start_ev_charging_dynamic.await_count == 3
    assert published == [True, False]


@pytest.mark.parametrize("drawing", [False, True])
def test_scheduled_failed_start_does_not_pulse_preserve(fake_actions, monkeypatch, drawing):
    """Ticket 480: each failed Start retry requested then cleared preserve."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    fake_actions._scheduled_tesla_charge_complete = AsyncMock(return_value=False)

    hass = _FakeHass()
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["automation_store"]._data["scheduled_charging"] = {"preserve_home_battery": True}
    published = []
    state = runtime.setdefault("scheduled_ev_preserve_state", {})
    runtime["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: published.append(bool(state.get("active"))),
    )
    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    charging = AsyncMock(return_value=drawing)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", charging)

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    for _ in range(4):
        assert asyncio.run(executor._start_charging("Scheduled window")) is False

    assert fake_actions._action_start_ev_charging_dynamic.await_count == 4
    # A car drawing power in its window keeps the hold; an idle one releases it once.
    assert published == ([True] if drawing else [True, False])

    # Once the car stops drawing, the hold is released and stays released.
    charging.return_value = False
    for _ in range(2):
        assert asyncio.run(executor._start_charging("Scheduled window")) is False
    assert published == [True, False]

    # An accepted Start still holds the battery.
    fake_actions._action_start_ev_charging_dynamic.return_value = True
    assert asyncio.run(executor._start_charging("Scheduled window")) is True
    assert published == [True, False, True]


def test_scheduled_failed_start_leaves_hold_to_the_mode_that_owns_the_car(scheduled_reconciliation):
    """Ticket 480: a drawing car under another mode does not keep Scheduled's hold."""
    f = scheduled_reconciliation
    f.failed.update(f.vins)
    published = []
    runtime = f.hass.data["power_sync"]["entry-1"]
    state = runtime.setdefault("scheduled_ev_preserve_state", {})
    runtime["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: published.append(bool(state.get("active"))),
    )
    for _ in range(3):
        asyncio.run(f.coordinator.evaluate({}, 0))
    assert published == [True, False]


def test_scheduled_no_grid_import_passes_dynamic_start_param(fake_actions, monkeypatch):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {"no_grid_import": True}

    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["no_grid_import"] is True


def test_scheduled_tesla_start_targets_single_plugged_home_vehicle(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (first_vin, second_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (first_vin, second_vin)
        return vehicle_vin == second_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == second_vin
    assert params["vehicle_vin"] == second_vin


def test_scheduled_tesla_start_targets_all_plugged_home_vehicles(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 2
    started_vins = {
        call.args[2]["vehicle_vin"]
        for call in fake_actions._action_start_ev_charging_dynamic.await_args_list
    }
    assert started_vins == {first_vin, second_vin}


def test_scheduled_coordinator_starts_second_tesla_when_first_already_charging(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 50,
    }

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def active_state(_hass, _entry, vehicle_vin=None):
        return vehicle_vin == first_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", active_state)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 11, 30, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())
    from power_sync.automations.ev_ownership import claim_ev_ownership
    claim_ev_ownership(hass, _FakeConfigEntry(), first_vin, owner_mode="scheduled")
    coordinator._is_charging = True

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 0))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == second_vin
    assert params["vehicle_vin"] == second_vin


def test_coordinator_does_not_report_price_level_after_smart_schedule_rejects_start(
    monkeypatch,
    fake_actions,
):
    """A rejected Price-Level intent must not become coordinator ownership."""
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass(price_settings={"opportunity_price_cents": 10})
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="smart_schedule")

    async def price_level_decision(self, vehicle_vin, current_price_cents):
        if current_price_cents <= 10:
            return True, "Cheap price", "price_level_opportunity"
        return False, "Price above threshold", ""

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        price_level_decision,
    )

    price_level = ev_planner.PriceLevelChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    stop_spy = AsyncMock(return_value=False)
    monkeypatch.setattr(coordinator, "_stop_charging", stop_spy)

    previous_price_executor = ev_planner.get_price_level_executor()
    previous_scheduled_executor = ev_planner.get_scheduled_charging_executor()
    try:
        ev_planner.set_price_level_executor(price_level)
        ev_planner.set_scheduled_charging_executor(None)

        asyncio.run(coordinator.evaluate({}, 5))
        cheap_state = coordinator.get_state()

        asyncio.run(coordinator.evaluate({}, 50))
        high_state = coordinator.get_state()
    finally:
        ev_planner.set_price_level_executor(previous_price_executor)
        ev_planner.set_scheduled_charging_executor(previous_scheduled_executor)

    assert fake_actions._action_start_ev_charging_dynamic.await_count == 0
    assert cheap_state["is_charging"] is False
    assert cheap_state["active_modes"] == []
    assert high_state["is_charging"] is False
    assert high_state["active_modes"] == []
    stop_spy.assert_not_awaited()
    assert ev_ownership.get_active_ev_owner_mode(hass, entry, VIN) == "smart_schedule"


def test_coordinator_does_not_stop_price_level_session_twice_after_release(
    monkeypatch,
    fake_actions,
):
    """Price-Level owns its per-VIN stop; the coordinator must not stop again."""
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    hass = _FakeHass(price_settings={"opportunity_price_cents": 10})
    entry = _FakeConfigEntry()

    async def price_level_decision(self, vehicle_vin, current_price_cents):
        if current_price_cents <= 10:
            return True, "Cheap price", "price_level_opportunity"
        return False, "Price above threshold", ""

    async def stop_and_release(*args, **kwargs):
        ev_ownership.release_ev_ownership(
            hass,
            entry,
            VIN,
            reason=kwargs.get("stop_reason"),
            command="stop",
        )
        return True

    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(
        side_effect=stop_and_release
    )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        price_level_decision,
    )

    price_level = ev_planner.PriceLevelChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    coordinator_stop = AsyncMock(return_value=True)
    monkeypatch.setattr(coordinator, "_stop_charging", coordinator_stop)

    previous_price_executor = ev_planner.get_price_level_executor()
    previous_scheduled_executor = ev_planner.get_scheduled_charging_executor()
    try:
        ev_planner.set_price_level_executor(price_level)
        ev_planner.set_scheduled_charging_executor(None)

        asyncio.run(coordinator.evaluate({}, 5))
        cheap_state = coordinator.get_state()
        assert cheap_state["is_charging"] is True
        assert cheap_state["active_modes"] == ["Price-Level"]

        asyncio.run(coordinator.evaluate({}, 50))
        high_state = coordinator.get_state()
    finally:
        ev_planner.set_price_level_executor(previous_price_executor)
        ev_planner.set_scheduled_charging_executor(previous_scheduled_executor)

    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == 1
    coordinator_stop.assert_not_awaited()
    assert ev_ownership.get_active_ev_owner_mode(hass, entry, VIN) is None
    assert high_state["is_charging"] is False
    assert high_state["active_modes"] == []


def test_price_level_preserve_home_battery_sets_optimizer_intent(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass(price_settings={"preserve_home_battery": True})

    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Cheap price",
            vehicle_vin="generic_ev",
        )
    )

    assert result is True
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"
    assert preserve_state["mode"] == "no_discharge_charge_allowed"

    result = asyncio.run(executor._stop_charging("Price above threshold", "generic_ev"))

    assert result is True
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "price_level_charging"


@pytest.mark.parametrize("mode", ["price_level", "scheduled", "smart_schedule"])
def test_preserve_transitions_wake_optimizer_once_per_effective_change(mode):
    """Each EV mode wakes execution; repeated evaluations do not issue more work."""
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    calls = []
    data = hass.data["power_sync"]["entry-1"]
    data["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: calls.append(
            data["scheduled_ev_preserve_state"]["active"]
        )
    )
    if mode == "smart_schedule":
        executor = ev_planner.AutoScheduleExecutor(hass, entry, None)
        start = lambda: executor._set_active_charging_preserve_intent(VIN, "charging")
        stop = lambda: executor._clear_active_charging_preserve_intent(VIN, "stopped")
    else:
        cls = (ev_planner.PriceLevelChargingExecutor if mode == "price_level"
               else ev_planner.ScheduledChargingExecutor)
        executor = cls(hass, entry)
        start = lambda: executor._set_preserve_home_battery_intent("charging")
        stop = lambda: executor._clear_preserve_home_battery_intent("stopped")
    start()
    start()
    stop()
    stop()
    start()
    assert calls == [True, False, True]


def test_preserve_mode_handoff_does_not_release_battery():
    """Ending Price-Level must retain a simultaneous Scheduled preserve request."""
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    calls = []
    data = hass.data["power_sync"]["entry-1"]
    data["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: calls.append(
            data["scheduled_ev_preserve_state"]["active"]
        )
    )
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    previous_price = ev_planner.get_price_level_executor()
    previous_scheduled = ev_planner.get_scheduled_charging_executor()
    ev_planner.set_price_level_executor(price)
    ev_planner.set_scheduled_charging_executor(scheduled)
    try:
        scheduled._set_preserve_home_battery_intent("scheduled")
        price._set_preserve_home_battery_intent("price accepted")
        price._clear_preserve_home_battery_intent("price rejected")
        assert calls == [True]
        assert data["scheduled_ev_preserve_state"]["source"] == "scheduled_charging"
        scheduled._clear_preserve_home_battery_intent("window ended")
        assert calls == [True, False]
    finally:
        ev_planner.set_price_level_executor(previous_price)
        ev_planner.set_scheduled_charging_executor(previous_scheduled)


@pytest.mark.parametrize("other_mode", ["scheduled_charging", "price_level_charging"])
@pytest.mark.parametrize("smart_first", [False, True])
def test_smart_schedule_preserve_survives_other_mode_ending(monkeypatch, other_mode, smart_first):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    data = hass.data["power_sync"]["entry-1"]
    calls = []
    data["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: calls.append(
            data["scheduled_ev_preserve_state"]["active"]
        )
    )
    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
    data["auto_schedule_executor"] = smart
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: price)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: scheduled)
    other = scheduled if other_mode == "scheduled_charging" else price

    if smart_first:
        smart._set_active_charging_preserve_intent(VIN, "Car A is charging")
    other._set_preserve_home_battery_intent("Car B is charging")
    if not smart_first:
        smart._set_active_charging_preserve_intent(VIN, "Car A is charging")

    other._clear_preserve_home_battery_intent("Car B stopped")
    assert data["scheduled_ev_preserve_state"]["active"] is True
    assert data["scheduled_ev_preserve_state"]["source"] == "smart_schedule"
    assert data["scheduled_ev_preserve_state"]["reason"] == "Car A is charging"
    smart._clear_active_charging_preserve_intent(VIN, "Car A stopped")
    assert calls == [True, False]


def test_scheduled_does_not_yield_an_ambiguous_default_loadpoint(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def actively_charging(*args, **kwargs):
        return True

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", actively_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        ev_ownership.DEFAULT_VEHICLE_ID,
    )[1]
    assert lease is None


def test_scheduled_yields_to_active_second_tesla_outside_window(monkeypatch, fake_actions):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    _set_external_policy(hass, first_vin, second_vin)
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (None, first_vin, second_vin)
        return "home"

    async def actively_charging(_hass, _entry, vehicle_vin=None):
        return vehicle_vin == second_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", actively_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    assert ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        first_vin,
    ) == (None, None)
    lease = ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        second_vin,
    )[1]
    assert lease["owner"] == "external"


def test_unspecified_ev_location_prefers_home_vehicle(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _FakeHass(
        states={
            "device_tracker.tesla_flinn_location": "not_home",
            "binary_sensor.tesla_yf88_located_at_home": "on",
        }
    )
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", first_vin)},
            ),
            "device-2": SimpleNamespace(
                id="device-2",
                identifiers={("tesla_fleet", second_vin)},
            ),
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            "device_tracker.tesla_flinn_location": SimpleNamespace(
                entity_id="device_tracker.tesla_flinn_location",
                device_id="device-1",
            ),
            "binary_sensor.tesla_yf88_located_at_home": SimpleNamespace(
                entity_id="binary_sensor.tesla_yf88_located_at_home",
                device_id="device-2",
            ),
        }
    )
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert asyncio.run(ev_planner.get_ev_location(hass, _FakeConfigEntry())) == "home"
    assert (
        asyncio.run(
            ev_planner.get_ev_location(hass, _FakeConfigEntry(), vehicle_vin=first_vin)
        )
        == "not_home"
    )


@pytest.mark.parametrize(
    ("tracker_id", "unique_id"),
    [
        ("device_tracker.location", None),
        ("device_tracker.location_2", None),
        ("device_tracker.betty", "5YJTEST0000000301-location"),
    ],
)
@pytest.mark.parametrize(
    ("reported", "expected"),
    [("not_home", "not_home"), ("home", "home"), ("unknown", "unavailable")],
)
def test_location_tracker_without_car_name_prefix_is_read(
    monkeypatch, tracker_id, unique_id, reported, expected
):
    """Ticket 231: an away car with ``device_tracker.location`` was stopped."""
    vin = "5YJTEST0000000301"
    # A route tracker is the destination, never where the car is.
    hass = _FakeHass(states={tracker_id: reported, "device_tracker.route": "home"})
    hass.device_registry = SimpleNamespace(devices={
        "device-1": SimpleNamespace(id="device-1", identifiers={("tesla_fleet", vin)}),
    })
    hass.entity_registry = SimpleNamespace(entities={
        "device_tracker.route": SimpleNamespace(
            entity_id="device_tracker.route", device_id="device-1",
            unique_id=f"{vin}-route"),
        tracker_id: SimpleNamespace(
            entity_id=tracker_id, device_id="device-1", unique_id=unique_id),
    })
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert asyncio.run(
        ev_planner.get_ev_location(hass, _FakeConfigEntry(), vehicle_vin=vin)
    ) == expected


def test_specific_tesla_unavailable_location_is_not_permissive_unknown(monkeypatch):
    """A known tracker outage after reload must not authorize Tesla commands."""
    vehicle_vin = "LRWYTEST000000001"
    hass = _FakeHass(
        states={"device_tracker.w3rt1e_location": "unavailable"}
    )
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", vehicle_vin)},
            )
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            "device_tracker.w3rt1e_location": SimpleNamespace(
                entity_id="device_tracker.w3rt1e_location",
                device_id="device-1",
            )
        }
    )
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(
            ev_planner.get_ev_location(
                hass,
                _FakeConfigEntry(),
                vehicle_vin=vehicle_vin,
            )
        )
        == "unavailable"
    )


@pytest.mark.parametrize(
    ("fleet_location", "secondary_location", "secondary_age", "expected"),
    [
        ("not_home", "home", timedelta(minutes=2), "home"),
        ("home", "not_home", timedelta(minutes=2), "not_home"),
        ("home", "work", timedelta(minutes=8), "work"),
        ("not_home", "home", timedelta(minutes=8), "not_home"),
        ("not_home", "home", None, "not_home"),
        ("home", "not_home", None, "not_home"),
        ("not_home", "home", timedelta(minutes=-2), "not_home"),
        ("unavailable", "unavailable", None, "home"),
    ],
)
def test_exact_vin_location_prefers_newer_report_and_keeps_away_on_conflict(
    monkeypatch, fleet_location, secondary_location, secondary_age, expected,
):
    vin = "LRWYTEST000000001"
    other_vin = "LRWYTEST000000002"
    fleet = "device_tracker.first_location"
    secondary = "device_tracker.second_location"
    home_binary = "binary_sensor.second_located_at_home"
    other = "binary_sensor.other_located_at_home"
    hass = _FakeHass(states={
        fleet: fleet_location, secondary: secondary_location, home_binary: "on", other: "on",
    })
    hass.device_registry = SimpleNamespace(devices={
        "fleet": SimpleNamespace(id="fleet", identifiers={("tesla_fleet", vin)}),
        "secondary": SimpleNamespace(id="secondary", identifiers={("teslemetry", vin)}),
        "other": SimpleNamespace(id="other", identifiers={("teslemetry", other_vin)}),
    })
    hass.entity_registry = SimpleNamespace(entities={
        entity: SimpleNamespace(entity_id=entity, device_id=device)
        for entity, device in (
            (fleet, "fleet"), (secondary, "secondary"), (home_binary, "secondary"), (other, "other"),
        )
    })
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)
    now = datetime.now(timezone.utc)
    first = hass.states.get(fleet)
    first.last_reported = now - timedelta(minutes=8)
    second = hass.states.get(secondary)
    if secondary_age is not None:
        second.last_updated = now - secondary_age
    hass.states.get(home_binary).last_reported = now
    hass.states.get(other).last_reported = now

    assert asyncio.run(ev_planner.get_ev_location(hass, _FakeConfigEntry(), vin)) == expected


def test_unspecified_ev_plug_state_checks_later_home_vehicle(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _FakeHass(
        states={
            "binary_sensor.tesla_flinn_charge_cable": "off",
            "binary_sensor.tesla_yf88_charge_cable": "on",
        }
    )
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", first_vin)},
            ),
            "device-2": SimpleNamespace(
                id="device-2",
                identifiers={("tesla_fleet", second_vin)},
            ),
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            "binary_sensor.tesla_flinn_charge_cable": SimpleNamespace(
                entity_id="binary_sensor.tesla_flinn_charge_cable",
                device_id="device-1",
            ),
            "binary_sensor.tesla_yf88_charge_cable": SimpleNamespace(
                entity_id="binary_sensor.tesla_yf88_charge_cable",
                device_id="device-2",
            ),
        }
    )
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry())) is True
    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry(), vehicle_vin=first_vin)
        )
        is False
    )
    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry(), vehicle_vin=second_vin)
        )
        is True
    )


def _paired_ble_plug_hass(
    states: dict[str, str],
    first_vin: str,
    second_vin: str,
) -> _FakeHass:
    hass = _FakeHass(states=states)
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", first_vin)},
            ),
            "device-2": SimpleNamespace(
                id="device-2",
                identifiers={("tesla_fleet", second_vin)},
            ),
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            entity_id: SimpleNamespace(
                entity_id=entity_id,
                device_id=("device-1" if "flinn" in entity_id else "device-2"),
            )
            for entity_id in states
            if entity_id.endswith("_charge_cable")
        }
    )
    return hass


def _paired_ble_plug_entry(first_vin: str, second_vin: str):
    return SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "tesla_flinn,tesla_yf88",
            "tesla_ble_vehicle_mapping": (
                f"{first_vin}=tesla_flinn,{second_vin}=tesla_yf88"
            ),
        },
    )


def test_mapped_ble_plug_state_wins_over_stale_fleet_row(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_yf88_charge_flap": "on",
            "binary_sensor.tesla_yf88_charge_cable": "off",
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=second_vin)
        )
        is True
    )


@pytest.mark.parametrize(
    ("sensor_age", "local_state", "same_vin", "newer_cable", "expect_plugged"),
    (
        (timedelta(seconds=5), "off", True, False, False),
        (timedelta(minutes=5), "off", True, False, True),
        (timedelta(seconds=5), "off", False, False, True),
        (timedelta(seconds=5), "on", True, False, True),
        (timedelta(seconds=5), "off", True, True, True),
    ),
)
def test_plug_detection_uses_fresh_exact_wall_connector_unplug_readback(
    monkeypatch, sensor_age, local_state, same_vin, newer_cable, expect_plugged,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    cable = "binary_sensor.tesla_yf88_charge_cable"
    local = "binary_sensor.tesla_wall_connector_vehicle_connected"
    fleet = "sensor.wall_connector_vehicle"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_yf88_charge_flap": "on",
            cable: "on",
            local: local_state,
            fleet: second_vin if same_vin else first_vin,
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    now = datetime.now(timezone.utc)
    hass.states.get(local).last_reported = now - sensor_age
    hass.states.get(local).last_changed = now - timedelta(hours=1)
    hass.states.get(cable).last_changed = now - (
        timedelta(minutes=30) if newer_cable else timedelta(hours=1)
    )
    hass.states.get(cable).last_reported = now - timedelta(seconds=2)
    hass.entity_registry.entities[cable].platform = "tesla_fleet"
    hass.entity_registry.entities.update({
        local: SimpleNamespace(entity_id=local, device_id="wall-local",
                               platform="tesla_wall_connector"),
        fleet: SimpleNamespace(entity_id=fleet, device_id="wall-fleet",
                               platform="tesla_fleet"),
    })
    hass.device_registry.devices.update({
        "wall-local": SimpleNamespace(
            id="wall-local", identifiers={("tesla_wall_connector", "TEST-SERIAL")},
            serial_number="TEST-SERIAL",
        ),
        "wall-fleet": SimpleNamespace(
            id="wall-fleet", identifiers={("tesla_fleet", "TEST-SERIAL")},
            serial_number="TEST-SERIAL",
        ),
    })
    hass.device_registry.async_get = hass.device_registry.devices.get
    monkeypatch.setattr(_ha_dr, "async_get", lambda value: value.device_registry)

    assert asyncio.run(ev_planner.is_ev_plugged_in(
        hass, entry, vehicle_vin=second_vin,
    )) is expect_plugged
    if not expect_plugged:
        actions = importlib.import_module("power_sync.automations.actions")
        params = {"vehicle_vin": second_vin, "owner_mode": "smart_schedule_solar_surplus"}
        authority = actions._tesla_transport_authority(
            hass, entry, params,
            operation="start", ignore_recovery_gate=True,
        )
        assert not authority()
        assert actions._tesla_transport_authority(
            hass, entry, params,
            cleanup=True, operation="stop", ignore_recovery_gate=True,
        )()

        # The same captured request consults the current connector report.
        hass.states.get(local).state = "on"
        assert authority()


@pytest.mark.parametrize(
    ("transition", "veto"),
    (
        ("unplug", True),
        ("edge_only_report", True),
        ("expired", False),
        ("unobserved", False),
        ("replacement_vin", False),
        ("intervening_vin", False),
        ("intervening_plug_cycle", False),
        ("unavailable", False),
        ("registry_rebind", False),
        ("vin_from_old_episode", False),
        ("integration_unloaded", False),
    ),
)
def test_solar_start_veto_when_tesla_clears_connector_vin_before_cable_off(
    monkeypatch, transition, veto,
):
    vin = "5YJTEST0000000301"
    other_vin = "XP7YHCEL7TB811704"
    local = "binary_sensor.tesla_wall_connector_vehicle_connected"
    fleet = "sensor.wall_connector_vehicle"
    cable = "binary_sensor.tesla_yf88_charge_cable"
    hass = _paired_ble_plug_hass({local: "on", fleet: vin, cable: "on"}, other_vin, vin)
    entry = _paired_ble_plug_entry(other_vin, vin)
    ev_load = importlib.import_module("power_sync.ev_load")
    actions = importlib.import_module("power_sync.automations.actions")
    clock = datetime.now(timezone.utc)
    monkeypatch.setattr(ev_load, "utc_now", lambda: clock)
    local_state = hass.states.get(local)
    fleet_state = hass.states.get(fleet)
    cable_state = hass.states.get(cable)
    local_state.last_changed = clock - timedelta(minutes=3)
    local_state.last_reported = clock
    fleet_state.last_changed = local_state.last_changed + timedelta(seconds=10)
    cable_state.last_changed = local_state.last_changed
    cable_state.last_reported = clock
    hass.entity_registry.entities[cable].platform = "tesla_fleet"
    hass.entity_registry.entities.update({
        local: SimpleNamespace(device_id="wall-local", platform="tesla_wall_connector"),
        fleet: SimpleNamespace(device_id="wall-fleet", platform="tesla_fleet"),
    })
    hass.device_registry.devices.update({
        "wall-local": SimpleNamespace(serial_number="EXACT-TEST-SERIAL"),
        "wall-fleet": SimpleNamespace(serial_number="EXACT-TEST-SERIAL"),
    })
    hass.device_registry.async_get = hass.device_registry.devices.get
    monkeypatch.setattr(_ha_dr, "async_get", lambda value: value.device_registry)

    listeners = {}
    on_unload = []
    entry.async_on_unload = on_unload.append

    def subscribe(current_hass, entities, handler):
        assert current_hass is hass and set(entities) == {local, fleet}
        listeners.update({entity: handler for entity in entities})
        return listeners.clear

    def dispatch(entity, previous, current):
        if listener := listeners.get(entity):
            listener(SimpleNamespace(data={
                "entity_id": entity, "old_state": previous, "new_state": current,
            }))

    def emit(previous_state, new_state, changed_at):
        previous = SimpleNamespace(state=previous_state, last_changed=local_state.last_changed)
        local_state.state = new_state
        local_state.last_changed = changed_at
        local_state.last_reported = clock
        dispatch(local, previous, local_state)

    monkeypatch.setattr(_ha_core, "callback", lambda func: func, raising=False)
    monkeypatch.setattr(_ha_event, "async_track_state_change_event", subscribe, raising=False)
    if transition == "vin_from_old_episode":
        fleet_state.last_changed = local_state.last_changed - timedelta(seconds=1)
    if transition == "edge_only_report":
        # The native coordinator's binary sensor may publish only on a change,
        # including when Tesla's VIN arrives a few seconds after the ON edge.
        local_state.last_reported = local_state.last_changed
    if transition != "unobserved":
        assert actions._fresh_wall_connector_unplugged_at(hass, entry, vin) is None

    if transition == "integration_unloaded":
        assert len(on_unload) == 1
        on_unload[0]()

    clock += timedelta(minutes=30) if transition == "edge_only_report" else timedelta(seconds=210)
    if transition == "intervening_vin":
        fleet_state.state = other_vin
        dispatch(fleet, None, fleet_state)
    fleet_state.state = other_vin if transition == "replacement_vin" else "unknown"
    if transition == "unavailable":
        emit("on", "unavailable", clock - timedelta(seconds=80))
    if transition == "registry_rebind":
        hass.entity_registry.entities[local].config_entry_id = "rebound"
    unplug_age = {"edge_only_report": 105, "expired": 181}.get(transition, 75)
    emit(local_state.state, "off", clock - timedelta(seconds=unplug_age))
    if transition == "edge_only_report":
        local_state.last_reported = local_state.last_changed
    if transition == "intervening_plug_cycle":
        emit("off", "on", clock - timedelta(seconds=50))
        emit("on", "off", clock - timedelta(seconds=31))
    cable_state.last_reported = clock

    assert (actions._fresh_wall_connector_unplugged_at(hass, entry, vin) is not None) is veto
    authority = actions._tesla_transport_authority(
        hass, entry, {"vehicle_vin": vin, "owner_mode": "smart_schedule_solar_surplus"},
        operation="start", ignore_recovery_gate=True,
    )
    assert authority() is not veto
    cable_state.last_changed = clock - timedelta(seconds=1)
    assert authority()
    assert not listeners


def test_unavailable_mapped_ble_falls_back_to_fleet_plug_state(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_yf88_charge_flap": "unavailable",
            "sensor.tesla_yf88_charging_state": "unavailable",
            "switch.tesla_yf88_charger": "unavailable",
            "binary_sensor.tesla_yf88_charge_cable": "on",
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=second_vin)
        )
        is True
    )


def test_mapped_ble_plug_state_does_not_borrow_another_vehicle(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_flinn_charge_flap": "off",
            "binary_sensor.tesla_yf88_charge_flap": "on",
            "binary_sensor.tesla_flinn_charge_cable": "off",
            "binary_sensor.tesla_yf88_charge_cable": "off",
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=first_vin))
        is False
    )
    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=second_vin)
        )
        is True
    )


def test_external_scheduled_guard_does_not_report_away_vehicle_when_home_vehicle_seen(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    hass = _FakeHass()

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def location(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (first_vin, second_vin)
        return "home" if vehicle_vin == second_vin else "not_home"

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", location)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))

    vehicle_vin, can_stop, reason = asyncio.run(
        ev_planner._find_external_scheduled_charging_vehicle(hass, _FakeConfigEntry())
    )

    assert vehicle_vin is None
    assert can_stop is False
    assert reason == "no active external scheduled session"


def test_scheduled_external_owner_is_retained_while_tesla_state_is_stale(
    monkeypatch,
    fake_actions,
):
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    _set_external_policy(hass, second_vin)
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def one_vehicle(*args, **kwargs):
        return [{"vin": second_vin, "name": "Tesla_YF88"}]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (None, second_vin)
        return "home"

    async def still_reports_charging(_hass, _entry, vehicle_vin=None):
        return vehicle_vin == second_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", one_vehicle)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", still_reports_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        second_vin,
    )[1]
    assert lease["owner"] == "external"


def test_scheduled_leaves_solar_surplus_owned_session_alone(
    monkeypatch,
    fake_actions,
):
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    active_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", active_probe)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    active_probe.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert scheduled.get_state()["last_decision"] == "waiting"


def test_scheduled_does_not_stop_external_charging_when_vehicle_away(
    monkeypatch,
    fake_actions,
):
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def away(*args, **kwargs):
        return "not_home"

    async def actively_charging(*args, **kwargs):
        return True

    active_probe = AsyncMock(side_effect=actively_charging)
    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", active_probe)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    active_probe.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert scheduled.get_state()["last_decision"] == "away"


def test_scheduled_time_window_excludes_end_boundary(monkeypatch):
    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())

    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 21, 15, 0, tzinfo=timezone.utc),
    )

    assert executor._is_in_time_window("11:00", "15:00") is False


def test_scheduled_overnight_time_window_excludes_end_boundary(monkeypatch):
    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())

    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 21, 6, 0, tzinfo=timezone.utc),
    )

    assert executor._is_in_time_window("22:00", "06:00") is False


def test_auto_schedule_sigenergy_start_uses_modbus_backend(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.20",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVAC",
        charger_type="tesla",
        max_charge_amps=30,
    )
    state = ev_planner.AutoScheduleState(vehicle_id="sigenergy_charger")

    asyncio.run(executor._start_charging("sigenergy_charger", settings, state, "grid_opportunistic"))

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.20"
    assert params["sigenergy_charger_slave_id"] == 1
    assert params["target_battery_charge_kw"] == 0


def test_auto_schedule_blank_charger_type_uses_configured_sigenergy(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.21",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVAC",
        charger_type="",
        max_charge_amps=30,
    )
    state = ev_planner.AutoScheduleState(vehicle_id="sigenergy_charger")

    asyncio.run(executor._start_charging("sigenergy_charger", settings, state, "grid_opportunistic"))

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.21"


def test_auto_schedule_rate_update_blank_charger_type_uses_configured_sigenergy(
    monkeypatch,
    fake_actions,
):
    set_amps_calls = []

    async def set_vehicle_amps(hass, entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params))
        return True

    fake_actions._set_vehicle_amps = set_vehicle_amps
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.22",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVAC",
        charger_type="",
        min_charge_amps=5,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    assert asyncio.run(
        executor._set_vehicle_charge_rate("sigenergy_charger", 3680, settings)
    )

    assert len(set_amps_calls) == 1
    vehicle_id, amps, params = set_amps_calls[0]
    assert vehicle_id == "sigenergy_charger"
    assert amps == 16
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.22"


def test_auto_schedule_rate_update_skips_sigenergy_evdc(
    monkeypatch,
    fake_actions,
):
    set_amps_calls = []

    async def set_vehicle_amps(hass, entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params))
        return True

    fake_actions._set_vehicle_amps = set_vehicle_amps
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.23",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVDC",
        charger_type="",
        min_charge_amps=6,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    assert asyncio.run(
        executor._set_vehicle_charge_rate("sigenergy_charger", 3680, settings)
    )
    assert set_amps_calls == []


def test_auto_schedule_rate_update_uses_configured_sigenergy_evdc_rate_entity(
    monkeypatch,
    fake_actions,
):
    set_amps_calls = []

    async def set_vehicle_amps(hass, entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params))
        return True

    fake_actions._set_vehicle_amps = set_vehicle_amps
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.24",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
            "sigenergy_charger_charge_power_limit_entity": "number.evdc_charge_limit",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVDC",
        charger_type="",
        min_charge_amps=6,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    assert asyncio.run(
        executor._set_vehicle_charge_rate("sigenergy_charger", 3680, settings)
    )

    assert len(set_amps_calls) == 1
    vehicle_id, amps, params = set_amps_calls[0]
    assert vehicle_id == "sigenergy_charger"
    assert amps == 16
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_type"] == "evdc"
    assert params["supports_rate_control"] is True
    assert params["solar_control_strategy"] == "dynamic_rate"
    assert params["sigenergy_charger_charge_power_limit_entity"] == "number.evdc_charge_limit"


def test_price_level_ocpp_start_uses_detected_hacs_prefix(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def wants_charge(self, current_price_cents, **_kwargs):
        return True, "Opportunity", "price_level_opportunity"

    class OcppEntry(_FakeConfigEntry):
        options = {"ocpp_enabled": True}

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision",
        wants_charge,
    )

    hass = _FakeHass(
        states={
            "switch.charger_charge_control": "off",
            "sensor.charger_status_connector": "Finishing",
        }
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, OcppEntry())
    results = asyncio.run(executor.evaluate_all_vehicles(10))

    assert "ocpp_charger" in results
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "ocpp_charger"
    assert params["vehicle_vin"] == "ocpp_charger"
    assert params["charger_type"] == "ocpp"
    assert params["ocpp_charger_id"] == "charger"


def test_auto_schedule_start_allows_solar_surplus_takeover(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        charger_type="generic",
        charger_switch_entity="switch.garage_ev",
        charger_amps_entity="number.garage_ev_current",
        charger_status_entity="sensor.garage_ev_status",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(executor._start_charging(VIN, settings, state, "grid_offpeak"))

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["owner_mode"] == "smart_schedule"
    assert params["dynamic_mode"] == "battery_target"
    assert params["allow_ownership_takeover"] is True


@pytest.mark.parametrize(
    "preserve_home_battery",
    [False, True],
)
def test_auto_schedule_keeps_future_plan_without_preserving_for_away_vehicle(
    monkeypatch,
    fake_actions,
    preserve_home_battery,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)
    start = now.replace(hour=23)
    end = start.replace(hour=23, minute=30)
    plan_calls = []

    class FuturePlanner:
        async def plan_charging(self, **kwargs):
            plan_calls.append(kwargs)
            return ev_planner.ChargingPlan(
                vehicle_id=kwargs["vehicle_id"],
                current_soc=kwargs["current_soc"],
                target_soc=kwargs["target_soc"],
                target_time=(
                    kwargs["target_time"].isoformat()
                    if kwargs["target_time"]
                    else None
                ),
                energy_needed_kwh=12.0,
                windows=[
                    ev_planner.PlannedChargingWindow(
                        start_time=start.isoformat(),
                        end_time=end.isoformat(),
                        source="grid_offpeak",
                        estimated_power_kw=7.0,
                        estimated_energy_kwh=3.5,
                        price_cents_kwh=10.0,
                        reason="target_deadline",
                    )
                ],
                estimated_grid_kwh=3.5,
            )

        async def should_charge_now(self, *args, **kwargs):
            raise AssertionError("away vehicle must not reach charge decision")

    async def away(*args, **kwargs):
        return "not_home"

    async def plugged_in(*args, **kwargs):
        raise AssertionError("away vehicle should return before plug check")

    async def vehicle_soc(self, vehicle_id):
        return 40

    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", AsyncMock())
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=FuturePlanner(),
    )
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        departure_times=dict.fromkeys(range(5), "07:00"),
        charge_from="solar_only" if preserve_home_battery else "cheapest",
    )

    asyncio.run(
        executor.evaluate(
            {
                "battery_soc": 75,
                "solar_power": 0,
                "load_power": 1000,
                "grid_power": 0,
            },
            current_price_cents=20,
        )
    )

    state = executor.get_state(VIN)
    assert state.last_decision == "away"
    assert state.current_plan is not None
    assert state.current_plan.energy_needed_kwh == 12.0
    assert plan_calls[0]["current_soc"] == 40
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state.get("active", False) is False
    assert preserve_state.get("source") in (None, "smart_schedule")


def test_auto_schedule_clears_legacy_future_preserve_while_vehicle_away(
    monkeypatch,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "smart_schedule",
        "reason": "future EV demand while unavailable: Model 3",
    }
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        charge_from="solar_only",
    )
    executor._settings[VIN] = settings
    state = executor.get_state(VIN)
    state.last_decision = "away"
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.replace(hour=23).isoformat(),
                end_time=now.replace(hour=23, minute=30).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=3.5,
                price_cents_kwh=10.0,
                reason="target_deadline",
            )
        ],
    )

    executor._sync_inactive_smart_schedule_preserve_intent()

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "smart_schedule"
    assert preserve_state["reason"] == "no active Smart Schedule charging"


def test_auto_schedule_yields_to_untracked_tesla_while_waiting(monkeypatch, fake_actions):
    now = datetime.now()
    ha_now = now.replace(tzinfo=timezone.utc)
    stop_reason = "Cheapest charging window starts later"
    physical_probe = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    async def vehicle_soc(self, vehicle_id):
        return 55

    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: ha_now)

    hass = _FakeHass()
    _set_external_policy(hass, VIN)
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(
            return_value=(False, stop_reason, "grid_offpeak")
        )
    )
    executor = ev_planner.AutoScheduleExecutor(hass, _FakeConfigEntry(), planner)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=80,
    )
    executor._settings[VIN] = settings
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=55,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=10.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=(now + timedelta(hours=1)).isoformat(),
                end_time=(now + timedelta(hours=2)).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=7.0,
                price_cents_kwh=0.0,
                reason="cheapest_window",
            )
        ],
    )
    state.last_plan_update = now

    asyncio.run(
        executor.evaluate(
            {
                "battery_soc": 100,
                "solar_power": 0,
                "load_power": 10000,
                "grid_power": 10000,
            },
            current_price_cents=47.3,
        )
    )

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert state.last_decision == "waiting"
    physical_probe.assert_awaited_once_with(
        hass,
        executor.config_entry,
        vehicle_vin=VIN,
    )
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(hass, executor.config_entry, VIN)[1]
    assert lease["owner"] == "external"


def test_auto_schedule_stop_uses_targeted_smart_schedule_owner_guard(monkeypatch):
    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        charger_type="tesla",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)
    state.curtailment_override_active = True
    guarded_stop = AsyncMock(return_value=True)
    restore = AsyncMock()
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", guarded_stop)
    monkeypatch.setattr(executor, "_restore_curtailment", restore)

    assert asyncio.run(
        executor._stop_charging(
            VIN,
            settings,
            state,
            reason="Surplus 1.9kW < min 3.5kW",
        )
    ) is True
    guarded_stop.assert_awaited_once()
    assert guarded_stop.await_args.kwargs["expected_owner_mode"] == "smart_schedule"
    assert guarded_stop.await_args.kwargs["vehicle_vin"] == VIN
    assert guarded_stop.await_args.kwargs["stop_untracked"] is False
    assert (
        guarded_stop.await_args.kwargs["reason"]
        == "Surplus 1.9kW < min 3.5kW"
    )
    assert state.is_charging is False
    restore.assert_awaited_once_with(state)


def test_auto_schedule_failed_stop_preserves_local_state(monkeypatch):
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(vehicle_id=VIN, charger_type="tesla")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)
    state.curtailment_override_active = True
    monkeypatch.setattr(
        ev_planner,
        "_stop_coordinated_charging",
        AsyncMock(return_value=False),
    )
    restore = AsyncMock()
    monkeypatch.setattr(executor, "_restore_curtailment", restore)

    assert asyncio.run(executor._stop_charging(VIN, settings, state)) is False
    assert state.is_charging is True
    restore.assert_not_awaited()


@pytest.mark.parametrize(
    ("owner_mode", "physical_charging", "expect_stop", "expect_probe"),
    [
        ("smart_schedule_grid_offpeak", True, True, True),
        ("manual", True, False, False),
        ("solar_surplus", True, False, False),
        ("external", True, False, False),
        (None, True, True, True),
        (None, False, False, True),
    ],
)
def test_auto_schedule_external_stop_respects_owner_and_physical_state(
    monkeypatch,
    fake_actions,
    owner_mode,
    physical_charging,
    expect_stop,
    expect_probe,
):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    if owner_mode == "external":
        _set_external_policy(hass, VIN)
    if owner_mode is not None:
        ev_ownership.claim_ev_ownership(
            hass,
            entry,
            VIN,
            owner="external" if owner_mode == "external" else "powersync",
            owner_mode=owner_mode,
        )
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    physical_probe = AsyncMock(return_value=physical_charging)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    executor = ev_planner.AutoScheduleExecutor(hass, entry, SimpleNamespace())
    stopped = asyncio.run(
        executor._stop_external_charging_if_needed(
            VIN,
            ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN),
            executor.get_state(VIN),
            "Waiting for planned window",
        )
    )

    assert stopped is expect_stop
    assert physical_probe.await_count == int(expect_probe)
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == int(expect_stop)
    if not expect_stop:
        assert executor._last_external_smart_schedule_stops == {}


def test_auto_schedule_external_stop_requires_specific_tesla_loadpoint(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    physical_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id="_default",
        charger_type="generic",
    )

    stopped = asyncio.run(
        executor._stop_external_charging_if_needed(
            "_default",
            settings,
            executor.get_state("_default"),
            "Waiting for planned window",
        )
    )

    assert stopped is False
    physical_probe.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()


@pytest.mark.parametrize(
    ("managed", "stop_result", "decision"),
    [
        (False, False, "waiting"),
        (True, False, "stopping"),
        (True, True, "stopped"),
    ],
)
def test_auto_schedule_battery_floor_reports_stop_result(
    monkeypatch, managed, stop_result, decision,
):
    now = datetime(2026, 7, 31, 10, 0, tzinfo=timezone(timedelta(hours=10)))

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 60

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    vehicle_id = "ble_donkey"
    executor._stop_charging = AsyncMock(return_value=stop_result)
    executor._stop_external_charging_if_needed = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=vehicle_id,
        target_soc=80,
        charge_from="solar_battery",
        home_battery_floor=30,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=vehicle_id)
    state.is_charging = managed
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    executor._settings[vehicle_id] = settings
    executor._state[vehicle_id] = state

    asyncio.run(
        executor._evaluate_vehicle(
            vehicle_id,
            settings,
            {
                "battery_soc": 27,
                "solar_power": 4000,
                "load_power": 3000,
                "grid_power": 16000,
            },
            current_price_cents=0,
        )
    )

    assert state.last_decision == decision
    if managed:
        executor._stop_charging.assert_awaited_once_with(
            vehicle_id, settings, state,
            reason="Battery 27% at consume floor 30% (stop at floor enabled)",
        )
        executor._stop_external_charging_if_needed.assert_not_awaited()
    else:
        executor._stop_charging.assert_not_awaited()
        executor._stop_external_charging_if_needed.assert_awaited_once()
    assert "Battery 27% at consume floor 30%" in state.last_decision_reason
    if managed and not stop_result:
        assert state.is_charging
        assert "stop unconfirmed" in state.last_decision_reason


def test_auto_schedule_owned_stop_suppression_is_per_vehicle(
    monkeypatch,
    fake_actions,
):
    second_vin = "5YJTEST0000000301"
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    physical_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, SimpleNamespace())
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    for vehicle_id in (VIN, second_vin):
        ev_ownership.claim_ev_ownership(
            hass,
            entry,
            vehicle_id,
            owner_mode="smart_schedule",
        )
    reason = "Waiting for planned window"

    async def run_stops():
        for vehicle_id in (VIN, VIN, second_vin):
            await executor._stop_external_charging_if_needed(
                vehicle_id,
                ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=vehicle_id),
                executor.get_state(vehicle_id),
                reason,
            )

    asyncio.run(run_stops())

    assert fake_actions._action_stop_ev_charging_dynamic.await_count == 2
    assert physical_probe.await_count == 2
    stopped_ids = [
        call.args[2]["vehicle_id"]
        for call in fake_actions._action_stop_ev_charging_dynamic.await_args_list
    ]
    assert stopped_ids == [VIN, second_vin]


def test_auto_schedule_failed_owned_stop_is_not_suppressed(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=False)
    physical_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, SimpleNamespace())
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ev_ownership.claim_ev_ownership(
        hass,
        entry,
        VIN,
        owner_mode="smart_schedule",
    )
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN)
    state = executor.get_state(VIN)

    async def run_stops():
        return [
            await executor._stop_external_charging_if_needed(
                VIN,
                settings,
                state,
                "Waiting for planned window",
            )
            for _ in range(2)
        ]

    assert asyncio.run(run_stops()) == [False, False]
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == 2
    assert physical_probe.await_count == 2
    assert executor._last_external_smart_schedule_stops == {}


def test_auto_schedule_clears_stale_plan_when_away_vehicle_reaches_target(
    monkeypatch,
    fake_actions,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)

    async def away(*args, **kwargs):
        return "not_home"

    async def vehicle_soc(self, vehicle_id):
        return 82

    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "smart_schedule",
        "reason": "future EV demand while unavailable: Model 3",
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        departure_times=dict.fromkeys(range(5), "07:00"),
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.replace(hour=23).isoformat(),
                end_time=now.replace(hour=23, minute=30).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=3.5,
                price_cents_kwh=10.0,
                reason="target_deadline",
            )
        ],
    )

    asyncio.run(
        executor.evaluate(
            {
                "battery_soc": 75,
                "solar_power": 0,
                "load_power": 1000,
                "grid_power": 0,
            },
            current_price_cents=20,
        )
    )

    assert state.last_decision == "away"
    assert state.current_plan is None
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "smart_schedule"


def test_auto_schedule_forecast_refresh_updates_plan_without_charger_commands(
    monkeypatch,
    fake_actions,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)
    plan_calls = []

    class ForecastPlanner:
        async def plan_charging(self, **kwargs):
            plan_calls.append(kwargs)
            return ev_planner.ChargingPlan(
                vehicle_id=kwargs["vehicle_id"],
                current_soc=kwargs["current_soc"],
                target_soc=kwargs["target_soc"],
                target_time=None,
                energy_needed_kwh=10.0,
                windows=[
                    ev_planner.PlannedChargingWindow(
                        start_time=now.replace(hour=23).isoformat(),
                        end_time=now.replace(hour=23, minute=30).isoformat(),
                        source="grid_offpeak",
                        estimated_power_kw=7.0,
                        estimated_energy_kwh=3.5,
                        price_cents_kwh=10.0,
                        reason="target_deadline",
                    )
                ],
                estimated_grid_kwh=3.5,
            )

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 45

    start_charging = AsyncMock()
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=ForecastPlanner(),
    )
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        departure_times=dict.fromkeys(range(5), "07:00"),
    )

    asyncio.run(executor.refresh_optimizer_forecast_plans(current_price_cents=20))

    state = executor.get_state(VIN)
    assert state.current_plan is not None
    assert state.last_decision == "forecast_ready"
    assert plan_calls[0]["current_soc"] == 45
    start_charging.assert_not_awaited()


def test_auto_schedule_preserve_does_not_overwrite_price_level_intent(
    monkeypatch,
    fake_actions,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "price_level_charging",
        "reason": "cheap price",
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    state = executor.get_state(VIN)
    state.last_decision = "away"
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.replace(hour=23).isoformat(),
                end_time=now.replace(hour=23, minute=30).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=3.5,
                price_cents_kwh=10.0,
                reason="target_deadline",
            )
        ],
    )

    executor._sync_inactive_smart_schedule_preserve_intent()
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"
    assert preserve_state["reason"] == "cheap price"

    state.current_plan = None
    executor._sync_inactive_smart_schedule_preserve_intent()
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"


def test_auto_schedule_active_preserve_sets_optimizer_intent():
    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        charge_from="solar_only",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)

    executor._sync_active_charging_preserve_intent(
        VIN,
        True,
        state,
        "Smart Schedule charging",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "smart_schedule"
    assert preserve_state["mode"] == "no_discharge_charge_allowed"
    assert preserve_state["reason"] == "Smart Schedule charging"


def test_auto_schedule_active_preserve_waits_for_all_vehicles_before_clear():
    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(charge_from="solar_only")
    first = ev_planner.AutoScheduleState(vehicle_id="ev-1", is_charging=True)
    second = ev_planner.AutoScheduleState(vehicle_id="ev-2", is_charging=True)

    executor._sync_active_charging_preserve_intent(
        "ev-1",
        True,
        first,
        "first vehicle charging",
    )
    executor._sync_active_charging_preserve_intent(
        "ev-2",
        True,
        second,
        "second vehicle charging",
    )

    first.is_charging = False
    executor._sync_active_charging_preserve_intent(
        "ev-1",
        True,
        first,
        "first vehicle stopped",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "smart_schedule"
    assert preserve_state["reason"] == "second vehicle charging"

    second.is_charging = False
    executor._sync_active_charging_preserve_intent(
        "ev-2",
        True,
        second,
        "all smart schedule charging stopped",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "smart_schedule"


def test_auto_schedule_active_preserve_does_not_overwrite_other_ev_mode():
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "price_level_charging",
        "reason": "cheap price",
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(charge_from="solar_only")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)

    executor._sync_active_charging_preserve_intent(
        VIN,
        True,
        state,
        "Smart Schedule charging",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"
    assert preserve_state["reason"] == "cheap price"


def test_auto_schedule_grid_start_uses_optimizer_battery_target(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["home_power_settings"] = {
        "phase_type": "single",
        "max_grid_import_amps": 80,
        "default_voltage": 240,
    }
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=14700, max_discharge_w=10000)
    )
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(executor._start_charging(VIN, settings, state, "grid_offpeak"))

    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["dynamic_mode"] == "battery_target"
    assert params["target_battery_charge_kw"] == 14.7
    assert params["max_battery_charge_rate_kw"] == 14.7
    assert params["max_inverter_kw"] == 10.0
    assert "max_grid_import_kw" not in params


def test_auto_schedule_grid_start_leaves_tesla_site_limit_to_runtime(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["home_power_settings"] = {
        "phase_type": "single",
        "max_grid_import_amps": 80,
        "default_voltage": 240,
    }
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=14700, max_discharge_w=10000)
    )
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = SimpleNamespace(
        _site_info_cache={"max_site_meter_power_ac": 16.1}
    )
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(executor._start_charging(VIN, settings, state, "grid_offpeak"))

    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert "max_grid_import_kw" not in params


def test_auto_schedule_solar_has_no_minimum_battery_to_start(monkeypatch, fake_actions):
    """Smart Schedule has no start minimum: Solar Surplus's own does not apply."""
    start_calls: list[str] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    async def start_charging(self, vehicle_id, settings, state, source, force_max_rate=False):
        start_calls.append(source)
        state.is_charging = True

    class SolarPlanner:
        async def should_charge_now(self, **kwargs):
            assert "min_battery_soc" not in kwargs
            return True, "solar surplus available", "solar_surplus"

    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {
        "home_battery_minimum": 80,
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SolarPlanner(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 10,
                "solar_power": 7000,
                "load_power": 1000,
                "grid_power": -1000,
            },
            current_price_cents=10,  # paid: free periods use a free-grid session
        )
    )

    assert start_calls == ["solar_surplus"]
    assert state.last_decision == "started"


@pytest.mark.parametrize(
    ("limit_grid_import", "demand_blocked", "expected_start"),
    ((False, False, True), (True, False, False), (False, True, False)),
)
def test_time_critical_solar_window_falls_back_to_grid_only_when_permitted(
    monkeypatch,
    limit_grid_import,
    demand_blocked,
    expected_start,
):
    """A forecast-solar deadline must not become solar-only after the forecast fails."""
    start_calls: list[tuple[str, bool]] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    async def start_charging(
        self, vehicle_id, settings, state, source, force_max_rate=False
    ):
        start_calls.append((source, force_max_rate))
        state.is_charging = True
        return True

    class DeadlineSolarPlanner:
        async def should_charge_now(self, **kwargs):
            return True, "In planned solar_surplus window (0c)", "solar_surplus"

        def _is_grid_charging_blocked_at(self, when):
            return demand_blocked

    now = datetime(2026, 9, 16, 14, 30, tzinfo=timezone.utc)
    local_now = now.replace(tzinfo=None)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {}
    executor = ev_planner.AutoScheduleExecutor(
        hass, _FakeConfigEntry(), planner=DeadlineSolarPlanner()
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        # Must reach: grid after the floor is the only grid "Solar + home battery" has.
        charge_from="solar_battery" if limit_grid_import else "cheapest",
        grid_after_floor=True,
        must_reach_by_departure=True,
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=(local_now + timedelta(minutes=30)).isoformat(),
        energy_needed_kwh=5.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=(local_now - timedelta(minutes=13)).isoformat(),
                end_time=(local_now + timedelta(minutes=30)).isoformat(),
                source="solar_surplus",
                estimated_power_kw=7.0,
                estimated_energy_kwh=5.0,
                price_cents_kwh=0.0,
                reason="target_deadline",
            )
        ],
    )
    state.last_plan_update = local_now

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 90,
                "solar_power": 0,
                "load_power": 1000,
                "grid_power": 1000,
            },
            current_price_cents=31,
        )
    )

    if expected_start:
        assert start_calls == [("grid_deadline_fallback", True)]
        assert state.last_decision == "started"
        assert "permitted grid fallback" in state.last_decision_reason
    else:
        assert start_calls == []
        assert state.last_decision == "waiting"


@pytest.mark.parametrize(
    ("charge_from", "must_reach", "demand_blocked", "price", "cap", "expected_start"),
    (
        ("cheapest", True, False, 0, -2, True),
        ("cheapest", False, False, 0, -2, False),
        ("cheapest", False, False, 0, 25, True),
        ("cheapest", False, False, -2, -2, True),
        ("cheapest", True, True, 0, 25, False),
        # Never grid, not even free or paid-to-import grid.
        ("solar_only", False, False, 0, 25, False),
        ("solar_only", False, False, -2, -2, False),
        ("solar_battery", True, False, 0, 25, False),
    ),
)
def test_auto_schedule_free_grid_overrides_priority_without_forcing_max_rate(
    monkeypatch,
    charge_from,
    must_reach,
    demand_blocked,
    price,
    cap,
    expected_start,
):
    actions_module = importlib.import_module("power_sync.automations.actions")
    actions_module._smart_schedule_effective_authorizations.clear()
    start_calls: list[tuple[str, bool]] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 71

    async def start_charging(
        self,
        vehicle_id,
        settings,
        state,
        source,
        force_max_rate=False,
    ):
        start_calls.append((source, force_max_rate))
        state.is_charging = True
        return True

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.AutoScheduleExecutor,
        "_get_vehicle_soc",
        vehicle_soc,
    )
    monkeypatch.setattr(
        ev_planner.AutoScheduleExecutor,
        "_start_charging",
        start_charging,
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 10, 5, 1, 0, tzinfo=timezone.utc),
    )

    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda now: demand_blocked)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="TESSY",
        target_soc=80,
        charge_from=charge_from,
        must_reach_by_departure=must_reach,
        max_grid_price_cents=cap,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = ev_planner.datetime.now()
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 82,
                "solar_power": 1100,
                "load_power": 1800,
                "grid_power": 13000,
            },
            current_price_cents=price,
        )
    )

    assert start_calls == ([("grid_free", False)] if expected_start else [])
    assert state.last_decision == ("started" if expected_start else "waiting")
    authorization = actions_module._smart_schedule_effective_authorizations[
        "entry-1"
    ][VIN]
    assert authorization["allowed"] is expected_start
    if charge_from == "cheapest":
        assert authorization["source"] == "grid_free"
    # Standalone Solar Surplus reads the same live decision before it may
    # claim this car (field case: it took the car between Start retries).
    settings.enabled = True
    executor._settings[VIN] = settings
    assert state.wants_charge is expected_start
    assert executor.smart_schedule_wants_charge(VIN) is expected_start


@pytest.mark.parametrize("must_reach", (False, True))
@pytest.mark.parametrize(
    ("price", "charge_from", "demand_blocked", "battery_power", "grid_power", "source"),
    (
        (0, "cheapest", False, -16000, 7500, "grid_free"),
        # Ticket 158: spare solar during a free period must not throttle the
        # car to solar tracking while free grid headroom goes unused.
        (0, "cheapest", False, -2000, -6500, "grid_free"),
        (0, "cheapest", False, -300, -2000, "grid_free"),
        (15, "cheapest", False, -16000, 7500, "solar_surplus"),
        (0, "solar_battery", False, -16000, 7500, "solar_surplus"),
        (0, "solar_only", False, -16000, 7500, "solar_surplus"),
        (0, "cheapest", True, -16000, 7500, "solar_surplus"),
    ),
)
def test_planned_solar_uses_free_grid_if_battery_leaves_no_ev_surplus(
    monkeypatch, must_reach, price, charge_from, demand_blocked, battery_power, grid_power, source,
):
    now = datetime(2026, 11, 21, 12, 46, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now.replace(tzinfo=None))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_pricing, "get_current_export_price", lambda *_: 0)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {
        "enabled": True,
        "household_buffer_kw": 2.0,
        "allow_parallel_charging": True,
        "max_battery_charge_rate_kw": 15.0,
    }
    entry = _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda _: demand_blocked)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=65)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)

    async def mark_started(vehicle_id, settings, state, source, force_max_rate=False):
        state.is_charging = True
        return True

    executor._start_charging = AsyncMock(side_effect=mark_started)
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Test Tesla",
        target_soc=70,
        charge_from=charge_from,
        home_battery_floor=30,
        must_reach_by_departure=must_reach,
        min_charge_amps=1,
    )
    state = executor.get_state(VIN)
    state.last_plan_update = now.replace(tzinfo=None)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=65,
        target_soc=70,
        target_time=(now + timedelta(hours=17)).isoformat(),
        energy_needed_kwh=4.8,
        windows=[ev_planner.PlannedChargingWindow(
            start_time=(now - timedelta(minutes=13)).isoformat(),
            end_time=(now + timedelta(minutes=30)).isoformat(),
            source="solar_surplus",
            estimated_power_kw=7.0,
            estimated_energy_kwh=4.8,
            price_cents_kwh=0.0,
            reason="solar_forecast",
        )],
    )

    asyncio.run(executor._evaluate_vehicle(VIN, settings, {
        "battery_soc": 100 if battery_power in (-2000, -300) else 87,
        "solar_power": 11600,
        "load_power": 3100,
        "battery_power": battery_power,
        "grid_power": grid_power,
        "ev_power": 0,
    }, current_price_cents=price))

    executor._start_charging.assert_awaited_once_with(
        VIN, settings, state, source, force_max_rate=False
    )
    assert state.last_decision == "started"


@pytest.mark.parametrize(
    ("active_owner_mode", "selected_source", "restore_curtailment"),
    (
        ("smart_schedule", "solar_surplus", False),
        ("smart_schedule_solar_surplus", "grid_offpeak", True),
    ),
)
def test_auto_schedule_switches_active_controller_when_source_family_changes(
    monkeypatch,
    active_owner_mode,
    selected_source,
    restore_curtailment,
):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    class TransitionPlanner:
        async def should_charge_now(self, **kwargs):
            return True, f"{selected_source} selected", selected_source

        def _is_grid_charging_blocked_at(self, when):
            return False

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {
            "owner": "powersync",
            "owner_mode": active_owner_mode,
        }
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=TransitionPlanner(),
    )
    executor._start_charging = AsyncMock(return_value=True)
    executor._restore_curtailment = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 80,
                "solar_power": 7000,
                "load_power": 1000,
                "grid_power": -1000,
            },
            current_price_cents=10,  # paid: free periods use a free-grid session
        )
    )

    executor._start_charging.assert_awaited_once()
    assert (
        executor._start_charging.await_args.args[3]
        == selected_source
    )
    assert executor._restore_curtailment.await_count == int(restore_curtailment)
    assert state.last_decision == "switched"


@pytest.mark.parametrize(
    (
        "active_owner_mode",
        "selected_source",
        "release_previous_owner",
        "expected_is_charging",
        "expected_decision",
        "expected_restore_count",
    ),
    (
        (
            "smart_schedule",
            "solar_surplus",
            False,
            True,
            "charging",
            1,
        ),
        (
            "smart_schedule",
            "solar_surplus",
            True,
            False,
            "waiting",
            1,
        ),
        (
            "smart_schedule_solar_surplus",
            "grid_offpeak",
            False,
            True,
            "charging",
            0,
        ),
        (
            "smart_schedule_solar_surplus",
            "grid_offpeak",
            True,
            False,
            "waiting",
            1,
        ),
    ),
)
def test_auto_schedule_reconciles_failed_source_family_switch(
    monkeypatch,
    active_owner_mode,
    selected_source,
    release_previous_owner,
    expected_is_charging,
    expected_decision,
    expected_restore_count,
):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    class TransitionPlanner:
        async def should_charge_now(self, **kwargs):
            return True, f"{selected_source} selected", selected_source

        def _is_grid_charging_blocked_at(self, when):
            return False

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    ownership = {
        VIN: {
            "owner": "powersync",
            "owner_mode": active_owner_mode,
        }
    }
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = ownership

    async def fail_switch(*args, **kwargs):
        if release_previous_owner:
            ownership.clear()
        return False

    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=TransitionPlanner(),
    )
    executor._start_charging = AsyncMock(side_effect=fail_switch)
    executor._restore_curtailment = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 80,
                "solar_power": 7000,
                "load_power": 1000,
                "grid_power": -1000,
            },
            current_price_cents=10,  # paid: free periods use a free-grid session
        )
    )

    assert state.is_charging is expected_is_charging
    assert state.last_decision == expected_decision
    assert executor._restore_curtailment.await_count == expected_restore_count


@pytest.mark.parametrize(
    ("owner_mode", "expected_decision"),
    [
        ("manual_solar_surplus", "external"),
        ("smart_schedule_solar_surplus", "charging"),
    ],
)
def test_smart_schedule_reports_existing_solar_session_owner(
    monkeypatch, owner_mode, expected_decision,
):
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {"owner": "powersync", "owner_mode": owner_mode},
    }
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(
            True, "In planned solar_surplus window (1c)", "solar_surplus",
        )),
    )
    executor = ev_planner.AutoScheduleExecutor(hass, _FakeConfigEntry(), planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=66)
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(vehicle_id=VIN, display_name="Model 3")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[VIN] = state

    asyncio.run(executor._evaluate_vehicle(
        VIN,
        settings,
        {
            "battery_soc": 34, "solar_power": 12500, "load_power": 2200,
            "grid_power": 0, "ev_power": 0,
        },
        current_price_cents=4.4,
    ))

    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()
    assert state.is_charging is True
    assert state.last_decision == expected_decision


@pytest.mark.parametrize(
    (
        "schedule_vehicle_id",
        "resolved_vehicle_id",
        "owner_mode",
        "expected_stop_count",
    ),
    (
        (VIN, VIN, "smart_schedule_solar_surplus", 0),
        ("1", "ble_tesla_flinn", "smart_schedule_solar_surplus", 0),
        (VIN, VIN, None, 1),
    ),
)
def test_auto_schedule_active_solar_session_delegates_low_surplus_stop(
    monkeypatch,
    schedule_vehicle_id,
    resolved_vehicle_id,
    owner_mode,
    expected_stop_count,
):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 73

    class SolarPlanner:
        async def should_charge_now(self, **kwargs):
            assert kwargs["current_surplus_kw"] == pytest.approx(3.0)
            return True, "planned solar window", "solar_surplus"

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    if owner_mode is not None:
        hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
            resolved_vehicle_id: {
                "owner": "powersync",
                "owner_mode": owner_mode,
            }
        }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SolarPlanner(),
    )
    executor._resolve_vehicle_vin = lambda vehicle_id: resolved_vehicle_id
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=schedule_vehicle_id,
        display_name="Model 3",
        phases=3,
        voltage=230,
        min_charge_amps=5,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=schedule_vehicle_id)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[schedule_vehicle_id] = state

    asyncio.run(
        executor._evaluate_vehicle(
            schedule_vehicle_id,
            settings,
            {
                "battery_soc": 100,
                "solar_power": 7700,
                "load_power": 4700,
                "grid_power": -2970,
            },
            current_price_cents=10,  # paid: free periods use a free-grid session
        )
    )

    assert executor._stop_charging.await_count == expected_stop_count
    assert state.last_decision == (
        "charging"
        if owner_mode == "smart_schedule_solar_surplus"
        else "stopped"
    )


def test_auto_schedule_deadline_uses_vehicle_max_amps(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=24,
        min_charge_amps=5,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(
        executor._start_charging(
            VIN,
            settings,
            state,
            "grid_deadline",
            force_max_rate=True,
        )
    )

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["max_charge_amps"] == 24
    assert params["start_amps"] == 24
    assert "fixed_charge_amps" not in params
    assert params["allow_stale_entity_max_override"] is False


def test_auto_schedule_deadline_preserves_lower_active_tesla_limit(
    monkeypatch,
    fake_actions,
    caplog,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._resolve_effective_charger_capability = AsyncMock(
        return_value={
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 15,
            "max_charge_amps_source": "active_charger",
            "voltage": 230,
            "phases": 1,
        }
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=32,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    with caplog.at_level("WARNING"):
        assert asyncio.run(
            executor._start_charging(
                VIN,
                settings,
                state,
                "grid_deadline",
                force_max_rate=True,
            )
        ) is True

    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    assert params["max_charge_amps"] == 15
    assert params["start_amps"] == 15
    assert "fixed_charge_amps" not in params
    assert "configured for 32A" in caplog.text
    assert "reports a 15A limit" in caplog.text


def test_auto_schedule_deadline_preserves_exact_wall_connector_override(
    monkeypatch,
    fake_actions,
):
    """Deadline mode must retain the guarded stale BLE max override."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._resolve_effective_charger_capability = AsyncMock(
        return_value={
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_wall_connector_vehicle",
            "voltage": 230,
            "phases": 1,
            "allow_stale_entity_max_override": True,
            "prefer_vin_scoped_current_control": True,
        }
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=32,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    assert asyncio.run(
        executor._start_charging(
            VIN,
            settings,
            state,
            "grid_deadline",
            force_max_rate=True,
        )
    ) is True

    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    assert params["configured_max_charge_amps"] == 32
    assert params["max_charge_amps"] == 32
    assert params["start_amps"] == 32
    assert "fixed_charge_amps" not in params
    assert params["allow_stale_entity_max_override"] is True
    assert params["prefer_vin_scoped_current_control"] is True


def test_auto_schedule_unconfirmed_tesla_start_replans_and_uses_backoff(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(vehicle_id=VIN, display_name="Model 3")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = object()
    state.current_window = object()

    assert asyncio.run(
        executor._start_charging(VIN, settings, state, "grid_deadline")
    ) is False
    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    assert params["require_physical_start_confirmation"] is True
    assert state.is_charging is False
    assert state.current_plan is None
    assert state.current_window is None
    assert executor._start_failure_state[VIN][0] == 1

    assert asyncio.run(
        executor._start_charging(VIN, settings, state, "grid_deadline")
    ) is False
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1


@pytest.mark.parametrize("reason,counted", [
    ("boost already owns this loadpoint", False),
    ("capability_probe already owns this loadpoint", False),
    ("Awaiting telemetry confirmation of PowerSync stop", False),
    ("physical start failed", True),
])
def test_auto_schedule_refusal_by_another_powersync_owner_is_not_a_failure(
    monkeypatch, fake_actions, reason, counted,
):
    """Live 2026-12-01: refusals while a Boost owned the car built up an
    8-minute retry wait, so solar charging did not resume when it ended."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: SimpleNamespace(weekday=lambda: 0))
    from power_sync.automations import ev_ownership

    monkeypatch.setattr(ev_ownership, "latest_ev_refusal", lambda *_args: {"reason": reason})
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(), _FakeConfigEntry(), planner=SimpleNamespace())
    settings = ev_planner.AutoScheduleSettings(vehicle_id=VIN, display_name="Model 3")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    assert asyncio.run(executor._start_charging(VIN, settings, state, "grid_deadline")) is False
    assert (VIN in executor._start_failure_state) is counted


def test_auto_schedule_coalesces_same_vehicle_start_but_not_other_vehicle(
    monkeypatch,
    fake_actions,
):
    vin_b = "5YJTEST00000000B2"
    entered = {VIN: asyncio.Event(), vin_b: asyncio.Event()}
    release = asyncio.Event()

    async def pending_start(_hass, _entry, params, context=None):
        entered[params["vehicle_vin"]].set()
        await release.wait()
        return False

    fake_actions._action_start_ev_charging_dynamic = AsyncMock(
        side_effect=pending_start
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings_a = ev_planner.AutoScheduleSettings(vehicle_id=VIN)
    settings_b = ev_planner.AutoScheduleSettings(vehicle_id=vin_b)
    state_a = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state_b = ev_planner.AutoScheduleState(vehicle_id=vin_b)

    async def run_scenario():
        first_a = asyncio.create_task(
            executor._start_charging(
                VIN,
                settings_a,
                state_a,
                "grid_deadline",
            )
        )
        await entered[VIN].wait()

        duplicate_a = await executor._start_charging(
            VIN,
            settings_a,
            state_a,
            "grid_deadline",
        )
        first_b = asyncio.create_task(
            executor._start_charging(
                vin_b,
                settings_b,
                state_b,
                "grid_deadline",
            )
        )
        await entered[vin_b].wait()
        release.set()
        return duplicate_a, await first_a, await first_b

    duplicate_a, first_a, first_b = asyncio.run(run_scenario())

    assert duplicate_a is False
    assert first_a is False
    assert first_b is False
    assert [
        call.args[2]["vehicle_vin"]
        for call in fake_actions._action_start_ev_charging_dynamic.await_args_list
    ] == [VIN, vin_b]


def test_auto_schedule_rate_update_is_blocked_when_vehicle_moved_away(
    monkeypatch,
    fake_actions,
):
    fake_actions._set_vehicle_amps = AsyncMock(return_value=True)

    async def away_location(*args, **kwargs):
        return "remote_charger"

    monkeypatch.setattr(ev_planner, "get_ev_location", away_location)
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=24,
        min_charge_amps=5,
    )

    result = asyncio.run(
        executor._set_vehicle_charge_rate(
            VIN,
            4600,
            settings,
        )
    )

    assert result is False
    fake_actions._set_vehicle_amps.assert_not_awaited()


def test_price_level_stop_uses_vehicle_charger_config(fake_actions):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "generic_ev",
        "charger_type": "generic",
        "charger_switch_entity": "switch.garage_ev",
        "charger_amps_entity": "number.garage_ev_current",
        "charger_status_entity": "sensor.garage_ev_status",
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(
        executor._stop_charging("Price above threshold", vehicle_vin="generic_ev")
    )

    assert result is True
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["charger_amps_entity"] == "number.garage_ev_current"
    assert params["charger_status_entity"] == "sensor.garage_ev_status"
    assert params["stop_untracked"] is True


def test_price_level_stop_blocks_manual_owned_dynamic_stop(fake_actions):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="manual")

    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    result = asyncio.run(executor._stop_charging("Price above threshold", vehicle_vin=VIN))

    assert result is False
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()


def test_price_level_leaves_ownership_lease_session_alone(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {}

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not stop an owned session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {"owner": "powersync", "owner_mode": "manual"}
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert "manual mode owns" in state.last_decision_reason


def test_price_level_zaptec_start_is_blocked_by_manual_owner(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    client = SimpleNamespace(resume_charging=AsyncMock(return_value=True))
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"].update(
        {
            "zaptec_client": client,
            "ev_ownership": {
                "zaptec_standalone": {
                    "owner": "powersync",
                    "owner_mode": "manual",
                }
            },
        }
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())

    result = asyncio.run(
        executor._start_charging(
            "price_level_recovery",
            "cheap price",
            vehicle_vin="zaptec_standalone",
        )
    )

    assert result is False
    client.resume_charging.assert_not_awaited()
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["zaptec_standalone"]
    assert last_command["command"] == "start_price_level_recovery"
    assert last_command["success"] is False
    assert "manual already owns" in last_command["reason"]


def test_price_level_start_respects_manual_stop_hold(fake_actions):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.record_manual_stop_hold(
        hass,
        entry,
        "generic_ev",
        reason="Manual stop from mobile",
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    result = asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "cheap price",
            vehicle_vin="generic_ev",
        )
    )

    assert result is False
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    state = executor._get_or_create_vehicle_state("generic_ev")
    assert state.last_decision == "waiting"
    assert "Manual stop hold active" in state.last_decision_reason


def test_price_level_disabled_does_not_stop_unowned_charging(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {}

    async def disabled_decision(self, vehicle_vin, current_price_cents):
        return False, "Price-level charging is disabled", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("disabled price-level charging must be passive")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        disabled_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(enabled=False), _FakeConfigEntry()
    )
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "disabled"
    assert state.last_decision_reason == "Price-level charging is disabled"


def test_generic_plug_detection_allows_missing_status_entity():
    hass = _FakeHass()
    hass.states = _FakeStates()
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is True


def test_generic_plug_detection_uses_connector_fallback():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "sensor.garage_ev_status": "Available",
        "sensor.evse_status_connector": "Preparing",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is True


def test_generic_plug_detection_blocks_available_without_connector():
    hass = _FakeHass()
    hass.states = _FakeStates({"sensor.garage_ev_status": "Available"})
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is False


@pytest.mark.parametrize("status", ["not_plugged_in", "unplugged"])
def test_generic_plug_detection_blocks_explicit_disconnected_status(status):
    hass = _FakeHass()
    hass.states = _FakeStates({"sensor.garage_ev_status": status})
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is False


def test_sigenergy_plug_detection_wins_before_ocpp_false(monkeypatch):
    hass = _FakeHass()
    hass.states = _FakeStates()
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_enabled": True,
            "ocpp_enabled": True,
        },
    )

    async def sigenergy_plugged(config_entry, hass=None):
        assert config_entry is entry
        return True

    monkeypatch.setattr(
        ev_planner,
        "_read_sigenergy_charger_plugged_state",
        sigenergy_plugged,
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="sigenergy_charger")
    ) is True


def test_sigenergy_plug_detection_can_report_unplugged(monkeypatch):
    hass = _FakeHass()
    hass.states = _FakeStates()
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"sigenergy_charger_enabled": True},
    )

    async def sigenergy_unplugged(config_entry, hass=None):
        return False

    monkeypatch.setattr(
        ev_planner,
        "_read_sigenergy_charger_plugged_state",
        sigenergy_unplugged,
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="sigenergy_charger")
    ) is False


def test_disconnected_sigenergy_does_not_block_any_vehicle_fallback(monkeypatch):
    hass = _FakeHass()
    hass.states = _FakeStates({
        "sensor.garage_ev_status": "Available",
        "sensor.evse_status_connector": "Preparing",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_enabled": True,
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    async def sigenergy_unplugged(config_entry, hass=None):
        return False

    monkeypatch.setattr(
        ev_planner,
        "_read_sigenergy_charger_plugged_state",
        sigenergy_unplugged,
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is True


def test_tesla_ble_plug_detection_ignores_off_charger_switch():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "binary_sensor.ble_slater_status": "off",
        "switch.ble_slater_charger": "off",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "ble_slater",
        },
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="ble_ble_slater")
    ) is False
    assert asyncio.run(
        ev_planner.get_ev_location(hass, entry, vehicle_vin="ble_ble_slater")
    ) == "unknown"


def test_tesla_ble_plug_detection_uses_charge_flap():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "binary_sensor.ble_phoenix_status": "off",
        "switch.ble_phoenix_charger": "off",
        "binary_sensor.ble_phoenix_charge_flap": "on",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "ble_phoenix",
        },
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="ble_ble_phoenix")
    ) is True
    assert asyncio.run(
        ev_planner.get_ev_location(hass, entry, vehicle_vin="ble_ble_phoenix")
    ) == "home"


def test_tesla_ble_disconnected_state_overrides_open_charge_flap():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "binary_sensor.ble_phoenix_status": "on",
        "switch.ble_phoenix_charger": "off",
        "binary_sensor.ble_phoenix_charge_flap": "on",
        "sensor.ble_phoenix_charging_state": "Disconnected",
        "sensor.ble_phoenix_charge_power": "0",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "ble_phoenix",
        },
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(
            hass,
            entry,
            vehicle_vin="ble_ble_phoenix",
        )
    ) is False


def test_enabled_price_level_yields_to_external_high_price_charging(
    monkeypatch, fake_actions
):
    fake_actions._dynamic_ev_state = {}

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def is_charging(*args, **kwargs):
        return True

    stop_charging = AsyncMock(return_value=True)

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", is_charging)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        stop_charging,
    )

    hass = _FakeHass()
    _set_external_policy(hass, VIN)
    entry = _FakeConfigEntry()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    asyncio.run(executor.evaluate_all_vehicles(50))

    stop_charging.assert_not_awaited()
    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "external"
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    assert ev_ownership.get_ev_ownership(hass, entry, VIN)[1]["owner"] == "external"


@pytest.mark.parametrize("tracked_session", (False, True))
def test_enabled_price_level_leaves_away_vehicle_charging_alone(
    monkeypatch, fake_actions, tracked_session
):
    fake_actions._dynamic_ev_state = {}

    async def away(*args, **kwargs):
        return "work"

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not probe or stop an away vehicle")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    state = executor._get_or_create_vehicle_state(VIN)
    state.is_charging = tracked_session
    state.charging_mode = "price_level_opportunity" if tracked_session else ""
    executor.apply_preserve_home_battery = AsyncMock()
    asyncio.run(executor.evaluate_all_vehicles(50))

    assert state.last_decision == "away"
    assert state.last_decision_reason == "Vehicle not at home (location: work)"


@pytest.mark.parametrize(
    ("vehicle_specific", "price"),
    [
        (False, 5),
        (False, 25),
        (True, 5),
        (True, 25),
    ],
)
def test_price_level_enforces_native_home_battery_minimum(
    monkeypatch, vehicle_specific, price
):
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        AsyncMock(return_value=50),
    )

    hass = _FakeHass(
        price_settings={
            "recovery_soc": 40,
            "recovery_price_cents": 30,
            "opportunity_price_cents": 10,
            "home_battery_minimum": 20,
        }
    )
    hass.data["power_sync"]["entry-1"]["battery_energy_coordinator"] = (
        SimpleNamespace(data={"battery_level": 10})
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())

    if vehicle_specific:
        decision = asyncio.run(
            executor.get_charging_decision_for_vehicle(VIN, price)
        )
    else:
        decision = asyncio.run(executor.get_charging_decision(price))

    assert decision == (
        False,
        "Home battery 10% < 20% minimum",
        "",
    )


def test_price_level_native_home_battery_blocks_sigenergy_charger_start(monkeypatch):
    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        AsyncMock(return_value=50),
    )

    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"sigenergy_charger_enabled": True},
    )
    hass = _FakeHass(
        price_settings={
            "recovery_soc": 40,
            "recovery_price_cents": 30,
            "opportunity_price_cents": 10,
            "home_battery_minimum": 20,
        }
    )
    hass.data["power_sync"]["entry-1"]["battery_energy_coordinator"] = (
        SimpleNamespace(data={"battery_level": 10})
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._start_charging = AsyncMock()

    results = asyncio.run(executor.evaluate_all_vehicles(5))

    assert results["sigenergy_charger"] == (
        False,
        "Home battery 10% < 20% minimum",
        "",
    )
    executor._start_charging.assert_not_awaited()


def test_price_level_prefers_active_native_battery_over_legacy_sources():
    hass = _FakeHass(states={"sensor.sigenergy_battery_soc": "90"})
    hass.data["power_sync"]["entry-1"].update(
        {
            "battery_energy_coordinator": SimpleNamespace(
                data={"battery_level": 10}
            ),
            "tesla_coordinator": SimpleNamespace(data={"battery_level": 80}),
        }
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())

    assert asyncio.run(executor._get_home_battery_soc()) == 10


@pytest.mark.parametrize(
    "value",
    [None, True, "unknown", "unavailable", "nan", float("inf"), -1, 101],
)
def test_price_level_ignores_invalid_home_battery_soc(value):
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["battery_energy_coordinator"] = (
        SimpleNamespace(data={"battery_level": value})
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())

    assert asyncio.run(executor._get_home_battery_soc()) is None


def test_unknown_soc_uses_recovery_price_fallback(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def unknown_soc(self, vehicle_vin=None):
        return None

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        unknown_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(25))

    assert should_charge is True
    assert mode == "price_level_recovery"
    assert "EV SOC unknown" in reason
    assert executor._state.last_decision == "wants_charge"


def test_full_soc_blocks_price_level_opportunity(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def full_soc(self, vehicle_vin=None):
        return 100

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        full_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(1))

    assert should_charge is False
    assert mode == ""
    assert "already full" in reason
    assert executor._state.last_decision == "waiting"


def test_unknown_vehicle_soc_uses_recovery_price_fallback(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def unknown_soc(self, vehicle_vin=None):
        return None

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        unknown_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(
        executor.get_charging_decision_for_vehicle(VIN, 25)
    )

    state = executor._get_or_create_vehicle_state(VIN)
    assert should_charge is True
    assert mode == "price_level_recovery"
    assert "EV SOC unknown" in reason
    assert state.last_decision == "wants_charge"


def _mixed_ble_config_entry():
    return SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_garage_ble_gateway",
        },
    )


def test_price_level_pairs_all_fleet_ble_aliases_and_preserves_partial_mapping(
    fake_actions,
):
    fleet_a = "5YJTEST0000000001"
    fleet_b = "5YJTEST0000000002"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_gateway,driveway_gateway",
            "tesla_ble_vehicle_mapping": (
                f"{fleet_a}=driveway_gateway,{fleet_b}=garage_gateway"
            ),
        },
    )
    vehicles = [
        {"vin": fleet_a, "source": "fleet_api"},
        {"vin": fleet_b, "source": "fleet_api"},
        {"vin": "ble_garage_gateway", "source": "tesla_ble"},
        {"vin": "ble_driveway_gateway", "source": "tesla_ble"},
    ]

    assert ev_planner._paired_ble_aliases_for_fleet_vins(
        _FakeHass(), entry, vehicles
    ) == {"ble_garage_gateway", "ble_driveway_gateway"}
    assert ev_planner._paired_ble_aliases_for_fleet_vins(
        _FakeHass(),
        entry,
        vehicles[:2] + [vehicles[2]],
    ) == {"ble_garage_gateway", "ble_driveway_gateway"}


def test_mixed_tesla_ble_unknown_soc_does_not_recovery_start_duplicate(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 59
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 5,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(7.8))

    assert results[VIN] == (False, "EV 59% >= 30%, price 7.8c > 5c", "")
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


def test_mixed_tesla_ble_unknown_soc_uses_duplicate_guard_above_recovery_price(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 49
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 5,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(34.3))

    assert results[VIN] == (False, "EV 49% >= 30%, price 34.3c > 5c", "")
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


def test_mixed_tesla_ble_unknown_soc_does_not_opportunity_start_duplicate(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 59
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 5,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(4.0))

    assert results[VIN] == (
        True,
        "Opportunity: EV 59%, price 4.0c <= 5c",
        "price_level_opportunity",
    )
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_vin"] == VIN


def test_mixed_tesla_ble_unknown_soc_does_not_stop_real_vehicle_after_start(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 20
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner,
        "is_ev_actively_charging",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(10.7))

    assert results[VIN] == (
        True,
        "Recovery: EV 20% < 30%, price 10.7c <= 30c",
        "price_level_recovery",
    )
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_vin"] == VIN
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_planner.is_ev_actively_charging.assert_not_awaited()


def test_full_vehicle_soc_blocks_price_level_opportunity(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def full_soc(self, vehicle_vin=None):
        return 100

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        full_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(
        executor.get_charging_decision_for_vehicle(VIN, 1)
    )

    state = executor._get_or_create_vehicle_state(VIN)
    assert should_charge is False
    assert mode == ""
    assert "already full" in reason
    assert state.last_decision == "waiting"


def test_price_level_generic_soc_uses_fallback_sensor():
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_soc_entity": "sensor.primary_ev_soc",
            "generic_charger_soc_entity_2": "sensor.fallback_ev_soc",
        },
    )
    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            states={
                "sensor.primary_ev_soc": "unknown",
                "sensor.fallback_ev_soc": "68",
            },
            entries=[entry],
        ),
        entry,
    )

    assert asyncio.run(executor._get_ev_soc()) == 68


@pytest.mark.parametrize("primary,expected", [("36", 36), ("unknown", 68), ("nan", 68), ("120", 68), ("0", 0)])
def test_ocpp_uses_shared_ev_soc_without_generic_control(primary, expected):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True,
        "generic_charger_enabled": False,
        "generic_charger_soc_entity": "sensor.car_soc",
        "generic_charger_soc_entity_2": "sensor.backup_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": primary, "sensor.backup_soc": "68"}, entries=[entry])
    hass.entity_registry.entities = {"status": SimpleNamespace(
        platform="ocpp", entity_id="sensor.beny_status_connector",
    )}
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    auto = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    assert asyncio.run(price._get_ev_soc("ocpp_beny")) == expected
    assert asyncio.run(auto._get_vehicle_soc("ocpp_beny")) == expected
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, "ocpp_beny")) == expected


def test_ocpp_session_limit_does_not_create_a_second_charger():
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_enabled": False,
        "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={
        "sensor.car_soc": "52.6", "sensor.charger_soc": "unknown",
        "sensor.charger_status_connector": "Charging",
        "number.charger_session_current_limit": "24",
    }, entries=[entry])
    hass.entity_registry.entities = {
        key: SimpleNamespace(platform="ocpp", entity_id=key)
        for key in ("sensor.charger_status_connector", "sensor.charger_soc",
                    "number.charger_session_current_limit")
    }
    assert ev_planner._resolve_ocpp_charger_id(hass) == "charger"
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    assert asyncio.run(price._get_ev_soc("ocpp_charger")) == 52.6
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, "ocpp_charger")) == 52.6


def test_ocpp_projection_ignores_disabled_generic_profile(monkeypatch):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_enabled": False,
        "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "52.6"}, entries=[entry])
    hass.entity_registry.entities = {"status": SimpleNamespace(
        platform="ocpp", entity_id="sensor.charger_status_connector",
    )}
    old = {"vehicle_id": "generic_ev", "charger_type": "generic"}
    store = hass.data["power_sync"]["entry-1"]["automation_store"]
    store._data["vehicle_charging_configs"] = [old]
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    soc = AsyncMock(return_value=52.6)
    monkeypatch.setattr(executor, "_get_ev_soc", soc)
    snapshots = asyncio.run(executor.collect_projection_snapshots())
    assert [row.vehicle_id for row in snapshots] == ["ocpp_charger"]
    soc.assert_awaited_once_with("ocpp_charger")
    assert store._data["vehicle_charging_configs"] == [old]
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("vehicle_id", ["ocpp_beny", "ocpp_charger", "_default", None])
def test_ocpp_soc_native_precedes_configured_and_never_reads_tesla(vehicle_id):
    from power_sync.automations.generic_charger_soc import resolve_ocpp_charger_soc
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={
        "sensor.car_soc": "41", "sensor.beny_soc": "92.5",
        "sensor.tesla_charge_level": "99",
    }, entries=[entry])
    hass.entity_registry.entities = {
        key: SimpleNamespace(platform="ocpp", entity_id=key)
        for key in ("sensor.beny_status_connector", "sensor.beny_soc")
    }
    assert resolve_ocpp_charger_soc(hass, entry, vehicle_id) == 92.5
    for executor, method in (
        (ev_planner.PriceLevelChargingExecutor(hass, entry), "_get_ev_soc"),
        (ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace()), "_get_vehicle_soc"),
    ):
        assert asyncio.run(getattr(executor, method)(vehicle_id)) == 92.5
    hass.states._states["sensor.beny_soc"].state = "unavailable"
    assert resolve_ocpp_charger_soc(hass, entry, vehicle_id) == 41
    hass.states._states["sensor.car_soc"].state = "unavailable"
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, vehicle_id)) is None


@pytest.mark.parametrize("variant", ["second_charger", "generic_enabled", "wrong_charger", "disabled", "wrong_unit"])
def test_ocpp_shared_soc_rejects_ambiguous_or_unusable_source(variant):
    from power_sync.automations.generic_charger_soc import resolve_ocpp_charger_soc
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "71", "sensor.tesla_charge_level": "99"}, entries=[entry])
    hass.entity_registry.entities = {"one": SimpleNamespace(platform="ocpp", entity_id="sensor.beny_status_connector")}
    requested = "ocpp_beny"
    if variant == "second_charger":
        hass.entity_registry.entities["two"] = SimpleNamespace(platform="ocpp", entity_id="sensor.offline_charger_status")
    elif variant == "generic_enabled":
        entry.options["generic_charger_enabled"] = True
    elif variant == "wrong_charger":
        requested = "ocpp_other"
    elif variant == "disabled":
        entry.options["ocpp_enabled"] = False
    elif variant == "wrong_unit":
        hass.states._states["sensor.car_soc"].attributes["unit_of_measurement"] = "kWh"
    assert resolve_ocpp_charger_soc(hass, entry, requested) is None
    auto = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    assert asyncio.run(auto._get_vehicle_soc(requested)) is None
    assert auto._cached_soc == {}
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    assert asyncio.run(price._get_ev_soc(requested)) is None
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, requested)) is None


def test_two_ocpp_chargers_keep_their_native_soc_and_ignore_global_fallback():
    from power_sync.automations.generic_charger_soc import resolve_ocpp_charger_soc
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "71", "sensor.one_soc": "20", "sensor.two_soc": "80"}, entries=[entry])
    hass.entity_registry.entities = {
        key: SimpleNamespace(platform="ocpp", entity_id=key)
        for key in ("sensor.one_soc", "sensor.two_soc")
    }
    assert resolve_ocpp_charger_soc(hass, entry, "ocpp_one") == 20
    assert resolve_ocpp_charger_soc(hass, entry, "ocpp_two") == 80
    assert resolve_ocpp_charger_soc(hass, entry, "ocpp_charger") is None
    hass.states._states["sensor.two_soc"].state = "unknown"
    assert resolve_ocpp_charger_soc(hass, entry, "ocpp_two") is None


def test_ocpp_builtin_server_uses_existing_sensor_without_generic_control():
    from power_sync.automations.generic_charger_soc import resolve_ocpp_charger_soc
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "71"}, entries=[entry])
    hass.data["power_sync"]["entry-1"]["ocpp_server"] = SimpleNamespace(charge_points={"beny": SimpleNamespace()})
    assert resolve_ocpp_charger_soc(hass, entry, "ocpp_beny") == 71


@pytest.mark.parametrize("already_charging", [False, True])
def test_ocpp_smart_schedule_clears_plan_without_soc(monkeypatch, already_charging):
    # Keep the car at home and plugged in, so only the car level is missing.
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={"ocpp_enabled": True})
    hass = _FakeHass(entries=[entry])
    hass.entity_registry.entities = {"status": SimpleNamespace(platform="ocpp", entity_id="sensor.beny_status")}
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id="ocpp_beny", charger_type="ocpp")
    state = executor.get_state("ocpp_beny")
    state.current_plan = SimpleNamespace(windows=[SimpleNamespace()])
    state.is_charging = already_charging
    asyncio.run(executor._evaluate_vehicle("ocpp_beny", settings, {}, 5))
    if already_charging:
        # Phase 2: a running charge rides out the gap before the plan is
        # cleared and the car stopped.
        assert state.current_plan is not None
        executor._stop_charging.assert_not_awaited()
        assert "ev_soc" in state.missing_data["_missing_data_since"]
        _expire(state.missing_data, "ev_soc")
        asyncio.run(executor._evaluate_vehicle("ocpp_beny", settings, {}, 5))
    assert state.current_plan is None
    assert state.last_decision == "soc_unavailable"
    executor._start_charging.assert_not_awaited()
    assert executor._stop_charging.await_count == int(already_charging)


def test_explicit_tesla_does_not_use_ocpp_or_generic_car_sensor():
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_enabled": True,
        "generic_charger_soc_entity": "sensor.other_car_soc",
    })
    hass = _FakeHass(states={"sensor.other_car_soc": "99"}, entries=[entry])
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, "5YJTEST0000000001")) is None


@pytest.mark.parametrize("backend", ["hacs", "builtin"])
def test_ocpp_soc_reaches_canonical_loadpoint_projection(backend):
    import ast
    from power_sync import const
    from power_sync.automations.loadpoint_status import build_loadpoint_status
    path = ROOT / "__init__.py"
    tree = ast.parse(path.read_text())
    method = next(
        item for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "EVLoadpointStatusView"
        for item in node.body if isinstance(item, ast.AsyncFunctionDef) and item.name == "_async_build_response"
    )
    body = method.body[1].body
    start = next(i for i, node in enumerate(body) if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ocpp_server" for t in node.targets))
    stop = next(i for i, node in enumerate(body) if isinstance(node, ast.If) and isinstance(node.test, ast.Compare) and isinstance(node.test.left, ast.Name) and node.test.left.id == "observed_vehicle_sink")
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "64", "sensor.beny_status_connector": "Charging", "sensor.beny_current_power": "2300"}, entries=[entry])
    runtime = hass.data["power_sync"]["entry-1"]
    if backend == "builtin":
        runtime["ocpp_server"] = SimpleNamespace(charge_points={"beny": SimpleNamespace(meter_power_w=2300, active_transaction=True)})
    else:
        hass.entity_registry.entities = {key: SimpleNamespace(platform="ocpp", entity_id=key) for key in ("sensor.beny_status_connector", "sensor.beny_current_power")}
    from power_sync.automations.generic_charger_soc import resolve_ocpp_charger_soc
    observed = []
    namespace = {
        **vars(const), "__package__": "power_sync", "_LOGGER": ev_planner._LOGGER,
        "self": SimpleNamespace(_hass=hass, _config_entry=entry), "entry_data": runtime,
        "opts": entry.options, "observed_vehicles": observed,
        "zaptec_cached": None,
        "resolve_ocpp_charger_soc": resolve_ocpp_charger_soc,
    }
    exec(compile(ast.Module(body=body[start:stop], type_ignores=[]), str(path), "exec"), namespace)
    rows = build_loadpoint_status({}, observed)
    assert len(rows) == 1
    assert rows[0]["soc"] == 64
    assert rows[0]["current_power_kw"] == 2.3


def test_ocpp_schedule_preview_without_executor_uses_shared_source(monkeypatch):
    import ast
    path = ROOT / "__init__.py"
    tree = ast.parse(path.read_text())
    method = next(
        item for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ChargingScheduleView"
        for item in node.body if isinstance(item, ast.AsyncFunctionDef) and item.name == "_get_vehicle_soc"
    )
    namespace = {"__package__": "power_sync", "DOMAIN": "power_sync"}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "64"}, entries=[entry])
    hass.entity_registry.entities = {"status": SimpleNamespace(platform="ocpp", entity_id="sensor.beny_status")}
    monkeypatch.setattr(ev_planner, "_auto_schedule_executor", None)
    view = SimpleNamespace(_hass=hass)
    assert asyncio.run(namespace["_get_vehicle_soc"](view, "ocpp_beny")) == 64
    hass.states._states["sensor.car_soc"].state = "unavailable"
    assert asyncio.run(namespace["_get_vehicle_soc"](view, "ocpp_beny")) is None


def test_price_level_ble_soc_uses_vehicle_specific_charge_level_sensor():
    ble_vin = "ble_garage_garage_ble_gateway"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_garage_ble_gateway",
        },
    )
    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            states={"sensor.garage_garage_ble_gateway_charge_level": "20"},
            entries=[entry],
        ),
        entry,
    )

    assert asyncio.run(executor._get_ev_soc(ble_vin)) == 20


def test_mixed_tesla_ble_known_soc_does_not_start_shared_alias(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_garage_ble_gateway",
        },
    )
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
                "ble_prefix": "garage_garage_ble_gateway",
            },
        ]

    async def known_low_soc_decision(self, vehicle_vin, current_price_cents):
        return (
            True,
            "Recovery: EV 20% < 30%, price 10.7c <= 30c",
            "price_level_recovery",
        )

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        known_low_soc_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    results = asyncio.run(executor.evaluate_all_vehicles(10.7))

    assert results[VIN][0] is True
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_vin"] == VIN


def test_mixed_tesla_ble_known_high_soc_does_not_stop_shared_session(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    entry = _mixed_ble_config_entry()
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {"vin": ble_vin, "name": "Shared BLE", "source": "tesla_ble"},
        ]

    async def divergent_known_soc_decision(self, vehicle_vin, current_price_cents):
        if vehicle_vin == VIN:
            return (
                True,
                "Recovery: EV 20% < 30%, price 10.7c <= 30c",
                "price_level_recovery",
            )
        return False, "EV 80% >= 30%, price 10.7c > 5c", ""

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        divergent_known_soc_decision,
    )
    monkeypatch.setattr(
        ev_planner,
        "is_ev_actively_charging",
        AsyncMock(return_value=True),
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    results = asyncio.run(executor.evaluate_all_vehicles(10.7))

    assert results[VIN][0] is True
    assert results[ble_vin][0] is False
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_planner.is_ev_actively_charging.assert_not_awaited()


def test_mixed_tesla_ble_keeps_second_configured_vehicle_actionable(
    monkeypatch,
    fake_actions,
):
    shared_ble_vin = "ble_garage_gateway"
    second_ble_vin = "ble_driveway_gateway"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_gateway,driveway_gateway",
            "tesla_ble_vehicle_mapping": f"{VIN}=garage_gateway",
        },
    )
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {"vin": shared_ble_vin, "name": "Shared BLE", "source": "tesla_ble"},
            {"vin": second_ble_vin, "name": "Second BLE", "source": "tesla_ble"},
        ]

    async def charge_decision(self, vehicle_vin, current_price_cents):
        return True, "Opportunity: EV 20%, price 4.0c <= 5c", "price_level_opportunity"

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        charge_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    results = asyncio.run(executor.evaluate_all_vehicles(4.0))

    assert results[shared_ble_vin][0] is False
    assert results[VIN][0] is True
    assert results[second_ble_vin][0] is True
    started_vins = {
        call.args[2]["vehicle_vin"]
        for call in fake_actions._action_start_ev_charging_dynamic.await_args_list
    }
    assert started_vins == {VIN, second_ble_vin}


def test_solar_surplus_skips_unplugged_priority_vehicle(monkeypatch):
    plugged_vin = "XP7YGCEL7NB001704"
    unplugged_vin = "5YJTEST0000000301"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return vehicle_vin == plugged_vin

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {
                    "vehicle_id": unplugged_vin,
                    "display_name": "Tesla 2",
                    "priority": 1,
                },
                {
                    "vehicle_id": plugged_vin,
                    "display_name": "Tesla 1",
                    "priority": 2,
                },
            ],
            set(),
            allow_parallel=False,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [plugged_vin]


def _smart_schedule_claiming(vin, *, enabled=True, wants=True, age_seconds=0.0):
    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), planner=None)
    executor._settings[vin] = ev_planner.AutoScheduleSettings(vehicle_id=vin, enabled=enabled, target_soc=70)
    state = ev_planner.AutoScheduleState(vehicle_id=vin)
    state.wants_charge = wants
    state.wants_charge_source = "grid_offpeak"
    state.wants_charge_at = time.monotonic() - age_seconds
    executor._state[vin] = state
    return executor


@pytest.mark.parametrize(
    "enabled, wants, age_seconds, expected",
    [
        (True, True, 0.0, True),
        (True, True, ev_planner.SMART_SCHEDULE_CLAIM_MAX_AGE_SECONDS + 1, False),
        (True, False, 0.0, False),
        (False, True, 0.0, False),
    ],
    ids=["fresh-decision", "stale-decision", "not-charging", "disabled"],
)
def test_smart_schedule_claim_requires_a_fresh_enabled_charge_decision(enabled, wants, age_seconds, expected):
    vin = "5YJTEST0000000001"
    executor = _smart_schedule_claiming(vin, enabled=enabled, wants=wants, age_seconds=age_seconds)
    assert executor.smart_schedule_wants_charge(vin) is expected
    assert executor.smart_schedule_wants_charge("5YJTEST0000000002") is False


def test_solar_surplus_leaves_a_car_smart_schedule_is_charging(monkeypatch, fake_actions):
    """Field case (2026-11-26 10:00, free grid window): standalone Solar Surplus
    claimed the car at 0 A between Smart Schedule start retries. Each takeover
    needed a Stop the sleeping car could not confirm, which then blocked Smart
    Schedule's Start, so the car never charged in the 0c window."""
    smart_vin = "5YJTEST0000000201"
    other_vin = "XP7YGCEL7NB001704"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return True

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    hass = _FakeHass()
    configs = [
        {"vehicle_id": smart_vin, "display_name": "W3RT1E", "priority": 1, "charger_type": "generic"},
        {"vehicle_id": other_vin, "display_name": "Other", "priority": 2, "charger_type": "generic"},
    ]

    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = _smart_schedule_claiming(smart_vin)
    selected = asyncio.run(ev_planner.get_solar_surplus_start_configs(
        hass, _FakeConfigEntry(), configs, set(), allow_parallel=True,
    ))
    assert [config["vehicle_id"] for config in selected] == [other_vin]

    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = _smart_schedule_claiming(smart_vin, wants=False)
    selected = asyncio.run(ev_planner.get_solar_surplus_start_configs(
        hass, _FakeConfigEntry(), configs, set(), allow_parallel=True,
    ))
    assert [config["vehicle_id"] for config in selected] == [smart_vin, other_vin]


def test_solar_ceiling_lookup_ignores_disabled_and_unconfigured_vehicles():
    vin = "5YJTEST0000000001"
    absent_vin = "5YJTEST0000000002"
    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), planner=None)
    settings = ev_planner.AutoScheduleSettings(vehicle_id=vin, enabled=False, target_soc=70)
    executor._settings[vin] = settings

    assert executor.enabled_target_soc(vin) is None
    settings.enabled = True
    assert executor.enabled_target_soc(vin) == 70
    assert executor.enabled_target_soc(absent_vin) is None
    assert list(executor._settings) == [vin]


@pytest.mark.parametrize("at_charge_ceiling", [False, True], ids=["tesla-complete", "soc-ceiling"])
def test_solar_surplus_skips_complete_tesla_before_opening_a_session(
    monkeypatch, fake_actions, at_charge_ceiling,
):
    complete_vin = "5YJTEST0000000301"
    eligible_vin = "XP7YGCEL7NB001704"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return vehicle_vin in {complete_vin, eligible_vin}

    fake_actions._is_vehicle_charge_complete = AsyncMock(
        side_effect=lambda _hass, vin: not at_charge_ceiling and vin == complete_vin
    )
    fake_actions._dynamic_ev_full_soc_reason = AsyncMock(
        side_effect=lambda _hass, _entry, vin, params: (
            "EV reached target 70%" if at_charge_ceiling and vin == complete_vin else None
        )
    )
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {"vehicle_id": complete_vin, "display_name": "Complete", "priority": 1},
                {"vehicle_id": eligible_vin, "display_name": "Ready", "priority": 2},
            ],
            set(),
            allow_parallel=False,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [eligible_vin]


def test_solar_surplus_skips_away_vehicle_even_when_remote_charge_looks_plugged(
    monkeypatch,
):
    away_vin = "5YJTEST0000000301"
    home_vin = "XP7YGCEL7NB001704"
    plugged_checks = []

    async def vehicle_location(_hass, _entry, vehicle_vin=None):
        return "work" if vehicle_vin == away_vin else "home"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        plugged_checks.append(vehicle_vin)
        return True

    monkeypatch.setattr(ev_planner, "get_ev_location", vehicle_location)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {
                    "vehicle_id": away_vin,
                    "display_name": "Remote Tesla",
                    "priority": 1,
                },
                {
                    "vehicle_id": home_vin,
                    "display_name": "Home Tesla",
                    "priority": 2,
                },
            ],
            set(),
            allow_parallel=False,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [home_vin]
    assert plugged_checks == [home_vin]


def test_solar_surplus_configs_honor_enabled_toggle_and_coalesce_paired_ble():
    second_vin = "5YJTEST0000000002"

    class PairedEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha,bridge_beta",
            "tesla_ble_vehicle_mapping": (
                f"{VIN}=bridge_alpha,{second_vin}=bridge_beta"
            ),
        }

    stored = {
        "vehicle_charging_configs": [
            {
                "vehicle_id": VIN,
                "display_name": "Primary EV",
                "solar_charging_enabled": False,
                "priority": 1,
            },
            {
                "vehicle_id": second_vin,
                "display_name": "Secondary EV",
                "solar_charging_enabled": True,
                "priority": 2,
            },
            {
                "vehicle_id": "ble_bridge_alpha",
                "display_name": "Primary bridge",
                "solar_charging_enabled": True,
                "priority": 3,
            },
            {
                "vehicle_id": "ble_bridge_beta",
                "display_name": "Secondary bridge",
                "solar_charging_enabled": True,
                "priority": 4,
            },
        ],
    }
    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(), PairedEntry(), stored,
    )

    assert configs == [
        {
            "vehicle_id": second_vin,
            "display_name": "Secondary EV",
            "solar_charging_enabled": True,
            "priority": 2,
        }
    ]
    # Scheduled Charging and manual sessions still charge the opted-out car.
    everything = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(), PairedEntry(), stored,
        include_solar_disabled=True,
    )
    assert [config["vehicle_id"] for config in everything] == [VIN, second_vin]


def test_ble_only_multi_bridge_solar_configs_drop_stale_vin_profiles():
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        BleOnlyEntry(),
        {
            "vehicle_charging_configs": [
                {
                    "vehicle_id": VIN,
                    "charger_type": "ocpp",
                    "solar_charging_enabled": True,
                },
                {
                    "vehicle_id": "ble_tesla_flinn",
                    "charger_type": "tesla",
                    "solar_charging_enabled": True,
                },
            ],
        },
    )

    assert [config["vehicle_id"] for config in configs] == ["ble_tesla_flinn"]


def test_solar_surplus_config_falls_back_to_unique_tesla_ble_loadpoint():
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        BleOnlyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert configs == [
        {
            "vehicle_id": "ble_tesla_yf88",
            "display_name": "Tesla BLE charger",
            "charger_type": "tesla",
        }
    ]


def test_solar_surplus_config_does_not_guess_between_tesla_ble_loadpoints():
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        BleOnlyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert configs == []


def test_solar_surplus_parallel_selects_only_available_inactive_vehicles(
    monkeypatch,
):
    active_vin = "5YJTEST0000000002"
    unplugged_vin = "5YJ3E1EA7KF000002"
    plugged_vin = "5YJ3E1EA7KF000003"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return vehicle_vin != unplugged_vin

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {"vehicle_id": active_vin, "priority": 1},
                {"vehicle_id": unplugged_vin, "priority": 2},
                {"vehicle_id": plugged_vin, "priority": 3},
            ],
            {active_vin},
            allow_parallel=True,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [plugged_vin]


def test_price_forecast_uses_the_configured_tariff_for_custom_tou(monkeypatch):
    """#371: a fixed-TOU site planned its EV against a generic curve.

    ``get_price_forecast()`` only reached the site's own tariff schedule for
    five provider values. Every other site -- including every WA one, which
    can only be configured as ``other`` -- fell through to a hard-coded
    generic Australian curve, so a 09:00-15:00 super off-peak read as more
    expensive than 06:00, and the car was scheduled before the cheap window.
    """
    perth_tz = timezone(timedelta(hours=8))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 20, 6, 25, tzinfo=perth_tz),
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["tariff_schedule"] = {
        # Synergy EV Add On shape: cheap 09:00-15:00, peak 15:00-21:00.
        "buy_rates": {
            "SUPER_OFF_PEAK": 0.085,
            "ON_PEAK": 0.467,
            "PARTIAL_PEAK": 0.239,
        },
        "sell_rates": {"ALL": 0},
        "tou_periods": {
            "SUPER_OFF_PEAK": {
                "periods": [{"fromHour": 9, "toHour": 15, "toDayOfWeek": 6}]
            },
            "ON_PEAK": {
                "periods": [{"fromHour": 15, "toHour": 21, "toDayOfWeek": 6}]
            },
            "PARTIAL_PEAK": {
                "periods": [
                    {"toHour": 9, "toDayOfWeek": 6},
                    {"fromHour": 21, "toDayOfWeek": 6},
                ]
            },
        },
        "current_season": "Summer",
    }
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "other"}
    forecaster = ev_planner.PriceForecaster(hass, entry)

    forecast = asyncio.run(forecaster.get_price_forecast(hours=10))

    by_hour = {
        datetime.fromisoformat(item.hour).hour: item.import_cents
        for item in forecast
    }
    # The site's own rates, not the generic 15/25/45 c/kWh estimate.
    assert by_hour[6] == 23.9
    assert by_hour[9] == 8.5
    assert by_hour[14] == 8.5
    # And the ordering the planner sorts on is the real one: the super
    # off-peak window is cheaper than now, so the car belongs in it.
    assert min(by_hour.values()) == 8.5
    assert by_hour[9] < by_hour[6]


@pytest.mark.parametrize("unavailable", [None, "gap", "missing_price", "stale", "failed"])
def test_localvolts_forecast_covers_each_remaining_interval(monkeypatch, unavailable):
    adelaide_tz = timezone(timedelta(hours=9, minutes=30))
    now = datetime(2026, 7, 3, 20, 51, tzinfo=adelaide_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide_tz),
        raising=False,
    )
    current, forecast_rows = [], []
    for minute in range(0, 120, 5):
        start = now.replace(minute=0) + timedelta(minutes=minute)
        if unavailable == "gap" and minute == 55:
            continue
        items = current if minute == 50 else forecast_rows
        for channel, price in (
            ("general", {0: -30.0, 50: -2.0, 55: 52.0, 60: -4.0}.get(
                minute, 13.0 if minute < 60 else -1.0
            )),
            ("feedIn", -8.0 if minute == 55 else 3.0),
        ):
            items.append({
                "nemTime": (start + timedelta(minutes=5)).isoformat(),
                "startTime": start.isoformat(),
                "channelType": channel,
                "perKwh": price,
                "price_available": not (
                    unavailable == "missing_price" and minute == 55 and channel == "general"
                ),
            })

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["localvolts_coordinator"] = SimpleNamespace(
        last_update_success=unavailable != "failed",
        data={
            "current": current,
            "forecast": forecast_rows,
            "last_update": now - timedelta(minutes=20 if unavailable == "stale" else 1),
        },
    )
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "localvolts"}
    prices = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(1))

    planner = ev_planner.ChargingPlanner(hass, entry)
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN,
        current_soc=60,
        target_soc=70,
        target_time=now.replace(hour=22, minute=0),
        energy_needed_kwh=5,
        charger_power_kw=6,
        surplus_forecast=[],
        price_forecast=prices,
        max_grid_price_cents=25,
    ))
    if unavailable in {"failed", "stale"}:
        assert prices == []
        assert plan.windows == []
        return
    assert [window.start_time for window in plan.windows] == ["2026-07-03T21:00:00"]
    if unavailable is None:
        this_hour, next_hour = prices
        assert this_hour.hour == "2026-07-03T20:00:00"
        assert this_hour.import_cents == 52.0
        assert this_hour.export_cents == 8.0
    else:
        (next_hour,) = prices
    assert next_hour.hour == "2026-07-03T21:00:00"
    assert next_hour.import_cents == -1.0
    assert next_hour.export_cents == -3.0


def test_epex_price_forecast_uses_real_optimizer_slots_not_generic_tou(monkeypatch):
    """A high current EPEX price must not become a synthetic 15c off-peak."""
    now = datetime(2026, 9, 16, 21, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        data={
            "schedule": {
                "timestamps": [
                    "2026-09-16T21:00:00+00:00",
                    "2026-09-16T21:30:00+00:00",
                    "2026-09-16T22:00:00+00:00",
                ],
                "import_price": [1.9728, 0.15, 0.12],
                "export_price": [0.0, 0.0, 0.0],
            }
        }
    )
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}

    forecast = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))

    assert [item.import_cents for item in forecast] == [197.28, 15.0, 12.0]
    assert all(item.period == "epex" for item in forecast)


def test_epex_without_real_optimizer_coverage_does_not_use_generic_tou():
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}

    forecast = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))

    assert forecast == []


def test_epex_current_price_uses_the_active_optimizer_slot(monkeypatch):
    now = datetime(2026, 9, 16, 21, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        data={
            "schedule": {
                "timestamps": [
                    "2026-09-16T21:00:00+00:00",
                    "2026-09-16T21:30:00+00:00",
                ],
                "import_price": [1.9728, 0.15],
            }
        }
    )
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry

    assert asyncio.run(executor._get_current_price()) == 197.28


def test_epex_cost_optimized_bounds_each_slot_to_real_duration(monkeypatch):
    """A five-minute cheap slot must not be advertised as a one-hour window."""
    now = datetime(2026, 9, 17, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour=f"2026-09-17T18:{minute:02d}:00",
            import_cents=price,
            export_cents=0.0,
            period="epex",
        )
        for minute, price in ((0, 5.0), (5, 100.0), (10, 100.0))
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 9, 17, 20, 0),
            energy_needed_kwh=5.0,
            charger_power_kw=6.0,
            surplus_forecast=[],
            price_forecast=price_forecast,
            max_grid_price_cents=25.0,
        )
    )

    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-09-17T18:00:00", "2026-09-17T18:05:00")
    ]
    assert plan.estimated_grid_kwh == pytest.approx(0.5)
    assert plan.can_meet_target is False
    assert "0.5kWh" in plan.warning


@pytest.mark.parametrize(("strategy", "start_min", "end_min", "energy", "can_meet"), [
    ("solar_preferred", 0, 10, 1.0, False),
    ("time_critical", 10, 60, 5.0, True),
])
def test_epex_departure_windows_fit_real_price_intervals(
    monkeypatch, strategy, start_min, end_min, energy, can_meet,
):
    now = datetime(2026, 9, 17, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    start = now.replace(tzinfo=None)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    prices = [
        ev_planner.PriceForecast(
            (start + timedelta(minutes=minute)).isoformat(),
            5.0 if minute < 10 else 100.0, 0.0, "epex",
        )
        for minute in range(0, 60, 5)
    ]
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id=VIN, current_soc=60, target_soc=70,
        target_time=start + timedelta(hours=1), energy_needed_kwh=5.0,
        charger_power_kw=6.0, surplus_forecast=[], price_forecast=prices,
        **({"max_grid_price_cents": 25.0} if strategy == "solar_preferred" else {}),
    ))

    bounds = [(datetime.fromisoformat(w.start_time), datetime.fromisoformat(w.end_time))
              for w in plan.windows]
    assert bounds == [(start + timedelta(minutes=i), start + timedelta(minutes=i + 5))
                      for i in range(start_min, end_min, 5)]
    assert plan.estimated_grid_kwh == pytest.approx(energy)
    assert plan.can_meet_target is can_meet


@pytest.mark.parametrize("strategy", ["solar_preferred", "time_critical", "cost_optimized"])
def test_native_price_intervals_cross_dst_and_stop_at_departure(monkeypatch, strategy):
    eastern = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 1, 1, 57, tzinfo=eastern, fold=0)
    departure = datetime(2026, 11, 1, 1, 23, tzinfo=eastern, fold=1)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(eastern), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    prices = [
        ev_planner.PriceForecast(start, 20.0, 0.0, "octopus", end)
        for start, end in [
            ("2026-11-01T01:55:00-04:00", "2026-11-01T01:05:00-05:00"),
            ("2026-11-01T01:15:00-05:00", "2026-11-01T01:30:00-05:00"),
        ]
    ]
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id=VIN, current_soc=50, target_soc=70, target_time=departure,
        energy_needed_kwh=10.0, charger_power_kw=6.0,
        surplus_forecast=[], price_forecast=prices,
    ))
    assert [(w.start_time, w.end_time) for w in plan.windows] == [
        (now.isoformat(), "2026-11-01T01:00:00-05:00"),
        ("2026-11-01T01:00:00-05:00", "2026-11-01T01:05:00-05:00"),
        ("2026-11-01T01:15:00-05:00", departure.isoformat()),
    ]
    assert plan.estimated_grid_kwh == pytest.approx(1.6)


@pytest.mark.parametrize("strategy", ["solar_only", "solar_preferred"])
def test_solar_uses_each_native_export_price_and_real_surplus(monkeypatch, strategy):
    now = datetime(2026, 9, 17, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    prices = [
        ev_planner.PriceForecast(start, 100.0, export, "epex", end)
        for start, end, export in [
            ("2026-09-17T12:00:00+00:00", "2026-09-17T12:15:00+00:00", 5.0),
            ("2026-09-17T12:15:00+00:00", "2026-09-17T12:45:00+00:00", 100.0),
        ]
    ]
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id=VIN, current_soc=40, target_soc=80,
        target_time=now.replace(hour=13), energy_needed_kwh=5.0,
        charger_power_kw=7.0, price_forecast=prices,
        surplus_forecast=[ev_planner.SurplusForecast(now.replace(tzinfo=None).isoformat(), 4, 1, 3, 0.9)],
        **({"max_grid_price_cents": 25.0} if strategy == "solar_preferred" else {}),
    ))
    assert [(w.start_time, w.end_time) for w in plan.windows] == [(prices[0].hour, prices[0].end_time)]
    assert plan.estimated_solar_kwh == pytest.approx(0.75)


@pytest.mark.parametrize("strategy", ["cost_optimized", "solar_preferred", "time_critical", "solar_only"])
@pytest.mark.parametrize("other_simultaneous_kw", [0.0, 2.0])
@pytest.mark.parametrize("month, day, minute", [(9, 17, 0), (11, 1, 40)])
def test_planning_shares_only_concurrent_ev_window_power(
    monkeypatch, strategy, other_simultaneous_kw, month, day, minute,
):
    eastern = ZoneInfo("America/New_York")
    start = datetime(2026, month, day, 1, minute, tzinfo=eastern, fold=0)
    utc_start = start.astimezone(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: start)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(eastern), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry(), grid_capacity_kw=6.0)
    executor = ev_planner.AutoScheduleExecutor(planner.hass, planner.config_entry, planner)
    def stamp(minutes):
        return (utc_start + timedelta(minutes=minutes)).astimezone(eastern).isoformat()
    def reserve(vehicle, windows):
        executor._settings[vehicle] = SimpleNamespace(enabled=True)
        selected = [SimpleNamespace(start_time=stamp(a), end_time=stamp(b), estimated_power_kw=power,
                                    source="grid_offpeak")
                    for a, b, power in windows]
        executor._state[vehicle] = SimpleNamespace(last_decision="charging", current_plan=SimpleNamespace(windows=selected))

    # Equal adjacent 3 kW windows from one car, then a disjoint later window.
    # A duplicate overlapping record for the same physical car also cannot add a second draw.
    reserve("car-a", [(0, 15, 3), (15, 30, 3), (25, 31, 2), (45, 55, 3)])
    if other_simultaneous_kw:
        reserve("car-c", [(10, 20, other_simultaneous_kw)])
    reservations = executor._other_planned_ev_power_schedule("car-b")
    # Reservation boundaries fall inside one tariff interval, including across DST.
    prices = [ev_planner.PriceForecast(stamp(0), 20.0, 0.0, "octopus", stamp(60))]
    surplus = [ev_planner.SurplusForecast(stamp(minute), 6, 0, 6, 1) for minute in (0, 20)]
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id="car-b", current_soc=20, target_soc=80,
        target_time=datetime.fromisoformat(stamp(60)), energy_needed_kwh=10.0,
        charger_power_kw=6.0, price_forecast=prices, minimum_charging_power_kw=1.0,
        surplus_forecast=surplus if strategy == "solar_only" else [],
        reserved_ev_power_schedule=reservations,
    ))

    draws = []
    for minute in range(60):
        at = utc_start + timedelta(minutes=minute, seconds=30)
        draws.append(sum(w.estimated_power_kw for w in plan.windows
                         if datetime.fromisoformat(w.start_time) <= at < datetime.fromisoformat(w.end_time)))
    expected = [6.0 - (3 if minute < 30 or 45 <= minute < 55 else 2 if minute == 30 else 0)
                - (other_simultaneous_kw if 10 <= minute < 20 else 0) for minute in range(60)]
    assert draws == pytest.approx(expected)
    assert plan.estimated_grid_kwh + plan.estimated_solar_kwh == pytest.approx(sum(expected) / 60)


def test_other_car_home_battery_window_reserves_no_site_power():
    """Another car on the home battery takes neither site import nor solar."""
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    executor = ev_planner.AutoScheduleExecutor(planner.hass, planner.config_entry, planner)
    executor._settings["car-a"] = SimpleNamespace(enabled=True)
    executor._state["car-a"] = SimpleNamespace(
        last_decision="charging",
        current_plan=SimpleNamespace(windows=[
            SimpleNamespace(
                start_time="2026-08-19T05:00:00+10:00", end_time="2026-08-19T06:00:00+10:00",
                estimated_power_kw=4.83, source="home_battery",
            ),
            SimpleNamespace(
                start_time="2026-08-19T06:00:00+10:00", end_time="2026-08-19T07:00:00+10:00",
                estimated_power_kw=7.0, source="grid_offpeak",
            ),
        ]),
    )

    reservations = executor._other_planned_ev_power_schedule("car-b")

    brisbane_tz = timezone(timedelta(hours=10))
    assert reservations.power_at(datetime(2026, 8, 19, 5, 30, tzinfo=brisbane_tz)) == 0
    assert reservations.power_at(datetime(2026, 8, 19, 6, 30, tzinfo=brisbane_tz)) == 7.0


@pytest.mark.parametrize("strategy", ["cost_optimized", "solar_preferred", "time_critical"])
@pytest.mark.parametrize("start_min, end_min, expected", [(30, 60, [(0, 30)]), (15, 45, [(0, 15), (45, 60)])])
def test_native_grid_plan_observes_actual_demand_window(
    monkeypatch, strategy, start_min, end_min, expected,
):
    from test_demand_charge_coordinator import _coordinator_module

    brisbane = ZoneInfo("Australia/Brisbane")
    start = datetime(2026, 11, 16, 16, tzinfo=brisbane)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: start)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(brisbane), raising=False)
    def at(minutes):
        return start + timedelta(minutes=minutes)
    hass = _FakeHass()
    with monkeypatch.context() as isolated:
        demand = _coordinator_module(isolated).DemandChargeCoordinator(
            hass, SimpleNamespace(), enabled=True, days="Weekdays Only",
            start_time=at(start_min).strftime("%H:%M"), end_time=at(end_min).strftime("%H:%M"),
        )
    hass.data["power_sync"]["entry-1"]["demand_charge_coordinator"] = demand
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry(), grid_capacity_kw=6.0)
    assert planner._is_grid_charging_blocked_at(at(start_min).astimezone(timezone.utc))
    assert not planner._is_grid_charging_blocked_at(at(end_min).astimezone(timezone.utc))
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id=VIN, current_soc=20, target_soc=90, target_time=at(60),
        energy_needed_kwh=6.0, charger_power_kw=6.0, surplus_forecast=[],
        price_forecast=[ev_planner.PriceForecast(at(0).isoformat(), 10, 0, "epex", at(60).isoformat())],
    ))
    assert [(w.start_time, w.end_time) for w in plan.windows] == [
        (at(a).isoformat(), at(b).isoformat()) for a, b in expected
    ]
    assert plan.estimated_grid_kwh == pytest.approx(3)
    assert plan.can_meet_target is False


@pytest.mark.parametrize("strategy", ["solar_only", "solar_preferred", "cost_optimized", "time_critical"])
def test_unaligned_native_price_rechecks_hourly_solar(monkeypatch, strategy):
    zone = ZoneInfo("Asia/Kathmandu")
    start = datetime(2026, 9, 17, 16, 45, tzinfo=zone)
    end = start + timedelta(hours=1)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: start)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(zone), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry(), grid_capacity_kw=6)
    prices = [ev_planner.PriceForecast(start.astimezone(timezone.utc).isoformat(), 100, 0, "epex",
                                       end.astimezone(timezone.utc).isoformat())]
    solar = [ev_planner.SurplusForecast(start.replace(minute=0).isoformat(), 6, 0, 6, 1),
             ev_planner.SurplusForecast(end.replace(minute=0).isoformat(), 0, 0, 0, 1)]
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id=VIN, current_soc=20, target_soc=90, target_time=end,
        energy_needed_kwh=6.0, charger_power_kw=6.0, surplus_forecast=solar,
        price_forecast=prices,
        **({"max_grid_price_cents": 25} if strategy in {"solar_preferred", "cost_optimized"} else {}),
    ))
    assert plan.estimated_solar_kwh == pytest.approx(1.5)
    assert plan.estimated_grid_kwh == pytest.approx(4.5 if strategy == "time_critical" else 0)


@pytest.mark.parametrize("demand_blocked", [False, True])
def test_time_critical_uses_permitted_grid_when_another_ev_consumes_solar(monkeypatch, demand_blocked):
    now = datetime(2026, 9, 17, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry(), grid_capacity_kw=10)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda _when: demand_blocked)
    hour = now.replace(tzinfo=None).isoformat()
    plan = asyncio.run(planner._plan_time_critical(
        VIN, 20, 80, now + timedelta(hours=1), 4.0, 6.0,
        [ev_planner.SurplusForecast(hour, 2, 0, 2, 1)],
        [ev_planner.PriceForecast(hour, 10, 0, "shoulder")],
        reserved_ev_power_schedule={hour: 2.0},
    ))
    assert plan.can_meet_target is (not demand_blocked)
    assert plan.estimated_solar_kwh == 0
    assert plan.estimated_grid_kwh == pytest.approx(0 if demand_blocked else 4)
    if not demand_blocked:
        assert [(w.start_time, w.end_time, w.source) for w in plan.windows] == [
            ("2026-09-17T16:20:00", "2026-09-17T17:00:00", "grid_shoulder")
        ]


def test_epex_cost_optimized_accumulates_distinct_final_slots(monkeypatch):
    """Distinct five-minute slots may meet a small target without overlap."""
    now = datetime(2026, 9, 17, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour=f"2026-09-17T18:{minute:02d}:00",
            import_cents=5.0,
            export_cents=0.0,
            period="epex",
        )
        for minute in (0, 5)
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 9, 17, 20, 0),
            energy_needed_kwh=0.8,
            charger_power_kw=6.0,
            surplus_forecast=[],
            price_forecast=price_forecast,
            max_grid_price_cents=25.0,
        )
    )

    # Paid grid before a departure fills the latest equal-price slot first.
    assert sorted((window.start_time, window.end_time) for window in plan.windows) == [
        ("2026-09-17T18:00:00", "2026-09-17T18:03:00"),
        ("2026-09-17T18:05:00", "2026-09-17T18:10:00"),
    ]
    assert plan.estimated_grid_kwh == pytest.approx(0.8)
    assert plan.can_meet_target is True


@pytest.fixture
def scheduled_reconciliation(monkeypatch, fake_actions):
    from power_sync.automations import ev_ownership as ownership
    hass, entry = _FakeHass(), _FakeConfigEntry()
    vins = ["XP7YHCEL7TB811704", "5YJTEST0000000301"]
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["scheduled_charging"] = {
        "enabled": True, "start_time": "12:00", "end_time": "14:00",
        "max_price_cents": 80, "preserve_home_battery": True,
    }
    fake_actions._dynamic_ev_state = {"entry-1": {}}
    for vin in vins:
        ownership.claim_ev_ownership(hass, entry, vin, owner_mode="solar_surplus")
        fake_actions._dynamic_ev_state["entry-1"][vin] = {
            "active": True, "params": {"owner_mode": "solar_surplus", "dynamic_mode": "solar_surplus"},
        }
    failed = set()
    async def start(_hass, _entry, params, context=None):
        vin = params["vehicle_id"]
        if vin in failed:
            return False
        ownership.claim_ev_ownership(hass, entry, vin, owner_mode=params["owner_mode"])
        fake_actions._dynamic_ev_state["entry-1"][vin] = {
            "active": True, "params": dict(params),
        }
        return True
    async def stop(_hass, _entry, params):
        vin = params["vehicle_id"]
        assert ownership.get_active_ev_owner_mode(hass, entry, vin) == "scheduled"
        ownership.release_ev_ownership(hass, entry, vin)
        fake_actions._dynamic_ev_state["entry-1"].pop(vin, None)
        return True
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(side_effect=start)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(side_effect=stop)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": v} for v in vins]))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 12, tzinfo=timezone.utc))
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    monkeypatch.setattr(ev_planner, "_scheduled_charging_executor", scheduled)
    monkeypatch.setattr(ev_planner, "_price_level_executor", None)
    return SimpleNamespace(hass=hass, entry=entry, vins=vins, failed=failed, scheduled=scheduled,
                           coordinator=coordinator, actions=fake_actions, ownership=ownership)


@pytest.fixture
def stopped_scheduled_session(monkeypatch, scheduled_reconciliation):
    """One scheduled Tesla owner whose fresh telemetry says it is stopped."""
    f = scheduled_reconciliation
    vin = f.vins[0]
    for existing_vin in f.vins:
        f.ownership.release_ev_ownership(f.hass, f.entry, existing_vin)
    f.actions._dynamic_ev_state["entry-1"].clear()

    f.ownership.claim_ev_ownership(f.hass, f.entry, vin, owner_mode="scheduled")
    original_state = {
        "active": True,
        "session_id": "scheduled-session-before-stop",
        "current_amps": 32,
        "target_amps": 32,
        "charging_started": True,
        "params": {
            "vehicle_id": vin,
            "vehicle_vin": vin,
            "charger_type": "tesla",
            "charger_power_entity": f"sensor.{vin}_charger_power",
            "owner_mode": "scheduled",
            "dynamic_mode": "battery_target",
        },
    }
    f.actions._dynamic_ev_state["entry-1"][vin] = original_state
    observed_at = datetime.now(timezone.utc)
    f.hass.states._states.update({
        f"sensor.{vin}_charging_state": SimpleNamespace(
            entity_id=f"sensor.{vin}_charging_state",
            state="Stopped",
            last_updated=observed_at,
            attributes={},
        ),
        f"sensor.{vin}_charge_current": SimpleNamespace(
            entity_id=f"sensor.{vin}_charge_current",
            state="0",
            last_updated=observed_at,
            attributes={"unit_of_measurement": "A"},
        ),
        f"sensor.{vin}_charger_power": SimpleNamespace(
            entity_id=f"sensor.{vin}_charger_power",
            state="0",
            last_updated=observed_at,
            attributes={"unit_of_measurement": "kW"},
        ),
    })
    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": vin}]),
    )
    monkeypatch.setattr(
        ev_planner,
        "is_ev_actively_charging",
        AsyncMock(return_value=False),
    )
    return SimpleNamespace(**vars(f), vin=vin, original_state=original_state)


@pytest.mark.parametrize("recovery_succeeds", [True, False])
def test_scheduled_owner_with_fresh_stopped_telemetry_retries_start(
    stopped_scheduled_session,
    recovery_succeeds,
):
    f = stopped_scheduled_session
    vin = f.vin
    stopped = f.hass.states.get(f"sensor.{vin}_charging_state")
    current = f.hass.states.get(f"sensor.{vin}_charge_current")
    power = f.hass.states.get(f"sensor.{vin}_charger_power")
    observed_at = datetime.now(timezone.utc)

    async def release_stopped(_hass, _entry, vehicle_vin):
        assert vehicle_vin == vin
        assert stopped.state.lower() == "stopped"
        assert float(current.state) == 0
        assert float(power.state) == 0
        assert (observed_at - stopped.last_updated).total_seconds() < 5
        assert (observed_at - current.last_updated).total_seconds() < 5
        assert (observed_at - power.last_updated).total_seconds() < 5
        if not recovery_succeeds:
            return False

        params = {
            "vehicle_id": vin,
            "stop_charging": False,
            "_expected_state": f.original_state,
        }
        released = await f.actions._action_stop_ev_charging_dynamic(
            f.hass,
            f.entry,
            params,
        )
        return released

    f.actions._release_stopped_scheduled_tesla = AsyncMock(
        side_effect=release_stopped
    )

    asyncio.run(f.coordinator.evaluate({}, 10))

    f.actions._release_stopped_scheduled_tesla.assert_awaited_once_with(
        f.hass,
        f.entry,
        vin,
    )
    if recovery_succeeds:
        f.actions._action_stop_ev_charging_dynamic.assert_awaited_once()
        stop_params = f.actions._action_stop_ev_charging_dynamic.await_args.args[2]
        assert stop_params["stop_charging"] is False
        f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
        assert vin not in f.actions._dynamic_ev_state.get("entry-1", {})
        assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, vin) is None

        f.hass.data["power_sync"]["entry-1"]["force_charge_state"] = {"active": True}
        asyncio.run(f.coordinator.evaluate({}, 10))
        f.actions._release_stopped_scheduled_tesla.assert_awaited_once()
        f.actions._action_start_ev_charging_dynamic.assert_not_awaited()

        f.hass.data["power_sync"]["entry-1"]["force_charge_state"] = {"active": False}
        asyncio.run(f.coordinator.evaluate({}, 10))
        f.actions._action_start_ev_charging_dynamic.assert_awaited_once()
        start_params = f.actions._action_start_ev_charging_dynamic.await_args.args[2]
        assert start_params["vehicle_id"] == vin
        assert start_params["vehicle_vin"] == vin
        assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, vin) == "scheduled"
        assert f.actions._dynamic_ev_state["entry-1"][vin] is not f.original_state
    else:
        f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
        f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
        assert f.actions._dynamic_ev_state["entry-1"][vin] is f.original_state
        assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, vin) == "scheduled"


def test_scheduled_releases_a_completed_tesla_without_restarting_it(stopped_scheduled_session):
    """Ticket 183: a car that finished at its own limit is released, not restarted."""
    f = stopped_scheduled_session
    vin = f.vin

    async def release_completed(_hass, _entry, vehicle_vin):
        return await f.actions._action_stop_ev_charging_dynamic(
            f.hass, f.entry,
            {"vehicle_id": vehicle_vin, "stop_charging": False, "_expected_state": f.original_state},
        )

    f.actions._release_stopped_scheduled_tesla = AsyncMock(side_effect=release_completed)
    f.actions._scheduled_tesla_charge_complete = AsyncMock(return_value=True)

    asyncio.run(f.coordinator.evaluate({}, 10))
    assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, vin) is None

    for _ in range(2):
        asyncio.run(f.coordinator.evaluate({}, 10))
        view = f.scheduled.get_state()
        assert view["vehicle_results"][vin]["reason"] == "Vehicle reports charge complete"
        assert view["is_charging"] is False
        assert view["preserve_home_battery_active"] is False
    f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, vin) is None

    # Raising the limit clears Complete; Scheduled may start again.
    f.actions._scheduled_tesla_charge_complete = AsyncMock(return_value=False)
    asyncio.run(f.coordinator.evaluate({}, 10))
    f.actions._action_start_ev_charging_dynamic.assert_awaited_once()


def test_scheduled_withheld_tesla_start_keeps_one_controller_without_reporting_charging(
    stopped_scheduled_session,
):
    f = stopped_scheduled_session
    state = f.original_state
    state.update(charging_started=False, transport_recovery_pending=True)
    for _ in range(2):
        asyncio.run(f.coordinator.evaluate({}, 10))
        view = f.scheduled.get_state()
        assert view["is_charging"] is False
        assert view["last_decision"] == "starting"
        assert view["vehicle_results"][f.vin]["start_pending"] is True
        assert f.coordinator.get_state()["is_charging"] is False
        assert view["preserve_home_battery_active"] is True
        assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, f.vin) == "scheduled"
    f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()

    # The same controller can confirm a subsequent retry.
    state.update(charging_started=True, transport_recovery_pending=False)
    f.actions._release_stopped_scheduled_tesla = AsyncMock(return_value=False)
    asyncio.run(f.coordinator.evaluate({}, 10))
    assert f.scheduled.get_state()["is_charging"] is True
    assert f.coordinator.get_state()["is_charging"] is True


def test_scheduled_stopped_session_recovery_waits_for_force_charge_to_end(
    stopped_scheduled_session,
):
    f = stopped_scheduled_session
    f.hass.data["power_sync"]["entry-1"]["force_charge_state"] = {"active": True}
    f.actions._release_stopped_scheduled_tesla = AsyncMock(return_value=True)

    asyncio.run(f.coordinator.evaluate({}, 10))

    f.actions._release_stopped_scheduled_tesla.assert_not_awaited()
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert f.actions._dynamic_ev_state["entry-1"][f.vin] is f.original_state
    assert f.ownership.get_active_ev_owner_mode(f.hass, f.entry, f.vin) == "scheduled"


@pytest.mark.parametrize("already_charging", [True, False])
def test_scheduled_reconciliation_acquires_each_surplus_vehicle(monkeypatch, scheduled_reconciliation, already_charging):
    f = scheduled_reconciliation
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(side_effect=lambda *a, **kw: already_charging or kw.get("vehicle_vin") == f.vins[0]))
    for _ in range(3):
        asyncio.run(f.coordinator.evaluate({}, 0))
    assert [f.ownership.get_active_ev_owner_mode(f.hass, f.entry, v) for v in f.vins] == ["scheduled", "scheduled"]
    assert f.actions._action_start_ev_charging_dynamic.await_count == 2
    assert f.coordinator.get_state()["active_modes"] == ["Scheduled"]


def test_scheduled_reconciliation_partial_failure_retries_only_failed_vehicle(scheduled_reconciliation):
    f = scheduled_reconciliation
    f.failed.add(f.vins[1])
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.scheduled.get_state()["is_charging"] is True
    assert f.scheduled.get_state()["last_decision"] == "partial"
    assert f.scheduled.get_state()["vehicle_results"][f.vins[1]]["active"] is False
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is True
    f.failed.clear()
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.actions._action_start_ev_charging_dynamic.await_count == 3
    assert all(v["active"] for v in f.scheduled.get_state()["vehicle_results"].values())


def test_scheduled_reconciliation_rejected_start_is_not_active_and_can_recover(scheduled_reconciliation):
    f = scheduled_reconciliation
    f.failed.update(f.vins)
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["is_charging"] is False
    assert f.coordinator.get_state()["active_modes"] == []
    assert f.scheduled.get_state()["is_charging"] is False
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False
    f.failed.clear()
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["active_modes"] == ["Scheduled"]


@pytest.mark.parametrize("foreign", ["manual", "external", "smart_schedule", "price_level"])
def test_scheduled_reconciliation_preserves_foreign_owner_and_exact_cleanup(monkeypatch, scheduled_reconciliation, foreign):
    f = scheduled_reconciliation
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[1], owner_mode=foreign,
                                  owner="external" if foreign == "external" else "powersync")
    f.actions._dynamic_ev_state["entry-1"][f.vins[1]]["params"]["owner_mode"] = foreign
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.actions._action_start_ev_charging_dynamic.await_count == 1
    assert f.ownership.get_ev_ownership(f.hass, f.entry, f.vins[1])[1]["owner_mode"] == foreign
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 14, tzinfo=timezone.utc))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list] == [f.vins[0]]
    assert f.ownership.get_ev_ownership(f.hass, f.entry, f.vins[1])[1]["owner_mode"] == foreign
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False


def test_scheduled_reconciliation_mixed_price_level_does_not_mask_failed_start(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.failed.update(f.vins)
    price = SimpleNamespace(
        evaluate_all_vehicles=AsyncMock(return_value={"other": (True, "cheap", "opportunity")}),
        _vehicle_states={"other": SimpleNamespace(is_charging=True)},
    )
    monkeypatch.setattr(ev_planner, "_price_level_executor", price)
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["active_modes"] == ["Price-Level"]
    assert f.scheduled.get_state()["is_charging"] is False
    f.failed.clear()
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert set(f.coordinator.get_state()["active_modes"]) == {"Price-Level", "Scheduled"}
    # Price-Level on another vehicle must not leave Scheduled cars running after disable.
    f.hass.data["power_sync"]["entry-1"]["automation_store"]._data["scheduled_charging"]["enabled"] = False
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert {c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list} == set(f.vins)
    assert f.coordinator.get_state()["active_modes"] == ["Price-Level"]


def test_scheduled_reconciliation_paired_alias_only_one_command(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car", "tesla_ble_vehicle_mapping": f.vins[0] + "=car"}
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": "ble_car"}, {"vin": f.vins[0]}]))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_start_ev_charging_dynamic.await_args_list] == [f.vins[0]]


@pytest.mark.parametrize("loss", ["unplugged", "discovery_error", "empty_discovery"])
def test_scheduled_reconciliation_retains_cleanup_after_observation_loss(monkeypatch, scheduled_reconciliation, loss):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    if loss == "unplugged":
        monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(side_effect=lambda *a, **kw: kw.get("vehicle_vin") is None))
    else:
        monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(
            side_effect=RuntimeError("offline") if loss == "discovery_error" else None, return_value=[],
        ))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.scheduled.get_state()["is_charging"] is True
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is True
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 14, tzinfo=timezone.utc))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert {c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list} == set(f.vins)
    assert f.coordinator.get_state()["active_modes"] == []


def test_scheduled_reconciliation_implicitly_paired_alias_only_one_command(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car"}
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": "ble_car"}, {"vin": f.vins[0]}]))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_start_ev_charging_dynamic.await_args_list] == [f.vins[0]]


def test_scheduled_reconciliation_cleanup_blocks_foreign_canonical_alias(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car", "tesla_ble_vehicle_mapping": f.vins[0] + "=car"}
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[0], owner_mode="manual")
    f.ownership.claim_ev_ownership(f.hass, f.entry, "ble_car", owner_mode="scheduled")
    f.actions._dynamic_ev_state["entry-1"]["ble_car"] = {"active": True, "params": {"owner_mode": "scheduled"}}
    f.actions._dynamic_ev_state["entry-1"][f.vins[0]]["params"]["owner_mode"] = "manual"
    f.scheduled._state.is_charging = True
    assert asyncio.run(f.scheduled._stop_charging("window ended")) is True
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert f.scheduled.get_state()["last_decision"] == "released"
    assert f.ownership.get_ev_ownership(f.hass, f.entry, f.vins[0])[1]["owner_mode"] == "manual"


def test_scheduled_reconciliation_failed_teardown_remains_unconfirmed(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    original_stop = f.actions._action_stop_ev_charging_dynamic.side_effect
    async def teardown_then_fail(*args):
        await original_stop(*args)
        return False
    f.actions._action_stop_ev_charging_dynamic.side_effect = teardown_then_fail
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 14, tzinfo=timezone.utc))
    # Probe at the observation boundary, not a fabricated successful command.
    observed = AsyncMock(return_value=False)
    monkeypatch.setattr(f.scheduled, "_pending_stop_observed", observed)
    for _ in range(3):
        asyncio.run(f.coordinator.evaluate({}, 0))
        assert f.scheduled.get_state()["last_decision"] == "stop_failed"
        assert set(f.scheduled.get_state()["pending_stop_vehicle_ids"]) == set(f.vins)
        assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is True
        assert f.coordinator.get_state()["is_charging"] is False
        assert not any(r["active"] for r in f.scheduled.get_state()["vehicle_results"].values())
    assert f.actions._action_stop_ev_charging_dynamic.await_count == 2
    observed.return_value = True
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.scheduled.get_state()["pending_stop_vehicle_ids"] == []
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False
    assert f.actions._action_stop_ev_charging_dynamic.await_count == 2


def test_scheduled_reconciliation_default_owner_remains_ambiguous(scheduled_reconciliation):
    f = scheduled_reconciliation
    f.ownership.claim_ev_ownership(f.hass, f.entry, "_default", owner_mode="scheduled")
    asyncio.run(f.coordinator.evaluate({}, 0))
    f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert asyncio.run(f.scheduled._stop_charging("window ended")) is False
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()


def test_scheduled_reconciliation_pending_stop_foreign_takeover_is_not_stopped(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.scheduled._pending_stops[f.vins[0]] = {"at": datetime.now(timezone.utc), "params": {}}
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[0], owner_mode="manual")
    f.scheduled._preserve_home_battery_active = True
    assert asyncio.run(f.scheduled._stop_charging("disabled")) is True
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert f.scheduled.get_state()["last_decision"] == "released"
    assert f.scheduled.get_state()["pending_stop_vehicle_ids"] == []


@pytest.mark.parametrize("state,fresh,power,available,expected", [
    ("stopped", True, 0, True, True), ("stopped", False, 0, True, False),
    ("charging", True, 0, True, False), ("stopped", True, 1.2, True, False),
    ("stopped", True, 0, False, False),
])
def test_scheduled_pending_stop_observation_contract(monkeypatch, scheduled_reconciliation, state, fresh, power, available, expected):
    f = scheduled_reconciliation
    at = datetime.now(timezone.utc) - timedelta(minutes=1)
    f.actions._get_tesla_charging_state = lambda h, vin, entity: state if vin == f.vins[0] else "charging"
    f.actions._get_tesla_charging_state_changed_at = lambda *a: at + timedelta(seconds=1 if fresh else -1)
    f.actions._datetime_is_after = lambda a, b: a > b
    f.actions._TESLA_NON_CHARGING_STATES = {"stopped", "complete"}
    f.actions._ACTIVE_EV_POWER_EPSILON_KW = 0.05
    f.actions._get_observed_ev_power_reading_kw = AsyncMock(return_value=(power, available))
    assert asyncio.run(f.scheduled._pending_stop_observed(f.vins[0], {"at": at, "params": {}})) is expected
    if state == "stopped" and fresh:
        assert f.actions._get_observed_ev_power_reading_kw.await_args.args[1] == f.vins[0]
        assert f.actions._get_observed_ev_power_reading_kw.await_args.kwargs["allow_wall_connector_fallback"] is False


def test_scheduled_reconciliation_cleanup_uses_actuator_identity_before_discovery(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car"}
    # Downstream action resolves the single Fleet registry VIN despite no
    # Scheduled discovery having run yet. Cleanup must use that same identity.
    f.actions._canonical_dynamic_tesla_vehicle_id = lambda h, e, vin: f.vins[0] if vin == "ble_car" else vin
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[0], owner_mode="manual")
    f.ownership.claim_ev_ownership(f.hass, f.entry, "ble_car", owner_mode="scheduled")
    f.actions._dynamic_ev_state["entry-1"]["ble_car"] = {"active": True, "params": {"owner_mode": "scheduled"}}
    f.actions._dynamic_ev_state["entry-1"][f.vins[0]]["params"]["owner_mode"] = "manual"
    assert f.scheduled._fleet_vins == []
    assert asyncio.run(f.scheduled._stop_charging("disabled")) is True
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert f.scheduled.get_state()["last_decision"] == "released"


def test_scheduled_reconciliation_takeover_during_eligibility_is_not_active(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    async def takeover(*args, **kwargs):
        for vin in f.vins:
            f.ownership.claim_ev_ownership(f.hass, f.entry, vin, owner_mode="manual")
            f.actions._dynamic_ev_state["entry-1"][vin]["params"]["owner_mode"] = "manual"
        return "home"
    monkeypatch.setattr(ev_planner, "get_ev_location", takeover)
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["active_modes"] == []
    assert not any(r["active"] for r in f.scheduled.get_state()["vehicle_results"].values())
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False
    assert f.actions._action_start_ev_charging_dynamic.await_count == 2


def test_scheduled_cleanup_rechecks_alias_owner_after_await(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    first, second = sorted(f.vins)
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car", "tesla_ble_vehicle_mapping": second + "=car"}
    original = f.actions._action_stop_ev_charging_dynamic.side_effect
    async def stop_then_takeover(*args):
        result = await original(*args)
        f.ownership.claim_ev_ownership(f.hass, f.entry, "ble_car", owner_mode="manual")
        return result
    f.actions._action_stop_ev_charging_dynamic.side_effect = stop_then_takeover
    assert asyncio.run(f.scheduled._stop_charging("ended")) is True
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list] == [first]
    assert f.scheduled.get_state()["last_decision"] == "released"
    assert f.ownership.get_ev_ownership(f.hass, f.entry, "ble_car")[1]["owner_mode"] == "manual"


@pytest.mark.parametrize("charger_type,loadpoint", [("generic", "generic_ev"), ("ocpp", "ocpp_garage")])
@pytest.mark.parametrize("guard", ["price", "battery"])
@pytest.mark.parametrize("tracked", [False, True])
def test_price_level_enforces_non_tesla_limits_on_plug_in_charging(
    monkeypatch, fake_actions, charger_type, loadpoint, guard, tracked
):
    """Ticket #99: plug-in auto-start and late cloud starts obey the same limits."""
    hass = _FakeHass(price_settings={"opportunity_price_cents": 18, "home_battery_minimum": 20})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": charger_type == "generic",
        "ocpp_enabled": charger_type == "ocpp", "ocpp_charger_id": "garage",
        "generic_charger_switch_entity": "switch.zeekr_charge",
        "generic_charger_status_entity": "sensor.zeekr_status",
        "generic_charger_power_entity": "sensor.zeekr_power",
    })
    status_id = "sensor.zeekr_status" if charger_type == "generic" else "sensor.garage_status_connector"
    hass.states._states[status_id] = SimpleNamespace(
        entity_id=status_id, state="Charging", attributes={}, last_reported=datetime.now(timezone.utc)
    )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_ev_soc = AsyncMock(return_value=88)
    executor._get_home_battery_soc = AsyncMock(return_value=19 if guard == "battery" else 78)
    executor.apply_preserve_home_battery = AsyncMock()
    executor._start_charging = AsyncMock()
    executor._get_or_create_vehicle_state(loadpoint).is_charging = tracked
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    results = asyncio.run(executor.evaluate_all_vehicles(5 if guard == "battery" else 28))

    assert results[loadpoint][0] is False
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    params = fake_actions._action_stop_ev_charging_dynamic.call_args.args[2]
    assert params["vehicle_id"] == loadpoint
    assert params["charger_type"] == charger_type
    if charger_type == "generic":
        assert params["charger_switch_entity"] == "switch.zeekr_charge"
    executor._start_charging.assert_not_awaited()


@pytest.mark.parametrize("charger_type,loadpoint", [("generic", "generic_ev"), ("ocpp", "ocpp_garage")])
@pytest.mark.parametrize("evidence,expected_stop", [("power", True), ("status", True), ("stale", False), ("other", False), ("switch", False), ("unknown", False)])
def test_price_level_untracked_stop_requires_current_exact_charger_evidence(
    monkeypatch, fake_actions, charger_type, loadpoint, evidence, expected_stop
):
    hass = _FakeHass()
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": charger_type == "generic", "ocpp_enabled": charger_type == "ocpp",
        "ocpp_charger_id": "garage", "generic_charger_switch_entity": "switch.zeekr_charge",
        "generic_charger_status_entity": "sensor.zeekr_status", "generic_charger_power_entity": "sensor.zeekr_power",
    })
    status = "sensor.zeekr_status" if charger_type == "generic" else "sensor.garage_status_connector"
    power = "sensor.zeekr_power" if charger_type == "generic" else "sensor.garage_current_power"
    if evidence == "other":
        status, power = "sensor.other_status_connector", "sensor.other_current_power"
    observed_at = datetime.now(timezone.utc) - timedelta(minutes=10 if evidence == "stale" else 0)
    for entity_id, value in [(status, "Charging" if evidence in ("status", "stale", "other") else "unknown"),
                             (power, "2.3" if evidence == "power" else "0"),
                             ("switch.zeekr_charge", "on")]:
        hass.states._states[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=value, attributes={"unit_of_measurement": "kW"}, last_reported=observed_at
        )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, "Price above threshold", ""))
    executor.apply_preserve_home_battery = AsyncMock()
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(28))

    assert fake_actions._action_stop_ev_charging_dynamic.await_count == int(expected_stop)


@pytest.mark.parametrize("charger_type,loadpoint", [("generic", "generic_ev"), ("ocpp", "ocpp_garage")])
@pytest.mark.parametrize("owner", ["yield", "manual", "smart_schedule", "solar_surplus", "away", "unplugged", "disabled"])
def test_price_level_untracked_non_tesla_charge_preserves_ownership_and_scope(
    monkeypatch, fake_actions, charger_type, loadpoint, owner
):
    hass = _FakeHass()
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": charger_type == "generic", "ocpp_enabled": charger_type == "ocpp",
        "ocpp_charger_id": "garage", "generic_charger_switch_entity": "switch.zeekr_charge",
        "generic_charger_status_entity": "sensor.zeekr_status",
    })
    status = "sensor.zeekr_status" if charger_type == "generic" else "sensor.garage_status_connector"
    hass.states._states[status] = SimpleNamespace(
        entity_id=status, state="Charging", attributes={}, last_reported=datetime.now(timezone.utc)
    )
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    if owner == "yield":
        _set_external_policy(hass, loadpoint, policy="yield")
    elif owner not in ("away", "unplugged", "disabled"):
        ownership.claim_ev_ownership(hass, entry, loadpoint, owner_mode=owner)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._state.last_decision = owner if owner in ("away", "unplugged") else "waiting"
    reason = "Price-level charging is disabled" if owner == "disabled" else "Price above threshold"
    executor.get_charging_decision = AsyncMock(return_value=(False, reason, ""))
    executor.apply_preserve_home_battery = AsyncMock()
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(28))

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    if owner == "yield":
        assert ownership.get_ev_ownership(hass, entry, loadpoint)[1]["owner"] == "external"
        assert executor._get_or_create_vehicle_state(loadpoint).last_decision == "external"


@pytest.mark.parametrize("charger_type,loadpoint", [("generic", "generic_ev"), ("ocpp", "ocpp_garage")])
def test_price_level_yields_eligible_untracked_non_tesla_charge(monkeypatch, fake_actions, charger_type, loadpoint):
    hass = _FakeHass()
    _set_external_policy(hass, loadpoint, policy="yield")
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": charger_type == "generic", "ocpp_enabled": charger_type == "ocpp",
        "ocpp_charger_id": "garage", "generic_charger_status_entity": "sensor.zeekr_status",
    })
    status = "sensor.zeekr_status" if charger_type == "generic" else "sensor.garage_status_connector"
    hass.states._states[status] = SimpleNamespace(entity_id=status, state="Charging", attributes={}, last_reported=datetime.now(timezone.utc))
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(True, "Cheap price", "price_level_opportunity"))
    executor.apply_preserve_home_battery = AsyncMock()
    executor._start_charging = AsyncMock()
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(5))

    executor._start_charging.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert executor._get_or_create_vehicle_state(loadpoint).last_decision == "external"


@pytest.mark.parametrize("disabled", [False, True])
def test_price_level_cancels_pending_generic_start_when_price_becomes_ineligible(monkeypatch, fake_actions, disabled):
    hass = _FakeHass()
    pending = {"cancelled": False}
    hass.data["power_sync"]["entry-1"]["_pending_generic_ev_starts"] = {"generic_ev": pending}
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={"generic_charger_enabled": True})
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    reason = "Price-level charging is disabled" if disabled else "Price above threshold"
    executor.get_charging_decision = AsyncMock(return_value=(False, reason, ""))
    executor.apply_preserve_home_battery = AsyncMock()
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(28))

    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    assert fake_actions._action_stop_ev_charging_dynamic.call_args.args[2]["vehicle_id"] == "generic_ev"


@pytest.mark.parametrize("charger_type,loadpoint", [("generic", "generic_ev"), ("ocpp", "ocpp_garage")])
@pytest.mark.parametrize("should_charge", [False, True])
def test_price_level_preserves_unique_default_profile_hands_off_policy(
    monkeypatch, fake_actions, charger_type, loadpoint, should_charge
):
    """A legacy anonymous profile must keep its explicitly saved hands-off policy."""
    hass = _FakeHass()
    _set_external_policy(hass, "_default", policy="yield")
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["vehicle_charging_configs"][0]["charger_type"] = charger_type
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": charger_type == "generic", "ocpp_enabled": charger_type == "ocpp",
        "ocpp_charger_id": "garage", "generic_charger_status_entity": "sensor.zeekr_status",
    })
    status = "sensor.zeekr_status" if charger_type == "generic" else "sensor.garage_status_connector"
    hass.states._states[status] = SimpleNamespace(entity_id=status, state="Charging", attributes={}, last_reported=datetime.now(timezone.utc))
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(should_charge, "Price policy", "price_level_opportunity" if should_charge else ""))
    executor.apply_preserve_home_battery = AsyncMock()
    executor._start_charging = AsyncMock()
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(5 if should_charge else 28))

    executor._start_charging.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert executor._get_or_create_vehicle_state(loadpoint).last_decision == "external"


@pytest.mark.parametrize("observation,expected_preserve", [
    ("manual_stop", False), ("vehicle_full", False), ("zero_power", False),
    ("charging", True), ("positive_power", True), ("stale", True),
    ("missing", True), ("unknown", True), ("pending_start", True),
    ("pending_stop", True),
])
def test_generic_price_level_preserve_follows_current_charge_readback(
    monkeypatch, fake_actions, observation, expected_preserve,
):
    """Ticket #441: a retained price-level session must not strand the battery hold."""
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_status_entity": "sensor.garage_status",
        "generic_charger_power_entity": "sensor.garage_power",
    })
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    observed_at = datetime.now(timezone.utc) - timedelta(
        minutes=10 if observation == "stale" else 0
    )
    if observation != "missing":
        for entity_id, value in [
            ("sensor.garage_status", "Charging" if observation == "charging" else
             "Complete" if observation == "vehicle_full" else
             "unknown" if observation in ("unknown", "zero_power") else "Connected"),
            ("sensor.garage_power", "3.5" if observation == "positive_power" else
             "unknown" if observation == "unknown" else "0"),
        ]:
            hass.states._states[entity_id] = SimpleNamespace(
                entity_id=entity_id, state=value,
                attributes={"unit_of_measurement": "kW"}, last_reported=observed_at,
            )
    if observation == "manual_stop":
        from power_sync.automations.ev_ownership import record_manual_stop_hold
        record_manual_stop_hold(hass, entry, "generic_ev")

    # The armed dynamic session still holds the Price-Level lease.
    importlib.import_module("power_sync.automations.ev_ownership").claim_ev_ownership(
        hass, entry, "generic_ev", owner_mode="price_level_opportunity",
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("generic_ev")
    state.is_charging = True
    state.charging_mode = "price_level_opportunity"
    state.start_pending = observation == "pending_start"
    state.stop_pending = observation == "pending_stop"
    executor._set_preserve_home_battery_intent("charging")
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "Cheap price", "price_level_opportunity")
    )
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(5))

    preserve = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve["active"] is expected_preserve
    assert state.is_charging is True  # Retain logical session/paused-controller ownership.
    assert state.charging_mode == "price_level_opportunity"
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()

    # Cheap prices must not relatch the hold on the next periodic evaluation.
    asyncio.run(executor.evaluate_all_vehicles(5))
    assert preserve["active"] is expected_preserve
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()


@pytest.mark.parametrize("scenario", [
    "unplugged_unowned", "away_unowned", "demand_window_solar_surplus",
    "cheap_solar_surplus", "owned_by_price_level", "pending_start",
])
def test_generic_price_level_retires_session_it_no_longer_owns(
    monkeypatch, fake_actions, scenario,
):
    """Ticket #481: unplug cleanup or another owner must not strand the hold.

    Template charger entities go stale while the car is idle, so stale
    readback alone keeps the hold. Only a lost Price-Level lease retires it.
    """
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_status_entity": "sensor.garage_status",
        "generic_charger_power_entity": "sensor.garage_power",
    })
    stale = datetime.now(timezone.utc) - timedelta(minutes=10)
    for entity_id, value in [("sensor.garage_status", "Stopped"), ("sensor.garage_power", "0")]:
        hass.states._states[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=value,
            attributes={"unit_of_measurement": "kW"}, last_reported=stale,
        )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    owner = {
        "demand_window_solar_surplus": "solar_surplus",
        "cheap_solar_surplus": "solar_surplus",
        "owned_by_price_level": "price_level_opportunity",
    }.get(scenario)
    if owner:
        ownership.claim_ev_ownership(hass, entry, "generic_ev", owner_mode=owner)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("generic_ev")
    state.is_charging = True
    state.charging_mode = "price_level_opportunity"
    state.start_pending = scenario == "pending_start"
    executor._set_preserve_home_battery_intent("charging")
    if scenario in ("unplugged_unowned", "away_unowned"):
        executor._state.last_decision = "unplugged" if scenario == "unplugged_unowned" else "away"
        decision = (False, "Vehicle not plugged in", "")
    elif scenario == "demand_window_solar_surplus":
        decision = (False, "In demand peak period - grid charging blocked", "")
    else:
        decision = (True, "Opportunity: price 6c <= 10c", "price_level_opportunity")
    executor.get_charging_decision = AsyncMock(return_value=decision)
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock(return_value=False)
    executor._has_current_non_tesla_charge = lambda loadpoint_id: False

    for _ in range(2):
        asyncio.run(executor.evaluate_all_vehicles(6))

    preserve = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    retained = scenario in ("owned_by_price_level", "pending_start")
    assert preserve["active"] is retained
    assert state.is_charging is retained
    # Never retry a stop that the current owner refuses.
    executor._stop_charging.assert_not_awaited()
    if scenario == "cheap_solar_surplus":
        # Normal arbitration may start again; the stale flag no longer blocks it.
        executor._start_charging.assert_awaited()
    elif scenario != "pending_start":
        executor._start_charging.assert_not_awaited()


@pytest.mark.parametrize("source", ["price_level_charging", "scheduled_charging"])
def test_generic_stopped_price_level_preserve_retains_scheduled_intent(
    monkeypatch, fake_actions, source,
):
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_status_entity": "sensor.garage_status",
    })
    hass.states._states["sensor.garage_status"] = SimpleNamespace(
        entity_id="sensor.garage_status", state="Complete", attributes={},
        last_reported=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda:
                        SimpleNamespace(_preserve_home_battery_active=True))
    importlib.import_module("power_sync.automations.ev_ownership").claim_ev_ownership(
        hass, entry, "generic_ev", owner_mode="price_level_opportunity",
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_or_create_vehicle_state("generic_ev").is_charging = True
    executor._set_preserve_home_battery_intent("charging")
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["source"] = source
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "Cheap price", "price_level_opportunity")
    )

    asyncio.run(executor.evaluate_all_vehicles(5))

    preserve = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve["active"] is True
    assert preserve["source"] == "scheduled_charging"


@pytest.mark.parametrize("status,power,age,expected", [
    ("Connected", "3.5", 0, True),  # Positive power overrides a stopped status.
    ("Charging", "0", 0, True),    # Positive status overrides zero power.
    ("Complete", "unknown", 0, False),
    ("Connected", "0", -60, None),  # Future timestamps are not current evidence.
    ("mystery", "NaN", 0, None),
    ("unknown", "-1", 0, None),
])
def test_generic_price_level_readback_is_conservative(status, power, age, expected):
    hass = _FakeHass()
    for entity_id, value in [("sensor.status", status), ("sensor.power", power)]:
        hass.states._states[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=value, attributes={"unit_of_measurement": "kW"},
            last_reported=datetime.now(timezone.utc) - timedelta(seconds=age),
        )
    assert ev_planner._generic_charger_charge_state(hass, {
        "charger_status_entity": "sensor.status", "charger_power_entity": "sensor.power",
    }) is expected


@pytest.mark.parametrize("observation,expected_preserve", [
    ("disconnected", False), ("connected", True), ("charging", True),
    ("positive_power", True), ("discharging", True),
    ("missing_power", True), ("invalid_power", True),
    ("stale", True), ("future", True), ("missing", True), ("unknown", True),
    ("missing_timestamp", True),
    ("pending_start", True), ("pending_stop", True), ("evdc", True),
    ("replugged", True),
])
def test_sigenergy_unplugged_price_level_releases_only_confirmed_ev_ac_hold(
    monkeypatch, fake_actions, observation, expected_preserve,
):
    """Ticket #448: unplugging must not preserve an old EVAC battery hold."""
    hass = _FakeHass(price_settings={
        "preserve_home_battery": True, "recovery_price_cents": 20,
        "opportunity_price_cents": 15,
    })
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac",
    })
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "_read_sigenergy_charger_plugged_state",
                        AsyncMock(return_value=observation == "replugged"))
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    entry_data = hass.data["power_sync"]["entry-1"]
    if observation != "missing":
        entry_data["observed_sigenergy_charger_state"] = SimpleNamespace(
            charger_type="evdc" if observation == "evdc" else "evac",
            status="unknown" if observation == "unknown" else "a1_a2",
            is_connected=observation == "connected",
            is_charging=observation == "charging",
            is_discharging=observation == "discharging",
            power_kw=(3.5 if observation == "positive_power" else
                      None if observation == "missing_power" else
                      float("nan") if observation == "invalid_power" else 0.0),
        )
        entry_data["observed_sigenergy_charger_state_at"] = (
            datetime.now(timezone.utc) - timedelta(
                minutes=10 if observation == "stale" else
                -1 if observation == "future" else 0,
            )
        )
        if observation == "missing_timestamp":
            entry_data.pop("observed_sigenergy_charger_state_at")
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_home_battery_soc = AsyncMock(return_value=82)
    executor._get_ev_soc = AsyncMock(return_value=50)
    state = executor._get_or_create_vehicle_state("sigenergy_charger")
    state.is_charging = True
    state.charging_mode = "price_level_opportunity"
    state.start_pending = observation == "pending_start"
    state.stop_pending = observation == "pending_stop"
    executor._set_preserve_home_battery_intent("Previously charging at cheap price")
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()

    for _ in range(2):
        decisions = asyncio.run(executor.evaluate_all_vehicles(
            5 if observation == "replugged" else 45
        ))
        if observation == "replugged":
            assert decisions["sigenergy_charger"][0] is True
        else:
            assert decisions["sigenergy_charger"] == (False, "Vehicle not plugged in", "")
        assert entry_data["scheduled_ev_preserve_state"]["active"] is expected_preserve
        assert state.last_decision == ("charging" if observation == "replugged" else "unplugged")
        assert state.is_charging is True  # Preserve the logical session's ownership.
        assert state.charging_mode == "price_level_opportunity"
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()

    if observation == "disconnected":
        # Another EV mode's valid hold must survive either shared-state source.
        monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda:
                            SimpleNamespace(_preserve_home_battery_active=True))
        for source in ("price_level_charging", "scheduled_charging"):
            entry_data["scheduled_ev_preserve_state"].update(active=True, source=source)
            asyncio.run(executor.evaluate_all_vehicles(45))
            assert entry_data["scheduled_ev_preserve_state"]["active"] is True
            assert entry_data["scheduled_ev_preserve_state"]["source"] == "scheduled_charging"


@pytest.mark.parametrize(("status", "power_kw", "expected"), [
    ("a1_a2", 0.0, True),
    ("b1", 0.0, False),
    ("a1_a2", 1.0, False),
    ("a1_a2", None, False),
    (None, None, False),
])
def test_sigenergy_evac_unplug_confirmation_requires_explicit_readback(
    status, power_kw, expected,
):
    observation = None if status is None else SimpleNamespace(
        charger_type="evac", status=status, power_kw=power_kw,
        is_connected=status != "a1_a2", is_charging=False, is_discharging=False,
    )
    assert ev_planner._is_disconnected_sigenergy_evac(observation) is expected


def test_sigenergy_price_level_restarts_for_next_ev_after_unplug_cleanup(
    monkeypatch, fake_actions,
):
    hass = _FakeHass(price_settings={
        "recovery_soc": 0,
        "recovery_price_cents": 1,
        "opportunity_price_cents": 1,
    })
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    })
    loadpoint_id = "sigenergy_charger"
    entry_data = hass.data["power_sync"][entry.entry_id]
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    plugged = AsyncMock(return_value=False)
    monkeypatch.setattr(ev_planner, "_read_sigenergy_charger_plugged_state", plugged)
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_ev_soc = AsyncMock(return_value=None)
    # A Sigenergy site reports its home battery; an unknown level blocks a start.
    executor._get_home_battery_soc = AsyncMock(return_value=60.0)
    state = executor._get_or_create_vehicle_state(loadpoint_id)
    state.is_charging = True
    state.charging_mode = "price_level_opportunity"
    sessions = fake_actions._dynamic_ev_state.setdefault(entry.entry_id, {})
    sessions[loadpoint_id] = {
        "active": True,
        "params": {"owner_mode": "price_level_opportunity"},
    }
    entry_data["observed_sigenergy_charger_state"] = SimpleNamespace(
        charger_type="evac", status="a1_a2", power_kw=0,
        is_connected=False, is_charging=False, is_discharging=False,
    )
    entry_data["observed_sigenergy_charger_state_at"] = datetime.now(timezone.utc)

    asyncio.run(executor.evaluate_all_vehicles(0))
    assert state.is_charging
    # The next EV can connect before another evaluation sees an unplugged EVSE.
    del sessions[loadpoint_id]
    executor.reconcile_evac_unplug(loadpoint_id)
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()

    plugged.return_value = True
    entry_data["observed_sigenergy_charger_state"] = SimpleNamespace(
        charger_type="evac", status="b1", power_kw=0,
        is_connected=True, is_charging=False, is_discharging=False,
    )
    result = asyncio.run(executor.evaluate_all_vehicles(0))
    assert result[loadpoint_id][0]
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    assert fake_actions._action_start_ev_charging_dynamic.await_args.args[2]["vehicle_id"] == loadpoint_id
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()


@pytest.mark.parametrize("provider", ["epex", "octopus", "localvolts"])
def test_standalone_scheduled_uses_only_current_selected_retail_interval(monkeypatch, provider):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass, entry = _scheduled_price_hass(None), _FakeConfigEntry()
    entry.options = {"electricity_provider": provider}
    runtime = hass.data["power_sync"][entry.entry_id]
    def row(minute, price):
        return {"channelType": "general", "perKwh": price,
                "startTime": now.replace(minute=minute).isoformat(),
                "endTime": now.replace(minute=minute+5).isoformat()}
    expired, current, future = row(0, 99), row(5, 5), row(15, -10)
    feed = SimpleNamespace(last_update_success=True, data={
        "current": [expired, current], "forecast": [future], "last_update": now,
    })
    runtime[f"{provider}_coordinator"] = feed
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
    assert asyncio.run(scheduled.get_charging_decision(None))[0]
    assert asyncio.run(smart._get_current_price()) == 5
    feed.data["current"] = [expired, future]
    assert not asyncio.run(scheduled.get_charging_decision(None))[0]
    assert asyncio.run(smart._get_current_price()) is None
    feed.data["current"] = [current]
    feed.last_update_success = False
    assert not asyncio.run(scheduled.get_charging_decision(None))[0]


def test_standalone_epex_preserves_interval_bounds_and_selected_sensor(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex", "epex_region": "BE"}
    runtime = hass.data["power_sync"][entry.entry_id]
    a, b, c, d = [now.replace(minute=n).isoformat() for n in (0, 15, 30, 45)]
    runtime["epex_coordinator"] = SimpleNamespace(last_update_success=True, data={
        "current": [{"channelType":"general", "startTime":a, "endTime":b, "perKwh":8}],
        "forecast": [{"channelType":"general", "startTime":c, "endTime":d, "perKwh":23}],
    })
    forecaster = ev_planner.PriceForecaster(hass, entry)
    forecast = asyncio.run(forecaster.get_price_forecast(hours=1))
    assert [x.import_cents for x in forecast] == [8, 23]
    start = now.replace(minute=0, tzinfo=None)
    assert ev_planner._forecast_interval_end(forecast, 0, start) == start + timedelta(minutes=15)
    assert ev_planner._forecast_interval_end(forecast, 1, start+timedelta(minutes=30)) == start+timedelta(minutes=45)
    entry.options["epex_import_price_entity"] = "sensor.retail"
    assert not asyncio.run(forecaster.get_price_forecast(hours=1))
    hass.states._states["sensor.retail"] = SimpleNamespace(state="0.31", attributes={
        "unit_of_measurement":"EUR/kWh", "price_values":{a:0.31, b:0.17, c:0.20},
    })
    assert [round(x.import_cents) for x in asyncio.run(forecaster.get_price_forecast(hours=1))] == [31, 17, 20]


@pytest.mark.parametrize(("unit", "expected"), [
    ("SEK/kWh", [258, 260, 251]),
    ("öre/kWh", [2.58, 2.6, 2.51]),
    ("SEK/MWh", None),
])
def test_epex_sensor_in_non_euro_currency_feeds_ev_prices(monkeypatch, unit, expected):
    # Ticket 477: the optimizer used a SEK/kWh EPEX sensor while every EV
    # mode logged "price=unknown" because only EUR/ct units were accepted.
    now = datetime(2026, 11, 29, 10, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex", "epex_region": "SE3",
                     "epex_import_price_entity": "sensor.powersync_import_price_forecast"}
    a, b, c = [now.replace(minute=n).isoformat() for n in (0, 15, 30)]
    hass.states._states["sensor.powersync_import_price_forecast"] = SimpleNamespace(
        state="2.58", attributes={"unit_of_measurement": unit, "currency": "SEK",
                                  "price_values": {a: 2.58, b: 2.60, c: 2.51}})
    forecast = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(hours=1))
    live = ev_pricing.get_ev_control_import_price(hass, entry)
    if expected is None:
        assert not forecast and live is None
        return
    assert [round(x.import_cents, 2) for x in forecast] == expected
    assert round(live, 2) == expected[0]


@pytest.mark.parametrize("site_key", [
    "esy_sunhome_coordinator", "custom_energy_coordinator", "amber_smartshift_coordinator", None,
])
def test_standalone_ev_tick_runs_disabled_cleanup_and_supplies_retail_price(monkeypatch, site_key):
    import ast
    import logging

    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime["epex_coordinator"] = SimpleNamespace(last_update_success=True, data={"current": [{
        "channelType": "general", "perKwh": 5, "startTime": now.replace(minute=0).isoformat(),
        "endTime": now.replace(minute=15).isoformat(),
    }]})
    if site_key:
        runtime[site_key] = SimpleNamespace(last_update_success=True, data={
            "battery_level": 80, "load_power": 2, "solar_power": 5, "battery_power": 0, "grid_power": -3,
        })
    # Use the production control-side selection and validation with isolated HA modules.
    live_status = importlib.import_module("power_sync.automations.live_status")
    fake_actions = types.ModuleType("power_sync.automations.actions")
    fake_actions.EV_LIVE_STATUS_COORDINATOR_KEYS = live_status.SITE_LIVE_STATUS_COORDINATOR_KEYS
    fake_actions._coordinator_has_normalized_ev_live_data = (
        lambda coordinator: live_status.coordinator_snapshot_is_usable(coordinator, now)
    )
    monkeypatch.setitem(sys.modules, fake_actions.__name__, fake_actions)
    auto = ev_planner.AutoScheduleExecutor(hass, entry, None)
    auto.update_settings(VIN, {"enabled": False})
    auto.get_state(VIN).is_charging = True
    auto._stop_charging = AsyncMock(return_value=True)
    auto._retry_curtailment_restoration = AsyncMock()
    auto._save_cached_soc_if_needed = AsyncMock()
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: auto)
    combined = SimpleNamespace(evaluate=AsyncMock())
    monkeypatch.setattr(ev_planner, "get_ev_charging_coordinator", lambda: combined)
    tick = next(n for n in ast.walk(ast.parse((ROOT / "__init__.py").read_text()))
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "auto_evaluate_automations")
    namespace = {"__package__": "power_sync", "entry": entry, "hass": hass, "DOMAIN": "power_sync",
                 "_LOGGER": logging.getLogger(__name__),
                 "automation_engine": SimpleNamespace(async_evaluate_all=AsyncMock(return_value=0))}
    exec(compile(ast.Module(body=[tick], type_ignores=[]), "<timer>", "exec"), namespace)
    asyncio.run(namespace["auto_evaluate_automations"](now))
    auto._stop_charging.assert_awaited_once()
    live, price = combined.evaluate.await_args.args
    assert price == 5
    assert live.get("load_power") == (2000 if site_key else None)


def test_epex_disabled_optimizer_cache_cannot_authorize_ev_or_hide_new_source(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    runtime = hass.data["power_sync"][entry.entry_id]
    a, b, c = [now.replace(minute=n).isoformat() for n in (5, 10, 15)]
    runtime["optimization_coordinator"] = SimpleNamespace(enabled=False, data={"schedule": {
        "timestamps": [a, b], "import_price": [0, 0], "export_price": [0, 0],
    }})
    forecaster = ev_planner.PriceForecaster(hass, entry)
    assert ev_pricing.get_ev_control_import_price(hass, entry) is None
    assert ev_pricing.get_current_export_price(hass, entry.entry_id) is None
    assert not asyncio.run(forecaster.get_price_forecast(1))
    runtime["entry"] = entry
    runtime["epex_coordinator"] = SimpleNamespace(last_update_success=True, data={
        "current": [{"channelType": "general", "startTime": a, "endTime": b, "perKwh": 32}],
        "forecast": [{"channelType": "feedIn", "startTime": b, "endTime": c, "perKwh": 0}],
    })
    assert ev_pricing.get_ev_control_import_price(hass, entry) == 32
    assert ev_pricing.get_current_export_price(hass, entry.entry_id) is None
    assert asyncio.run(forecaster.get_price_forecast(1))[0].export_cents is None


@pytest.mark.parametrize("site", [{}, {"solar_power": None, "load_power": 1000}])
def test_missing_site_snapshot_blocks_smart_schedule_capability_probe_and_grid_start(monkeypatch, site):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass, entry = _FakeHass(), _FakeConfigEntry()
    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
    smart._get_vehicle_soc = AsyncMock(return_value=40)
    smart._resolve_effective_charger_capability = AsyncMock(return_value={
        "association_known": True, "capability_known": False, "max_charge_amps": 16,
        "voltage": 230, "phases": 1, "max_charge_amps_source": "configured_charger",
        "capability_refresh_required": True,
    })
    smart._capability_refresh_coordinator = SimpleNamespace(request=AsyncMock())
    smart._start_charging = AsyncMock()
    state = smart.get_state(VIN)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = now.replace(tzinfo=None)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80)
    asyncio.run(smart._evaluate_vehicle(VIN, settings, site, -5))
    smart._capability_refresh_coordinator.request.assert_not_awaited()
    smart._start_charging.assert_not_awaited()
    assert state.last_decision == "waiting"


def test_octopus_published_blocks_require_a_real_vat_inclusive_rate():
    """An absent Octopus retail rate must never become a free EV interval."""
    import ast
    import math

    root = ast.parse((ROOT / "coordinator.py").read_text())
    cls = next(n for n in root.body if isinstance(n, ast.ClassDef) and n.name == "OctopusPriceCoordinator")
    expand = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_expand_to_half_hourly")
    expand.decorator_list = []
    finite = next(n for n in root.body if isinstance(n, ast.FunctionDef) and n.name == "_finite_float")
    namespace = {"Any": object, "datetime": datetime, "timedelta": timedelta, "math": math}
    exec(compile(ast.Module(body=[finite, expand], type_ignores=[]), "<Octopus retail block>", "exec"), namespace)
    row = {"valid_from": "2026-08-05T12:00:00+00:00", "valid_to": "2026-08-05T12:30:00+00:00"}
    for price in (None, True, "nan"):
        assert not namespace["_expand_to_half_hourly"]([{**row, "value_inc_vat": price}])
    assert not namespace["_expand_to_half_hourly"]([row])
    assert namespace["_expand_to_half_hourly"]([{**row, "value_inc_vat": 0}])[0]["value_inc_vat"] == 0


def test_configured_but_unavailable_retail_source_cannot_borrow_optimizer_cache(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime["optimization_coordinator"] = SimpleNamespace(enabled=True, data={"schedule": {
        "timestamps": [now.replace(minute=i).isoformat() for i in (5, 10)],
        "import_price": [0, 0], "export_price": [0, 0],
    }})
    assert ev_pricing.get_ev_control_import_price(hass, entry) == 0
    runtime["epex_coordinator"] = None
    runtime["entry"] = entry
    assert ev_pricing.get_ev_control_import_price(hass, entry) is None
    assert ev_pricing.get_current_export_price(hass, entry.entry_id) is None
    assert not asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(1))


@pytest.mark.parametrize("export_bounds, expected", [
    ([(0, 15, -5), (15, 30, 0), (30, 45, 8), (45, 60, 13)],
     [(0, 15, -5), (15, 30, 0), (30, 45, 8), (45, 60, 13)]),
    ([(5, 15, -3), (30, 70, 10)], [(0, 5, None), (5, 15, -3), (15, 30, None), (30, 60, 10)]),
    ([(-5, 5, 8), (5, 15, 12)], [(0, 5, 8), (5, 15, 12), (15, 60, None)]),
])
def test_native_ev_forecast_splits_import_at_export_boundaries(monkeypatch, export_bounds, expected):
    now = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    def row(channel, start, end, cents):
        return {"channelType": channel, "perKwh": cents,
                "startTime": (now + timedelta(minutes=start)).isoformat(),
                "endTime": (now + timedelta(minutes=end)).isoformat()}
    rates = [row("general", 0, 60, -2)]
    rates.extend(row("feedIn", start, end, -value) for start, end, value in export_bounds)
    hass.data["power_sync"][entry.entry_id]["epex_coordinator"] = SimpleNamespace(
        last_update_success=True, data={"forecast": rates},
    )
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(1))
    assert [(datetime.fromisoformat(item.hour), datetime.fromisoformat(item.end_time),
             item.import_cents, item.export_cents) for item in result] == [
        (now + timedelta(minutes=start), now + timedelta(minutes=end), -2.0, value)
        for start, end, value in expected
    ]


def test_price_level_restarts_a_car_that_returns_home_after_charging_away(monkeypatch):
    """Away is left alone, but must not leave a stale is_charging behind."""
    hass = _FakeHass(price_settings={"preserve_home_battery": False})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.apply_preserve_home_battery = AsyncMock()
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock(return_value=True)
    state = executor._get_or_create_vehicle_state(VIN)
    state.is_charging = True  # was charging when the car drove off

    async def away(vin, price):
        state.last_decision = "away"
        return False, "Vehicle not at home (work)", ""

    executor.get_charging_decision_for_vehicle = away
    asyncio.run(executor.evaluate_all_vehicles(5.0))
    executor._stop_charging.assert_not_awaited()
    assert state.is_charging is False

    async def home_cheap(vin, price):
        state.last_decision = "charging"
        return True, "Price 5c <= 12c", "opportunity"

    executor.get_charging_decision_for_vehicle = home_cheap
    asyncio.run(executor.evaluate_all_vehicles(5.0))
    executor._start_charging.assert_awaited_once()


@pytest.mark.parametrize("state,power,available,expected", [
    ("stopped", 0, True, True),     # already-stopped car never reports a change
    ("charging", 0, False, True),   # asleep: stale state, no reading
    ("charging", 7.2, True, False), # a measured draw still blocks the restart
])
def test_scheduled_pending_stop_expires_without_a_measured_draw(
    monkeypatch, scheduled_reconciliation, state, power, available, expected,
):
    f = scheduled_reconciliation
    at = datetime.now(timezone.utc) - timedelta(
        seconds=ev_planner.SCHEDULED_PENDING_STOP_MAX_SECONDS + 1
    )
    f.actions._get_tesla_charging_state = lambda h, vin, entity: state
    f.actions._get_tesla_charging_state_changed_at = lambda *a: at - timedelta(hours=1)
    f.actions._datetime_is_after = lambda a, b: a > b
    f.actions._TESLA_NON_CHARGING_STATES = {"stopped", "complete"}
    f.actions._ACTIVE_EV_POWER_EPSILON_KW = 0.05
    f.actions._get_observed_ev_power_reading_kw = AsyncMock(return_value=(power, available))

    assert asyncio.run(
        f.scheduled._pending_stop_observed(f.vins[0], {"at": at, "params": {}})
    ) is expected


@pytest.mark.parametrize("active,expected", [(False, False), (True, True)])
def test_opportunistic_solar_threshold_gates_starts_not_running_sessions(monkeypatch, active, expected):
    """A dip below 1.5 kW must not stop a running solar session immediately;
    the Solar Surplus controller applies stop_delay_minutes instead."""
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util, "now", lambda: datetime(2026, 8, 16, 11, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(windows=[], target_time="2026-08-17T07:00:00", can_meet_target=True)

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.6,
            current_price_cents=35.0,
            current_export_price_cents=5.0,
            battery_soc=90.0,
            solar_session_active=active,
        )
    )

    assert should_charge is expected
    if expected:
        assert source == "solar_surplus"


@pytest.mark.parametrize("vehicle_specific", [False, True])
@pytest.mark.parametrize("charging", [False, True])
def test_price_level_unknown_home_battery_blocks_only_a_new_start(monkeypatch, vehicle_specific, charging):
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.PriceLevelChargingExecutor, "_get_ev_soc", AsyncMock(return_value=50))
    hass = _FakeHass(price_settings={
        "recovery_soc": 40, "recovery_price_cents": 30,
        "opportunity_price_cents": 10, "home_battery_minimum": 20,
    })
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    executor._get_home_battery_soc = AsyncMock(return_value=None)
    state = executor._get_or_create_vehicle_state(VIN) if vehicle_specific else executor._state
    state.is_charging = charging

    decision = asyncio.run(
        executor.get_charging_decision_for_vehicle(VIN, 5)
        if vehicle_specific else executor.get_charging_decision(5)
    )

    if charging:
        assert decision[0] is True
    else:
        assert decision[0] is False
        assert "Home battery level unknown" in decision[1]


def _smart_schedule_floor_case(monkeypatch, *, charging, live_status, floor=None):
    now = datetime(2026, 7, 31, 10, 0, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", AsyncMock(return_value=60))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(True, "Planned grid window", "grid_planned")),
        _is_grid_charging_blocked_at=lambda *_: False,
    )
    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), planner=planner)
    vehicle_id = "ble_donkey"
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock(return_value=True)
    executor._stop_external_charging_if_needed = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=vehicle_id, target_soc=80, max_grid_price_cents=50,
        charge_from="cheapest" if floor is None else "solar_battery", home_battery_floor=floor or 0,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=vehicle_id)
    state.is_charging = charging
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    executor._settings[vehicle_id] = settings
    executor._state[vehicle_id] = state
    asyncio.run(executor._evaluate_vehicle(
        vehicle_id, settings,
        {"solar_power": 0, "load_power": 1000, "grid_power": 1000, **live_status},
        current_price_cents=10,
    ))
    return executor, state


@pytest.mark.parametrize(("live_status", "starts", "reason"), [
    # No minimum to start: a low home battery does not hold a grid start.
    ({"battery_soc": 10}, True, None),
    ({"battery_soc": None}, False, "Waiting for the home battery level"),
    ({"battery_soc": 40}, True, None),
])
def test_smart_schedule_grid_start_waits_only_for_an_unknown_battery(monkeypatch, live_status, starts, reason):
    executor, state = _smart_schedule_floor_case(monkeypatch, charging=False, live_status=live_status)
    assert executor._start_charging.await_count == int(starts)
    if reason:
        assert reason in state.last_decision_reason


def test_smart_schedule_unknown_battery_never_stops_a_running_session(monkeypatch):
    executor, _state = _smart_schedule_floor_case(
        monkeypatch, charging=True, floor=30,
        live_status={"battery_soc": None},
    )
    executor._stop_charging.assert_not_awaited()
    executor._stop_external_charging_if_needed.assert_not_awaited()


@pytest.mark.parametrize(("consume", "reserve", "at_floor", "above_floor"), [
    (30, None, 30, 45),
    # Floor 0 is the battery's own reserve.
    (0, 0.2, 18, 40),
    # A floor below the reserve: the battery stops at its 20% reserve.
    (10, 0.2, 19, 40),
])
def test_smart_schedule_grid_after_floor_lifts_no_grid_only_at_the_floor(
    monkeypatch, fake_actions, consume, reserve, at_floor, above_floor,
):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    now = datetime(2026, 7, 31, 10, 0, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", AsyncMock(return_value=60))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    if reserve is not None:
        hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = SimpleNamespace(
            _hardware_reserve_ratio=lambda: reserve)
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(True, "Planned grid window", "grid_planned")),
        _is_grid_charging_blocked_at=lambda *_: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock(return_value=True)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=VIN, target_soc=80, charge_from="solar_battery",
        home_battery_floor=consume, grid_after_floor=True, max_grid_price_cents=50,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.is_charging = True
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    executor._settings[VIN] = settings
    executor._state[VIN] = state
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="smart_schedule")
    session = {"owner_mode": "smart_schedule", "dynamic_mode": "battery_target", "no_grid_import": True}
    fake_actions._dynamic_ev_state[entry.entry_id] = {VIN: {"active": True, "params": session}}

    for battery_soc, no_grid in ((at_floor, False), (above_floor, True)):
        asyncio.run(executor._evaluate_vehicle(
            VIN, settings,
            {"battery_soc": battery_soc, "solar_power": 0, "load_power": 1000, "grid_power": 1000},
            current_price_cents=10,
        ))
        assert session["no_grid_import"] is no_grid
        assert session["home_battery_floor"] == pytest.approx(max(consume, (reserve or 0) * 100))
        assert session["home_battery_window"] is False  # A grid window.

    executor._apply_session_grid_rules(VIN, True, 30, home_battery_window=True)
    assert session["home_battery_window"] is True
    executor._stop_charging.assert_not_awaited()


def test_smart_schedule_battery_window_at_the_floor_does_not_authorize_grid(
    monkeypatch, fake_actions,
):
    """Grid after the floor needs a planned grid window, not the battery's.

    At the floor the planned home_battery window is still current; treating
    it as permission would lift the no-grid ceiling without the price cap
    or demand-window checks, which only run for grid sources.
    """
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    now = datetime(2026, 7, 31, 18, 0, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", AsyncMock(return_value=60))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(
            return_value=(True, "In planned home_battery window (0c)", "home_battery"),
        ),
        _is_grid_charging_blocked_at=lambda *_: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock(return_value=True)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=VIN, target_soc=80, charge_from="solar_battery",
        home_battery_floor=30, grid_after_floor=True, max_grid_price_cents=25,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.is_charging = True
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    executor._settings[VIN] = settings
    executor._state[VIN] = state
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="smart_schedule")
    session = {"owner_mode": "smart_schedule", "dynamic_mode": "battery_target", "no_grid_import": True}
    fake_actions._dynamic_ev_state[entry.entry_id] = {VIN: {"active": True, "params": session}}

    asyncio.run(executor._evaluate_vehicle(
        VIN, settings,
        {"battery_soc": 30, "solar_power": 0, "load_power": 1000, "grid_power": 0},
        current_price_cents=60,  # above the 25c cap
    ))

    executor._stop_charging.assert_awaited_once()
    assert "replanning grid" in state.last_decision_reason
    assert session["no_grid_import"] is True
    # The existing regeneration path builds the next plan, with grid windows
    # under the normal rules, on the next evaluation.
    assert state.last_plan_update is None


@pytest.mark.parametrize("stop_settling", [True, False])
def test_scheduled_guard_names_powersync_unconfirmed_stop_not_external(
    monkeypatch,
    fake_actions,
    stop_settling,
):
    """Ticket #183: PowerSync's own stop-settling lease is not an external session."""
    vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    hass = _FakeHass()
    _set_external_policy(hass, vin)
    lease = {"owner": "external", "owner_mode": "external", "observed": True}
    if stop_settling:
        lease.update(
            stop_settling=True,
            stop_command_at=datetime.now(timezone.utc).isoformat(),
            stop_settling_expires_at=(
                datetime.now(timezone.utc) + timedelta(minutes=15)
            ).isoformat(),
        )
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {vin: lease}

    async def one_vehicle(*args, **kwargs):
        return [{"vin": vin, "name": "Tesla"}]

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))

    vehicle_vin, can_stop, reason = asyncio.run(
        ev_planner._find_external_scheduled_charging_vehicle(hass, _FakeConfigEntry())
    )

    assert (vehicle_vin, can_stop) == (None, False)
    assert reason == (
        "awaiting vehicle confirmation of PowerSync's Stop"
        if stop_settling
        else "external owns the active loadpoint"
    )
    assert hass.data["power_sync"]["entry-1"]["ev_ownership"][vin] is lease


@pytest.mark.parametrize("should_charge", [False, True])
def test_zaptec_stop_that_never_reads_back_is_re_evaluated_after_the_limit(monkeypatch, should_charge):
    """A charger re-authorised after Stop must not freeze Price-Level for ever."""
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {"charger_operation_mode": "charging", "total_charge_power_w": 7000}
    clock = [200.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state(VIN)
    state.stop_pending = state.is_charging = state.zaptec_owned = True
    state.stop_requested_at = 100.0
    decision = (should_charge, "Price below threshold" if should_charge else "Price above threshold",
                "price_level_opportunity" if should_charge else "")
    executor.get_charging_decision = AsyncMock(return_value=decision)
    executor._start_charging = AsyncMock()

    # A fresh poll after the Stop still shows charging: keep waiting, inside the limit.
    runtime["zaptec_state_poll"] = {"started_at": 150, "completed_at": 151}
    asyncio.run(executor.evaluate_all_vehicles(10))
    assert state.stop_pending is True
    stop.assert_not_awaited()

    # Past the limit, the charger is re-evaluated instead of waited on for ever.
    clock[0] = 100.0 + ev_planner.ZAPTEC_STOP_READBACK_MAX_SECONDS + 1
    runtime["zaptec_state_poll"] = {"started_at": clock[0] - 2, "completed_at": clock[0] - 1}
    asyncio.run(executor.evaluate_all_vehicles(10))
    if should_charge:
        stop.assert_not_awaited()
        assert state.stop_pending is False
        assert state.is_charging is True
    else:
        stop.assert_awaited_once()  # Stop sent again
        assert state.stop_pending is True  # a new, bounded wait
        assert state.stop_requested_at == clock[0]
    executor._start_charging.assert_not_awaited()


def test_smart_schedule_waits_instead_of_reading_unknown_home_battery_as_empty(monkeypatch, fake_actions):
    """Phase 2: a missing home-battery level holds a start; it is not 0%."""
    now = datetime.now()
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc",
                        AsyncMock(return_value=55))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *a, **k: now.replace(tzinfo=timezone.utc))
    hass = _FakeHass()
    planner = SimpleNamespace(should_charge_now=AsyncMock(return_value=(True, "solar", "solar_surplus")))
    executor = ev_planner.AutoScheduleExecutor(hass, _FakeConfigEntry(), planner)
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80)
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN, current_soc=55, target_soc=80, target_time=None,
        energy_needed_kwh=10.0, windows=[])
    state.last_plan_update = now

    asyncio.run(executor.evaluate(
        {"solar_power": 8000, "load_power": 1000, "grid_power": -7000}, current_price_cents=10))

    assert state.last_decision == "waiting"
    assert state.last_decision_reason == "Waiting for the home battery level (currently unknown)"
    planner.should_charge_now.assert_not_awaited()


# Phase 2 grace periods in the planner modes.


def _expire(holder, key):
    from power_sync.automations import stale_data
    holder["_missing_data_since"][key] -= stale_data.STALE_DATA_GRACE_SECONDS


def test_price_level_rides_out_a_missing_price_only_while_charging():
    from power_sync.optimization.price_level_projection import PriceLevelPolicyDecision

    no_price = PriceLevelPolicyDecision(False, "No price data available")
    waiting = ev_planner.PriceLevelChargingState()
    assert ev_planner._price_level_ride_out_price_gap(waiting, no_price) is no_price

    charging = ev_planner.PriceLevelChargingState(is_charging=True, charging_mode="opportunity")
    held = ev_planner._price_level_ride_out_price_gap(charging, no_price)
    assert held.should_charge is True and held.mode == "opportunity"
    assert held.reason == "No price data available; continuing for up to 15 min while it returns"

    _expire(charging.missing_data, "price")
    assert ev_planner._price_level_ride_out_price_gap(charging, no_price) is no_price

    # A real price refusal is never softened, and it resets the clock.
    too_dear = PriceLevelPolicyDecision(False, "Price 40c > 30c")
    assert ev_planner._price_level_ride_out_price_gap(charging, too_dear) is too_dear
    assert "price" not in charging.missing_data["_missing_data_since"]


def test_smart_schedule_hold_helper_only_holds_a_running_charge():
    hold = ev_planner._hold_running_charge_through_gap
    idle = ev_planner.AutoScheduleState(vehicle_id=VIN)
    assert hold(idle, "ev_soc", "EV SOC unavailable") is False

    running = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)
    assert hold(running, "ev_soc", "EV SOC unavailable") is True
    assert running.last_decision == "charging"
    assert running.last_decision_reason == "EV SOC unavailable; continuing for up to 15 min while it returns"
    _expire(running.missing_data, "ev_soc")
    assert hold(running, "ev_soc", "EV SOC unavailable") is False


def test_scheduled_rides_out_a_missing_retail_price_inside_its_window(monkeypatch):
    executor = ev_planner.ScheduledChargingExecutor.__new__(ev_planner.ScheduledChargingExecutor)
    executor.hass = _FakeHass()
    executor.config_entry = _FakeConfigEntry()
    executor._state = ev_planner.ScheduledChargingState(is_charging=True)
    monkeypatch.setattr(executor, "_get_settings", lambda: {"enabled": True, "start_time": "00:00",
                                                            "end_time": "23:59", "max_price_cents": 30},
                        raising=False)
    monkeypatch.setattr(executor, "_is_in_time_window", lambda *a: True, raising=False)
    ev_pricing = importlib.import_module("power_sync.automations.ev_pricing")
    monkeypatch.setattr(ev_pricing, "get_current_retail_price", lambda *a: None)

    should, reason, mode = asyncio.run(_scheduled_price_decision(executor, monkeypatch))

    assert (should, mode) == (True, "scheduled")
    assert reason.endswith("current retail price unavailable; continuing for up to 15 min while it returns")
    _expire(executor._state.missing_data, "retail_price")
    should, _, _ = asyncio.run(_scheduled_price_decision(executor, monkeypatch))
    assert should is False


async def _scheduled_price_decision(executor, monkeypatch):
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    return await executor.get_charging_decision(None)


@pytest.mark.parametrize("is_charging, location, probe, expected", [
    (False, None, True, False),           # starts are never overruled
    (True, None, True, True),             # unplugged reading, car charging
    (True, "unavailable", True, True),    # offline tracker, car charging
    (True, "not_home", True, False),      # a real away is never overruled
    (True, None, False, False),           # no charging seen: trust the reading
])
def test_unknown_plug_or_location_overruled_only_by_a_running_charge(
    monkeypatch, is_charging, location, probe, expected,
):
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=probe))
    result = asyncio.run(ev_planner._unknown_reading_contradicted(
        _FakeHass(), _FakeConfigEntry(), VIN, is_charging, location=location))
    assert result is expected


def test_every_planner_plug_and_location_gate_uses_the_running_charge_check():
    """Smart Schedule, Price Level (both paths) and Scheduled all route
    their unplugged/away gates through _unknown_reading_contradicted."""
    import ast
    tree = ast.parse((ROOT / "automations" / "ev_charging_planner.py").read_text())
    gates = []
    for cls_name, method in (
        ("AutoScheduleExecutor", "_evaluate_vehicle"),
        ("PriceLevelChargingExecutor", "get_charging_decision"),
        ("PriceLevelChargingExecutor", "get_charging_decision_for_vehicle"),
        ("ScheduledChargingExecutor", "get_charging_decision"),
    ):
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name)
        fn = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == method)
        for node in ast.walk(fn):
            if isinstance(node, ast.If):
                test = ast.unparse(node.test)
                if test.startswith("not plugged_in") or "location not in ('home', 'unknown')" in test:
                    gates.append((cls_name, method, "_unknown_reading_contradicted" in test))
    assert len(gates) == 8, gates
    assert all(wired for *_, wired in gates), gates


# Codex review of #227: the grace periods must not mask other stop rules,
# leak across gaps, use the wrong state, start other cars, or overrule a
# confirmed unplug with stale evidence.


def _soc_gap_executor(monkeypatch, *, floor=None):
    now = datetime.now()
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", AsyncMock(return_value=None))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *a, **k: now.replace(tzinfo=timezone.utc))
    planner = SimpleNamespace(should_charge_now=AsyncMock(return_value=(True, "window", "grid_offpeak")))
    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), planner)
    executor._stop_charging = AsyncMock(return_value=True)
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=VIN, target_soc=80,
        charge_from="cheapest" if floor is None else "solar_battery", home_battery_floor=floor or 0)
    state = executor.get_state(VIN)
    state.is_charging = True
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN, current_soc=55, target_soc=80, target_time=None,
        energy_needed_kwh=10.0, windows=[])
    state.last_plan_update = now
    return executor, state


def test_soc_grace_still_applies_the_home_battery_consume_floor(monkeypatch, fake_actions):
    executor, state = _soc_gap_executor(monkeypatch, floor=40)
    asyncio.run(executor.evaluate(
        {"battery_soc": 20, "solar_power": 0, "load_power": 1000, "grid_power": 1000},
        current_price_cents=10))
    executor._stop_charging.assert_awaited_once()
    assert "consume floor" in executor._stop_charging.await_args.kwargs["reason"]
    assert state.current_plan is not None  # the plan is not dropped for the gap


def test_soc_grace_keeps_the_plan_and_reaches_the_charging_policy(monkeypatch, fake_actions):
    executor, state = _soc_gap_executor(monkeypatch)
    asyncio.run(executor.evaluate(
        {"battery_soc": 90, "solar_power": 0, "load_power": 1000, "grid_power": 1000},
        current_price_cents=10))
    executor._stop_charging.assert_not_awaited()
    executor.planner.should_charge_now.assert_awaited_once()
    assert state.current_plan is not None
    assert "ev_soc" in state.missing_data["_missing_data_since"]


def test_resolved_price_resets_the_grid_price_clock_for_any_source(monkeypatch, fake_actions):
    executor, state = _soc_gap_executor(monkeypatch)
    executor.planner.should_charge_now = AsyncMock(return_value=(True, "solar", "solar_surplus"))
    state.missing_data["_missing_data_since"] = {"grid_price": 1.0}
    asyncio.run(executor.evaluate(
        {"battery_soc": 90, "solar_power": 6000, "load_power": 1000, "grid_power": -5000},
        current_price_cents=10))
    assert "grid_price" not in state.missing_data["_missing_data_since"]


def test_standalone_price_level_grace_uses_the_charging_loadpoint_state(monkeypatch):
    executor = ev_planner.PriceLevelChargingExecutor.__new__(ev_planner.PriceLevelChargingExecutor)
    executor.hass = _FakeHass()
    executor.config_entry = _FakeConfigEntry()
    executor._domain = "power_sync"
    executor._state = ev_planner.PriceLevelChargingState()          # unused default
    executor._vehicle_states = {}
    loadpoint = executor._get_or_create_vehicle_state("generic_ev")
    loadpoint.is_charging = True
    executor.get_charging_decision = AsyncMock(return_value=(False, "No price data available", ""))
    executor._stop_charging = AsyncMock(return_value=True)
    executor._start_charging = AsyncMock(return_value=True)
    executor._has_current_non_tesla_charge = lambda *_: True

    should, reason, _ = asyncio.run(executor._evaluate_non_tesla_loadpoint("generic_ev", None))

    assert should is True and reason.endswith("while it returns")
    executor._stop_charging.assert_not_awaited()
    executor._start_charging.assert_not_awaited()


def test_scheduled_price_gap_hold_starts_no_other_vehicle(monkeypatch):
    import ast
    executor = ev_planner.ScheduledChargingExecutor.__new__(ev_planner.ScheduledChargingExecutor)
    executor.hass = _FakeHass()
    executor.config_entry = _FakeConfigEntry()
    executor._state = ev_planner.ScheduledChargingState(is_charging=True)
    monkeypatch.setattr(executor, "_get_settings", lambda: {"enabled": True, "max_price_cents": 30},
                        raising=False)
    monkeypatch.setattr(executor, "_is_in_time_window", lambda *a: True, raising=False)
    ev_pricing = importlib.import_module("power_sync.automations.ev_pricing")
    monkeypatch.setattr(ev_pricing, "get_current_retail_price", lambda *a: None)
    asyncio.run(_scheduled_price_decision(executor, monkeypatch))
    assert executor._state.price_gap_hold is True
    asyncio.run(executor.get_charging_decision(10))
    assert executor._state.price_gap_hold is False

    # The per-vehicle start loop honours the hold before any new start.
    tree = ast.parse((ROOT / "automations" / "ev_charging_planner.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ScheduledChargingExecutor")
    fn = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef)
              and n.name == "_start_scheduled_tesla_vehicles")
    source = ast.unparse(fn)
    assert source.index("self._state.price_gap_hold") < source.index("_start_coordinated_charging(")


def test_planner_override_respects_a_fresh_wall_connector_unplug(monkeypatch):
    actions_module = importlib.import_module("power_sync.automations.actions")
    monkeypatch.setattr(actions_module, "_fresh_wall_connector_unplugged_at",
                        lambda *a: datetime.now(timezone.utc), raising=False)
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", probe)
    assert asyncio.run(ev_planner._unknown_reading_contradicted(
        _FakeHass(), _FakeConfigEntry(), VIN, True)) is False
    probe.assert_not_awaited()


@pytest.mark.parametrize("age_s, expected", [(30, True), (3600, False)])
def test_charging_probe_with_max_age_ignores_stale_readings(monkeypatch, age_s, expected):
    monkeypatch.setattr(ev_planner.dt_util, "utcnow", lambda: datetime.now(timezone.utc), raising=False)
    hass = _FakeHass(states={"switch.car_charger": "on"})
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    hass.states._states["switch.car_charger"].last_reported = stamp
    result = asyncio.run(ev_planner.is_ev_actively_charging(
        hass, _FakeConfigEntry(), vehicle_vin="ble_car", max_age_s=300))
    assert result is expected
    # Without max_age the existing behaviour is unchanged.
    assert asyncio.run(ev_planner.is_ev_actively_charging(
        hass, _FakeConfigEntry(), vehicle_vin="ble_car")) is True


def test_standalone_loadpoint_grace_restarts_after_the_price_returns(monkeypatch):
    executor = ev_planner.PriceLevelChargingExecutor.__new__(ev_planner.PriceLevelChargingExecutor)
    executor.hass = _FakeHass()
    executor.config_entry = _FakeConfigEntry()
    executor._domain = "power_sync"
    executor._state = ev_planner.PriceLevelChargingState()
    executor._vehicle_states = {}
    loadpoint = executor._get_or_create_vehicle_state("generic_ev")
    loadpoint.is_charging = True
    executor._stop_charging = AsyncMock(return_value=True)
    executor._start_charging = AsyncMock(return_value=True)
    executor._has_current_non_tesla_charge = lambda *_: True

    async def decide(reason, should=False):
        executor.get_charging_decision = AsyncMock(return_value=(should, reason, "opportunity"))
        return await executor._evaluate_non_tesla_loadpoint("generic_ev", None)

    assert asyncio.run(decide("No price data available"))[0] is True
    _expire(loadpoint.missing_data, "price")          # the first gap ran long...
    asyncio.run(decide("Price 8c <= 10c", should=True))  # ...then the price came back
    assert "price" not in loadpoint.missing_data["_missing_data_since"]
    # A later gap gets a fresh grace period instead of an immediate stop.
    assert asyncio.run(decide("No price data available"))[0] is True
    executor._stop_charging.assert_not_awaited()


@pytest.mark.parametrize("reason, key, running_source", [
    ("Current retail price unavailable", "grid_price", "grid_offpeak"),
    ("Export price unavailable; automatic solar charging paused", "export_price", "solar_surplus"),
])
def test_planner_missing_price_refusal_gets_the_grace_while_charging(
    monkeypatch, fake_actions, reason, key, running_source,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    executor, state = _soc_gap_executor(monkeypatch)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", AsyncMock(return_value=55))
    executor.planner.should_charge_now = AsyncMock(return_value=(False, reason, "waiting"))
    executor.planner._get_solar_surplus_config = AsyncMock(return_value={})
    state.charging_source = running_source
    # Enough solar that only the missing price could stop a solar session.
    live = {"battery_soc": 90, "solar_power": 8000, "load_power": 1000, "grid_power": -7000}

    asyncio.run(executor.evaluate(dict(live), current_price_cents=None))

    executor._stop_charging.assert_not_awaited()
    assert key in state.missing_data["_missing_data_since"]

    _expire(state.missing_data, key)
    asyncio.run(executor.evaluate(dict(live), current_price_cents=None))
    executor._stop_charging.assert_awaited_once()


@pytest.mark.parametrize("loadpoint_charging", [True, False])
def test_unknown_home_battery_uses_standalone_loadpoint_charging_state(monkeypatch, loadpoint_charging):
    """An unknown home battery blocks a new standalone start, never a running one."""
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def ev_soc(self, vehicle_vin=None):
        return 30

    async def unknown_home_battery(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.PriceLevelChargingExecutor, "_get_ev_soc", ev_soc)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor, "_get_home_battery_soc", unknown_home_battery)
    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(price_settings={
            "recovery_soc": 40, "recovery_price_cents": 30,
            "opportunity_price_cents": 10, "home_battery_minimum": 20,
        }),
        _FakeConfigEntry(),
    )
    # The legacy single-vehicle state is idle; only the loadpoint is charging.
    executor._state.is_charging = False
    should_charge, reason, _mode = asyncio.run(
        executor.get_charging_decision(25, is_charging=loadpoint_charging))
    if loadpoint_charging:
        assert should_charge is True
    else:
        assert should_charge is False and "unknown" in reason.lower()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("readback,expect_hold", [
    ({"total_charge_power_w": 0, "phase_a_current": 0, "phase_b_current": 0, "phase_c_current": 0}, False),
    ({"total_charge_power_w": 7400, "phase_a_current": 10.7, "phase_b_current": 10.7, "phase_c_current": 10.7}, True),
    (None, True),  # no fresh telemetry
])
def test_price_level_zaptec_stop_hold_follows_measured_draw(monkeypatch, readback, expect_hold, enabled):
    """Ticket #186: a stopped Zaptec left in 'charging' at 0 W must not pin no_discharge."""
    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    clock = [200.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    hass = _FakeHass(enabled=enabled, price_settings={"preserve_home_battery": True})
    data = hass.data["power_sync"]["entry-1"]
    data["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", **(readback or {"total_charge_power_w": 0}),
    }
    polled = 200.0 if readback is not None else 10.0  # None: last poll is stale
    data["zaptec_state_poll"] = {"started_at": polled - 1, "completed_at": polled}
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())
    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    state.is_charging = state.zaptec_owned = True
    state.charging_mode = "price_level_opportunity"
    executor._set_preserve_home_battery_intent("Cheap price")
    executor.get_charging_decision = AsyncMock(
        return_value=(False, "EV price 31.4c > 22c", "")
    )

    holds = []
    # 40 minutes of one-minute polls; missing telemetry keeps the existing
    # bounded stop-readback wait (ZAPTEC_STOP_READBACK_MAX_SECONDS).
    for _ in range(40 if readback is not None else 14):
        clock[0] += 60
        if readback is not None:
            data["zaptec_state_poll"] = {"started_at": clock[0] - 1, "completed_at": clock[0]}
        asyncio.run(executor.evaluate_all_vehicles(31.4))
        holds.append(data["scheduled_ev_preserve_state"]["active"])

    assert stop.await_count >= 1  # The stop obligation itself is unchanged.
    assert state.charging_mode == ""
    if expect_hold:
        assert all(holds)
    else:
        assert not any(holds)


def test_zaptec_alias_owner_does_not_pin_hold_for_idle_stopped_charger(monkeypatch):
    """Ticket #186 variant: another owner on the same Zaptec must not keep a
    stopped, 0 W Price-Level session holding no_discharge."""
    other = "5YJTEST0000000002"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", "total_charge_power_w": 0,
        "phase_a_current": 0, "phase_b_current": 0, "phase_c_current": 0,
    }
    now = ev_planner.time.monotonic()
    runtime["zaptec_state_poll"] = {"started_at": now - 1, "completed_at": now}
    runtime["automation_store"]._data["vehicle_charging_configs"] = [
        {"vehicle_id": vin, "charger_type": "zaptec", "external_control_policy": "override"}
        for vin in (VIN, other)
    ]
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(hass, entry, other, owner_mode="manual")
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": VIN}, {"vin": other}]))
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", AsyncMock(return_value=True))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state(VIN)
    state.is_charging = True  # stop readback timed out with mode still 'charging'
    executor._set_preserve_home_battery_intent("Cheap price")
    executor.get_charging_decision_for_vehicle = AsyncMock(return_value=(False, "Price above threshold", ""))

    asyncio.run(executor.evaluate_all_vehicles(31.4))

    assert state.last_decision == "waiting"
    assert runtime["scheduled_ev_preserve_state"]["active"] is False
    runtime["zaptec_cached_state"]["total_charge_power_w"] = 7400
    asyncio.run(executor.evaluate_all_vehicles(31.4))
    assert runtime["scheduled_ev_preserve_state"]["active"] is True


def test_multiple_tracked_zaptec_profiles_release_hold_for_idle_charger(monkeypatch):
    """Ticket #186 variant: unresolved Zaptec profiles cancel without pinning
    no_discharge while the charger reports 'charging' at 0 W."""
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "user@example.com",
        "zaptec_charger_id": "charger-1",
    })
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", "total_charge_power_w": 0,
        "phase_a_current": 0, "phase_b_current": 0, "phase_c_current": 0,
    }
    runtime["automation_store"]._data["vehicle_charging_configs"] = [
        {"vehicle_id": VIN, "charger_type": "zaptec"},
    ]
    clock = [500.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    for vin in (VIN, "zaptec_standalone"):
        state = executor._get_or_create_vehicle_state(vin)
        state.is_charging = state.zaptec_owned = True
    assert len(executor._tracked_zaptec_vehicle_ids()) == 2
    executor._set_preserve_home_battery_intent("Cheap price")
    executor.get_charging_decision = AsyncMock(return_value=(False, "Price above threshold", ""))

    holds = []
    for _ in range(5):
        clock[0] += 60
        runtime["zaptec_state_poll"] = {"started_at": clock[0] - 1, "completed_at": clock[0]}
        asyncio.run(executor.evaluate_all_vehicles(31.4))
        holds.append(runtime["scheduled_ev_preserve_state"]["active"])

    assert stop.await_count >= 1
    assert not any(holds)


def test_plan_capacity_uses_phase_load_management_margin_during_battery_overlap():
    """Ticket 477: 20 A mains with a 4 A margin must plan with 16 A per phase."""
    hass = _FakeHass()
    store = hass.data["power_sync"]["entry-1"]["automation_store"]._data
    store["home_power_settings"] = {
        "phase_type": "three",
        "max_grid_import_amps": 20,
        "default_voltage": 230,
        "phase_load_management_enabled": True,
        "phase_current_safety_margin_amps": 4,
    }
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    hour = "2026-11-30T02:00:00"

    assert planner._get_grid_capacity_kw() == pytest.approx(16 * 230 * 3 / 1000)
    # 11.04 kW charger while the home battery charges at 5 kW from the grid.
    assert planner._get_available_ev_power(
        hour, 11.04, {hour: 5.0}
    ) == pytest.approx(16 * 230 * 3 / 1000 - 5.0)

    # Without phase load management the Home Power limit is unchanged.
    store["home_power_settings"]["phase_load_management_enabled"] = False
    assert planner._get_grid_capacity_kw() == pytest.approx(20 * 230 * 3 / 1000)


# --- Away release uses current location evidence (real planner -> reservation) ---

_AWAY_VIN = "5YJTEST0000000101"


def _away_release_site(monkeypatch, tracker_state, *, reported_age=timedelta(0), extra_states=None):
    """Real get_ev_location + refresh_managed_records + SharedRateBudget."""
    admission = importlib.import_module("power_sync.native_rate_admission")
    budget_module = importlib.import_module("power_sync.native_rate_budget")
    states = {"device_tracker.tessy_location": tracker_state, **(extra_states or {})}
    hass = _FakeHass(states=states)
    tracker = hass.states.get("device_tracker.tessy_location")
    tracker.last_reported = datetime.now(timezone.utc) - reported_age
    hass.device_registry = SimpleNamespace(devices={
        "device-1": SimpleNamespace(id="device-1", identifiers={("tesla_fleet", _AWAY_VIN)}),
    })
    hass.entity_registry = SimpleNamespace(entities={
        "device_tracker.tessy_location": SimpleNamespace(
            entity_id="device_tracker.tessy_location", device_id="device-1"),
    })
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)
    monkeypatch.setattr(admission, "_AWAY_CHECK_INTERVAL_SECONDS", 0)
    clock = [1_800_000_000.0]

    class Store:
        data = None
        async def async_load(self): return self.data
        async def async_save(self, data): self.data = data

    budget = budget_module.SharedRateBudget(Store(), clock=lambda: clock[0])
    entry = _FakeConfigEntry()
    hass.data["power_sync"]["entry-1"]["entry"] = entry
    hass.data[budget_module.RUNTIME_KEY] = budget
    budget.managed[_AWAY_VIN] = {
        "entry_id": "entry-1", "site": "site", "identity": "esphome:e:d:amps",
        "entity_id": "number.teslable_charging_amps", "target_amps": 28,
        "target_w": 6132.0, "reserved_w": 7584.0, "watts_per_amp": 219.0,
        "submitted_at": clock[0] - 3600, "operation": "rate", "uncertain": True,
        "attempt_id": "attempt-1",
    }

    async def refresh():
        await admission.refresh_managed_records(hass, budget)

    return SimpleNamespace(hass=hass, budget=budget, clock=clock, refresh=refresh,
                           settle=budget_module.AWAY_SETTLE_SECONDS, tracker=tracker)


def test_current_away_tracker_releases_the_reservation_after_settling(monkeypatch):
    site = _away_release_site(monkeypatch, "not_home")
    asyncio.run(site.refresh())
    assert _AWAY_VIN in site.budget.managed
    site.clock[0] += site.settle
    asyncio.run(site.refresh())
    assert _AWAY_VIN not in site.budget.managed


@pytest.mark.parametrize("later_state", ["unavailable", "unknown"])
def test_cached_away_after_tracker_drops_out_keeps_the_reservation(monkeypatch, later_state):
    """A remembered away reading is not evidence the car is still away."""
    site = _away_release_site(monkeypatch, "not_home")
    asyncio.run(site.refresh())  # starts the away timer and fills the location cache
    site.tracker.state = later_state
    # The ordinary location read still falls back to the cached away value.
    assert asyncio.run(ev_planner.get_ev_location(
        site.hass, _FakeConfigEntry(), vehicle_vin=_AWAY_VIN)) == "not_home"
    for _ in range(3):
        site.clock[0] += site.settle
        asyncio.run(site.refresh())
    assert _AWAY_VIN in site.budget.managed


def test_stale_away_report_keeps_the_reservation(monkeypatch):
    site = _away_release_site(monkeypatch, "not_home", reported_age=timedelta(hours=2))
    for _ in range(3):
        asyncio.run(site.refresh())
        site.clock[0] += site.settle
    assert _AWAY_VIN in site.budget.managed


def test_away_timer_restarts_when_the_tracker_drops_out(monkeypatch):
    site = _away_release_site(monkeypatch, "not_home")
    asyncio.run(site.refresh())
    site.clock[0] += site.settle - 1
    site.tracker.state = "unavailable"
    asyncio.run(site.refresh())
    site.tracker.state = "not_home"
    site.clock[0] += 2
    asyncio.run(site.refresh())
    assert _AWAY_VIN in site.budget.managed
    site.clock[0] += site.settle
    asyncio.run(site.refresh())
    assert _AWAY_VIN not in site.budget.managed


@pytest.mark.parametrize(
    ("bridge_states", "released"),
    [
        # Codex review on #242: a legacy node-only status is not vehicle contact.
        ({"binary_sensor.tesla_ble_status": "on"}, True),
        ({"binary_sensor.tesla_ble_status": "on", "binary_sensor.tesla_ble_ble_status": "off"}, True),
        # The bridge's BLE link to the car does contradict an away tracker.
        ({"binary_sensor.tesla_ble_status": "on", "binary_sensor.tesla_ble_ble_status": "on"}, False),
    ],
)
def test_only_vehicle_contact_overrides_an_away_tracker(monkeypatch, bridge_states, released):
    site = _away_release_site(monkeypatch, "not_home", extra_states=bridge_states)
    admission = importlib.import_module("power_sync.native_rate_admission")
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    monkeypatch.setattr(planner, "_configured_ble_prefixes", lambda entry, vin, hass=None: ["tesla_ble"])
    asyncio.run(site.refresh())
    site.clock[0] += site.settle
    asyncio.run(site.refresh())
    assert (_AWAY_VIN not in site.budget.managed) is released
    assert admission._ble_reaches_vehicle(site.hass, "tesla_ble") is (not released)


def test_recent_receipted_vehicle_reply_overrides_an_away_tracker(monkeypatch):
    stamp = datetime.now(timezone.utc).replace(microsecond=0)
    packet = '{"v":1,"t":"%s","x":"Stopped"}' % stamp.isoformat().replace("+00:00", "Z")
    site = _away_release_site(monkeypatch, "not_home", extra_states={
        "sensor.tesla_ble_charging_state": "Stopped",
        "sensor.tesla_ble_charging_state_sample": packet,
    })
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    monkeypatch.setattr(planner, "_configured_ble_prefixes", lambda entry, vin, hass=None: ["tesla_ble"])
    asyncio.run(site.refresh())
    site.clock[0] += site.settle
    asyncio.run(site.refresh())
    assert _AWAY_VIN in site.budget.managed


@pytest.mark.parametrize(("price", "time_critical"), [
    (-5.0, True), (0.0, True),    # free / paid-to-use grid before a deadline
    (5.0, False), (15.0, False),  # very cheap / better than planned
])
def test_no_grid_car_takes_no_unplanned_grid_start(monkeypatch, price, time_critical):
    """'Solar + home battery': free, cheap, better-than-planned and negative grid
    prices must not start the car outside its plan."""
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 16, 1, 0, tzinfo=timezone(timedelta(hours=10))),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(windows=[], target_time="2026-08-16T07:00:00", can_meet_target=True)

    def decide(no_grid):
        return asyncio.run(planner.should_charge_now(
            vehicle_id=VIN, plan=plan, current_surplus_kw=0.0,
            current_price_cents=price, battery_soc=82.0, is_time_critical=time_critical,
            no_grid=no_grid,
        ))

    assert decide(False)[0] is True  # grid allowed: the cheap price starts it
    should_charge, _reason, source = decide(True)
    assert should_charge is False and not source.startswith("grid")



@pytest.mark.parametrize("in_flight,allowed,replacement", [
    (True, False, False), (False, True, False), (True, False, True), (False, True, True)])
def test_untracked_stop_leaves_a_boost_start_in_flight_alone(fake_actions, in_flight, allowed, replacement):
    """Live 2026-12-01: Smart Schedule stopped a Boost seconds after it started.

    The Boost was still dispatching its start, so it had no lease yet, and the
    "untracked charging while waiting" stop ended it. A Boost owns the car from
    its dispatch.
    """
    fake_actions._dynamic_ev_state = {"entry-1": {}}
    hass = _FakeHass()
    intent = {"vehicle_id": VIN, "start_in_flight": in_flight, "status": "pending_start"}
    hass.data["power_sync"]["entry-1"]["ev_boost_sessions"] = {
        VIN: ({"vehicle_id": VIN, "start_in_flight": False, "status": "blocked_new_owner",
               "pending_intent": intent} if replacement else intent)
    }

    assert ev_planner._can_stop_loadpoint_for_mode(
        hass,
        _FakeConfigEntry(),
        VIN,
        expected_owner_mode="smart_schedule",
        command="stop_smart_schedule_external",
        allow_unowned=True,
    ) is allowed


@pytest.mark.parametrize("stop_untracked", [False, True])
@pytest.mark.parametrize("boost_claimed_while_waiting", [True, False])
def test_coordinated_stop_rechecks_ownership_once_it_holds_the_control_lock(
    fake_actions, stop_untracked, boost_claimed_while_waiting,
):
    """Live 2026-12-05 07:42: Smart Schedule ended a Boost 3 s after it started.

    Boost's takeover had released the old lease, so Smart Schedule's "Waiting
    for 12:00" stop passed the ownership check on an unowned car. It then
    waited for the EV control lock while the Boost started W3RT1E and claimed
    it, and ran afterwards: it tore down the Boost session and stopped the car.
    """
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    sent = []

    async def stop_after_waiting_for_the_lock(_hass, _entry, params):
        if boost_claimed_while_waiting:
            ownership.claim_ev_ownership(
                hass, entry, VIN, owner_mode="boost", command="start_boost")
        recheck = params.pop("_ownership_recheck")
        if not recheck():
            return False
        sent.append(params)
        return True

    fake_actions._action_stop_ev_charging_dynamic = stop_after_waiting_for_the_lock

    stopped = asyncio.run(ev_planner._stop_coordinated_charging(
        hass, "power_sync", entry,
        expected_owner_mode="smart_schedule",
        reason="Waiting for 12:00 (4.3h, 0c)",
        vehicle_vin=VIN,
        command="stop_smart_schedule_external" if stop_untracked else "stop_smart_schedule",
        stop_untracked=stop_untracked,
    ))

    _, lease = ownership.get_ev_ownership(hass, entry, VIN)
    if boost_claimed_while_waiting:
        assert stopped is False
        assert sent == []
        assert lease["owner_mode"] == "boost"
        refusal = ownership.latest_ev_refusal(hass, entry, VIN)
        assert refusal["reason"] == "boost owns this loadpoint"
    else:
        assert stopped is True
        assert len(sent) == 1
        assert lease is None


def test_paused_owned_solar_session_is_not_reported_as_charging(monkeypatch):
    """Live 2026-12-02 the car sat Stopped for 18 min while the decision read
    charging=True, because the owned solar controller held it at 0 A."""
    actions_module = importlib.import_module("power_sync.automations.actions")
    entry = SimpleNamespace(entry_id="entry-pause")
    monkeypatch.setitem(actions_module._dynamic_ev_state, "entry-pause", {
        "VIN1": {"active": True, "current_amps": 0, "paused_reason": "Optimizer planned 0 kW"},
    })
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "smart_schedule_solar_surplus") == "Optimizer planned 0 kW"
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "boost") is None
    actions_module._dynamic_ev_state["entry-pause"]["VIN1"]["current_amps"] = 16
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "smart_schedule_solar_surplus") is None


def test_grid_controller_held_at_zero_is_not_reported_as_charging(monkeypatch):
    """Live 2026-12-21 W3RT1E sat Stopped from 10:04 while Smart Schedule read
    charging=True: the battery_target controller held it at 0 A because the
    home battery's force charge used all grid import headroom."""
    actions_module = importlib.import_module("power_sync.automations.actions")
    entry = SimpleNamespace(entry_id="entry-hold")
    monkeypatch.setitem(actions_module._dynamic_ev_state, "entry-hold", {
        "VIN1": {"active": True, "mode": "battery_target", "current_amps": 0,
                 "target_amps": 0, "reason": ""},
    })
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "smart_schedule"
    ) == "no grid import headroom left for the car"
    # A start toward a positive target is in flight: not a hold.
    actions_module._dynamic_ev_state["entry-hold"]["VIN1"]["target_amps"] = 16
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "smart_schedule") is None
    actions_module._dynamic_ev_state["entry-hold"]["VIN1"].update(
        target_amps=0, current_amps=16)
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "smart_schedule") is None
    actions_module._dynamic_ev_state["entry-hold"]["VIN1"].update(
        current_amps=0, active=False)
    assert ev_planner._solar_controller_pause_reason(
        None, entry, "VIN1", "smart_schedule") is None


def test_generic_charger_without_soc_warns_once_until_soc_returns(caplog):
    """Ticket 222: a generic charger with no SoC sensor warned every 30 s."""
    import logging

    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"generic_charger_enabled": True, "generic_charger_soc_entity": "sensor.car_soc"},
    )
    hass = _FakeHass(states={}, entries=[entry])
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    message = "Could not find SoC for vehicle generic_ev"

    def warnings():
        return [
            r for r in caplog.records
            if r.levelno == logging.WARNING and message in r.getMessage()
        ]

    with caplog.at_level(logging.DEBUG, logger=ev_planner._LOGGER.name):
        for _ in range(3):
            assert asyncio.run(executor._get_vehicle_soc("generic_ev")) == 50
        assert len(warnings()) == 1
        assert sum(
            1 for r in caplog.records
            if r.levelno == logging.DEBUG and message in r.getMessage()
        ) == 2

        # A real reading re-arms the warning for a later loss of SoC.
        hass.states._states["sensor.car_soc"] = SimpleNamespace(
            entity_id="sensor.car_soc", state="61", attributes={}
        )
        assert asyncio.run(executor._get_vehicle_soc("generic_ev")) == 61
        assert "generic_ev" not in executor._default_soc_warned


@pytest.mark.parametrize(
    ("force_key", "source", "evaluated"),
    [
        ("force_charge_state", "optimizer", True),
        ("force_charge_state", {"source": "user", "scope": "optimizer"}, False),
        ("force_charge_state", "user", False),
        ("force_discharge_state", "optimizer", False),
    ],
)
def test_optimizer_grid_charge_does_not_silence_price_level(
    force_key, source, evaluated,
):
    """Ticket 234: Price-Level waited out the optimiser's cheap grid charge.

    The optimiser's own charge and its 0 W full-battery hold run at the prices
    Price-Level starts on. A user Force Charge and any discharge still pause it.
    """
    hass = _FakeHass(price_settings={"opportunity_price_cents": 12})
    entry = _FakeConfigEntry()
    hass.data.setdefault("power_sync", {}).setdefault(entry.entry_id, {})[
        force_key
    ] = {"active": True, **(source if isinstance(source, dict) else {"source": source})}

    calls = []

    class _PriceLevel:
        live_status = {}

        async def evaluate_all_vehicles(self, price):
            calls.append(price)
            return {}

    previous_scheduled = ev_planner.get_scheduled_charging_executor()
    previous_price = ev_planner.get_price_level_executor()
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    try:
        ev_planner.set_scheduled_charging_executor(None)
        ev_planner.set_price_level_executor(_PriceLevel())
        asyncio.run(coordinator.evaluate({}, -13.0))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_scheduled)
        ev_planner.set_price_level_executor(previous_price)

    assert calls == ([-13.0] if evaluated else [])


@pytest.mark.parametrize("vehicle_id", ["sigenergy_charger", "_default", None])
def test_sigenergy_evac_uses_owner_ev_soc_sensor_without_generic_control(vehicle_id):
    """Ticket 496: a Sigenergy EVAC can't read the car; the owner's sensor feeds SoC."""
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
        "generic_charger_enabled": False,
        "generic_charger_soc_entity": "sensor.j5_soc",
        "generic_charger_soc_entity_2": "sensor.wican_soc",
    })
    hass = _FakeHass(states={"sensor.j5_soc": "67", "sensor.wican_soc": "60"}, entries=[entry])
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    auto = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    assert asyncio.run(price._get_ev_soc(vehicle_id)) == 67
    assert asyncio.run(auto._get_vehicle_soc(vehicle_id)) == 67
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, vehicle_id)) == 67
    hass.states._states["sensor.j5_soc"].state = "unavailable"
    assert asyncio.run(ev_planner.get_ev_battery_level(hass, entry, vehicle_id)) == 60
    # A different car's lookup never borrows the charger car's sensor.
    assert ev_planner._sigenergy_charger_soc(hass, entry, "ble_tesla") is None


def test_ocpp_and_sigenergy_chargers_never_share_the_global_ev_soc_sensor():
    """Codex review on PR 349: with both chargers the sensor pair is ambiguous."""
    from power_sync.automations.generic_charger_soc import resolve_ocpp_charger_soc
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ocpp_enabled": True,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
        "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={"sensor.car_soc": "41"}, entries=[entry])
    hass.entity_registry.entities = {"status": SimpleNamespace(
        platform="ocpp", entity_id="sensor.beny_status_connector",
    )}
    assert resolve_ocpp_charger_soc(hass, entry, "ocpp_beny") is None
    assert ev_planner._sigenergy_charger_soc(hass, entry, "sigenergy_charger") is None


@pytest.mark.parametrize(
    "hour,price,policy,expected_stop",
    [
        (5, 5, "override", False),   # inside the Scheduled window: ticket #480
        (7, 5, "override", True),    # window over
        (5, 20, "override", True),   # above Scheduled's max price
        (5, None, "override", True), # price unknown: Scheduled has not agreed
        (5, 5, "yield", False),      # external charges stay external
        (5, 5, "abort", True),       # set to stop outside charges
        (5, 5, "demand", True),      # demand window blocks grid charging
    ],
)
def test_price_level_leaves_a_charge_scheduled_allows(
    monkeypatch, fake_actions, hour, price, policy, expected_stop
):
    """Price Level's battery minimum stopped a car inside the Scheduled window."""
    fake_actions._dynamic_ev_state = {}
    fake_actions._scheduled_tesla_charge_complete = AsyncMock(return_value=False)
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    hass = _FakeHass(price_settings={
        "home_battery_minimum": 90, "opportunity_price_cents": 10,
    })
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["battery_energy_coordinator"] = SimpleNamespace(data={"battery_level": 71})
    runtime["automation_store"]._data["scheduled_charging"] = {
        "enabled": True, "start_time": "00:00", "end_time": "06:00", "max_price_cents": 8,
    }
    _set_external_policy(hass, VIN, policy="yield" if policy == "yield" else "override")
    entry = _FakeConfigEntry()
    if policy == "abort":
        runtime["automation_store"]._data["vehicle_charging_configs"][0][
            "external_session_policy"] = "abort"
    elif policy == "demand":
        monkeypatch.setattr(
            ev_planner.PriceLevelChargingExecutor, "_is_grid_charging_blocked_now",
            lambda self: True)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor, "_get_ev_soc", AsyncMock(return_value=50))
    monkeypatch.setattr(
        ev_planner.dt_util, "now",
        lambda: datetime(2026, 12, 24, hour, 49, tzinfo=timezone.utc))
    price_level = ev_planner.PriceLevelChargingExecutor(hass, entry)
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    monkeypatch.setattr(ev_planner, "_price_level_executor", price_level)
    monkeypatch.setattr(ev_planner, "_scheduled_charging_executor", scheduled)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)

    asyncio.run(coordinator.evaluate({}, price))

    stops = fake_actions._action_stop_ev_charging_dynamic.await_count
    starts = fake_actions._action_start_ev_charging_dynamic.await_count
    assert bool(stops) is expected_stop
    if policy == "override":
        # Scheduled takes the running charge in the same evaluation.
        assert starts == (0 if expected_stop else 1)
    assert price_level.scheduled_wants_charge is False


@pytest.mark.parametrize("wants,expected_stop", [(True, False), (False, True)])
@pytest.mark.parametrize("charger_type", ["generic", "zaptec"])
def test_price_level_leaves_other_chargers_scheduled_allows(
    monkeypatch, fake_actions, charger_type, wants, expected_stop
):
    hass = _FakeHass()
    if charger_type == "generic":
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.zeekr_charge",
            "generic_charger_status_entity": "sensor.zeekr_status",
        }
        hass.states._states["sensor.zeekr_status"] = SimpleNamespace(
            entity_id="sensor.zeekr_status", state="Charging", attributes={},
            last_reported=datetime.now(timezone.utc))
    else:
        options = {
            "zaptec_standalone_enabled": True, "zaptec_username": "synthetic",
            "zaptec_charger_id": "charger-1",
        }
        runtime = hass.data["power_sync"]["entry-1"]
        runtime["zaptec_cached_state"] = {
            "charger_operation_mode": "charging", "total_charge_power_w": 10700,
        }
        runtime["zaptec_state_poll"] = {
            "started_at": ev_planner.time.monotonic() - 1,
            "completed_at": ev_planner.time.monotonic(),
        }
    entry = SimpleNamespace(entry_id="entry-1", data={}, options=options)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, "Home battery 71% < 90% minimum", ""))
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()
    executor.scheduled_wants_charge = wants

    asyncio.run(executor.evaluate_all_vehicles(5))

    assert bool(executor._stop_charging.await_count) is expected_stop


@pytest.mark.parametrize("configured,tesla,expected", [
    ("tesla", True, True), ("zaptec", True, False), ("zaptec", False, True),
])
def test_price_level_only_leaves_a_charger_scheduled_controls(
    monkeypatch, configured, tesla, expected
):
    monkeypatch.setattr(ev_planner, "_configured_charger_type", lambda _opts: configured)
    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    assert executor._scheduled_may_take(VIN, tesla=tesla) is False
    executor.scheduled_wants_charge = True
    assert executor._scheduled_may_take(VIN, tesla=tesla) is expected


@pytest.mark.parametrize(
    "soc, complete, starts",
    [
        (69, True, 0),   # live 2026-12-24: TESSY 69% of 70%, car Complete
        (68, True, 0),   # within Tesla's restart hysteresis
        (60, True, 1),   # well below target: still try (limit may be raised)
        (69, False, 1),  # car not Complete: start as before
    ],
)
def test_smart_schedule_does_not_retry_a_tesla_that_reports_complete_below_target(
    monkeypatch, soc, complete, starts,
):
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ev_planner, "_tesla_reports_charge_complete", AsyncMock(return_value=complete)
    )
    hass = _FakeHass()
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(
            True, "Solar surplus (4.3kW)", "solar_surplus",
        )),
        _is_grid_charging_blocked_at=lambda *_args: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, _FakeConfigEntry(), planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=soc)
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN, display_name="TESSY", target_soc=70,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    executor._state[VIN] = state

    asyncio.run(executor._evaluate_vehicle(
        VIN,
        settings,
        {
            "battery_soc": 80, "solar_power": 8000, "load_power": 3000,
            "grid_power": 0, "ev_power": 0,
        },
        current_price_cents=0.0,
    ))

    assert executor._start_charging.await_count == starts
    if not starts:
        assert state.last_decision == "complete"
        assert "reports charge complete" in state.last_decision_reason


def test_smart_schedule_complete_check_uses_the_resolved_vin_for_numbered_schedules(monkeypatch):
    """A schedule stored as vehicle "1" must check the car's own VIN."""
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    seen = []

    async def complete(_hass, vin):
        seen.append(vin)
        return vin == VIN

    monkeypatch.setattr(ev_planner, "_tesla_reports_charge_complete", complete)
    hass = _FakeHass()
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(True, "Solar surplus (4.3kW)", "solar_surplus")),
        _is_grid_charging_blocked_at=lambda *_args: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, _FakeConfigEntry(), planner=planner)
    executor._resolve_vehicle_vin = lambda _vehicle_id: VIN
    executor._get_vehicle_soc = AsyncMock(return_value=69)
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(vehicle_id="1", display_name="TESSY", target_soc=70)
    state = ev_planner.AutoScheduleState(vehicle_id="1")
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    executor._state["1"] = state

    asyncio.run(executor._evaluate_vehicle(
        "1", settings,
        {"battery_soc": 80, "solar_power": 8000, "load_power": 3000, "grid_power": 0, "ev_power": 0},
        current_price_cents=0.0,
    ))

    assert seen == [VIN]
    executor._start_charging.assert_not_awaited()
    assert state.last_decision == "complete"


# --- Grid outage hold (Discord #480) ---------------------------------------


def _outage_site(hass, grid_status="Off-Grid", *, planned=False):
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["tesla_coordinator"] = SimpleNamespace(data={"grid_status": grid_status})
    runtime["powerwall_local"] = {"curtailment_fallback": SimpleNamespace(active=planned)}
    return runtime


def _outage_schedule(monkeypatch, *, price_level=False):
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(
        ev_planner.dt_util, "now",
        lambda *a, **k: datetime(2026, 12, 27, 0, 18, tzinfo=timezone(timedelta(hours=10))),
    )
    hass, entry = _FakeHass(
        enabled=price_level, price_settings={"opportunity_price_cents": 10},
    ), _FakeConfigEntry()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["scheduled_charging"] = {
        "enabled": not price_level, "start_time": "00:00", "end_time": "06:00",
        "max_price_cents": 20,
    }
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    price = ev_planner.PriceLevelChargingExecutor(hass, entry) if price_level else None
    if price:
        price._get_ev_soc = AsyncMock(return_value=50)
        price._get_home_battery_soc = AsyncMock(return_value=41)
    monkeypatch.setattr(ev_planner, "_scheduled_charging_executor", scheduled)
    monkeypatch.setattr(ev_planner, "_price_level_executor", price)
    return hass, entry, scheduled, price, ev_planner.EVChargingModeCoordinator(hass, entry)


@pytest.mark.parametrize("price_level", [False, True])
def test_grid_outage_blocks_start_and_leaves_an_external_charge_alone(
    monkeypatch, fake_actions, price_level,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    hass, _entry, scheduled, price, coordinator = _outage_schedule(
        monkeypatch, price_level=price_level,
    )
    runtime = _outage_site(hass)
    asyncio.run(coordinator.evaluate({}, 5))
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    state = price._vehicle_states[VIN] if price_level else scheduled._state
    assert state.last_decision_reason == ev_planner.GRID_OUTAGE_REASON

    runtime["tesla_coordinator"].data["grid_status"] = "Active"
    ev_planner.is_ev_actively_charging.return_value = False
    asyncio.run(coordinator.evaluate({}, 5))
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()


@pytest.mark.parametrize("force_active", [False, True])
@pytest.mark.parametrize("owner,stops", [("scheduled", 1), ("manual", 0)])
def test_grid_outage_stops_only_the_scheduled_charge(
    monkeypatch, fake_actions, owner, stops, force_active,
):
    from power_sync.automations.ev_ownership import claim_ev_ownership

    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    hass, entry, _scheduled, _price, coordinator = _outage_schedule(monkeypatch)
    runtime = _outage_site(hass)
    if force_active:
        runtime["force_charge_state"] = {"active": True, "source": "manual"}
    claim_ev_ownership(hass, entry, VIN, owner_mode=owner)
    asyncio.run(coordinator.evaluate({}, 5))
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == stops


def test_grid_outage_stops_a_price_level_charge(monkeypatch, fake_actions):
    hass, _entry, _scheduled, price, coordinator = _outage_schedule(monkeypatch, price_level=True)
    _outage_site(hass)
    price._get_or_create_vehicle_state(VIN).is_charging = True
    price._stop_charging = AsyncMock(return_value=True)
    asyncio.run(coordinator.evaluate({}, 5))
    price._stop_charging.assert_awaited_once_with(
        ev_planner.GRID_OUTAGE_REASON, vehicle_vin=VIN,
    )


def test_grid_outage_beats_the_running_charge_price_gap_grace(monkeypatch, fake_actions):
    hass, _entry, scheduled, price, _coordinator = _outage_schedule(monkeypatch)
    _outage_site(hass)
    scheduled._state.is_charging = True
    monkeypatch.setattr(ev_pricing, "get_current_retail_price", lambda *a: None)
    assert asyncio.run(scheduled.get_charging_decision(None)) == (
        False, ev_planner.GRID_OUTAGE_REASON, "",
    )
    assert scheduled._state.price_gap_hold is False


@pytest.mark.parametrize("charging", [False, True])
@pytest.mark.parametrize("load_power", [1000, None])
def test_grid_outage_holds_smart_schedule_without_home_load(monkeypatch, charging, load_power):
    monkeypatch.setattr(ev_planner, "ev_grid_outage_active", lambda *_: True)
    executor, state = _smart_schedule_floor_case(
        monkeypatch, charging=charging,
        live_status={"battery_soc": 41, "load_power": load_power},
    )
    executor._start_charging.assert_not_awaited()
    executor._stop_external_charging_if_needed.assert_not_awaited()
    assert executor._stop_charging.await_count == int(charging)
    if charging or load_power is not None:
        assert state.last_decision_reason == ev_planner.GRID_OUTAGE_REASON
    assert state.wants_charge is False


def test_grid_outage_detection(monkeypatch):
    outage = importlib.import_module("power_sync.automations.ev_grid_outage")
    clock = [1000.0]
    monkeypatch.setattr(outage.time, "monotonic", lambda: clock[0])
    hass = _FakeHass()
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    active = lambda: outage.ev_grid_outage_active(hass, entry)  # noqa: E731
    assert active() is False  # Not a Powerwall site.
    runtime = _outage_site(hass, None)
    data = runtime["tesla_coordinator"].data
    assert active() is False  # Unknown never starts an outage...
    for status in ("Off-Grid", "Islanded", "Inactive", "SystemIslandedActive"):
        data["grid_status"] = status
        assert active() is True
    data["grid_status"] = None
    assert active() is True  # ...and never ends one.
    entry.options = {"ev_pause_during_grid_outage": False}
    assert active() is False
    entry.options = {}
    data["grid_status"] = "SystemGridConnected"
    assert active() is False

    # PowerSync's own solar curtailment, including the lag after it reconnects.
    data["grid_status"] = "Off-Grid"
    fallback = runtime["powerwall_local"]["curtailment_fallback"]
    fallback.active = True
    assert active() is False
    fallback.active = False
    clock[0] += outage.PLANNED_OFF_GRID_SETTLE_SECONDS - 1
    assert active() is False
    clock[0] += 2
    assert active() is True


def test_grid_outage_resends_a_failed_scheduled_stop(monkeypatch, fake_actions):
    """The first Stop releases ownership; an unreachable car must be retried."""
    from power_sync.automations.ev_ownership import claim_ev_ownership, release_ev_ownership

    hass, entry, scheduled, _price, coordinator = _outage_schedule(monkeypatch)
    _outage_site(hass)
    results = [False, False, True]
    sent = []

    async def stop(_hass, _entry, params):
        sent.append(params)
        release_ev_ownership(hass, entry, VIN)
        return results[len(sent) - 1]

    fake_actions._action_stop_ev_charging_dynamic = stop
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    scheduled._pending_stop_observed = AsyncMock(return_value=False)
    claim_ev_ownership(hass, entry, VIN, owner_mode="scheduled")
    asyncio.run(coordinator.evaluate({}, 5))
    asyncio.run(coordinator.evaluate({}, 5))
    assert len(sent) == 1  # Not every 30 s.

    def age():
        pending = scheduled._pending_stops[VIN]
        for key in ("at", "resent_at"):
            if key in pending:
                pending[key] -= timedelta(seconds=ev_planner.OUTAGE_STOP_RETRY_SECONDS)

    age()
    ev_planner.is_ev_actively_charging.return_value = False
    asyncio.run(coordinator.evaluate({}, 5))
    assert len(sent) == 1  # A car that is not charging gets no Stop.
    ev_planner.is_ev_actively_charging.return_value = True
    asyncio.run(coordinator.evaluate({}, 5))
    age()
    asyncio.run(coordinator.evaluate({}, 5))
    assert len(sent) == 3 and VIN not in scheduled._pending_stops
    asyncio.run(coordinator.evaluate({}, 5))
    assert len(sent) == 3  # Confirmed: a later charge is someone else's.
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


@pytest.mark.parametrize("price_level", [False, True])
@pytest.mark.parametrize("owner,stops", [
    ("scheduled", 1), ("price_level_recovery", 1), ("manual", 0), (None, 0),
])
def test_grid_outage_stops_powersyncs_charge_after_a_restart(
    monkeypatch, fake_actions, price_level, owner, stops,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    hass, _entry, _scheduled, _price, coordinator = _outage_schedule(
        monkeypatch, price_level=price_level,
    )
    runtime = _outage_site(hass)
    runtime["ev_recovered_ownership"] = {VIN: {"owner_mode": owner}} if owner else {}
    asyncio.run(coordinator.evaluate({}, 5))
    asyncio.run(coordinator.evaluate({}, 5))
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == stops


@pytest.mark.parametrize("price_level", [False, True])
def test_force_mode_in_an_outage_never_stops_an_external_charge(
    monkeypatch, fake_actions, price_level,
):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    hass, _entry, _scheduled, _price, coordinator = _outage_schedule(
        monkeypatch, price_level=price_level,
    )
    _outage_site(hass)["force_discharge_state"] = {"active": True}
    asyncio.run(coordinator.evaluate({}, 90))  # Above every price limit.
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()


@pytest.mark.parametrize("own", [True, False])
def test_grid_outage_retries_smart_schedules_failed_stop(monkeypatch, fake_actions, own):
    outage = importlib.import_module("power_sync.automations.ev_grid_outage")
    executor, state = _smart_schedule_floor_case(
        monkeypatch, charging=False, live_status={"battery_soc": 41},
    )
    executor._start_charging.reset_mock()
    _outage_site(executor.hass)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=True))
    executor._stop_charging = AsyncMock(return_value=False)
    settings = executor._settings["ble_donkey"]
    live = {"battery_soc": 41, "solar_power": 0, "load_power": None}
    run = lambda: asyncio.run(executor._evaluate_vehicle("ble_donkey", settings, live, 10))  # noqa: E731
    if own:
        state.is_charging = True
        run()
        assert state.last_decision == "stopping"
        state.is_charging = False  # The torn-down session reads as stopped.
    run()
    assert executor._stop_external_charging_if_needed.await_count == int(own)
    if own:
        assert "stop unconfirmed" in state.last_decision_reason
        executor._stop_external_charging_if_needed.return_value = True
        run()
        assert state.last_decision == "stopped"
        run()  # Confirmed: a later charge is not PowerSync's.
        assert executor._stop_external_charging_if_needed.await_count == 2
        # Without a draw for long enough, a later charge is not ours either.
        outage.note_unconfirmed_outage_stop(executor.hass, executor.config_entry, "ble_donkey")
        now = outage.time.monotonic()
        monkeypatch.setattr(
            outage.time, "monotonic", lambda: now + outage.OWN_CHARGE_FORGET_SECONDS + 1,
        )
        run()
        assert executor._stop_external_charging_if_needed.await_count == 2
    executor._start_charging.assert_not_awaited()


@pytest.mark.parametrize("owned", [True, False])
def test_grid_outage_cancels_a_delayed_zaptec_start_it_owns(monkeypatch, fake_actions, owned):
    hass = _FakeHass()
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "zaptec_standalone_enabled": True, "zaptec_username": "synthetic",
        "zaptec_charger_id": "charger-1",
    })
    runtime = _outage_site(hass)
    runtime["zaptec_cached_state"] = {
        "charger_operation_mode": "charging", "total_charge_power_w": 10700,
    }
    runtime["zaptec_state_poll"] = {
        "started_at": ev_planner.time.monotonic() - 1,
        "completed_at": ev_planner.time.monotonic(),
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()
    executor._get_or_create_vehicle_state("zaptec_standalone").zaptec_owned = owned
    asyncio.run(executor._evaluate_zaptec_loadpoint(
        "zaptec_standalone", (False, ev_planner.GRID_OUTAGE_REASON, ""),
    ))
    assert executor._stop_charging.await_count == int(owned)


def test_grid_outage_cancels_a_running_capability_refresh(monkeypatch):
    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), planner=None)
    _outage_site(executor.hass)
    executor._settings_for_vehicle_vin = lambda _vin: pytest.fail("must refuse first")
    assert asyncio.run(executor._capability_refresh_still_eligible(VIN, "S1")) is False


# --- Opt-in: stop every car in an outage, whoever started it (Discord #480) --


def _stop_all_site(monkeypatch, fake_actions, *, options=None, grid_status="Off-Grid", results=()):
    sent, pending = [], list(results)

    async def stop(_hass, _entry, params):
        assert params["_ownership_recheck"]() is True
        sent.append(params)
        return pending.pop(0) if pending else True

    fake_actions._action_stop_ev_charging_dynamic = stop
    fake_actions._dynamic_session_holds_no_charge = lambda state: state.get("holding", False)
    fake_actions._get_tesla_charging_state = lambda *_args: "stopped"
    fake_actions._get_tesla_ev_entity = AsyncMock(return_value=None)
    hass, entry, *_ = _outage_schedule(monkeypatch)
    entry.options = {"ev_stop_all_during_grid_outage": True, **(options or {})}
    runtime = _outage_site(hass, grid_status)
    outage = importlib.import_module("power_sync.automations.ev_grid_outage")
    clock = [1000.0]
    monkeypatch.setattr(outage.time, "monotonic", lambda: clock[0])
    sweep = lambda: asyncio.run(  # noqa: E731
        ev_planner.stop_all_charging_for_outage(hass, entry))
    return SimpleNamespace(hass=hass, entry=entry, runtime=runtime, sent=sent, clock=clock,
                           sweep=sweep, outage=outage)


@pytest.mark.parametrize("policy", ["override", "yield"])
@pytest.mark.parametrize("owner", [None, "manual", "boost", "solar_surplus"])
def test_stop_all_stops_a_charge_whoever_started_it(monkeypatch, fake_actions, owner, policy):
    from power_sync.automations.ev_ownership import claim_ev_ownership

    site = _stop_all_site(monkeypatch, fake_actions)
    _set_external_policy(site.hass, VIN, policy=policy)
    if owner:
        claim_ev_ownership(site.hass, site.entry, VIN, owner_mode=owner)
        fake_actions._dynamic_ev_state["entry-1"] = {
            VIN: {"active": True, "params": {"owner_mode": owner}}}
    site.sweep()
    assert [p["vehicle_vin"] for p in site.sent] == [VIN]
    assert site.sent[0]["stop_untracked"] is True
    assert site.sent[0]["stop_reason"] == ev_planner.GRID_OUTAGE_REASON


@pytest.mark.parametrize("options,grid_status,planned", [
    ({"ev_stop_all_during_grid_outage": False}, "Off-Grid", False),
    ({"monitoring_mode": True}, "Off-Grid", False),
    ({}, "Active", False),
    ({}, None, False),
    ({}, "Off-Grid", True),  # PowerSync's own solar curtailment.
])
def test_stop_all_does_nothing_outside_an_enabled_outage(
    monkeypatch, fake_actions, options, grid_status, planned,
):
    site = _stop_all_site(monkeypatch, fake_actions, options=options, grid_status=grid_status)
    site.runtime["powerwall_local"]["curtailment_fallback"].active = planned
    site.sweep()
    assert site.sent == []


def test_stop_all_is_off_by_default_and_implies_the_automatic_pause(monkeypatch, fake_actions):
    site = _stop_all_site(
        monkeypatch, fake_actions, options={"ev_pause_during_grid_outage": False})
    assert site.outage.ev_grid_outage_active(site.hass, site.entry) is True
    site.entry.options = {}
    assert site.outage.ev_outage_stops_all_charging(site.hass, site.entry) is False


@pytest.mark.parametrize("location", ["not_home", "unavailable", "unknown"])
def test_stop_all_leaves_a_car_charging_elsewhere(monkeypatch, fake_actions, location):
    """An OCPP or Zaptec site reads every car as home; ask for its own location."""
    site = _stop_all_site(monkeypatch, fake_actions)
    seen = []

    async def where(_hass, entry, _vin=None):
        seen.append(entry.data)
        return location

    monkeypatch.setattr(ev_planner, "get_ev_location", where)
    site.sweep()
    assert site.sent == []
    assert seen[0]["ocpp_enabled"] is False and seen[0]["zaptec_standalone_enabled"] is False


def test_stop_all_repeats_a_stop_only_when_it_is_due(monkeypatch, fake_actions):
    site = _stop_all_site(monkeypatch, fake_actions, results=[False, True, True, True])
    site.sweep()
    site.clock[0] += 30
    site.sweep()
    assert len(site.sent) == 1
    site.clock[0] += 31
    site.sweep()  # The failed Stop is repeated after a minute...
    assert len(site.sent) == 2
    site.clock[0] += 120
    site.sweep()  # ...an accepted one gets time to show in telemetry.
    assert len(site.sent) == 2
    site.clock[0] += 200
    site.sweep()
    assert len(site.sent) == 3
    ev_planner.is_ev_actively_charging.return_value = False
    site.sweep()
    assert len(site.sent) == 3
    ev_planner.is_ev_actively_charging.return_value = True
    site.sweep()  # The car's schedule started it again: no wait.
    assert len(site.sent) == 4


@pytest.mark.parametrize("reason,sent", [("outage", 0), ("other", 1)])
def test_stop_all_waits_for_a_stop_a_charging_mode_just_sent(
    monkeypatch, fake_actions, reason, sent,
):
    from power_sync.automations.ev_ownership import record_ev_command

    site = _stop_all_site(monkeypatch, fake_actions)
    record_ev_command(
        site.hass, site.entry, VIN, command="stop", success=True,
        reason=ev_planner.GRID_OUTAGE_REASON if reason == "outage" else "Manual owns it",
    )
    site.sweep()
    assert len(site.sent) == sent


@pytest.mark.parametrize("holding,stops", [(True, 0), (False, 1)])
def test_stop_all_ends_a_pending_session_but_not_a_parked_one(
    monkeypatch, fake_actions, holding, stops,
):
    site = _stop_all_site(monkeypatch, fake_actions)
    ev_planner.is_ev_actively_charging.return_value = False
    fake_actions._dynamic_ev_state["entry-1"] = {VIN: {
        "active": True, "holding": holding, "params": {"owner_mode": "solar_surplus"}}}
    site.sweep()
    assert len(site.sent) == stops


def test_stop_all_stops_a_configured_charger_once(monkeypatch, fake_actions):
    """A car paired with the configured charger is the same physical charge."""
    site = _stop_all_site(monkeypatch, fake_actions, options={
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.zeekr_charge",
        "generic_charger_status_entity": "sensor.zeekr_status",
    })
    site.hass.states._states["sensor.zeekr_status"] = SimpleNamespace(
        entity_id="sensor.zeekr_status", state="Charging", attributes={},
        last_reported=datetime.now(timezone.utc))
    site.sweep()
    assert [p["charger_type"] for p in site.sent] == ["generic"]
    assert site.sent[0]["charger_switch_entity"] == "switch.zeekr_charge"


def test_stop_all_continues_after_one_car_fails(monkeypatch, fake_actions):
    site = _stop_all_site(monkeypatch, fake_actions)
    other = VIN[:-1] + ("0" if VIN[-1] != "0" else "1")

    async def two(*_args, **_kwargs):
        return [{"vin": VIN}, {"vin": other}]

    tried = []

    async def stop(_hass, _entry, params):
        tried.append(params["vehicle_vin"])
        if len(tried) == 1:
            raise RuntimeError("offline")
        return True

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two)
    fake_actions._action_stop_ev_charging_dynamic = stop
    site.sweep()
    assert tried == [VIN, other]


_OTHER_CHARGERS = {
    "generic": {"generic_charger_enabled": True, "generic_charger_switch_entity": "switch.box"},
    "ocpp": {"ocpp_enabled": True, "ocpp_charger_id": "box"},
    "sigenergy": {"sigenergy_charger_enabled": True},
    "zaptec": {"zaptec_standalone_enabled": True, "zaptec_username": "synthetic"},
}


@pytest.mark.parametrize("charger", sorted(_OTHER_CHARGERS))
def test_stop_all_stops_a_tesla_that_is_not_on_the_configured_charger(
    monkeypatch, fake_actions, charger,
):
    """A car without a profile takes the configured charger's type."""
    site = _stop_all_site(monkeypatch, fake_actions, options=_OTHER_CHARGERS[charger])
    site.sweep()
    assert [(p["charger_type"], p["vehicle_vin"]) for p in site.sent] == [("tesla", VIN)]


def test_stop_all_asks_the_car_only_after_the_charger_stop_did_not_work(
    monkeypatch, fake_actions,
):
    site = _stop_all_site(monkeypatch, fake_actions, options={
        **_OTHER_CHARGERS["generic"], "generic_charger_status_entity": "sensor.box",
    })
    site.hass.states._states["sensor.box"] = SimpleNamespace(
        entity_id="sensor.box", state="Charging", attributes={},
        last_reported=datetime.now(timezone.utc))
    site.sweep()
    site.clock[0] += 30
    site.sweep()
    assert [p["charger_type"] for p in site.sent] == ["generic"]
    site.clock[0] += 31
    site.sweep()
    assert [p["charger_type"] for p in site.sent] == ["generic", "tesla"]


@pytest.mark.parametrize("session_id", ["box", "_default"])
def test_stop_all_repeats_a_failed_stop_on_a_charger_without_readings(
    monkeypatch, fake_actions, session_id,
):
    """The first Stop ends the session, so nothing else shows the charge."""
    site = _stop_all_site(monkeypatch, fake_actions, results=[False, False, True])
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    fake_actions._dynamic_ev_state["entry-1"] = {session_id: {"active": True, "params": {
        "owner_mode": "manual", "charger_type": "ha_native", "charger_entity_id": "switch.box"}}}
    site.sweep()
    fake_actions._dynamic_ev_state.clear()
    for _ in range(5):
        site.clock[0] += 61
        site.sweep()
    assert [p["charger_entity_id"] for p in site.sent] == ["switch.box"] * 3
    # With no session left, "_default" would stop nothing and report success.
    assert "_default" not in [p["vehicle_id"] for p in site.sent[1:]]


@pytest.mark.parametrize("known,stops", [(True, 1), (False, 2)])
def test_stop_all_keeps_retrying_a_tesla_only_while_its_state_is_unknown(
    monkeypatch, fake_actions, known, stops,
):
    site = _stop_all_site(monkeypatch, fake_actions, results=[False, True])
    fake_actions._get_tesla_charging_state = lambda *_args: "stopped" if known else None
    site.sweep()
    ev_planner.is_ev_actively_charging.return_value = False
    for _ in range(3):
        site.clock[0] += 61
        site.sweep()
    assert len(site.sent) == stops


@pytest.mark.parametrize("location,stops", [("unknown", 2), ("not_home", 1), ("unavailable", 1)])
def test_stop_all_repeats_a_failed_stop_for_a_car_without_a_location(
    monkeypatch, fake_actions, location, stops,
):
    site = _stop_all_site(monkeypatch, fake_actions, results=[False, True])
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="unknown"))
    fake_actions._dynamic_ev_state["entry-1"] = {
        VIN: {"active": True, "params": {"owner_mode": "manual"}}}
    site.sweep()
    fake_actions._dynamic_ev_state.clear()
    ev_planner.get_ev_location.return_value = location
    site.clock[0] += 61
    site.sweep()
    assert len(site.sent) == stops


_SLEEPING_VIN = "5YJTEST0000000301"
_SLEEPING_TRACKER = "device_tracker.sleeping_location"


def _sleeping_tesla_at_wall_connector(
    monkeypatch, *, tracker="unknown", age=timedelta(seconds=60), success=True, raw=None, **record
):
    """Ticket 461: after a restart the sleeping car's tracker has no state."""
    hass = _FakeHass(states={_SLEEPING_TRACKER: tracker, "binary_sensor.sleeping_charge_cable": "unknown"})
    hass.device_registry = SimpleNamespace(devices={
        "car": SimpleNamespace(id="car", identifiers={("tesla_fleet", _SLEEPING_VIN)}),
    })
    hass.entity_registry = SimpleNamespace(entities={
        entity: SimpleNamespace(entity_id=entity, device_id="car")
        for entity in (_SLEEPING_TRACKER, "binary_sensor.sleeping_charge_cable")
    })
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)
    hass.states.get(_SLEEPING_TRACKER).last_reported = datetime.now(timezone.utc)
    connector = {
        "vin": _SLEEPING_VIN, "wall_connector_state": 4, "wall_connector_power": 0, **record,
    }
    coordinator = SimpleNamespace(
        last_update_success=success,
        data={
            "site_measured_at": None if age is None else datetime.now(timezone.utc) - age,
            "wall_connectors_raw": [connector] if raw is None else raw(connector),
        },
    )
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = coordinator
    return hass, coordinator


def _sleeping_location(hass, **kwargs):
    return asyncio.run(
        ev_planner.get_ev_location(hass, _FakeConfigEntry(), _SLEEPING_VIN, **kwargs)
    )


@pytest.mark.parametrize(
    "case",
    [
        {},
        {"wall_connector_state": 11},
        {"wall_connector_state": 1, "wall_connector_power": 7000},
        {"vin": None, "vehicle_vin": _SLEEPING_VIN.lower()},
        {"raw": lambda connector: str([connector])},
        {"tracker": "unavailable"},
    ],
)
def test_sleeping_tesla_on_home_wall_connector_is_home(monkeypatch, case):
    hass, _ = _sleeping_tesla_at_wall_connector(monkeypatch, **case)

    assert _sleeping_location(hass) == "home"
    assert _sleeping_location(hass, allow_cached=False) == "home"
    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry(), _SLEEPING_VIN)
    ) is True


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        # The connector can keep the last VIN after the car has left.
        ({"wall_connector_state": 2}, "unavailable"),
        ({"wall_connector_state": None}, "unavailable"),
        ({"vin": "5YJTEST0000000302"}, "unavailable"),
        ({"vin": None}, "unavailable"),
        ({"age": timedelta(minutes=6)}, "unavailable"),
        ({"age": timedelta(minutes=-2)}, "unavailable"),
        ({"age": None}, "unavailable"),
        ({"success": False}, "unavailable"),
        ({"raw": lambda _connector: "not a list"}, "unavailable"),
        # The car's own location always wins.
        ({"tracker": "not_home"}, "not_home"),
    ],
)
def test_wall_connector_without_live_exact_match_is_not_home(monkeypatch, case, expected):
    hass, _ = _sleeping_tesla_at_wall_connector(monkeypatch, **case)

    assert _sleeping_location(hass) == expected


def test_wall_connector_presence_is_not_remembered_after_unplug(monkeypatch):
    hass, coordinator = _sleeping_tesla_at_wall_connector(monkeypatch)
    assert _sleeping_location(hass) == "home"

    coordinator.data["wall_connectors_raw"][0]["wall_connector_state"] = 2

    assert _sleeping_location(hass) == "unavailable"


def test_wall_connector_presence_outranks_remembered_away(monkeypatch):
    hass, coordinator = _sleeping_tesla_at_wall_connector(monkeypatch)
    hass.data["power_sync"]["_ev_location_cache"] = {_SLEEPING_VIN: "not_home"}
    assert _sleeping_location(hass) == "home"

    coordinator.data["wall_connectors_raw"][0]["wall_connector_state"] = 2
    assert _sleeping_location(hass) == "not_home"


def test_auto_schedule_location_uses_live_wall_connector(monkeypatch):
    hass, coordinator = _sleeping_tesla_at_wall_connector(monkeypatch)
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = _FakeConfigEntry()

    assert asyncio.run(executor._get_vehicle_location(_SLEEPING_VIN)) == "home"

    coordinator.data["wall_connectors_raw"][0]["wall_connector_state"] = 2
    assert asyncio.run(executor._get_vehicle_location(_SLEEPING_VIN)) == "unknown"
