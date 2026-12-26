"""Tests for auto-schedule settings serialization and clearing."""

from __future__ import annotations

import ast
import asyncio
import logging
import importlib
import sys
import types
from unittest.mock import AsyncMock
from datetime import datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
)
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
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
)
_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_core.HomeAssistant = type("HomeAssistant", (), {})
_ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
_ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
_ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
_ha_update.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "__init__": lambda self, *args, **kwargs: None,
    },
)
_ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
_ha_helpers.storage = _ha_storage
_ha_helpers.update_coordinator = _ha_update
_ha_helpers.event = _ha_event
_ha_dt.now = getattr(_ha_dt, "now", lambda *args, **kwargs: None)
_ha_util.dt = _ha_dt
_ha_root.helpers = _ha_helpers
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

sys.modules.pop("power_sync.const", None)
ev_planner = importlib.import_module("power_sync.automations.ev_charging_planner")


def test_optimizer_battery_params_do_not_snapshot_grid_import_limit():
    config = types.SimpleNamespace(
        max_charge_w=7160,
        max_discharge_w=10000,
        max_grid_import_w=14900,
    )
    hass = types.SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {
                    "optimization_coordinator": types.SimpleNamespace(_config=config),
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")

    assert ev_planner._get_optimizer_battery_params(hass, entry) == {
        "max_inverter_kw": 10.0,
        "max_battery_charge_rate_kw": 7.16,
    }


def test_optimizer_battery_params_keep_legacy_battery_limits_without_grid_limit():
    config = types.SimpleNamespace(max_charge_w=7160, max_discharge_w=10000)
    hass = types.SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {
                    "optimization_coordinator": types.SimpleNamespace(_config=config),
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")

    assert ev_planner._get_optimizer_battery_params(hass, entry) == {
        "max_inverter_kw": 10.0,
        "max_battery_charge_rate_kw": 7.16,
    }


def test_empty_departure_times_does_not_rehydrate_legacy_schedule():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "departure_time": "07:30",
        "departure_days": [0, 1, 2, 3, 4],
        "departure_times": {},
    })

    assert settings.departure_times == {}
    assert settings.to_dict()["departure_time"] is None
    assert settings.to_dict()["departure_days"] == []


def test_legacy_departure_edit_round_trips_and_empty_weekdays_clear_the_deadline():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings, executor._state = {}, {}
    current = executor.update_settings("car", {"departure_time": "06:30", "departure_days": [1, 5]})
    restored = ev_planner.AutoScheduleSettings.from_dict(current.to_storage_dict())
    assert restored.departure_times == {1: "06:30", 5: "06:30"}
    current = executor.update_settings("car", {"departure_days": []})
    assert current.to_dict()["departure_time"] is None and current.to_dict()["departure_times"] == {}
    assert "departure_time" not in current.to_storage_dict()


def test_generic_status_entity_round_trips_with_auto_schedule_settings():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "charger_type": "generic",
        "charger_switch_entity": "switch.garage_ev",
        "charger_amps_entity": "number.garage_ev_current",
        "charger_status_entity": "sensor.garage_ev_status",
    })

    assert settings.charger_status_entity == "sensor.garage_ev_status"
    assert settings.to_dict()["charger_status_entity"] == "sensor.garage_ev_status"


@pytest.mark.parametrize("invalid", [None, True, False, "5", [], {}, float("nan"), float("inf"), -float("inf"), 10**500])
def test_smart_schedule_rejects_invalid_grid_caps_without_partial_update(invalid):
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings, executor._state = {}, {}
    settings = executor.update_settings("car", {"target_soc": 77, "max_grid_price_cents": -3})
    with pytest.raises(ValueError, match="grid_price"):
        executor.update_settings("car", {"target_soc": 90, "max_grid_price_cents": invalid})
    assert settings.target_soc == 77
    assert settings.max_grid_price_cents == -3


def test_smart_schedule_caps_round_trip_per_vehicle_and_restore():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings, executor._state = {}, {}
    settings = executor.update_settings("car", {
        "max_grid_price_cents": -2.25,
        "charger_power_entity": "sensor.garage_charge_power",
    })
    executor.update_settings("car", {"target_soc": 89})
    assert executor.get_settings("other").max_grid_price_cents == 25
    restored = ev_planner.AutoScheduleSettings.from_dict(settings.to_storage_dict())
    assert restored.charger_power_entity == "sensor.garage_charge_power"
    assert restored.max_grid_price_cents == -2.25


def test_smart_schedule_restores_legacy_caps_with_a_finite_non_paid_fallback():
    restore = ev_planner.AutoScheduleSettings.from_dict
    assert restore({}).max_grid_price_cents == 25
    assert restore({"max_grid_price_cents": "-3.5"}).max_grid_price_cents == -3.5
    for invalid in (None, True, "no", float("inf"), float("nan")):
        assert restore({"max_grid_price_cents": invalid}).max_grid_price_cents == 0


@pytest.fixture
def smart_schedule_routes(monkeypatch):
    # Exercise the app routes and the real executor. Only the HA store and
    # plan regeneration are substituted.
    tree = ast.parse((ROOT / "__init__.py").read_text())
    views = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in {
        "AutoScheduleSettingsView", "AutoScheduleStatusView", "AutoScheduleToggleView",
    }]
    namespace = {
        "HomeAssistantView": object, "HomeAssistant": object, "ConfigEntry": object, "DOMAIN": "power_sync",
        "web": types.SimpleNamespace(json_response=lambda data, status=200: (status, data)),
        "_LOGGER": logging.getLogger(__name__), "__name__": "power_sync.test_views", "__package__": "power_sync",
    }
    exec(compile(ast.Module(body=views, type_ignores=[]), "smart_schedule_views", "exec"), namespace)
    entry = types.SimpleNamespace(entry_id="one", options={}, data={})
    hass = types.SimpleNamespace(data={"power_sync": {"one": {}}})
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=object())
    executor._regenerate_plan = AsyncMock()
    runtime = hass.data["power_sync"]["one"]
    runtime.update(auto_schedule_executor=executor, store=object())
    saved = {"auto_schedule_settings": {"other": {"max_grid_price_cents": 8}}}
    async def persist(store, merge):
        saved.update(merge(saved))
        return True
    storage = AsyncMock(side_effect=persist)
    monkeypatch.setattr(sys.modules["power_sync"], "_update_powerwall_store", storage, raising=False)
    get_post = namespace["AutoScheduleSettingsView"](hass, entry)
    status = namespace["AutoScheduleStatusView"](hass, entry)
    toggle = namespace["AutoScheduleToggleView"](hass, entry)
    def request(fields):
        return types.SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": "car", **fields}))
    return executor, runtime, saved, storage, get_post, status, toggle, request


@pytest.mark.asyncio
async def test_smart_schedule_api_saves_per_vehicle_and_returns_durable_caps(smart_schedule_routes):
    executor, runtime, saved, storage, get_post, status, toggle, request = smart_schedule_routes
    hass, entry = executor.hass, executor.config_entry
    code, response = await get_post.post(request({
        "max_grid_price_cents": 0, "charge_from": "solar_battery", "home_battery_floor": 30,
    }))
    assert code == 200 and response["settings"]["max_grid_price_cents"] == 0
    assert saved["auto_schedule_settings"]["other"] == {"max_grid_price_cents": 8}
    assert saved["auto_schedule_settings"]["car"]["home_battery_floor"] == 30
    for route in (get_post, status):
        code, response = await route.get(None)
        assert code == 200
        assert response["settings"]["car"]["max_grid_price_cents"] == 0
        assert response["settings"]["car"]["charge_from"] == "solar_battery"
        assert response["settings"]["car"]["home_battery_floor"] == 30
    assert (await get_post.post(request({"max_grid_price_cents": True})))[0] == 400
    assert storage.await_count == 1
    assert (await toggle.post(request({"enabled": True})))[0] == 200
    storage.side_effect = OSError("disk full")
    assert (await get_post.post(request({"max_grid_price_cents": 99})))[0] == 500
    assert executor.get_settings("car").max_grid_price_cents == 0
    assert (await toggle.post(request({"enabled": False})))[0] == 500
    assert executor.get_settings("car").enabled
    shared = importlib.import_module("power_sync.automations.shared_generic_charger")
    profiles = [
        {"id": name, "name": name, "battery_capacity_kwh": 60, "schedule": {}}
        for name in ("first", "second")
    ]
    entered, release = asyncio.Event(), asyncio.Event()
    async def delay_save():
        entered.set()
        await release.wait()
    shared_store = types.SimpleNamespace(
        _data={shared.KEY: {"profiles": profiles, "selected_vehicle_id": "first"}},
        async_save=AsyncMock(side_effect=delay_save),
    )
    runtime["automation_store"] = shared_store
    shared.restore_schedule(executor)
    edit = request({"vehicle_id": "generic_ev", "shared_charger_profile_id": "first", "max_grid_price_cents": -6.5})
    saving = asyncio.create_task(get_post.post(edit))
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert shared.selection_block_reason(hass, entry, executor)
    assert executor.get_settings("generic_ev").max_grid_price_cents == 25
    release.set()
    code, response = await saving
    assert code == 200 and response["settings"]["shared_charger_profile_id"] == "first"
    assert profiles[0]["schedule"]["max_grid_price_cents"] == -6.5
    wrong_value = await get_post.post(request({
        "vehicle_id": "generic_ev", "shared_charger_profile_id": "first", "max_grid_price_cents": 0,
        "expected_settings": {"max_grid_price_cents": 25},
    }))
    assert wrong_value[0] == 409 and wrong_value[1]["code"] == "settings_conflict"

    # A second request already sent by the old editor waits for the write lock.
    # Change the selected profile before the request can commit.
    async with executor._settings_write_lock:
        pending_toggle = asyncio.create_task(toggle.post(request({
            "vehicle_id": "generic_ev", "shared_charger_profile_id": "first", "enabled": True,
            "expected_settings": {"enabled": False},
        })))
        await asyncio.sleep(0)
        shared_store._data[shared.KEY]["selected_vehicle_id"] = "second"
        shared.restore_schedule(executor)
    toggle_conflict = await pending_toggle
    assert toggle_conflict[0] == 409 and toggle_conflict[1]["code"] == "shared_profile_changed"
    edit_conflict = await get_post.post(edit)
    assert edit_conflict[0] == 409 and edit_conflict[1]["code"] == "shared_profile_changed"
    shared_store.async_save.assert_awaited_once()
    assert profiles[1]["schedule"] == {}
    for route in (get_post, status):
        code, response = await route.get(None)
        assert code == 200 and response["settings"]["generic_ev"]["shared_charger_profile_id"] == "second"
    code, response = await toggle.post(request({"vehicle_id": "generic_ev", "enabled": True}))
    assert code == 200 and response["shared_charger_profile_id"] == "second"
    assert profiles[1]["schedule"]["enabled"] and not profiles[0]["schedule"]["enabled"]
    runtime.pop("store")
    assert (await get_post.post(request({"max_grid_price_cents": 99})))[0] == 503


@pytest.mark.asyncio
async def test_newly_added_tesla_gets_an_unsaved_smart_schedule_row(smart_schedule_routes, monkeypatch):
    """Ticket 227: a third Tesla had no Smart Schedule row to set up."""
    executor, runtime, saved, storage, get_post, status, toggle, request = smart_schedule_routes
    old_vin, new_vin = "5YJ3E7EB0LF000001", "LRWYGCEK0PC000003"
    executor._settings[old_vin] = ev_planner.AutoScheduleSettings(vehicle_id=old_vin, display_name="Bluey", enabled=True)
    discovered = [
        {"vin": old_vin.lower(), "name": "Bluey", "source": "fleet_api"},
        {"vin": new_vin, "name": "New car", "source": "fleet_api"},
    ]
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=discovered))

    code, response = await get_post.get(None)
    assert code == 200
    rows = response["settings"]
    assert set(rows) == {old_vin, new_vin}
    assert rows[old_vin]["enabled"] is True and rows[old_vin]["display_name"] == "Bluey"
    assert rows[new_vin]["enabled"] is False and rows[new_vin]["display_name"] == "New car"
    assert rows[new_vin]["settings_precondition_supported"] is True
    # Display only: nothing persisted and nothing for the executor to evaluate.
    assert new_vin not in executor._settings and new_vin not in executor._state
    assert storage.await_count == 0

    # Other charger setups do not list Tesla rows they cannot schedule.
    executor.config_entry.options["generic_charger_enabled"] = True
    code, response = await get_post.get(None)
    assert set(response["settings"]) == {old_vin}
    executor.config_entry.options.pop("generic_charger_enabled")

    # The dashboard's first guarded save creates the real entry under that ID.
    code, response = await toggle.post(types.SimpleNamespace(json=AsyncMock(return_value={
        "vehicle_id": new_vin, "enabled": True, "expected_settings": {"enabled": False},
    })))
    assert code == 200 and response["enabled"] is True
    assert saved["auto_schedule_settings"][new_vin]["enabled"] is True
    code, response = await get_post.get(None)
    assert response["settings"][new_vin]["enabled"] is True



@pytest.mark.asyncio
async def test_weekday_map_precondition_serializes_overlapping_edits_and_retries(smart_schedule_routes):
    executor, _, saved, storage, editor, _, _, req = smart_schedule_routes
    key = "departure_times"
    await editor.post(req({key: {"2": "07:00"}}))
    opened_a = (await editor.get(None))[1]["settings"]["car"][key]
    opened_b = (await editor.get(None))[1]["settings"]["car"][key]
    entered, release = asyncio.Event(), asyncio.Event()
    original_save = storage.side_effect

    async def delayed_save(store, merge):
        entered.set()
        await release.wait()
        return await original_save(store, merge)

    storage.side_effect = delayed_save
    first = {"expected_settings": {key: opened_a}, key: {**opened_a, "0": "06:15"}}
    second = {"expected_settings": {key: opened_b}, key: {**opened_b, "1": "08:00"}}
    writer_a = asyncio.create_task(editor.post(req(first)))
    await asyncio.wait_for(entered.wait(), 3)
    writer_b = asyncio.create_task(editor.post(req(second)))
    await asyncio.sleep(0)
    assert not writer_b.done()
    release.set()
    result_a, result_b = await asyncio.gather(writer_a, writer_b)
    assert result_a[0] == 200
    assert result_b[0] == 409, (result_b, saved["auto_schedule_settings"]["car"][key])
    assert result_b[1]["code"] == "settings_conflict"
    assert storage.await_count == 2
    latest = saved["auto_schedule_settings"]["car"][key]
    assert latest == {"2": "07:00", "0": "06:15"}
    assert executor.get_settings("car").to_dict()[key] == latest
    refreshed = {"expected_settings": {key: latest}, key: {**latest, "1": "08:00"}}
    assert (await editor.post(req(refreshed)))[0] == 200
    assert (await editor.post(req(refreshed)))[0] == 200
    assert storage.await_count == 3
    assert saved["auto_schedule_settings"]["car"][key] == {"0": "06:15", "1": "08:00", "2": "07:00"}

    # A stale request for a different value fails; an independently selected
    # car can use its own baseline.
    assert (await editor.post(req({"expected_settings": {key: {}}, key: {"1": "05:00"}})))[0] == 409
    assert (await editor.post(req({"vehicle_id": "different", "expected_settings": {key: {}}, key: {"1": "05:00"}})))[0] == 200
    assert saved["auto_schedule_settings"]["different"][key] == {"1": "05:00"}


@pytest.mark.asyncio
async def test_smart_schedule_guard_types_capability_toggle_and_rollback(smart_schedule_routes):
    executor, _, saved, storage, editor, status, toggle, req = smart_schedule_routes
    key = "max_grid_price_cents"
    assert (await editor.post(req({key: 0})))[0] == 200
    for view in (editor, status):
        response = (await view.get(None))[1]["settings"]["car"]
        assert response["settings_precondition_supported"] is True
    assert "settings_precondition_supported" not in saved["auto_schedule_settings"]["car"]
    for expected in (None, {}, [], {key: True}, {key: "0"}, {key: float("nan")}, {key: float("inf")},
                     {"vehicle_id": "car"}, {"unknown": 0}, {"priority": "cost_optimized"}):
        assert (await editor.post(req({key: -0.25, "expected_settings": expected})))[0] == 400
    for bad in ({"00": "07:00"}, {"7": "07:00"}, {"0": False}, {"0": "25:00"}, {"5": None}, []):
        day = "departure_times"
        assert (await editor.post(req({day: {}, "expected_settings": {day: bad}})))[0] == 400
    for bad in ({"charge_from": "grid"}, {"grid_after_floor": "yes"}, {"home_battery_floor": 101}):
        [(field, value)] = bad.items()
        assert (await editor.post(req({field: value, "expected_settings": {field: value}})))[0] == 400
    legacy_map = await editor.post(req({
        "departure_preserve_home_battery": {"0": True}, "expected_settings": {"departure_preserve_home_battery": {}},
    }))
    assert legacy_map[0] == 400 and legacy_map[1]["error"] == ev_planner.LEGACY_POLICY_UNSUPPORTED
    assert (await toggle.post(req({"expected_settings": {"enabled": False}})))[0] == 400
    assert storage.await_count == 1
    good = {"enabled": True, "expected_settings": {"enabled": False}}
    assert (await toggle.post(req(good)))[1]["enabled"] is True
    assert (await toggle.post(req(good)))[1]["enabled"] is True
    assert storage.await_count == 2
    # An application/storage failure is independent of the successful expected-value check.
    original_save = storage.side_effect
    storage.side_effect = OSError("unavailable")
    patch = {key: -2.125, "expected_settings": {key: 0}}
    assert (await editor.post(req(patch)))[0] == 500
    assert executor.get_settings("car").max_grid_price_cents == saved["auto_schedule_settings"]["car"][key] == 0
    storage.side_effect = original_save
    assert (await editor.post(req(patch)))[0] == 200
    await editor.post(req({key: 7}))
    conflict = await editor.post(req(patch))
    assert conflict[0] == 409 and conflict[1]["field"] == key
    assert saved["auto_schedule_settings"]["car"][key] == 7


# --- "Charge from" -------------------------------------------------------------

_POLICY_KEYS = (
    "priority", "limit_grid_import", "consume_battery_level", "stop_at_battery_floor",
    "preserve_home_battery",
)


@pytest.mark.parametrize("canonical,policy", [
    ({"charge_from": "cheapest"}, ("cost_optimized", False, 0, True, False)),
    ({"charge_from": "cheapest", "must_reach_by_departure": True}, ("time_critical", False, 0, True, False)),
    # Options of another "Charge from" are kept but do nothing here.
    ({"charge_from": "cheapest", "home_battery_floor": 30, "grid_after_floor": True},
     ("cost_optimized", False, 0, True, False)),
    ({"charge_from": "solar_battery", "home_battery_floor": 30}, ("cost_optimized", True, 30, True, False)),
    # Without grid after the floor there is no grid for must-reach to use.
    ({"charge_from": "solar_battery", "home_battery_floor": 30, "must_reach_by_departure": True},
     ("cost_optimized", True, 30, True, False)),
    ({"charge_from": "solar_battery", "home_battery_floor": 30, "grid_after_floor": True},
     ("cost_optimized", True, 30, False, False)),
    ({"charge_from": "solar_battery", "home_battery_floor": 0, "grid_after_floor": True,
      "must_reach_by_departure": True}, ("time_critical", True, 0, False, False)),
    ({"charge_from": "solar_only", "home_battery_floor": 30, "grid_after_floor": True,
      "must_reach_by_departure": True}, ("solar_only", True, 0, True, True)),
])
def test_charge_from_maps_onto_the_engine_policy(canonical, policy):
    settings = ev_planner.AutoScheduleSettings(vehicle_id="car", **canonical)
    expected = dict(zip(_POLICY_KEYS, policy))
    expected["priority"] = ev_planner.ChargingPriority(expected["priority"])
    assert settings.policy() == expected
    assert {key: getattr(settings, key) for key in _POLICY_KEYS} == expected
    stored = settings.to_storage_dict()
    assert not set(_POLICY_KEYS) & set(stored)
    assert ev_planner.AutoScheduleSettings.from_dict(stored).policy() == expected
    with pytest.raises(AttributeError):
        settings.limit_grid_import = not expected["limit_grid_import"]


def test_settings_store_only_the_canonical_fields_and_serve_legacy_keys():
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="car", charge_from="solar_battery", home_battery_floor=30,
        grid_after_floor=True, must_reach_by_departure=True, max_grid_price_cents=12.5,
        departure_times={0: "07:30", 4: "08:00"},
    )
    stored = settings.to_storage_dict()
    for key in ("charge_from", "home_battery_floor", "grid_after_floor", "must_reach_by_departure",
                "max_grid_price_cents", "target_soc", "auto_apply_suggestions"):
        assert key in stored, key
    assert stored["departure_times"] == {"0": "07:30", "4": "08:00"}
    for key in ("charge_source", "priority", "no_grid_import", "min_battery_to_start", "departure_time",
                "departure_days", "departure_priorities", "departure_max_grid_price_cents"):
        assert key not in stored, key
    data = settings.to_dict()
    assert {key: data[key] for key in (
        "charge_source", "priority", "limit_grid_import", "no_grid_import", "consume_battery_level",
        "stop_at_battery_floor", "preserve_home_battery", "min_battery_to_start", "departure_time",
        "departure_days",
    )} == {
        "charge_source": "solar_battery", "priority": "time_critical", "limit_grid_import": True,
        "no_grid_import": True, "consume_battery_level": 30, "stop_at_battery_floor": False,
        "preserve_home_battery": False, "min_battery_to_start": 0, "departure_time": "07:30",
        "departure_days": [0, 4],
    }
    for name in ev_planner.LEGACY_DAY_POLICY_FIELDS:
        assert data[name] == {}, name


# The owner's two cars as saved before "Charge from".
_TESSY_STORED = {
    "enabled": True, "vehicle_id": "LRWTESSY000000001", "display_name": "TESSY", "target_soc": 80,
    "limit_grid_import": True, "no_grid_import": True, "consume_battery_level": 30,
    "stop_at_battery_floor": True, "preserve_home_battery": False, "priority": "cost_optimized",
    "max_grid_price_cents": 0, "departure_max_grid_price_cents": {"5": 0, "6": 0},
    "departure_min_battery_to_start": {"5": 0, "6": 0},
    "departure_times": {str(day): "05:00" for day in range(7)},
    "departure_time": "05:00", "departure_days": list(range(7)),
    "charge_source": "solar_battery", "home_battery_floor": 30,
}
_W3RT1E_STORED = {
    "enabled": True, "vehicle_id": "5YJW3RT1E00000001", "display_name": "W3RT1E", "target_soc": 70,
    "limit_grid_import": False, "consume_battery_level": 0, "stop_at_battery_floor": True,
    "priority": "cost_optimized", "charge_source": "cheapest", "max_grid_price_cents": 25,
    "min_battery_to_start": 20, "departure_max_grid_price_cents": {"5": 0, "6": 0},
    "departure_times": {str(day): "07:30" for day in range(5)},
}


@pytest.mark.parametrize("stored,canonical,warning", [
    (_TESSY_STORED, {"charge_from": "solar_battery", "home_battery_floor": 30,
                     "grid_after_floor": False, "must_reach_by_departure": False, "max_grid_price_cents": 0}, None),
    (_W3RT1E_STORED, {"charge_from": "cheapest", "home_battery_floor": 0, "grid_after_floor": False,
                      "must_reach_by_departure": False, "max_grid_price_cents": 25},
     "Smart Schedule for W3RT1E: dropped per-day max grid price (Sat/Sun 0c) and min battery to start 20%"),
    ({"display_name": "Kona", "limit_grid_import": True, "preserve_home_battery": True,
      "priority": "time_critical"},
     {"charge_from": "solar_only", "must_reach_by_departure": True}, None),
    ({"display_name": "Leaf", "priority": "solar_only", "preserve_home_battery": True},
     {"charge_from": "solar_only", "must_reach_by_departure": False}, None),
    # Codex review on #244: Solar Only with no grid never used the home battery,
    # so it must not become Solar + home battery.
    ({"display_name": "Model3", "priority": "solar_only", "limit_grid_import": True,
      "preserve_home_battery": False, "consume_battery_level": 30, "stop_at_battery_floor": True},
     {"charge_from": "solar_only", "must_reach_by_departure": False}, None),
    ({"display_name": "Ioniq", "no_grid_import": True, "consume_battery_level": 40,
      "stop_at_battery_floor": False, "priority": "time_critical"},
     {"charge_from": "solar_battery", "home_battery_floor": 40, "grid_after_floor": True,
      "must_reach_by_departure": True}, None),
    ({"display_name": "Zoe", "priority": "solar_preferred", "preserve_home_battery": True,
      "departure_priorities": {"0": "time_critical", "1": "solar_preferred"},
      "departure_limit_grid_import": {"2": True}},
     {"charge_from": "cheapest", "must_reach_by_departure": False},
     "Smart Schedule for Zoe: dropped per-day strategy (Mon time_critical, Tue solar_preferred), "
     "per-day no grid (Wed on), "
     "solar-preferred strategy and keep the home battery for the house"),
    # The oldest form: one clock for a set of weekdays.
    ({"display_name": "Old", "departure_time": "06:45", "departure_days": [1, 3]},
     {"charge_from": "cheapest", "departure_times": {1: "06:45", 3: "06:45"}}, None),
])
def test_stored_settings_migrate_to_charge_from_with_one_warning(caplog, stored, canonical, warning):
    with caplog.at_level(logging.WARNING, logger=ev_planner._LOGGER.name):
        settings = ev_planner.AutoScheduleSettings.from_dict(stored)
    for key, value in canonical.items():
        assert getattr(settings, key) == value, key
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings == ([warning] if warning else [])
    caplog.clear()
    # The migrated form is canonical: loading it again changes and logs nothing.
    with caplog.at_level(logging.WARNING, logger=ev_planner._LOGGER.name):
        again = ev_planner.AutoScheduleSettings.from_dict(settings.to_storage_dict())
    assert again.to_storage_dict() == settings.to_storage_dict()
    assert not caplog.records


def test_load_persists_the_migrated_settings_once(monkeypatch):
    saves = []

    async def update_store(store, merge):
        saves.append(merge if isinstance(merge, dict) else merge({}))
        return True

    async def no_fleet_vehicles(*args, **kwargs):
        return []

    monkeypatch.setattr(sys.modules["power_sync"], "_update_powerwall_store", update_store, raising=False)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", no_fleet_vehicles)

    def load(stored):
        class Store:
            async def async_load(self):
                return stored

            async def async_save(self, data):
                pass

        executor = object.__new__(ev_planner.AutoScheduleExecutor)
        executor.hass = types.SimpleNamespace(data={})
        executor.config_entry = types.SimpleNamespace(data={}, options={}, entry_id="entry-1")
        executor._settings, executor._state = {}, {}
        asyncio.run(executor.load_settings(Store()))
        return executor

    executor = load({"auto_schedule_settings": {
        "LRWTESSY000000001": dict(_TESSY_STORED), "5YJW3RT1E00000001": dict(_W3RT1E_STORED),
    }})
    assert executor._settings["LRWTESSY000000001"].charge_from == "solar_battery"
    [saved] = saves
    stored = saved["auto_schedule_settings"]
    assert stored["LRWTESSY000000001"]["home_battery_floor"] == 30
    assert stored["5YJW3RT1E00000001"]["charge_from"] == "cheapest"
    assert all("departure_max_grid_price_cents" not in car and "priority" not in car for car in stored.values())
    load({"auto_schedule_settings": stored})
    assert len(saves) == 1


@pytest.mark.parametrize("bad", [
    {"charge_from": "grid_only"},
    {"charge_from": "custom"},
    {"home_battery_floor": 101},
    {"home_battery_floor": -1},
    {"home_battery_floor": 12.5},
    {"home_battery_floor": "30"},
    {"home_battery_floor": True},
    {"grid_after_floor": "true"},
    {"must_reach_by_departure": 1},
    {"target_soc": 0},
    {"target_soc": 101},
    {"target_soc": "80"},
    {"max_grid_price_cents": float("nan")},
])
def test_invalid_settings_are_rejected_without_partial_update(bad):
    settings = ev_planner.AutoScheduleSettings.from_dict({"vehicle_id": "car", "charge_from": "cheapest", "target_soc": 60})
    before = settings.to_dict()
    with pytest.raises(ValueError):
        _apply(settings, {"target_soc": 90, **bad})
    assert settings.to_dict() == before


@pytest.mark.parametrize("legacy", [
    {"departure_priorities": {"5": "solar_only"}},
    {"departure_max_grid_price_cents": {"5": 0}},
    {"departure_min_battery_to_start": {"0": 20}},
    {"departure_home_battery_min": {"0": 20}},
    {"departure_consume_battery_level": {"0": 30}},
    {"departure_stop_at_battery_floor": {"0": False}},
    {"departure_limit_grid_import": {"0": True}},
    {"departure_no_grid_import": {"0": True}},
    {"departure_preserve_home_battery": {"0": True}},
    {"min_battery_to_start": 20},
    {"home_battery_minimum": 20},
])
def test_per_day_rules_and_min_to_start_are_refused(legacy):
    settings = ev_planner.AutoScheduleSettings.from_dict({"vehicle_id": "car", "charge_from": "cheapest"})
    before = settings.to_dict()
    with pytest.raises(ValueError, match="no longer supported. Update the PowerSync app"):
        _apply(settings, {**legacy, "target_soc": 90})
    assert settings.to_dict() == before


@pytest.mark.parametrize("canonical,legacy,expected", [
    # Mobile 1.0.11 posts every legacy key; only the edited ones count.
    ({"charge_from": "cheapest", "home_battery_floor": 30}, {"limit_grid_import": True},
     {"charge_from": "solar_battery", "home_battery_floor": 30, "grid_after_floor": False}),
    ({"charge_from": "cheapest"}, {"limit_grid_import": True, "consume_battery_level": 40,
                                   "stop_at_battery_floor": False},
     {"charge_from": "solar_battery", "home_battery_floor": 40, "grid_after_floor": True}),
    ({"charge_from": "cheapest"}, {"no_grid_import": True}, {"charge_from": "solar_battery"}),
    ({"charge_from": "cheapest"}, {"priority": "time_critical"},
     {"charge_from": "cheapest", "must_reach_by_departure": True}),
    ({"charge_from": "cheapest", "must_reach_by_departure": True}, {"priority": "solar_only"},
     {"charge_from": "solar_only", "must_reach_by_departure": False}),
    ({"charge_from": "solar_battery", "home_battery_floor": 30}, {"preserve_home_battery": True},
     {"charge_from": "solar_only"}),
    ({"charge_from": "solar_battery", "home_battery_floor": 30, "must_reach_by_departure": True},
     {"stop_at_battery_floor": False},
     {"charge_from": "solar_battery", "grid_after_floor": True, "must_reach_by_departure": True}),
    ({"charge_from": "solar_battery", "home_battery_floor": 30}, {"limit_grid_import": False},
     {"charge_from": "cheapest", "home_battery_floor": 30}),
    # The stage-1 dashboard's "Charge from" name.
    ({"charge_from": "cheapest"}, {"charge_source": "solar_battery", "home_battery_floor": 25},
     {"charge_from": "solar_battery", "home_battery_floor": 25}),
    ({"charge_from": "solar_only"}, {"charge_source": "custom"}, {"charge_from": "solar_only"}),
])
def test_legacy_keys_from_older_clients_map_onto_charge_from(canonical, legacy, expected):
    settings = ev_planner.AutoScheduleSettings(vehicle_id="car", **canonical)
    echoed = {key: value for key, value in settings.to_dict().items() if key in (
        *_POLICY_KEYS, "no_grid_import", "charge_source", "min_battery_to_start",
        *ev_planner.LEGACY_DAY_POLICY_FIELDS)}
    updated = _apply(settings, {**echoed, **legacy})
    for key, value in expected.items():
        assert getattr(updated, key) == value, key


def test_echoing_the_whole_settings_dict_changes_nothing():
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="car", charge_from="solar_battery", home_battery_floor=30, must_reach_by_departure=True,
        departure_times={0: "07:30"},
    )
    before = settings.to_dict()
    after = _apply(copy_settings := ev_planner.AutoScheduleSettings.from_dict(settings.to_storage_dict()), dict(before))
    assert after.to_dict() == before
    assert copy_settings is after


@pytest.mark.asyncio
async def test_older_app_reads_and_writes_legacy_keys_through_the_api(smart_schedule_routes):
    """Mobile 1.0.11 posts every key it read; the API maps them onto "Charge from"."""
    executor, _, saved, storage, editor, status, _, req = smart_schedule_routes
    mobile = {
        "target_soc": 80, "departure_times": {"0": "07:30"},
        "departure_priorities": {}, "departure_min_battery_to_start": {},
        "departure_consume_battery_level": {}, "departure_stop_at_battery_floor": {},
        "departure_limit_grid_import": {}, "departure_preserve_home_battery": {},
        "priority": "cost_optimized", "min_battery_to_start": 0, "consume_battery_level": 30,
        "stop_at_battery_floor": True, "limit_grid_import": True, "preserve_home_battery": False,
    }
    code, reply = await editor.post(req(mobile))
    assert code == 200
    assert {key: reply["settings"][key] for key in ("charge_from", "home_battery_floor", "grid_after_floor")} == {
        "charge_from": "solar_battery", "home_battery_floor": 30, "grid_after_floor": False,
    }
    stored = saved["auto_schedule_settings"]["car"]
    assert stored["charge_from"] == "solar_battery" and "priority" not in stored
    for route in (editor, status):
        car = (await route.get(None))[1]["settings"]["car"]
        assert {key: car[key] for key in (
            "charge_source", "priority", "limit_grid_import", "no_grid_import", "consume_battery_level",
            "stop_at_battery_floor", "preserve_home_battery", "min_battery_to_start", "departure_time",
            "departure_days", "departure_max_grid_price_cents",
        )} == {
            "charge_source": "solar_battery", "priority": "cost_optimized", "limit_grid_import": True,
            "no_grid_import": True, "consume_battery_level": 30, "stop_at_battery_floor": True,
            "preserve_home_battery": False, "min_battery_to_start": 0, "departure_time": "07:30",
            "departure_days": [0], "departure_max_grid_price_cents": {},
        }

    writes = storage.await_count
    for refused in ({"departure_priorities": {"5": "solar_only"}}, {"min_battery_to_start": 20}):
        code, reply = await editor.post(req({**mobile, **refused}))
        assert code == 400
        assert reply["error"] == (
            "Per-day battery and grid rules are no longer supported. Update the PowerSync app."
        )
    assert storage.await_count == writes


@pytest.mark.asyncio
async def test_guarded_edits_check_canonical_and_legacy_keys(smart_schedule_routes):
    executor, _, saved, storage, editor, _, _, req = smart_schedule_routes
    code, reply = await editor.post(req({"charge_from": "solar_battery", "expected_settings": {"charge_from": "cheapest"}}))
    assert code == 200 and reply["settings"]["charge_from"] == "solar_battery"
    code, reply = await editor.post(req({"charge_from": "solar_only", "expected_settings": {"charge_from": "cheapest"}}))
    assert code == 409 and reply["field"] == "charge_from"
    code, reply = await editor.post(req({"grid_after_floor": True, "expected_settings": {"grid_after_floor": False}}))
    assert code == 200 and executor.get_settings("car").grid_after_floor is True
    # Older editors guard the derived names they read back.
    code, _ = await editor.post(req({"stop_at_battery_floor": True, "expected_settings": {"stop_at_battery_floor": False}}))
    assert code == 200 and executor.get_settings("car").grid_after_floor is False
    code, reply = await editor.post(req({"limit_grid_import": False, "expected_settings": {"limit_grid_import": False}}))
    assert code == 409 and reply["field"] == "limit_grid_import"
    assert executor.get_settings("car").charge_from == saved["auto_schedule_settings"]["car"]["charge_from"] == "solar_battery"


def test_vehicle_charger_config_syncs_generic_status_entity():
    settings = ev_planner.AutoScheduleSettings()

    settings.apply_charger_config({
        "charger_type": "generic",
        "min_amps": 6,
        "max_amps": 24,
        "voltage": 240,
        "phases": 3,
        "charger_switch_entity": "switch.garage_ev",
        "charger_amps_entity": "number.garage_ev_current",
        "charger_status_entity": "sensor.garage_ev_status",
    })

    assert settings.charger_type == "generic"
    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 24
    assert settings.voltage == 240
    assert settings.phases == 3
    assert settings.charger_status_entity == "sensor.garage_ev_status"


def test_vehicle_charger_config_syncs_app_charge_amp_aliases():
    settings = ev_planner.AutoScheduleSettings(
        min_charge_amps=5,
        max_charge_amps=32,
    )

    settings.apply_charger_config({
        "min_charge_amps": 6,
        "max_charge_amps": 15,
        "voltage": 240,
        "phases": 1,
    })

    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 15
    assert settings.voltage == 240
    assert settings.phases == 1


def test_vehicle_charger_config_syncs_nonempty_display_name():
    settings = ev_planner.AutoScheduleSettings(display_name="EV")

    settings.apply_charger_config({"display_name": "W3RT1E"})

    assert settings.display_name == "W3RT1E"

    settings.apply_charger_config({"display_name": ""})

    assert settings.display_name == "W3RT1E"


def test_auto_schedule_states_hide_disabled_cached_plan():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {
        "tessy": ev_planner.AutoScheduleSettings(
            enabled=False,
            vehicle_id="tessy",
            display_name="TESSY",
        ),
    }
    executor._state = {
        "tessy": ev_planner.AutoScheduleState(
            vehicle_id="tessy",
            is_charging=True,
            last_decision="waiting",
            last_decision_reason="Waiting for planned deadline window",
            current_plan=types.SimpleNamespace(
                windows=[object()],
                estimated_solar_kwh=0,
                estimated_grid_kwh=13,
                estimated_cost_cents=403,
                battery_capacity_kwh=60,
                effective_battery_capacity_kwh=60,
                battery_capacity_source="manual",
            ),
        ),
    }

    states = executor.get_all_states()

    assert states["tessy"]["enabled"] is False
    assert states["tessy"]["display_name"] == "TESSY"
    assert states["tessy"]["is_charging"] is False
    assert states["tessy"]["last_decision"] == "disabled"
    assert states["tessy"]["plan_summary"] is None
    assert executor.get_all_states(enabled_only=True) == {}


def test_auto_schedule_states_keep_enabled_vehicle_identity_and_plan():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {
        "w3rt1e": ev_planner.AutoScheduleSettings(
            enabled=True,
            vehicle_id="w3rt1e",
            display_name="W3RT1E",
        ),
    }
    executor._state = {
        "w3rt1e": ev_planner.AutoScheduleState(
            vehicle_id="w3rt1e",
            is_charging=True,
            last_decision="charging",
        ),
    }

    states = executor.get_all_states(enabled_only=True)

    assert states["w3rt1e"]["enabled"] is True
    assert states["w3rt1e"]["display_name"] == "W3RT1E"
    assert states["w3rt1e"]["is_charging"] is True
    assert states["w3rt1e"]["last_decision"] == "charging"


def test_auto_schedule_plan_presentation_is_offset_safe_and_read_only():
    plan = ev_planner.ChargingPlan(
        vehicle_id="tessy",
        current_soc=55,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-10-04T01:30:00+10:00",
                end_time="2026-10-04T02:30:00+10:00",
                source="solar_surplus",
                estimated_power_kw=7,
                estimated_energy_kwh=7,
                price_cents_kwh=0,
                reason="solar_forecast",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-10-04T03:30:00+11:00",
                end_time="2026-10-04T04:30:00+11:00",
                source="grid_offpeak",
                estimated_power_kw=7,
                estimated_energy_kwh=7,
                price_cents_kwh=12,
                reason="offpeak_rate",
            ),
        ],
    )
    state = ev_planner.AutoScheduleState(
        vehicle_id="tessy",
        current_plan=plan,
        last_plan_update=datetime(2026, 10, 3, 14, tzinfo=timezone.utc),
    )

    snapshot = state.plan_presentation_snapshot(
        datetime(2026, 10, 3, 16, tzinfo=timezone.utc)
    )

    assert snapshot == {
        "status": "active",
        "window": {
            "start_time": "2026-10-04T01:30:00+10:00",
            "end_time": "2026-10-04T02:30:00+10:00",
            "source": "solar_surplus",
        },
        "last_plan_update": "2026-10-03T14:00:00+00:00",
    }
    # Presentation does not alter the executable plan or its raw source.
    assert plan.windows[0].source == "solar_surplus"
    assert len(plan.windows) == 2


def test_auto_schedule_plan_presentation_distinguishes_no_plan_and_stale():
    now = datetime(2026, 10, 3, 12, tzinfo=timezone.utc)
    assert ev_planner.AutoScheduleState(vehicle_id="tessy").plan_presentation_snapshot(now)["status"] == "no_plan"

    stale_plan = types.SimpleNamespace(windows=[
        types.SimpleNamespace(
            start_time="2026-10-03T08:00:00+00:00",
            end_time="2026-10-03T09:00:00+00:00",
            source="grid_offpeak",
        ),
    ])
    assert ev_planner.AutoScheduleState(
        vehicle_id="tessy", current_plan=stale_plan
    ).plan_presentation_snapshot(now)["status"] == "stale"


def test_auto_schedule_fresh_empty_plan_is_unmet_not_stale():
    """Ticket 231: a plan regenerated every 5 min with no window that fits the
    09:00 departure (0 windows, can_meet=False) showed "plan is stale"."""
    now = datetime(2026, 12, 6, 10, 15, tzinfo=timezone.utc)
    warning = "Planned 0.0kWh but need 15.3kWh within configured price and site limits"
    plan = ev_planner.ChargingPlan(
        vehicle_id="LRWY0000000006919",
        current_soc=57,
        target_soc=80,
        target_time="2026-12-07T09:00:00",
        energy_needed_kwh=15.3,
        windows=[],
        can_meet_target=False,
        warning=warning,
    )
    snapshot = ev_planner.AutoScheduleState(
        vehicle_id="LRWY0000000006919",
        current_plan=plan,
        last_plan_update=now,
    ).plan_presentation_snapshot(now)
    assert snapshot["status"] == "unmet"
    assert snapshot["window"] is None
    assert snapshot["reason"] == warning
    assert snapshot["target_time"] == "2026-12-07T09:00:00"
    assert snapshot["last_plan_update"] == now.isoformat()

    # Already at target: an empty plan that meets its goal plans nothing.
    met = ev_planner.ChargingPlan(
        vehicle_id="tessy", current_soc=80, target_soc=80, target_time=None,
        energy_needed_kwh=0, windows=[], can_meet_target=True,
    )
    assert ev_planner.AutoScheduleState(
        vehicle_id="tessy", current_plan=met, last_plan_update=now,
    ).plan_presentation_snapshot(now)["status"] == "no_plan"


def test_auto_schedule_plan_presentation_says_charging_outside_planned_windows():
    """Live 2026-12-02: a car charging on free grid showed "Next 12:00" as its window."""
    plan = types.SimpleNamespace(windows=[
        types.SimpleNamespace(
            start_time="2026-12-02T12:00:00+10:00",
            end_time="2026-12-02T13:00:00+10:00",
            source="grid_offpeak",
        ),
    ])
    now = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)  # 11:00 AEST
    charging = ev_planner.AutoScheduleState(
        vehicle_id="tessy", current_plan=plan, is_charging=True,
        last_decision_reason="Free grid power (0.0c/kWh)",
    ).plan_presentation_snapshot(now)
    assert charging["status"] == "charging"
    assert charging["window"] is None
    assert charging["reason"] == "Free grid power (0.0c/kWh)"
    idle = ev_planner.AutoScheduleState(
        vehicle_id="tessy", current_plan=plan,
    ).plan_presentation_snapshot(now)
    assert idle["status"] == "next"


def test_auto_schedule_sync_reads_app_vehicle_config_store():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "ble_teslablefbd",
                    "charger_type": "tesla",
                    "min_amps": 5,
                    "max_amps": 15,
                    "voltage": 240,
                    "phases": 1,
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})

    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="ble_teslablefbd",
        max_charge_amps=32,
        voltage=230,
    )

    executor._sync_charger_params_from_vehicle_configs(
        "ble_teslablefbd",
        settings,
    )

    assert settings.max_charge_amps == 15
    assert settings.voltage == 240
    assert settings.phases == 1


def test_auto_schedule_sync_reads_app_charge_amp_aliases():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "ble_teslablefbd",
                    "charger_type": "tesla",
                    "min_charge_amps": 6,
                    "max_charge_amps": 15,
                    "voltage": 240,
                    "phases": 1,
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})

    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="ble_teslablefbd",
        min_charge_amps=5,
        max_charge_amps=32,
        voltage=230,
    )

    executor._sync_charger_params_from_vehicle_configs(
        "ble_teslablefbd",
        settings,
    )

    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 15
    assert settings.voltage == 240
    assert settings.phases == 1


def test_auto_schedule_sync_normalizes_stale_synthetic_backend():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "generic_ev",
                    "charger_type": "ocpp",
                    "charger_switch_entity": "switch.charger_charge_control",
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"generic_charger_enabled": True},
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="generic_ev",
        charger_type="ocpp",
    )

    executor._sync_charger_params_from_vehicle_configs(
        "generic_ev",
        settings,
    )

    assert settings.charger_type == "generic"
    assert (
        settings.charger_switch_entity
        == "switch.charger_charge_control"
    )


def test_generic_options_override_stale_app_profile_entities():
    """A saved Generic Charger replacement wins over legacy generic_ev data."""
    opts = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.replacement",
        "generic_charger_amps_entity": "number.replacement_amps",
        "generic_charger_status_entity": "sensor.replacement_status",
        "generic_charger_power_entity": "sensor.replacement_power",
    }
    params = ev_planner._with_configured_charger_entities(
        types.SimpleNamespace(),
        {
            "vehicle_id": "generic_ev",
            "charger_switch_entity": "input_boolean.deleted",
            "charger_amps_entity": "number.old_amps",
            "charger_status_entity": "sensor.old_status",
            "charger_power_entity": "sensor.old_power",
        },
        opts,
        "generic",
    )

    assert params == {
        "vehicle_id": "generic_ev",
        "charger_switch_entity": "switch.replacement",
        "charger_amps_entity": "number.replacement_amps",
        "charger_status_entity": "sensor.replacement_status",
        "charger_power_entity": "sensor.replacement_power",
    }


def test_coordinated_generic_start_uses_replaced_switch_over_stale_app_profile(monkeypatch):
    """Ticket 477: Scheduled starts must not use a deleted switch from the app profile."""
    opts = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.garo_charging_enable_disable",
        "generic_charger_status_entity": "sensor.garo_status_powersync",
    }
    store = types.SimpleNamespace(_data={"vehicle_charging_configs": [{
        "vehicle_id": "generic_ev",
        "charger_type": "generic",
        "charger_switch_entity": "input_boolean.garo_on_off",
        "charger_status_entity": "sensor.garo_status_powersync",
        "max_amps": 16,
        "phases": 3,
    }]})
    hass = types.SimpleNamespace(data={ev_planner.DOMAIN: {"entry-1": {"automation_store": store}}})
    entry = types.SimpleNamespace(entry_id="entry-1", data={}, options=opts)
    monkeypatch.setattr(ev_planner, "_get_optimizer_battery_params", lambda *_: {})

    for builder in (ev_planner._build_dynamic_charging_params, ev_planner._build_dynamic_stop_params):
        kwargs = {"owner_mode": "scheduled"} if builder is ev_planner._build_dynamic_charging_params else {}
        params = builder(hass, ev_planner.DOMAIN, entry, opts, **kwargs)
        assert params["vehicle_id"] == "generic_ev"
        assert params["charger_switch_entity"] == "switch.garo_charging_enable_disable"
        assert params["max_charge_amps"] == 16


def test_solar_surplus_generic_fill_uses_replaced_switch_over_stale_app_profile():
    """Ticket 477 variant: the solar-surplus start path follows the same option rule."""
    source = (Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py").read_text()
    tree = ast.parse(source)
    function = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "auto_evaluate_automations"
    )
    block = next(
        node for node in ast.walk(function)
        if isinstance(node, ast.If)
        and "vc_charger_type" in ast.unparse(node.test)
        and "CONF_GENERIC_CHARGER_ENABLED" in ast.unparse(node.test)
    )
    opts = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.garo_charging_enable_disable",
        "generic_charger_status_entity": "sensor.garo_status_powersync",
    }
    code = compile(ast.Module(body=[block], type_ignores=[]), "<solar_surplus_generic_fill>", "exec")

    def run(vc):
        namespace = {
            "__name__": "power_sync._t477", "__package__": "power_sync",
            "vc": vc, "vc_charger_type": "generic", "_opts": opts,
            "CONF_GENERIC_CHARGER_ENABLED": "generic_charger_enabled",
            "CONF_GENERIC_CHARGER_SWITCH_ENTITY": "generic_charger_switch_entity",
            "CONF_GENERIC_CHARGER_AMPS_ENTITY": "generic_charger_amps_entity",
            "CONF_GENERIC_CHARGER_STATUS_ENTITY": "generic_charger_status_entity",
            "CONF_GENERIC_CHARGER_POWER_ENTITY": "generic_charger_power_entity",
        }
        exec(code, namespace)
        return vc

    stale = run({"vehicle_id": "generic_ev", "charger_switch_entity": "input_boolean.garo_on_off"})
    assert stale["charger_switch_entity"] == "switch.garo_charging_enable_disable"
    assert stale["charger_status_entity"] == "sensor.garo_status_powersync"
    # Profiles without the synthetic id keep their own entity (existing rule).
    assert run({"charger_switch_entity": "switch.unnamed"})["charger_switch_entity"] == "switch.unnamed"
    # A distinct per-vehicle generic profile keeps its own loadpoint entity.
    own = run({"vehicle_id": "car_b", "charger_switch_entity": "switch.car_b"})
    assert own["charger_switch_entity"] == "switch.car_b"
    assert own["charger_status_entity"] == "sensor.garo_status_powersync"


def test_auto_schedule_sync_matches_ble_prefix_alias():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "teslablefbd",
                    "max_amps": 15,
                    "voltage": 240,
                    "phases": 1,
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})

    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="ble_teslablefbd",
        max_charge_amps=32,
    )

    executor._sync_charger_params_from_vehicle_configs(
        "ble_teslablefbd",
        settings,
    )

    assert settings.max_charge_amps == 15


def test_configured_generic_entities_preserve_vehicle_overrides():
    params = {
        "charger_switch_entity": "switch.vehicle_ev",
        "charger_amps_entity": "number.vehicle_ev_current",
        "charger_status_entity": "sensor.vehicle_ev_status",
    }

    result = ev_planner._with_configured_charger_entities(
        None,
        params,
        {
            "generic_charger_switch_entity": "switch.global_ev",
            "generic_charger_amps_entity": "number.global_ev_current",
            "generic_charger_status_entity": "sensor.global_ev_status",
        },
        "generic",
    )

    assert result["charger_switch_entity"] == "switch.vehicle_ev"
    assert result["charger_amps_entity"] == "number.vehicle_ev_current"
    assert result["charger_status_entity"] == "sensor.vehicle_ev_status"


def test_power_to_amps_uses_vehicle_charger_phase_settings():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)

    single_phase = ev_planner.AutoScheduleSettings(
        voltage=230,
        phases=1,
        max_charge_amps=32,
    )
    three_phase = ev_planner.AutoScheduleSettings(
        voltage=230,
        phases=3,
        max_charge_amps=32,
    )

    assert executor._power_to_amps_for_settings(6900, single_phase) == 30
    assert executor._power_to_amps_for_settings(6900, three_phase) == 10


def test_successful_smart_schedule_rates_are_suppressed_per_vehicle(monkeypatch):
    """A second car or repeated plan evaluation must not replay paid targets."""
    from unittest.mock import AsyncMock

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace()
    executor.config_entry = types.SimpleNamespace(data={}, options={})
    executor._current_charge_amps = {}
    executor._charge_rate_change_threshold = 1
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._resolve_vehicle_vin = lambda vehicle: vehicle
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "_with_configured_charger_entities", lambda _hass, params, *_: params)
    calls = []

    async def rate(_hass, _entry, vehicle, amps, params):
        calls.append((vehicle, amps))
        return True

    boundary = types.ModuleType("power_sync.automations.actions")
    boundary._set_vehicle_amps = rate
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", boundary)
    settings = ev_planner.AutoScheduleSettings(voltage=230, phases=1, max_charge_amps=32)

    async def replay():
        for _ in range(40):
            assert await executor._set_vehicle_charge_rate("VIN_A", 3680, settings)
            assert await executor._set_vehicle_charge_rate("VIN_B", 1840, settings)
        assert calls == [("VIN_A", 16), ("VIN_B", 8)]
        assert await executor._set_vehicle_charge_rate("VIN_A", 3910, settings)
        assert await executor._set_vehicle_charge_rate("VIN_B", 1840, settings)
        assert calls == [("VIN_A", 16), ("VIN_B", 8), ("VIN_A", 17)]

    asyncio.run(replay())


def test_power_to_amps_uses_configured_vehicle_minimum():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    settings = ev_planner.AutoScheduleSettings(
        min_charge_amps=8,
        max_charge_amps=10,
        voltage=240,
        phases=1,
    )

    assert executor._power_to_amps_for_settings(1000, settings) == 8
    assert executor._power_to_amps_for_settings(10000, settings) == 10

    malformed_legacy = ev_planner.AutoScheduleSettings(
        min_charge_amps=16,
        max_charge_amps=10,
        voltage=240,
        phases=1,
    )
    assert executor._power_to_amps_for_settings(1000, malformed_legacy) == 10


def test_legacy_numeric_schedule_uses_resolved_vehicle_current_and_capacity():
    secondary_vin = "5YJTEST0000000002"
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": secondary_vin,
                    "display_name": "Secondary EV",
                    "charger_type": "tesla",
                    "min_amps": 6,
                    "max_amps": 10,
                    "voltage": 240,
                    "phases": 1,
                    "battery_capacity_kwh": 86,
                },
            ],
        },
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {"automation_store": automation_store},
            },
        },
    )
    entry = types.SimpleNamespace(entry_id="entry-1", data={}, options={})
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})
    executor._resolve_vehicle_vin = lambda vehicle_id: (
        secondary_vin if vehicle_id == "2" else None
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="2",
        min_charge_amps=5,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    resolved = executor.resolve_vehicle_capacity("2", settings)

    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 10
    assert settings.voltage == 240
    assert settings.phases == 1
    assert settings.get_max_charge_power_kw() == 2.4
    assert resolved.effective_battery_capacity_kwh == 86
    assert resolved.battery_capacity_source == "manual"


def test_stored_default_migrates_to_configured_generic_id():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    stored_data = {
        "auto_schedule_settings": {
            "_default": {
                "enabled": True,
                "vehicle_id": "_default",
                "charger_type": "tesla",
            }
        },
        "cached_vehicle_soc": {
            "_default": {"soc": 61},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is True
    assert set(stored_data["auto_schedule_settings"]) == {"generic_ev"}
    assert (
        stored_data["auto_schedule_settings"]["generic_ev"]["vehicle_id"]
        == "generic_ev"
    )
    assert stored_data["cached_vehicle_soc"] == {
        "generic_ev": {"soc": 61},
    }


def test_existing_canonical_generic_settings_win_over_default():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    stored_data = {
        "auto_schedule_settings": {
            "_default": {"enabled": True, "charger_type": "tesla"},
            "generic_ev": {"enabled": False, "charger_type": "ocpp"},
        },
    }

    ev_planner._normalize_stored_auto_schedule_ids(None, entry, stored_data)

    assert stored_data["auto_schedule_settings"] == {
        "generic_ev": {
            "enabled": False,
            "vehicle_id": "generic_ev",
            "charger_type": "generic",
        },
    }


def test_existing_synthetic_backend_is_normalized_without_default_row():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    stored_data = {
        "auto_schedule_settings": {
            "generic_ev": {
                "enabled": True,
                "vehicle_id": "generic_ev",
                "charger_type": "ocpp",
            },
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is True
    assert (
        stored_data["auto_schedule_settings"]["generic_ev"]["charger_type"]
        == "generic"
    )


def test_tesla_default_settings_remain_backward_compatible():
    entry = types.SimpleNamespace(data={}, options={})
    stored_data = {
        "auto_schedule_settings": {
            "_default": {"enabled": True, "charger_type": "tesla"},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is False
    assert "_default" in stored_data["auto_schedule_settings"]


def test_stable_vehicle_settings_remove_legacy_phantom_rows():
    entry = types.SimpleNamespace(data={}, options={})
    stored_data = {
        "auto_schedule_settings": {
            "_default": {"enabled": False, "charger_type": "tesla"},
            "1": {"enabled": False, "charger_type": "tesla"},
            "5YJTEST0000000001": {
                "enabled": True,
                "charger_type": "tesla",
            },
        },
        "cached_vehicle_soc": {
            "_default": {"soc": 40},
            "1": {"soc": 45},
            "5YJTEST0000000001": {"soc": 50},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is True
    assert set(stored_data["auto_schedule_settings"]) == {"5YJTEST0000000001"}
    assert set(stored_data["cached_vehicle_soc"]) == {"5YJTEST0000000001"}


def test_paired_ble_auto_schedule_profile_is_coalesced_into_existing_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha",
            "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
        },
    )
    stored_data = {
        "auto_schedule_settings": {
            vin: {
                "enabled": True,
                "display_name": "Canonical Tesla",
                "charger_type": "tesla",
            },
            "ble_bridge_alpha": {
                "enabled": False,
                "display_name": "Stale BLE alias",
                "charger_type": "tesla",
            },
        },
        "cached_vehicle_soc": {
            vin: {"soc": 61},
            "ble_bridge_alpha": {"soc": 42},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
        fleet_vins=[vin],
        resolved_prefixes=["bridge_alpha"],
    )

    assert changed is True
    assert stored_data["auto_schedule_settings"] == {
        vin: {
            "enabled": True,
            "display_name": "Canonical Tesla",
            "charger_type": "tesla",
            "vehicle_id": vin,
        }
    }
    assert stored_data["cached_vehicle_soc"] == {vin: {"soc": 61}}


def test_paired_ble_only_auto_schedule_profile_migrates_to_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha",
            "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
        },
    )
    stored_data = {
        "auto_schedule_settings": {
            "ble_bridge_alpha": {
                "enabled": True,
                "display_name": "Tesla BLE",
                "charger_type": "tesla",
            },
        },
        "cached_vehicle_soc": {
            "ble_bridge_alpha": {"soc": 57},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
        fleet_vins=[vin],
        resolved_prefixes=["bridge_alpha"],
    )

    assert changed is True
    assert stored_data["auto_schedule_settings"] == {
        vin: {
            "enabled": True,
            "display_name": "Tesla BLE",
            "charger_type": "tesla",
            "vehicle_id": vin,
        }
    }
    assert stored_data["cached_vehicle_soc"] == {vin: {"soc": 57}}


def test_paired_ble_runtime_updates_use_canonical_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha",
            "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._fleet_vins = (vin,)
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings(
        "ble_bridge_alpha",
        {"enabled": True, "vehicle_id": "ble_bridge_alpha"},
    )

    assert settings.vehicle_id == vin
    assert set(executor._settings) == {vin}


def test_ble_only_storage_drops_ambiguous_fleet_profiles_and_keeps_aliases():
    vin_a = "5YJTEST0000000001"
    vin_b = "5YJTEST0000000002"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        },
    )
    stored_data = {
        "auto_schedule_settings": {
            vin_a: {"enabled": True, "charger_type": "ocpp"},
            vin_b: {"enabled": True, "charger_type": "ocpp"},
            "ble_tesla_flinn": {"enabled": True, "charger_type": "tesla"},
        },
        "cached_vehicle_soc": {
            vin_a: {"soc": 60},
            vin_b: {"soc": 61},
            "ble_tesla_flinn": {"soc": 67},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
        fleet_vins=[vin_a, vin_b],
        resolved_prefixes=["tesla_yf88", "tesla_flinn"],
    )

    assert changed is True
    assert stored_data["auto_schedule_settings"] == {
        "ble_tesla_flinn": {
            "enabled": True,
            "charger_type": "tesla",
            "vehicle_id": "ble_tesla_flinn",
        }
    }
    assert stored_data["cached_vehicle_soc"] == {
        "ble_tesla_flinn": {"soc": 67},
    }

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._fleet_vins = (vin_a, vin_b)
    executor._resolved_ble_prefixes = ("tesla_yf88", "tesla_flinn")
    executor._settings = {}
    executor._state = {}
    settings = executor.update_settings("ble_tesla_yf88", {"enabled": True})

    assert settings.vehicle_id == "ble_tesla_yf88"
    assert set(executor._settings) == {"ble_tesla_yf88"}


def test_autodiscovered_ble_runtime_updates_use_canonical_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "tesla_ble",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._fleet_vins = (vin,)
    executor._resolved_ble_prefixes = ("garage_ble",)
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings(
        "ble_garage_ble",
        {"enabled": True},
    )

    assert settings.vehicle_id == vin
    assert set(executor._settings) == {vin}


def test_missing_vehicle_id_updates_canonical_generic_settings():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings("_default", {"enabled": True})

    assert settings.vehicle_id == "generic_ev"
    assert set(executor._settings) == {"generic_ev"}


def test_generic_charger_load_provisions_disabled_runtime_schedule_candidate(monkeypatch):
    """A first Generic Charger schedule can be configured without a saved row."""
    class Store:
        saved = []

        async def async_load(self):
            return {}

        async def async_save(self, data):
            self.saved.append(data)

    async def no_fleet_vehicles(*args, **kwargs):
        return []

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", no_fleet_vehicles)
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(data={})
    executor.config_entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
        entry_id="entry-1",
    )
    executor._settings = {}
    executor._state = {}

    store = Store()
    asyncio.run(executor.load_settings(store))

    assert set(executor._settings) == {"generic_ev"}
    assert executor._settings["generic_ev"].enabled is False
    assert executor._settings["generic_ev"].charger_type == "generic"
    assert set(executor._state) == {"generic_ev"}
    assert store.saved == []


def test_configured_generic_backend_overrides_stale_ocpp_synthetic_type():
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="generic_ev",
        charger_type="ocpp",
    )

    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {"generic_charger_enabled": True},
    ) == "generic"


def test_real_vin_preserves_explicit_ocpp_backend():
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="5YJTEST0000000002",
        charger_type="ocpp",
    )

    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {"generic_charger_enabled": True},
    ) == "ocpp"


def test_disabled_sigenergy_charger_falls_back_from_saved_vin_profile():
    """Ticket 478: a Tesla schedule saved with the Sigenergy charger kept
    sending Modbus amp commands after the charger was disabled."""
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="LRWYTEST000000001",
        charger_type="sigenergy",
    )

    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {"sigenergy_charger_enabled": False},
    ) == "tesla"
    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {},
    ) == "tesla"
    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {"sigenergy_charger_enabled": True},
    ) == "sigenergy"


def test_stale_synthetic_ocpp_start_uses_configured_generic_backend(monkeypatch):
    captured = {}
    fake_actions = types.ModuleType("power_sync.automations.actions")

    async def fake_start(hass, entry, params, context=None):
        captured.update(params)
        return True

    fake_actions._action_start_ev_charging_dynamic = fake_start
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.actions",
        fake_actions,
    )
    monkeypatch.setattr(
        ev_planner,
        "_get_optimizer_battery_params",
        lambda *args, **kwargs: {},
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: types.SimpleNamespace(weekday=lambda: 0),
    )

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace()
    executor.config_entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.charger_charge_control",
        },
    )
    executor._last_external_smart_schedule_stops = {}
    executor._resolve_vehicle_vin = lambda vehicle_id: None
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id="generic_ev",
        charger_type="ocpp",
    )
    state = ev_planner.AutoScheduleState(vehicle_id="generic_ev")

    asyncio.run(
        executor._start_charging(
            "generic_ev",
            settings,
            state,
            "price_level_charging",
        )
    )

    assert state.is_charging is True
    assert captured["charger_type"] == "generic"
    assert captured["vehicle_id"] == "generic_ev"
    assert captured["vehicle_vin"] == "generic_ev"
    assert (
        captured["charger_switch_entity"]
        == "switch.charger_charge_control"
    )


def test_failed_start_backoff_suppresses_immediate_retry(monkeypatch):
    calls = []
    fake_actions = types.ModuleType("power_sync.automations.actions")

    async def fake_start(*args, **kwargs):
        calls.append(True)
        return True

    fake_actions._action_start_ev_charging_dynamic = fake_start
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.actions",
        fake_actions,
    )
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 100.0)

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._start_failure_state = {
        "generic_ev": (1, 130.0),
    }

    started = asyncio.run(
        executor._start_charging(
            "generic_ev",
            ev_planner.AutoScheduleSettings(vehicle_id="generic_ev"),
            ev_planner.AutoScheduleState(vehicle_id="generic_ev"),
            "price_level_charging",
        )
    )

    assert started is False
    assert calls == []


def test_failed_start_backoff_is_exponential_and_bounded(monkeypatch):
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 100.0)
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._start_failure_state = {}

    delays = [
        executor._record_start_failure("generic_ev")[1]
        for _ in range(10)
    ]

    assert delays[:4] == [30, 60, 120, 240]
    assert delays[-1] == ev_planner.AUTO_SCHEDULE_START_RETRY_MAX_SECONDS


def test_action_smart_schedule_save_reports_storage_failure(monkeypatch):
    import pytest

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {"car": ev_planner.AutoScheduleSettings(vehicle_id="car", enabled=True)}
    executor._cached_soc = {}
    failed_save = AsyncMock(side_effect=OSError("disk full"))
    monkeypatch.setattr(sys.modules["power_sync"], "_update_powerwall_store", failed_save, raising=False)
    store = types.SimpleNamespace(async_save=AsyncMock())
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(executor.save_settings(store, raise_errors=True))
    failed_save.assert_awaited_once()


@pytest.mark.asyncio
async def test_linked_tesla_target_round_trip_uses_vehicle_readback_and_survives_restart(
    smart_schedule_routes, monkeypatch,
):
    from power_sync.automations import tesla_target_sync as sync
    from unittest.mock import Mock

    executor, runtime, saved, _, settings_view, status_view, toggle, request = smart_schedule_routes
    vin = "5YJTEST0000000001"
    executor.hass.bus = types.SimpleNamespace(async_fire=Mock())
    coordinator = sync.TeslaTargetSync(executor.hass, executor.config_entry, executor, runtime["store"])
    executor.target_sync = coordinator
    clock = [1000.0]
    monkeypatch.setattr(sync, "time", types.SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(coordinator, "request", Mock())
    sample = AsyncMock(return_value=(999.0, 80))
    monkeypatch.setattr(coordinator, "_sample", sample)
    monkeypatch.setattr(coordinator, "_read", lambda _: sample.return_value)
    writer = AsyncMock(return_value=True)
    fake = types.ModuleType("power_sync.automations.actions")
    fake._action_set_ev_charge_limit = writer
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    query = types.SimpleNamespace(query={"target_only": "1", "vehicle_id": vin})
    async def edit(**fields):
        code, reply = await settings_view.post(request({"vehicle_id": vin, **fields}))
        assert code == 200, reply

    await edit(enabled=True, target_soc=70)
    await coordinator._tick(vin)
    assert writer.await_args.args[-1]["percent"] == 70
    assert writer.await_args.args[-1]["vehicle_vin"] == vin
    assert (await status_view.get(query))[1]["target_sync_status"]["status"] == "pending"
    # An unchanged old report cannot confirm or retry the submitted command.
    await coordinator._tick(vin)
    assert writer.await_count == 1
    clock[0] += 2
    sample.return_value = (clock[0], 70)
    await coordinator._tick(vin)
    assert (await status_view.get(query))[1]["target_sync_status"]["status"] == "synced"
    # A newer change in the Tesla app changes the saved target with no echo.
    clock[0] += 2
    sample.return_value = (clock[0], 85)
    await coordinator._tick(vin)
    persisted = saved["auto_schedule_settings"][vin]
    assert persisted["target_soc"] == 85
    restored = ev_planner.AutoScheduleSettings.from_dict(persisted)
    assert restored._tesla_target_link["baseline"] == 85
    assert "_tesla_target_link" not in restored.to_dict()
    assert writer.await_count == 1
    # A new app edit invalidates any previous pending write. Disabling the
    # schedule also revokes a captured transport callback before submission.
    await edit(target_soc=75)
    clock[0] += 1
    await coordinator._tick(vin)
    params = writer.await_args.args[-1]
    assert params["percent"] == 75 and params["_target_sync_current"]()
    # A coordinator update can precede the HA entity event during transport.
    old_sample = sample.return_value
    sample.return_value = (clock[0], 60)
    assert not params["_target_sync_current"]()
    assert vin in coordinator.dirty
    sample.return_value = old_sample
    assert (await toggle.post(request({"vehicle_id": vin, "enabled": False})))[0] == 200
    assert not params["_target_sync_current"]()
    await coordinator._tick(vin)
    assert (await status_view.get(query))[1] == {
        "success": True, "vehicle_id": vin, "enabled": False, "target_soc": 75,
    }
    assert saved["auto_schedule_settings"]["other"] == {"max_grid_price_cents": 8}
    assert (await status_view.get(types.SimpleNamespace(query={"target_only":"1","vehicle_id":"unknown"})))[0] == 404


def test_link_keeps_lower_initial_target_and_rejects_stale_or_superseded_vehicle_echo():
    from power_sync.automations.tesla_target_sync import TargetLink, reconcile
    target, link, send = reconcile(90, TargetLink(), 70, 100, 101)
    assert (target, send, link.baseline) == (70, False, 70)
    first = link.app_edit(70, 105)
    target, attempted, send = reconcile(75, first, 70, 106, 106)
    assert target == 75 and send
    from dataclasses import replace
    pending = replace(attempted, attempts=1, sent_at=106).app_edit(75, 107)
    target, pending, send = reconcile(85, pending, 75, 108, 108)
    assert target == 85 and send
    target, _, send = reconcile(85, pending, 60, 109, 109)
    assert target == 60 and not send
    target, _, send = reconcile(85, pending, 60, 5, 110)
    assert target == 85 and not send
    # A superseded command can reach Tesla even after its successor was confirmed.
    second = replace(attempted, attempts=1, sent_at=106).app_edit(75, 107)
    second = replace(second, sent_at=108, attempts=1)
    _, confirmed, send = reconcile(85, second, 85, 109, 109)
    assert not send and confirmed.baseline == 85
    target, _, send = reconcile(85, confirmed, 75, 110, 110)
    assert target == 85 and send
    # A fresh, explicit edit made while enabling supersedes a lower car setting.
    target, _, send = reconcile(90, TargetLink().app_edit(70, 110), 70, 111, 111)
    assert target == 90 and send


@pytest.mark.asyncio
async def test_target_sync_uses_exact_vehicle_reports_and_tracks_only_its_limit_entities(
    smart_schedule_routes, monkeypatch,
):
    from datetime import datetime, timezone
    from unittest.mock import Mock
    from power_sync.automations import tesla_target_sync as sync

    executor, runtime, *_ = smart_schedule_routes
    hass, entry = executor.hass, executor.config_entry
    vin = "5YJTEST0000000001"
    other = "5YJTEST0000000002"
    entry.options.update(ev_provider="both", tesla_ble_entity_prefix="left,right",
                         tesla_ble_vehicle_mapping=f"{vin}=right,{other}=left")
    when = datetime.now(timezone.utc)
    values = {"sensor.right_charge_limit": types.SimpleNamespace(state="65", last_reported=when),
              "sensor.left_charge_limit": types.SimpleNamespace(state="95", last_reported=when)}
    hass.states = types.SimpleNamespace(get=values.get)
    source = types.SimpleNamespace(vin=vin, source_charge_timestamp=when.timestamp()-4, charge_limit_soc=80)
    native = Mock(return_value=source)
    monkeypatch.setattr(sync, "get_tesla_vehicle_observation", native)
    monkeypatch.setattr(sync, "get_tesla_ble_observed_at", lambda _, state: state.last_reported if state else None)
    actions = types.ModuleType("power_sync.automations.actions")
    actions._get_tesla_ev_entity = AsyncMock(return_value="number.blue_charge_limit")
    actions._resolve_ble_prefix_for_vehicle = lambda h, e, v: "right" if v == vin else "left"
    monkeypatch.setitem(sys.modules, actions.__name__, actions)
    # No ha-tesla-ble car is installed, so its reader finds an empty registry.
    registry = types.ModuleType("homeassistant.helpers.entity_registry")
    registry.async_get = lambda _hass: types.SimpleNamespace(entities={})
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    monkeypatch.setattr(
        sys.modules["homeassistant.helpers"], "entity_registry", registry, raising=False)
    track = Mock(return_value=Mock())
    monkeypatch.setattr(sys.modules["homeassistant.helpers.event"], "async_track_state_change_event", track, raising=False)
    manager = sync.TeslaTargetSync(hass, entry, executor, runtime["store"])
    assert await manager._sample(vin) == (when.timestamp(), 65)
    assert track.call_args.args[1] == ("number.blue_charge_limit", "sensor.right_charge_limit")
    native.assert_called_once_with(hass, vin, preferred_entity_id="number.blue_charge_limit")
    values["sensor.right_charge_limit"].state = "unavailable"
    assert (await manager._sample(vin))[1] == 80
    source.vin = other
    assert await manager._sample(vin) is None
    manager.request = Mock()
    await track.call_args.args[2](None)
    manager.request.assert_called_once_with(vin)


# --- History-driven setting suggestions -------------------------------------

from datetime import timedelta as _timedelta
from types import SimpleNamespace as _NS

_BRISBANE = timezone(_timedelta(hours=10))


def _commute_points(weeks=4, *, start_soc=70.0, use=37.0):
    points = []
    monday = datetime(2026, 11, 2, tzinfo=_BRISBANE)
    for offset in range(weeks * 7):
        day = monday + _timedelta(days=offset)
        if day.weekday() >= 5:
            points.append(_NS(timestamp=day.replace(hour=9), soc=start_soc, home=True))
            continue
        out = day.replace(hour=7, minute=40)
        points += [
            _NS(timestamp=out - _timedelta(hours=1), soc=start_soc, home=True),
            _NS(timestamp=out, soc=start_soc - 2, home=False),
            _NS(timestamp=day.replace(hour=18), soc=start_soc - use, home=True),
        ]
    return points


def _suggestion_executor(monkeypatch, *, points, settings, store=object()):
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    recorder = _NS(history_points=lambda vehicle_id: list(points))
    coordinator = _NS(_ev_history_recorder=recorder,
                      _config=_NS(battery_capacity_wh=46_000))
    executor.hass = _NS(data={"power_sync": {"entry": {
        "optimization_coordinator": coordinator, "store": store,
    }}})
    executor.config_entry = _NS(entry_id="entry")
    executor._settings = {settings.vehicle_id: settings}
    executor.get_settings = lambda vehicle_id: executor._settings[vehicle_id]
    saved = []

    async def save(store_arg, vehicle_id, update, **_kwargs):
        saved.append((vehicle_id, dict(update)))
        for key, value in update.items():
            setattr(executor._settings[vehicle_id], key, value)
        return executor._settings[vehicle_id]

    executor.async_save_settings_update = save
    monkeypatch.setattr(ev_planner.dt_util, "now",
                        lambda: datetime(2026, 11, 29, 19, 0, tzinfo=_BRISBANE))
    return executor, saved


def _w3rt1e_settings(**overrides):
    data = {
        "enabled": True, "vehicle_id": "VIN8420", "target_soc": 70,
        "battery_capacity_kwh": 86,
        "departure_times": {str(d): "07:30" for d in range(7)},
        "charge_from": "solar_battery", "home_battery_floor": 30,
    }
    data.update(overrides)
    settings = ev_planner.AutoScheduleSettings.from_dict(data)
    settings.effective_battery_capacity_kwh = 86.0
    return settings


def test_auto_apply_suggestions_is_opt_in_and_round_trips():
    assert ev_planner.AutoScheduleSettings.from_dict({}).auto_apply_suggestions is False
    assert ev_planner.AutoScheduleSettings.from_dict(
        {"auto_apply_suggestions": "yes"}).auto_apply_suggestions is False
    settings = ev_planner.AutoScheduleSettings.from_dict({"auto_apply_suggestions": True})
    assert settings.to_dict()["auto_apply_suggestions"] is True
    assert ev_planner.AutoScheduleSettings.from_dict(
        settings.to_dict()).auto_apply_suggestions is True


def test_setting_suggestions_report_learning_without_history(monkeypatch):
    executor, _saved = _suggestion_executor(
        monkeypatch, points=[], settings=_w3rt1e_settings())
    result = executor.setting_suggestions("VIN8420")
    assert result["status"] == "learning"
    assert result["suggestions"] == [] and result["conflicts"] == []


def test_setting_suggestions_flag_w3rt1e_and_learn_the_routine(monkeypatch):
    executor, _saved = _suggestion_executor(
        monkeypatch, points=_commute_points(), settings=_w3rt1e_settings())
    result = executor.setting_suggestions("VIN8420")
    assert result["status"] == "ready" and result["auto_apply"] is False
    kinds = {(s["kind"], s.get("weekday")) for s in result["suggestions"]}
    assert ("remove_departure", 5) in kinds and ("remove_departure", 6) in kinds
    [conflict] = result["conflicts"]
    assert conflict["kind"] == "target_unreachable_without_grid"
    assert {"action": "set_target_soc", "target_soc": 65} in conflict["options"]


def test_accepting_suggestions_saves_only_what_was_accepted(monkeypatch):
    executor, saved = _suggestion_executor(
        monkeypatch, points=_commute_points(), settings=_w3rt1e_settings())
    outcome = asyncio.run(executor.async_apply_setting_suggestions(
        object(), "VIN8420", kinds=["remove_departure"]))
    assert saved == [("VIN8420", {"departure_times": {str(d): "07:30" for d in range(5)}})]
    assert outcome["applied"] == saved[0][1]
    # The policy was not touched.
    settings = executor._settings["VIN8420"]
    assert settings.charge_from == "solar_battery" and settings.grid_after_floor is False


def test_conflict_options_must_match_the_current_suggestion(monkeypatch):
    executor, saved = _suggestion_executor(
        monkeypatch, points=_commute_points(), settings=_w3rt1e_settings())
    with pytest.raises(ValueError):
        asyncio.run(executor.async_apply_setting_suggestions(
            object(), "VIN8420",
            option={"action": "set_target_soc", "target_soc": 20}))
    assert saved == []
    asyncio.run(executor.async_apply_setting_suggestions(
        object(), "VIN8420",
        option={"action": "allow_grid_after_floor", "grid_after_floor": True}))
    assert saved == [("VIN8420", {"grid_after_floor": True})]
    assert executor._settings["VIN8420"].stop_at_battery_floor is False


@pytest.mark.parametrize("opted_in", [False, True])
def test_auto_apply_runs_once_a_day_only_when_opted_in(monkeypatch, opted_in):
    settings = _w3rt1e_settings(auto_apply_suggestions=opted_in)
    executor, saved = _suggestion_executor(
        monkeypatch, points=_commute_points(), settings=settings)
    asyncio.run(executor._auto_apply_setting_suggestions())
    asyncio.run(executor._auto_apply_setting_suggestions())
    if not opted_in:
        assert saved == []
        return
    assert len(saved) == 1
    _vehicle, update = saved[0]
    # Departures/target only; never the battery or grid policy.
    assert set(update) <= {"departure_times", "target_soc"}


def test_car_set_limit_is_marked_and_cleared_by_an_app_edit():
    from power_sync.automations.tesla_target_sync import (
        TargetLink, reconcile, target_set_on_car,
    )
    from dataclasses import asdict
    # In sync at 50%; the owner raises the limit to 80% on the car.
    synced = TargetLink(baseline=50, observed_at=100)
    target, link, send = reconcile(50, synced, 80, 200, 201)
    assert (target, send, link.car_edit_at) == (80, False, 201)
    # Later matching reports keep the mark.
    _, kept, _ = reconcile(80, link, 80, 300, 301)
    assert kept.car_edit_at == 201
    # Restored from storage (and tolerated by an older journal without it).
    profile = _NS(_tesla_target_link=asdict(kept))
    assert target_set_on_car(profile)
    assert TargetLink.restore({k: v for k, v in asdict(kept).items() if k != "car_edit_at"}).car_edit_at == 0
    assert not target_set_on_car(_NS(_tesla_target_link={}))
    # Any app edit takes ownership back, and its acknowledgement keeps it.
    edited = kept.app_edit(80, 400)
    assert edited.car_edit_at == 0
    from dataclasses import replace
    _, acked, _ = reconcile(70, replace(edited, sent_at=401, attempts=1), 70, 402, 402)
    assert acked.car_edit_at == 0 and acked.baseline == 70


def test_auto_apply_never_overrides_a_limit_set_on_the_car(monkeypatch):
    """Live 2026-12-18: after a restart Learn re-saved 50% over TESSY's car-set 80%."""
    from dataclasses import asdict
    from power_sync.automations.tesla_target_sync import TargetLink
    settings = _w3rt1e_settings(
        auto_apply_suggestions=True, target_soc=50, charge_from="cheapest")
    settings._tesla_target_link = asdict(TargetLink(baseline=50, observed_at=1, car_edit_at=1))
    executor, saved = _suggestion_executor(
        monkeypatch, points=_commute_points(use=50.0, start_soc=90.0), settings=settings)
    assert any(s["kind"] == "target_soc" for s in executor.setting_suggestions("VIN8420")["suggestions"])
    asyncio.run(executor._auto_apply_setting_suggestions())
    assert all("target_soc" not in update for _vehicle, update in saved)
    assert executor._settings["VIN8420"].target_soc == 50
    # Without a car-side change the same raise is auto-applied.
    settings2 = _w3rt1e_settings(
        auto_apply_suggestions=True, target_soc=50, charge_from="cheapest")
    executor2, saved2 = _suggestion_executor(
        monkeypatch, points=_commute_points(use=50.0, start_soc=90.0), settings=settings2)
    asyncio.run(executor2._auto_apply_setting_suggestions())
    assert any(update.get("target_soc", 0) > 50 for _vehicle, update in saved2)


def _suggestions_view(hass, entry):
    tree = ast.parse((ROOT / "__init__.py").read_text())
    views = [n for n in tree.body if isinstance(n, ast.ClassDef)
             and n.name == "AutoScheduleSuggestionsView"]
    assert views, "AutoScheduleSuggestionsView must exist"
    namespace = {
        "HomeAssistantView": object, "HomeAssistant": object, "ConfigEntry": object,
        "DOMAIN": "power_sync",
        "web": types.SimpleNamespace(json_response=lambda data, status=200: (status, data)),
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(ast.Module(body=views, type_ignores=[]), "suggestion_view", "exec"), namespace)
    return namespace["AutoScheduleSuggestionsView"](hass, entry)


@pytest.mark.asyncio
async def test_suggestions_api_lists_and_applies_through_the_saved_settings(
    smart_schedule_routes, monkeypatch,
):
    executor, runtime, saved, _storage, get_post, status, _toggle, request = smart_schedule_routes
    code, _ = await get_post.post(request({
        "enabled": True, "target_soc": 70, "battery_capacity_kwh": 86,
        "departure_times": {str(d): "07:30" for d in range(7)},
        "charge_from": "solar_battery", "home_battery_floor": 30,
    }))
    assert code == 200
    runtime["optimization_coordinator"] = types.SimpleNamespace(
        _ev_history_recorder=types.SimpleNamespace(
            history_points=lambda vehicle_id: _commute_points() if vehicle_id == "car" else []),
        _config=types.SimpleNamespace(battery_capacity_wh=46_000),
    )
    monkeypatch.setattr(ev_planner.dt_util, "now",
                        lambda: datetime(2026, 11, 29, 19, 0, tzinfo=_BRISBANE))
    view = _suggestions_view(executor.hass, executor.config_entry)

    code, listed = await view.get(types.SimpleNamespace(query={"vehicle_id": "car"}))
    assert code == 200 and listed["suggestions"]["car"]["status"] == "ready"
    assert listed["suggestions"]["car"]["conflicts"]

    code, status_body = await status.get(types.SimpleNamespace(query={}))
    assert code == 200
    assert status_body["states"]["car"]["setting_suggestions"]["status"] == "ready"
    # A car new to Smart Schedule learns from its trips by default.
    assert status_body["settings"]["car"]["auto_apply_suggestions"] is True
    assert status_body["settings"]["car"]["charge_from"] == "solar_battery"
    assert status_body["settings"]["car"]["charge_source"] == "solar_battery"

    code, bad = await view.post(types.SimpleNamespace(
        json=AsyncMock(return_value={"vehicle_id": "car", "accept": ["stop_at_battery_floor"]})))
    assert code == 400 and not bad["success"]
    code, missing = await view.post(types.SimpleNamespace(
        json=AsyncMock(return_value={"vehicle_id": "nope", "accept": "all"})))
    assert code == 404

    code, applied = await view.post(types.SimpleNamespace(
        json=AsyncMock(return_value={"vehicle_id": "car", "accept": ["remove_departure"]})))
    assert code == 200 and applied["success"]
    assert applied["applied"]["departure_times"] == {str(d): "07:30" for d in range(5)}
    durable = saved["auto_schedule_settings"]["car"]
    assert set(durable["departure_times"]) == {str(d) for d in range(5)}
    assert durable["charge_from"] == "solar_battery" and durable["grid_after_floor"] is False


def _apply(settings, updates):
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = None
    return executor._apply_settings_update(settings.vehicle_id, settings, updates)


def test_new_cars_learn_from_trips_but_saved_cars_keep_their_settings():
    assert ev_planner.AutoScheduleSettings(vehicle_id="new").auto_apply_suggestions is True
    assert ev_planner.AutoScheduleSettings.from_dict({"vehicle_id": "old"}).auto_apply_suggestions is False


def test_tesla_target_suggestion_respects_the_50_percent_charge_limit_floor(monkeypatch):
    executor, _saved = _suggestion_executor(
        monkeypatch, points=_commute_points(use=15.0), settings=_w3rt1e_settings(target_soc=30))
    result = executor.setting_suggestions("VIN8420")
    # 15% daily use + 15% reserve would be 30%, below what a Tesla accepts.
    targets = [s["suggested"] for s in result["suggestions"] if s["kind"] == "target_soc"]
    assert targets == [50]


def test_learned_target_never_lowers_a_tesla_owner_target(monkeypatch):
    """Live 2026-12-16: Learn moved TESSY 80 -> 50% and it skipped charging at 61%."""
    executor, _saved = _suggestion_executor(
        monkeypatch, points=_commute_points(use=15.0), settings=_w3rt1e_settings(target_soc=80))
    result = executor.setting_suggestions("VIN8420")
    assert not [s for s in result["suggestions"] if s["kind"] == "target_soc"]


@pytest.mark.asyncio
@pytest.mark.parametrize("honour_eager_flag", [True, False])
async def test_target_sync_keeps_running_after_a_tick_finishes_eagerly(honour_eager_flag):
    """Live 2026-12-17: TESSY's car-set 80% was ignored until the next HA restart.

    HA starts tasks eagerly. A tick with nothing to await finished inside
    async_create_task, its cleanup ran first, and the finished task was then
    stored, so every later request() saw the car as busy and did nothing.
    """
    from power_sync.automations import tesla_target_sync as sync

    loop = asyncio.get_running_loop()

    def create_task(coro, name=None, eager_start=True):
        eager = eager_start or not honour_eager_flag
        return asyncio.Task(coro, loop=loop, eager_start=eager)

    manager = object.__new__(sync.TeslaTargetSync)
    manager.hass = types.SimpleNamespace(async_create_task=create_task)
    manager.tasks, manager.dirty, manager.closed = {}, set(), False
    manager.supports = lambda vin: True
    ticks = []

    async def tick(vin):
        ticks.append(vin)  # nothing to send: no await

    manager._tick = tick
    for _ in range(3):
        manager.request("VIN")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert ticks == ["VIN", "VIN", "VIN"]
    assert not manager.tasks or all(not t.done() for t in manager.tasks.values())
