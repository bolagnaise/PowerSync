"""Tests for OCPP EV action fallbacks and ownership guards."""

from __future__ import annotations

import asyncio
import io
import json
import time
import logging
import re
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"


def _legacy_teslemetry_bt_registry(prefixes):
    """Build registry identity for the legacy tesla_bluetooth fixture."""
    return {
        entity_id: SimpleNamespace(
            entity_id=entity_id,
            platform="tesla_bluetooth",
            config_entry_id="tesla-bt-entry",
            device_id="tesla-bt-device",
            unique_id=entity_id,
            disabled_by=None,
        )
        for prefix in prefixes
        for entity_id in (
            f"sensor.{prefix}_charging_state",
            f"switch.{prefix}_charge",
        )
    }


@pytest.mark.parametrize("requested,expected", [
    ("LRW3F7FS1NC484342", "lrw3f7fs1nc484342"),
    ("LRW3F7FS1NC484343", "lrw3f7fs1nc484343"),
    ("ble_second", "lrw3f7fs1nc484343"),
    ("ble_unmapped", None),
    ("unresolved_vehicle", None),
    (None, None),
])
def test_teslemetry_bt_prefix_is_vehicle_specific(requested, expected):
    entry = SimpleNamespace(data={}, options={
        "ev_provider": "both", "tesla_ble_entity_prefix": "first,second",
        "tesla_ble_vehicle_mapping": "LRW3F7FS1NC484342=first,LRW3F7FS1NC484343=second",
    })
    hass = _Hass([
        _State("sensor.lrw3f7fs1nc484342_charging_state", "Stopped"),
        _State("switch.lrw3f7fs1nc484342_charge", "off"),
        _State("sensor.lrw3f7fs1nc484343_charging_state", "Stopped"),
        _State("switch.lrw3f7fs1nc484343_charge", "off"),
    ], _legacy_teslemetry_bt_registry((
        "lrw3f7fs1nc484342", "lrw3f7fs1nc484343")))
    assert actions._resolve_teslemetry_bt_prefix_for_vehicle(hass, entry, requested) == expected


@pytest.mark.parametrize("command", ["start", "stop", "rate"])
@pytest.mark.parametrize("requested", ["LRW3F7FS1NC484343", "ble_second", "ble_unmapped"])
def test_teslemetry_bt_dispatch_never_selects_other_vehicle(monkeypatch, command, requested):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "both", "tesla_ble_entity_prefix": "first,second",
        "tesla_ble_vehicle_mapping": "LRW3F7FS1NC484342=first,LRW3F7FS1NC484343=second",
    })
    hass = _Hass([
        _State("sensor.lrw3f7fs1nc484342_charging_state", "Stopped"),
        _State("switch.lrw3f7fs1nc484342_charge", "off"),
        _State("sensor.lrw3f7fs1nc484343_charging_state", "Stopped"),
        _State("switch.lrw3f7fs1nc484343_charge", "off"),
    ], _legacy_teslemetry_bt_registry((
        "lrw3f7fs1nc484342", "lrw3f7fs1nc484343")))
    monkeypatch.setattr(actions, "_is_ble_available", lambda *args: False)
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", AsyncMock(return_value=None))
    called = AsyncMock(return_value=True)
    name = {"start": "_start_ev_charging_teslemetry_bt", "stop": "_stop_ev_charging_teslemetry_bt",
            "rate": "_set_ev_charging_amps_teslemetry_bt"}[command]
    monkeypatch.setattr(actions, name, called)
    action = {"start": actions._action_start_ev_charging, "stop": actions._action_stop_ev_charging,
              "rate": actions._action_set_ev_charging_amps}[command]
    asyncio.run(action(hass, entry, {"vehicle_vin": requested, "amps": 6,
                                   "_force_tesla_stop_request": True}))
    if requested == "ble_unmapped":
        called.assert_not_awaited()
    else:
        assert called.await_args.args[1] == "lrw3f7fs1nc484343"


def test_legacy_teslemetry_bt_rejects_vin_shaped_fleet_entities():
    vin = "LRW3F7FS1NC484342"
    hass = _Hass(
        [
            _State(f"sensor.{vin.lower()}_charging_state", "Stopped"),
            _State(f"switch.{vin.lower()}_charge", "off"),
        ],
        {
            f"sensor.{vin.lower()}_charging_state": SimpleNamespace(
                entity_id=f"sensor.{vin.lower()}_charging_state",
                platform="tesla_fleet", config_entry_id="fleet-entry",
                device_id="fleet-device", unique_id="fleet-state",
            ),
            f"switch.{vin.lower()}_charge": SimpleNamespace(
                entity_id=f"switch.{vin.lower()}_charge",
                platform="tesla_fleet", config_entry_id="fleet-entry",
                device_id="fleet-device", unique_id="fleet-charge",
            ),
        },
    )
    entry = SimpleNamespace(data={}, options={"ev_provider": "both"})
    assert actions._resolve_teslemetry_bt_prefix_for_vehicle(hass, entry, vin) is None
    assert actions._resolve_teslemetry_bt_prefix(hass) is None


def test_tesla_entity_lookup_canonicalizes_mapped_alias_and_rejects_unmapped():
    vin_a = "LRW3F7FS1NC484342"
    vin_b = "LRW3F7FS1NC484343"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "first,second",
            "tesla_ble_vehicle_mapping": f"{vin_a}=first,{vin_b}=second",
        },
    )
    devices = {
        "fleet-a": SimpleNamespace(
            id="fleet-a", name="A", identifiers={("tesla_fleet", vin_a)}
        ),
        "fleet-b": SimpleNamespace(
            id="fleet-b", name="B", identifiers={("tesla_fleet", vin_b)}
        ),
    }
    entities = {
        "switch.car_a_charge": SimpleNamespace(
            entity_id="switch.car_a_charge", platform="tesla_fleet",
            config_entry_id="fleet-entry", device_id="fleet-a",
            unique_id="car-a-charge",
        ),
        "switch.car_b_charge": SimpleNamespace(
            entity_id="switch.car_b_charge", platform="tesla_fleet",
            config_entry_id="fleet-entry", device_id="fleet-b",
            unique_id="car-b-charge",
        ),
    }
    hass = _Hass(
        [_State("switch.car_a_charge", "off"), _State("switch.car_b_charge", "off")],
        entities,
        devices,
    )
    hass.data["power_sync"][entry.entry_id]["entry"] = entry
    pattern = r"switch\..*(?<!dis)charge(?:_\d+)?$"
    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, "ble_second")) == "switch.car_b_charge"
    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, "ble_unmapped")) is None


def test_tesla_number_lookup_ignores_modern_command_only_entity():
    vin = "LRW3F7FS1NC484342"
    device = SimpleNamespace(
        id="teslemetry-device", name="car", identifiers={("teslemetry", vin)}
    )
    command_entity = "number.car_charge_current_request"
    native_entity = "number.car_charge_current"
    hass = _Hass(
        [_State(command_entity, "unknown"), _State(native_entity, "12")],
        {
            command_entity: SimpleNamespace(
                entity_id=command_entity, platform="teslemetry_bluetooth",
                config_entry_id="commands", device_id=device.id,
                unique_id=f"{vin}-bluetooth-charge_current_request",
            ),
            native_entity: SimpleNamespace(
                entity_id=native_entity, platform="teslemetry",
                config_entry_id="native", device_id=device.id,
                unique_id=f"{vin}-charge_current_request",
            ),
        },
        {device.id: device},
    )
    result = asyncio.run(actions._get_tesla_ev_number_entity(hass, vin))
    assert result == native_entity


def test_finite_tesla_binding_rejects_registry_rebind_before_dispatch():
    """A saved finite session cannot follow a rebound BLE entity on reload."""
    vin = "LRW3F7FS1NC484342"
    prefix = "car"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": prefix,
            "tesla_ble_vehicle_mapping": f"{vin}={prefix}",
        },
    )
    hass = _Hass(
        [
            _State("switch.car_charger", "off"),
            _State("number.car_charging_amps", "10"),
            _State("number.car_charging_limit", "70"),
        ]
    )
    params = {"vehicle_vin": vin, "charger_type": "tesla"}
    binding = asyncio.run(
        actions._tesla_quick_control_binding(hass, entry, params, vin)
    )
    params["_quick_control_binding"] = binding
    assert actions._tesla_quick_control_binding_current(hass, entry, params)

    hass.entity_registry.entities["switch.car_charger"].unique_id = "other-car"
    assert not actions._tesla_quick_control_binding_current(hass, entry, params)


@pytest.mark.parametrize('matched', [True, False])
def test_tesla_discovery_masks_vins_on_child_logger_without_parent_filter(matched):
    vin = 'LRW3F7FS1NC484342'
    other = 'LRW3F7FS1NC484343'
    device = SimpleNamespace(id='test-device', name=vin, identifiers={('tesla_fleet', vin)})
    hass = _Hass([], registry_devices={device.id: device})
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = actions._LOGGER
    old_level, old_propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    try:
        asyncio.run(actions._get_tesla_ev_entity(
            hass, r'switch\..*charge$', vin if matched else other))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate
    text = stream.getvalue()
    assert 'Tesla domain device' in text
    assert vin not in text
    assert other not in text


def _install_ha_stubs() -> None:
    ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    ha_config_entries = sys.modules.setdefault(
        "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
    )
    ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
    ha_exceptions = sys.modules.setdefault(
        "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
    )
    ha_helpers = sys.modules.setdefault(
        "homeassistant.helpers", types.ModuleType("homeassistant.helpers")
    )
    ha_storage = sys.modules.setdefault(
        "homeassistant.helpers.storage", types.ModuleType("homeassistant.helpers.storage")
    )
    ha_update = sys.modules.setdefault(
        "homeassistant.helpers.update_coordinator",
        types.ModuleType("homeassistant.helpers.update_coordinator"),
    )
    ha_er = sys.modules.setdefault(
        "homeassistant.helpers.entity_registry",
        types.ModuleType("homeassistant.helpers.entity_registry"),
    )
    ha_dr = sys.modules.setdefault(
        "homeassistant.helpers.device_registry",
        types.ModuleType("homeassistant.helpers.device_registry"),
    )
    ha_event = sys.modules.setdefault(
        "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
    )
    ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
    ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))

    ha_core.HomeAssistant = type("HomeAssistant", (), {})
    ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
    ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
    ha_er.async_get = lambda hass: hass.entity_registry
    ha_dr.async_get = lambda hass: getattr(
        hass,
        "device_registry",
        SimpleNamespace(devices={}),
    )
    ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
    ha_update.DataUpdateCoordinator = type(
        "DataUpdateCoordinator",
        (),
        {
            "__class_getitem__": classmethod(lambda cls, item: cls),
            "__init__": lambda self, *args, **kwargs: None,
        },
    )
    ha_event.async_track_time_interval = lambda *args, **kwargs: (lambda: None)
    ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
    ha_event.async_track_point_in_time = lambda *args, **kwargs: (lambda: None)
    ha_dt.now = getattr(ha_dt, "now", lambda *args, **kwargs: None)
    ha_dt.utcnow = getattr(ha_dt, "utcnow", lambda *args, **kwargs: None)

    ha_helpers.entity_registry = ha_er
    ha_helpers.device_registry = ha_dr
    ha_helpers.storage = ha_storage
    ha_helpers.update_coordinator = ha_update
    ha_helpers.event = ha_event
    ha_util.dt = ha_dt
    ha_root.helpers = ha_helpers
    ha_root.util = ha_util


_install_ha_stubs()

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

if not hasattr(sys.modules.get("power_sync.const"), "CONF_EV_PROVIDER"):
    sys.modules.pop("power_sync.const", None)
sys.modules.pop("power_sync.automations.actions", None)
actions = importlib.import_module("power_sync.automations.actions")


@pytest.fixture(autouse=True)
def _bind_actions_to_test_hass_registries(monkeypatch):
    """Keep lazy HA registry lookups scoped to each action test harness.

    Several test modules install lightweight Home Assistant registry modules
    at collection time and reuse the same ``async_get`` attribute.  The Tesla
    transport journal now pins entity identity through those lookups, so a
    later module's process-wide lambda can otherwise make this file inspect a
    different fake registry than the ``_Hass`` passed to the action.
    """
    monkeypatch.setattr(actions.er, "async_get", lambda hass: hass.entity_registry)
    monkeypatch.setattr(actions.dr, "async_get", lambda hass: hass.device_registry)

    # Recovery and observation modules import these modules lazily through
    # ``homeassistant.helpers``.  Full-suite collection can replace either
    # the sys.modules slot or the package attribute after actions.py loaded;
    # pin both views for this test's lifetime so they share the same fake HA
    # registry and identity metadata.
    monkeypatch.setitem(
        sys.modules, "homeassistant.helpers.entity_registry", actions.er
    )
    monkeypatch.setitem(
        sys.modules, "homeassistant.helpers.device_registry", actions.dr
    )
    ha_helpers = sys.modules.get("homeassistant.helpers")
    if ha_helpers is not None:
        monkeypatch.setattr(ha_helpers, "entity_registry", actions.er, raising=False)
        monkeypatch.setattr(ha_helpers, "device_registry", actions.dr, raising=False)


@pytest.fixture(autouse=True)
def _reset_ev_action_module_state():
    """Keep mutable EV action state isolated from test execution order."""
    mutable_state = (
        actions._dynamic_ev_state,
        actions._dynamic_ev_update_locks,
        actions._dynamic_ev_solar_update_locks,
        actions._phase_load_management_locks,
        actions._phase_load_management_targets,
        actions._ev_wake_lock,
        actions._ev_scheduled_stop,
        actions._charge_complete_notified_at,
    )
    for state in mutable_state:
        state.clear()
    yield
    for state in mutable_state:
        state.clear()


def _phase_managed_hass(*, currents=(20, 18, 17), age_seconds=1):
    now = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)
    states = [
        _State(
            f"sensor.grid_l{index}_current",
            str(current),
            {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=age_seconds),
        )
        for index, current in enumerate(currents, 1)
    ]
    hass = _Hass(states)
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "phase_type": "three",
                "max_grid_import_amps": 32,
                "phase_load_management_enabled": True,
                "phase_current_entity_l1": "sensor.grid_l1_current",
                "phase_current_entity_l2": "sensor.grid_l2_current",
                "phase_current_entity_l3": "sensor.grid_l3_current",
                "phase_current_safety_margin_amps": 2,
            }
        }
    )
    return hass, now


def test_phase_management_clamps_owned_initial_target_to_worst_phase(monkeypatch):
    hass, now = _phase_managed_hass(currents=(20, 18, 17))
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    params = {
        "owner_mode": "scheduled",
        "charger_type": "generic",
        "phases": 3,
        "min_charge_amps": 6,
        "max_charge_amps": 32,
    }

    target = asyncio.run(actions._phase_load_managed_target_amps(
        hass, _Entry(), "charger", 16, params
    ))

    assert target == 10
    status = hass.data["power_sync"]["entry-1"]["phase_load_management_status"]
    assert status["limiting_phase"] == "l1"
    assert status["allocated_amps"] == 10


def test_phase_management_does_not_persist_explicit_command_marker(monkeypatch):
    hass, now = _phase_managed_hass(currents=(20, 18, 17))
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)

    async def accept_command(*_args, **_kwargs):
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", accept_command)
    params = {
        "owner_mode": "boost",
        "charger_type": "generic",
        "phases": 3,
        "min_charge_amps": 6,
        "max_charge_amps": 32,
        "_user_initiated": True,
    }

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "boost-car", 16, params)
    ) is True
    cached_params = actions._phase_load_management_targets["entry-1"]["boost-car"][
        "params"
    ]
    assert "_user_initiated" not in cached_params


def test_phase_management_stale_data_stops_active_owned_charging(monkeypatch):
    hass, now = _phase_managed_hass(age_seconds=120)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    params = {
        "owner_mode": "scheduled",
        "charger_type": "generic",
        "phases": 3,
        "min_charge_amps": 6,
        "max_charge_amps": 32,
    }
    actions._dynamic_ev_state["entry-1"] = {
        "charger": {
            "active": True,
            "current_amps": 16,
            "target_amps": 16,
            "params": params,
        }
    }
    commanded: list[int] = []

    async def record_command(hass, entry, vehicle_id, amps, command_params):
        commanded.append(amps)
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", record_command)

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "charger", 16, params)
    ) is True
    assert commanded == [0]
    status = hass.data["power_sync"]["entry-1"]["phase_load_management_status"]
    assert status["available"] is False
    assert "stale" in status["telemetry_reason"]


def test_phase_management_never_clamps_manual_or_external_command(monkeypatch):
    hass, now = _phase_managed_hass(currents=(31, 31, 31))
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    commanded: list[int] = []

    async def record_command(hass, entry, vehicle_id, amps, command_params):
        commanded.append(amps)
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", record_command)

    assert asyncio.run(actions._set_vehicle_amps(
        hass,
        _Entry(),
        "charger",
        16,
        {"owner_mode": "manual", "charger_type": "generic"},
    )) is True
    assert asyncio.run(actions._set_vehicle_amps(
        hass,
        _Entry(),
        "external",
        20,
        {"charger_type": "generic"},
    )) is True
    assert commanded == [16, 20]


def test_phase_management_remembers_direct_owned_targets_without_meter_lag(monkeypatch):
    hass, now = _phase_managed_hass(currents=(14, 14, 14))
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    commanded: list[tuple[str, int]] = []

    async def record_command(hass, entry, vehicle_id, amps, command_params):
        commanded.append((vehicle_id, amps))
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", record_command)
    params = {
        "owner_mode": "smart_schedule",
        "charger_type": "generic",
        "phases": 3,
        "min_charge_amps": 6,
        "max_charge_amps": 32,
    }

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-a", 10, dict(params))
    ) is True
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 10, dict(params))
    ) is True

    assert commanded == [("car-a", 10), ("car-b", 6)]
    assert sum(
        target["amps"]
        for target in actions._phase_load_management_targets["entry-1"].values()
    ) == 16


def test_phase_management_settings_change_clears_remembered_targets():
    hass, _now = _phase_managed_hass()
    actions._phase_load_management_targets["entry-1"] = {
        "car-a": {"amps": 10, "params": {"owner_mode": "scheduled"}}
    }

    actions.reset_phase_load_management_runtime(
        hass,
        "entry-1",
        enabled=False,
    )

    assert "entry-1" not in actions._phase_load_management_targets
    assert hass.data["power_sync"]["entry-1"]["phase_load_management_status"] == {
        "enabled": False,
        "available": None,
        "reason": "disabled",
    }


class _State:
    def __init__(
        self,
        entity_id: str,
        state: str,
        attributes: dict | None = None,
        *,
        last_changed: datetime | None = None,
        last_updated: datetime | None = None,
        last_reported: datetime | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}
        self.last_changed = last_changed
        self.last_updated = last_updated or last_changed
        # A bridge re-reporting an unchanged value advances ``last_reported``
        # without advancing ``last_updated``.
        self.last_reported = last_reported


class _States:
    def __init__(self, states: list[_State]) -> None:
        self._states = {state.entity_id: state for state in states}

    def get(self, entity_id: str):
        return self._states.get(entity_id)

    def async_entity_ids(self, domain: str | None = None):
        if domain is None:
            return list(self._states)
        return [entity_id for entity_id in self._states if entity_id.startswith(f"{domain}.")]

    def async_all(self, domain: str | None = None):
        if domain is None:
            return list(self._states.values())
        return [
            state for entity_id, state in self._states.items()
            if entity_id.startswith(f"{domain}.")
        ]


class _Services:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    async def async_call(self, domain: str, service: str, data: dict, blocking: bool = True):
        self.calls.append((domain, service, data))


class _Hass:
    def __init__(
        self,
        states: list[_State],
        registry_entities: dict[str, object] | None = None,
        registry_devices: dict[str, object] | None = None,
    ) -> None:
        self.data = {"power_sync": {"entry-1": {"automation_store": SimpleNamespace(
            _data={}, async_save=AsyncMock(return_value=None))}}}
        self.states = _States(states)
        self.services = _Services()
        entities = registry_entities if registry_entities is not None else {
            state.entity_id: SimpleNamespace(entity_id=state.entity_id,
                platform="esphome", config_entry_id="ble-test-entry", device_id="ble-test-device",
                unique_id=state.entity_id, disabled_by=None)
            for state in states
        }
        self.entity_registry = SimpleNamespace(entities=entities, async_get=entities.get)
        devices = registry_devices or {}
        self.device_registry = SimpleNamespace(devices=devices, async_get=devices.get)


class _Entry:
    entry_id = "entry-1"
    data = {}
    options = {}


def _install_native_ha_writer(hass, vin, *entity_ids, platform="tesla_fleet"):
    """Supply real registry identity to tests exercising native service writes."""
    for entity_id in entity_ids:
        registration = hass.entity_registry.async_get(entity_id)
        existing_device = getattr(registration, "device_id", None)
        device_id = existing_device if existing_device in hass.device_registry.devices else (
            f"native-{platform}-{vin[-4:]}"
        )
        entry_id = f"{platform}-entry"
        hass.device_registry.devices[device_id] = SimpleNamespace(
            id=device_id, name="Test vehicle", identifiers={(platform, vin)},
            config_entries={entry_id},
        )
        if registration is None:
            registration = SimpleNamespace(entity_id=entity_id)
            hass.entity_registry.entities[entity_id] = registration
        registration.platform = platform
        registration.config_entry_id = entry_id
        registration.device_id = device_id
        registration.unique_id = f"{vin}-{entity_id.split('.', 1)[1]}"
        registration.disabled_by = None


def _native_number_range_error(monkeypatch, entity_id, value):
    """Model HA number's structured validation before invoking its provider."""
    exceptions = sys.modules["homeassistant.exceptions"]
    base = getattr(exceptions, "ServiceValidationError", None)
    if base is None:
        base = type("ServiceValidationError", (Exception,), {})
        monkeypatch.setattr(exceptions, "ServiceValidationError", base, raising=False)
    error_type = type("NumberRangeValidationError", (base,), {
        "translation_domain": "number", "translation_key": "out_of_range",
        "translation_placeholders": {"entity_id": entity_id, "value": value,
                                     "min_value": "5", "max_value": "16"},
    })
    return error_type("Number value is outside its allowed range")


def _install_fleet_observation_source(monkeypatch, hass, vin, *, state="ASLEEP"):
    """Add the minimal native Fleet coordinator used by command-gate tests."""
    coordinator = SimpleNamespace(
        data={"state": state},
        last_update_success=True,
    )

    async def refresh():
        return None

    coordinator.async_request_refresh = refresh
    fleet_entry = SimpleNamespace(
        entry_id="fleet-entry",
        runtime_data=SimpleNamespace(
            vehicles=[
                SimpleNamespace(
                    vin=vin,
                    coordinator=coordinator,
                    device=SimpleNamespace(
                        id="car-a",
                        identifiers={("tesla_fleet", vin)},
                    ),
                )
            ]
        ),
    )
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [fleet_entry] if domain == "tesla_fleet" else []
    )
    native = types.ModuleType("power_sync.native_rate_telemetry")

    def vehicle_sources(hass_arg, requested_vin, *, include_tessie=False):
        matches = []
        for domain in ("teslemetry", "tesla_fleet"):
            for entry in hass_arg.config_entries.async_entries(domain):
                for vehicle in getattr(getattr(entry, "runtime_data", None), "vehicles", ()):
                    if str(getattr(vehicle, "vin", "")).upper() != str(requested_vin).upper():
                        continue
                    coordinator_arg = getattr(vehicle, "coordinator", None)
                    if coordinator_arg is not None:
                        matches.append((domain, entry, vehicle, coordinator_arg))
        return matches

    native.vehicle_sources = vehicle_sources
    monkeypatch.setitem(sys.modules, "power_sync.native_rate_telemetry", native)


def _set_external_policy(hass, vehicle_id: str, policy: str = "yield") -> None:
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {"vehicle_id": vehicle_id, "external_control_policy": policy}
            ]
        }
    )


def _tesla_capability_hass(
    *,
    first_max: int = 32,
    second_max: int = 10,
    first_cable: str = "on",
    second_cable: str = "on",
):
    vin_a = "5YJTEST00000000A1"
    vin_b = "5YJTEST00000000B2"
    states = [
        _State("binary_sensor.car_a_charge_cable", first_cable),
        _State(
            "number.car_a_charge_current",
            str(first_max),
            {"min": 0, "max": first_max},
        ),
        _State("sensor.car_a_charger_voltage", "240", {"unit_of_measurement": "V"}),
        _State("sensor.car_a_charger_phases", "3"),
        _State("binary_sensor.car_b_charge_cable", second_cable),
        _State(
            "number.car_b_charge_current",
            str(second_max),
            {"min": 0, "max": second_max},
        ),
        _State("sensor.car_b_charger_voltage", "230", {"unit_of_measurement": "V"}),
        _State("sensor.car_b_charger_phases", "1"),
    ]
    registry_entities = {
        state.entity_id: SimpleNamespace(
            entity_id=state.entity_id,
            device_id="car-a" if "car_a" in state.entity_id else "car-b",
            platform="tesla_fleet",
        )
        for state in states
    }
    registry_devices = {
        "car-a": SimpleNamespace(
            id="car-a",
            identifiers={("tesla_fleet", vin_a)},
        ),
        "car-b": SimpleNamespace(
            id="car-b",
            identifiers={("tesla_fleet", vin_b)},
        ),
    }
    return _Hass(states, registry_entities, registry_devices), vin_a, vin_b


def test_tesla_active_charger_capability_reads_entities_without_car_prefix():
    """Unprefixed entities must not drop a plugged-in car to 5 A (ticket 231)."""
    hass, vin_a, vin_b = _tesla_capability_hass(first_max=16)
    for entity_id in [eid for eid in hass.states._states if ".car_a_" in eid]:
        renamed = entity_id.replace("car_a_", "")
        state = hass.states._states.pop(entity_id)
        state.entity_id = renamed
        hass.states._states[renamed] = state
        registered = hass.entity_registry.entities.pop(entity_id)
        registered.entity_id = renamed
        hass.entity_registry.entities[renamed] = registered

    def resolve(vin):
        return asyncio.run(
            actions._resolve_tesla_active_charger_capability(
                hass, _Entry(), vin, configured_max_amps=32
            )
        )

    capability = resolve(vin_a)
    assert capability["max_charge_amps_source"] == "active_charger"
    assert capability["max_charge_amps"] == 16
    assert capability["voltage"] == 240
    assert capability["phases"] == 3
    # The other car keeps its own limit.
    assert resolve(vin_b)["max_charge_amps"] == 10

    # An unplugged car still gets the safe limit.
    hass.states.get("binary_sensor.charge_cable").state = "off"
    assert resolve(vin_a)["max_charge_amps_source"] == "safe_unplugged"
    assert resolve(vin_a)["max_charge_amps"] == 5


def test_tesla_active_charger_capability_is_vin_scoped_and_follows_swap():
    hass, vin_a, vin_b = _tesla_capability_hass()

    first = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )
    second = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_b,
        )
    )

    assert first == {
        "association_known": True,
        "capability_known": True,
        "max_charge_amps": 32,
        "max_charge_amps_source": "active_charger",
        "voltage": 240,
        "phases": 3,
    }
    assert second["max_charge_amps"] == 10
    assert second["voltage"] == 230
    assert second["phases"] == 1

    hass.states.get("number.car_a_charge_current").attributes["max"] = 10
    hass.states.get("number.car_b_charge_current").attributes["max"] = 32
    swapped_first = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )
    swapped_second = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_b,
        )
    )

    assert swapped_first["max_charge_amps"] == 10
    assert swapped_second["max_charge_amps"] == 32


def test_tesla_active_charger_capability_applies_lower_site_limit():
    hass, vin_a, _vin_b = _tesla_capability_hass(first_max=32)
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "max_charge_speed_enabled": True,
                "max_amps_per_phase": 20,
            }
        }
    )

    capability = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )

    assert capability["max_charge_amps"] == 20
    assert capability["max_charge_amps_source"] == "active_charger_and_site_limit"


def test_exact_wall_connector_physical_current_promotes_stale_provider_cap():
    """Fresh exact-VIN charging proves a stale provider ceiling is too low."""
    connected_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    measured_at = connected_at + timedelta(seconds=30)
    hass, vin_a, _vin_b = _tesla_capability_hass(first_max=15)
    hass.states.get("sensor.car_a_charger_phases").state = "1"
    hass.states._states.update({
        "sensor.car_a_charger_current": _State(
            "sensor.car_a_charger_current",
            "32",
            {"unit_of_measurement": "A"},
            last_changed=measured_at,
        ),
        "sensor.car_a_charger_power": _State(
            "sensor.car_a_charger_power",
            "7.36",
            {"unit_of_measurement": "kW"},
            last_changed=measured_at,
        ),
        "binary_sensor.garage_wall_connector_vehicle_connected": _State(
            "binary_sensor.garage_wall_connector_vehicle_connected",
            "on",
            last_changed=connected_at,
        ),
        "sensor.garage_wall_connector_vehicle": _State(
            "sensor.garage_wall_connector_vehicle",
            vin_a,
            last_changed=measured_at,
        ),
    })
    hass.entity_registry.entities.update({
        "sensor.car_a_charger_current": SimpleNamespace(
            entity_id="sensor.car_a_charger_current",
            device_id="car-a",
            platform="tesla_fleet",
        ),
        "sensor.car_a_charger_power": SimpleNamespace(
            entity_id="sensor.car_a_charger_power",
            device_id="car-a",
            platform="tesla_fleet",
        ),
        "binary_sensor.garage_wall_connector_vehicle_connected": SimpleNamespace(
            entity_id="binary_sensor.garage_wall_connector_vehicle_connected",
            device_id="garage-wall-connector-local",
            platform="tesla_wall_connector",
        ),
        "sensor.garage_wall_connector_vehicle": SimpleNamespace(
            entity_id="sensor.garage_wall_connector_vehicle",
            device_id="garage-wall-connector-fleet",
            platform="tesla_fleet",
        ),
    })
    hass.device_registry.devices.update({
        "garage-wall-connector-local": SimpleNamespace(
            id="garage-wall-connector-local",
            identifiers={("tesla_wall_connector", "WC-SERIAL-A")},
            serial_number="WC-SERIAL-A",
        ),
        "garage-wall-connector-fleet": SimpleNamespace(
            id="garage-wall-connector-fleet",
            identifiers={("tesla_fleet", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
    })

    capability = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=32,
        )
    )

    assert capability["max_charge_amps"] == 32
    assert capability["max_charge_amps_source"] == (
        "active_wall_connector_measured"
    )
    assert capability["allow_stale_entity_max_override"] is True
    assert capability["prefer_vin_scoped_current_control"] is True
    assert capability["capability_refresh_required"] is False


def test_tesla_active_charger_capability_uses_exact_wall_connector_over_stale_ble(
    monkeypatch,
):
    """An exact Wall Connector VIN fences out a prior BLE pilot limit."""
    hass, vin_a, _vin_b = _tesla_capability_hass(first_max=32)
    hass.states._states.update({
        "binary_sensor.teslable_charge_flap": _State(
            "binary_sensor.teslable_charge_flap",
            "on",
        ),
        "number.teslable_charging_amps": _State(
            "number.teslable_charging_amps",
            "5",
            {"min": 0, "max": 15},
        ),
    })
    monkeypatch.setattr(
        actions,
        "_resolve_ble_prefix_for_vehicle",
        lambda _hass, _entry, _vin: "teslable",
    )

    stale_ble_only = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=32,
        )
    )
    assert stale_ble_only["max_charge_amps"] == 15
    assert stale_ble_only["max_charge_amps_source"] == "active_charger"

    hass.states._states.update({
        "binary_sensor.tesla_wall_connector_vehicle_connected": _State(
            "binary_sensor.tesla_wall_connector_vehicle_connected",
            "on",
        ),
        "sensor.wall_connector_vehicle_2": _State(
            "sensor.wall_connector_vehicle_2",
            vin_a,
        ),
        "sensor.wall_connector_teslemetry_vehicle": _State(
            "sensor.wall_connector_teslemetry_vehicle",
            vin_a,
        ),
    })
    hass.entity_registry.entities.update({
        "binary_sensor.tesla_wall_connector_vehicle_connected": SimpleNamespace(
            entity_id="binary_sensor.tesla_wall_connector_vehicle_connected",
            device_id="wall-connector-local",
            platform="tesla_wall_connector",
        ),
        "sensor.wall_connector_vehicle_2": SimpleNamespace(
            entity_id="sensor.wall_connector_vehicle_2",
            device_id="wall-connector-fleet",
            platform="tesla_fleet",
        ),
        "sensor.wall_connector_teslemetry_vehicle": SimpleNamespace(
            entity_id="sensor.wall_connector_teslemetry_vehicle",
            device_id="wall-connector-teslemetry",
            platform="teslemetry",
        ),
    })
    hass.device_registry.devices.update({
        "wall-connector-local": SimpleNamespace(
            id="wall-connector-local",
            identifiers={("tesla_wall_connector", "WC-SERIAL-A")},
            serial_number="WC-SERIAL-A",
        ),
        "wall-connector-fleet": SimpleNamespace(
            id="wall-connector-fleet",
            identifiers={("tesla_fleet", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
        "wall-connector-teslemetry": SimpleNamespace(
            id="wall-connector-teslemetry",
            identifiers={("teslemetry", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
    })

    hass.states._states[
        "binary_sensor.tesla_wall_connector_vehicle_connected"
    ].state = "off"
    disconnected_wall_connector = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=32,
        )
    )
    assert disconnected_wall_connector["max_charge_amps"] == 15
    assert "allow_stale_entity_max_override" not in disconnected_wall_connector

    hass.states._states[
        "binary_sensor.tesla_wall_connector_vehicle_connected"
    ].state = "on"
    exact_wall_connector = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=32,
        )
    )

    assert exact_wall_connector == {
        "association_known": True,
        "capability_known": True,
        "max_charge_amps": 32,
        "max_charge_amps_source": "active_wall_connector_vehicle",
        "voltage": 240,
        "phases": 3,
        "allow_stale_entity_max_override": True,
        "prefer_vin_scoped_current_control": True,
        "active_wall_connector_serial": "WC-SERIAL-A",
        "wall_connector_connected_observed_at": None,
        "capability_observed_at": None,
        "provider_max_charge_amps": [32],
        "capability_refresh_required": False,
    }

    configured_limit = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=24,
        )
    )
    assert configured_limit["max_charge_amps"] == 24
    assert configured_limit["max_charge_amps_source"] == (
        "active_wall_connector_vehicle_and_configured_limit"
    )
    assert configured_limit["allow_stale_entity_max_override"] is True


def test_tesla_active_charger_capability_marks_pre_connection_pilot_stale(
    monkeypatch,
):
    """A pilot observation from before the exact plug episode needs refresh."""
    now = datetime.now(timezone.utc)
    hass, vin_a, _vin_b = _tesla_capability_hass(first_max=10)
    hass.states.get("binary_sensor.car_a_charge_cable").last_changed = now
    hass.states.get("binary_sensor.car_a_charge_cable").last_updated = now
    hass.states.get("number.car_a_charge_current").last_changed = (
        now - timedelta(minutes=5)
    )
    hass.states.get("number.car_a_charge_current").last_updated = (
        now - timedelta(minutes=5)
    )
    hass.states._states.update({
        "binary_sensor.garage_wall_connector_vehicle_connected": _State(
            "binary_sensor.garage_wall_connector_vehicle_connected",
            "on",
            last_changed=now,
        ),
        "sensor.garage_wall_connector_vehicle": _State(
            "sensor.garage_wall_connector_vehicle",
            vin_a,
            last_changed=now,
        ),
    })
    hass.entity_registry.entities.update({
        "binary_sensor.garage_wall_connector_vehicle_connected": SimpleNamespace(
            entity_id="binary_sensor.garage_wall_connector_vehicle_connected",
            device_id="garage-wall-connector-local",
            platform="tesla_wall_connector",
        ),
        "sensor.garage_wall_connector_vehicle": SimpleNamespace(
            entity_id="sensor.garage_wall_connector_vehicle",
            device_id="garage-wall-connector-fleet",
            platform="tesla_fleet",
        ),
    })
    hass.device_registry.devices.update({
        "garage-wall-connector-local": SimpleNamespace(
            id="garage-wall-connector-local",
            identifiers={("tesla_wall_connector", "WC-SERIAL-A")},
            serial_number="WC-SERIAL-A",
        ),
        "garage-wall-connector-fleet": SimpleNamespace(
            id="garage-wall-connector-fleet",
            identifiers={("tesla_fleet", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
    })
    monkeypatch.setattr(
        actions,
        "_resolve_ble_prefix_for_vehicle",
        lambda _hass, _entry, _vin: None,
    )

    stale = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass, _Entry(), vin_a, configured_max_amps=32
        )
    )

    assert stale["active_wall_connector_serial"] == "WC-SERIAL-A"
    assert stale["wall_connector_connected_observed_at"] == now.timestamp()
    assert stale["provider_max_charge_amps"] == [10]
    assert stale["capability_refresh_required"] is True

    refreshed_at = now + timedelta(seconds=1)
    current = hass.states.get("number.car_a_charge_current")
    current.state = "32"
    current.attributes["max"] = 32
    current.last_changed = refreshed_at
    current.last_updated = refreshed_at
    fresh = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass, _Entry(), vin_a, configured_max_amps=32
        )
    )

    assert fresh["max_charge_amps"] == 32
    assert fresh["capability_refresh_required"] is False


def test_tesla_active_charger_capability_keeps_ble_cap_for_conflicting_connector_vins(
    monkeypatch,
):
    """Conflicting Wall Connector identities cannot lift the BLE cap."""
    hass, vin_a, vin_b = _tesla_capability_hass(first_max=32)
    hass.states._states.update({
        "binary_sensor.teslable_charge_flap": _State(
            "binary_sensor.teslable_charge_flap",
            "on",
        ),
        "number.teslable_charging_amps": _State(
            "number.teslable_charging_amps",
            "5",
            {"min": 0, "max": 15},
        ),
        "binary_sensor.tesla_wall_connector_vehicle_connected": _State(
            "binary_sensor.tesla_wall_connector_vehicle_connected",
            "on",
        ),
        "sensor.wall_connector_vehicle_2": _State(
            "sensor.wall_connector_vehicle_2",
            vin_a,
        ),
        "sensor.wall_connector_teslemetry_vehicle": _State(
            "sensor.wall_connector_teslemetry_vehicle",
            vin_b,
        ),
    })
    hass.entity_registry.entities.update({
        "binary_sensor.tesla_wall_connector_vehicle_connected": SimpleNamespace(
            entity_id="binary_sensor.tesla_wall_connector_vehicle_connected",
            device_id="wall-connector-local",
            platform="tesla_wall_connector",
        ),
        "sensor.wall_connector_vehicle_2": SimpleNamespace(
            entity_id="sensor.wall_connector_vehicle_2",
            device_id="wall-connector-fleet",
            platform="tesla_fleet",
        ),
        "sensor.wall_connector_teslemetry_vehicle": SimpleNamespace(
            entity_id="sensor.wall_connector_teslemetry_vehicle",
            device_id="wall-connector-teslemetry",
            platform="teslemetry",
        ),
    })
    hass.device_registry.devices.update({
        "wall-connector-local": SimpleNamespace(
            id="wall-connector-local",
            identifiers={("tesla_wall_connector", "WC-SERIAL-A")},
            serial_number="WC-SERIAL-A",
        ),
        "wall-connector-fleet": SimpleNamespace(
            id="wall-connector-fleet",
            identifiers={("tesla_fleet", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
        "wall-connector-teslemetry": SimpleNamespace(
            id="wall-connector-teslemetry",
            identifiers={("teslemetry", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
    })
    monkeypatch.setattr(
        actions,
        "_resolve_ble_prefix_for_vehicle",
        lambda _hass, _entry, _vin: "teslable",
    )

    capability = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=32,
        )
    )

    assert capability["max_charge_amps"] == 15
    assert capability["max_charge_amps_source"] == "active_charger"
    assert "allow_stale_entity_max_override" not in capability


def test_tesla_active_charger_capability_supports_multiple_wall_connectors(
    monkeypatch,
):
    """Each connected Wall Connector is associated by its physical serial."""
    hass, vin_a, vin_b = _tesla_capability_hass(first_max=32, second_max=32)
    hass.states._states.update({
        "binary_sensor.garage_wall_connector_vehicle_connected": _State(
            "binary_sensor.garage_wall_connector_vehicle_connected",
            "on",
        ),
        "binary_sensor.driveway_wall_connector_vehicle_connected": _State(
            "binary_sensor.driveway_wall_connector_vehicle_connected",
            "on",
        ),
        "sensor.garage_wall_connector_vehicle": _State(
            "sensor.garage_wall_connector_vehicle",
            vin_a,
        ),
        "sensor.driveway_wall_connector_vehicle": _State(
            "sensor.driveway_wall_connector_vehicle",
            vin_b,
        ),
        "binary_sensor.teslable_charge_flap": _State(
            "binary_sensor.teslable_charge_flap",
            "on",
        ),
        "number.teslable_charging_amps": _State(
            "number.teslable_charging_amps",
            "5",
            {"min": 0, "max": 15},
        ),
    })
    hass.entity_registry.entities.update({
        "binary_sensor.garage_wall_connector_vehicle_connected": SimpleNamespace(
            entity_id="binary_sensor.garage_wall_connector_vehicle_connected",
            device_id="garage-wall-connector-local",
            platform="tesla_wall_connector",
        ),
        "binary_sensor.driveway_wall_connector_vehicle_connected": SimpleNamespace(
            entity_id="binary_sensor.driveway_wall_connector_vehicle_connected",
            device_id="driveway-wall-connector-local",
            platform="tesla_wall_connector",
        ),
        "sensor.garage_wall_connector_vehicle": SimpleNamespace(
            entity_id="sensor.garage_wall_connector_vehicle",
            device_id="garage-wall-connector-fleet",
            platform="tesla_fleet",
        ),
        "sensor.driveway_wall_connector_vehicle": SimpleNamespace(
            entity_id="sensor.driveway_wall_connector_vehicle",
            device_id="driveway-wall-connector-fleet",
            platform="tesla_fleet",
        ),
    })
    hass.device_registry.devices.update({
        "garage-wall-connector-local": SimpleNamespace(
            id="garage-wall-connector-local",
            identifiers={("tesla_wall_connector", "WC-SERIAL-A")},
            serial_number="WC-SERIAL-A",
        ),
        "driveway-wall-connector-local": SimpleNamespace(
            id="driveway-wall-connector-local",
            identifiers={("tesla_wall_connector", "WC-SERIAL-B")},
            serial_number="WC-SERIAL-B",
        ),
        "garage-wall-connector-fleet": SimpleNamespace(
            id="garage-wall-connector-fleet",
            identifiers={("tesla_fleet", "wall-connector-a")},
            serial_number="WC-SERIAL-A",
        ),
        "driveway-wall-connector-fleet": SimpleNamespace(
            id="driveway-wall-connector-fleet",
            identifiers={("tesla_fleet", "wall-connector-b")},
            serial_number="WC-SERIAL-B",
        ),
    })
    monkeypatch.setattr(
        actions,
        "_resolve_ble_prefix_for_vehicle",
        lambda _hass, _entry, _vin: "teslable",
    )

    first = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
            configured_max_amps=32,
        )
    )
    second = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_b,
            configured_max_amps=32,
        )
    )

    assert first["max_charge_amps"] == 32
    assert second["max_charge_amps"] == 32
    assert first["max_charge_amps_source"] == "active_wall_connector_vehicle"
    assert second["max_charge_amps_source"] == "active_wall_connector_vehicle"
    assert first["prefer_vin_scoped_current_control"] is True
    assert second["prefer_vin_scoped_current_control"] is True


def test_tesla_active_charger_capability_fails_closed_when_unplugged_or_unavailable():
    hass, vin_a, _vin_b = _tesla_capability_hass(first_cable="off")
    unplugged = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )
    assert unplugged["association_known"] is False
    assert unplugged["max_charge_amps"] == 5
    assert unplugged["max_charge_amps_source"] == "safe_unplugged"

    hass.states.get("binary_sensor.car_a_charge_cable").state = "on"
    hass.states.get("number.car_a_charge_current").state = "unavailable"
    unavailable = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )
    assert unavailable["association_known"] is True
    assert unavailable["capability_known"] is False
    assert unavailable["max_charge_amps"] == 5
    assert unavailable["max_charge_amps_source"] == (
        "safe_unavailable_charger_capability"
    )


def test_tesla_active_charger_capability_rejects_conflicting_sources_and_unknown_vin():
    hass, vin_a, _vin_b = _tesla_capability_hass()
    hass.device_registry.devices["car-a-stale"] = SimpleNamespace(
        id="car-a-stale",
        identifiers={("teslemetry", vin_a)},
    )
    hass.entity_registry.entities["binary_sensor.car_a_stale_charge_cable"] = (
        SimpleNamespace(
            entity_id="binary_sensor.car_a_stale_charge_cable",
            device_id="car-a-stale",
        )
    )
    hass.entity_registry.entities["number.car_a_stale_charge_current"] = (
        SimpleNamespace(
            entity_id="number.car_a_stale_charge_current",
            device_id="car-a-stale",
        )
    )
    hass.states._states["binary_sensor.car_a_stale_charge_cable"] = _State(
        "binary_sensor.car_a_stale_charge_cable",
        "off",
    )
    hass.states._states["number.car_a_stale_charge_current"] = _State(
        "number.car_a_stale_charge_current",
        "10",
        {"min": 0, "max": 10},
    )

    ambiguous = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )
    unknown = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            "5YJTEST00000000C3",
        )
    )

    assert ambiguous["max_charge_amps"] == 5
    assert ambiguous["max_charge_amps_source"] == "safe_ambiguous_charger"
    assert unknown["association_known"] is False
    assert unknown["max_charge_amps"] == 5


def test_tesla_active_charger_capability_ignores_clearly_stale_plug_conflict():
    now = datetime.now(timezone.utc)
    hass, vin_a, _vin_b = _tesla_capability_hass(first_max=10)
    hass.states.get("binary_sensor.car_a_charge_cable").last_changed = now
    hass.states.get("binary_sensor.car_a_charge_cable").last_updated = now
    hass.device_registry.devices["car-a-stale"] = SimpleNamespace(
        id="car-a-stale",
        identifiers={("tesla_fleet", vin_a)},
    )
    for entity_id in (
        "binary_sensor.car_a_stale_charge_cable",
        "number.car_a_stale_charge_current",
    ):
        hass.entity_registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            device_id="car-a-stale",
        )
    hass.states._states["binary_sensor.car_a_stale_charge_cable"] = _State(
        "binary_sensor.car_a_stale_charge_cable",
        "off",
        last_updated=now - timedelta(minutes=10),
    )
    hass.states._states["number.car_a_stale_charge_current"] = _State(
        "number.car_a_stale_charge_current",
        "32",
        {"min": 0, "max": 32},
    )

    capability = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )

    assert capability["association_known"] is True
    assert capability["capability_known"] is True
    assert capability["max_charge_amps"] == 10
    assert capability["max_charge_amps_source"] == "active_charger"


def test_tesla_active_charger_capability_keeps_recent_conflict_fail_closed():
    now = datetime.now(timezone.utc)
    hass, vin_a, _vin_b = _tesla_capability_hass(first_max=10)
    hass.states.get("binary_sensor.car_a_charge_cable").last_changed = now
    hass.states.get("binary_sensor.car_a_charge_cable").last_updated = now
    hass.device_registry.devices["car-a-conflict"] = SimpleNamespace(
        id="car-a-conflict",
        identifiers={("teslemetry", vin_a)},
    )
    hass.entity_registry.entities[
        "binary_sensor.car_a_conflict_charge_cable"
    ] = SimpleNamespace(
        entity_id="binary_sensor.car_a_conflict_charge_cable",
        device_id="car-a-conflict",
    )
    hass.states._states["binary_sensor.car_a_conflict_charge_cable"] = _State(
        "binary_sensor.car_a_conflict_charge_cable",
        "off",
        last_updated=now - timedelta(seconds=30),
    )

    capability = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )

    assert capability["association_known"] is False
    assert capability["max_charge_amps"] == 5
    assert capability["max_charge_amps_source"] == "safe_ambiguous_charger"


def test_tesla_active_charger_capability_prefers_fresh_unplugged_state():
    now = datetime.now(timezone.utc)
    hass, vin_a, _vin_b = _tesla_capability_hass(
        first_max=10,
        first_cable="off",
    )
    hass.states.get("binary_sensor.car_a_charge_cable").last_changed = now
    hass.states.get("binary_sensor.car_a_charge_cable").last_updated = now
    hass.device_registry.devices["car-a-stale"] = SimpleNamespace(
        id="car-a-stale",
        identifiers={("teslemetry", vin_a)},
    )
    hass.entity_registry.entities[
        "binary_sensor.car_a_stale_charge_cable"
    ] = SimpleNamespace(
        entity_id="binary_sensor.car_a_stale_charge_cable",
        device_id="car-a-stale",
    )
    hass.states._states["binary_sensor.car_a_stale_charge_cable"] = _State(
        "binary_sensor.car_a_stale_charge_cable",
        "on",
        last_updated=now - timedelta(minutes=10),
    )

    capability = asyncio.run(
        actions._resolve_tesla_active_charger_capability(
            hass,
            _Entry(),
            vin_a,
        )
    )

    assert capability["association_known"] is False
    assert capability["max_charge_amps"] == 5
    assert capability["max_charge_amps_source"] == "safe_unplugged"


def _tesla_confirmation_hass():
    vin_a = "5YJTEST00000000A1"
    vin_b = "5YJTEST00000000B2"
    states = [
        _State("sensor.car_a_charging", "stopped"),
        _State("sensor.car_a_charger_actual_current", "0", {"unit_of_measurement": "A"}),
        _State("switch.car_a_charge", "off"),
        _State("sensor.car_b_charging", "charging"),
        _State("sensor.car_b_charger_actual_current", "15", {"unit_of_measurement": "A"}),
    ]
    registry_entities = {
        state.entity_id: SimpleNamespace(
            entity_id=state.entity_id,
            device_id="car-a" if "car_a" in state.entity_id else "car-b",
        )
        for state in states
    }
    registry_devices = {
        "car-a": SimpleNamespace(
            id="car-a",
            identifiers={("tesla_fleet", vin_a)},
        ),
        "car-b": SimpleNamespace(
            id="car-b",
            identifiers={("tesla_fleet", vin_b)},
        ),
    }
    return _Hass(states, registry_entities, registry_devices), vin_a, vin_b


def test_tesla_physical_start_requires_fresh_state_and_measured_draw():
    hass, vin_a, _vin_b = _tesla_confirmation_hass()
    command_started_at = datetime.now(timezone.utc)
    baseline = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )

    # A start-control switch changing to on is not measured charging evidence.
    hass.states.get("switch.car_a_charge").state = "on"
    hass.states.get("sensor.car_a_charging").state = "charging"
    no_draw = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_a,
            {},
            baseline,
            command_started_at,
            timeout_seconds=0,
        )
    )
    assert no_draw[0] is False

    # Fresh VIN-scoped actual current plus the charging-state transition proves
    # the vehicle physically started; the 15A value is observation, not a cap
    # override or proof that PowerSync set the limit.
    actual_current = hass.states.get("sensor.car_a_charger_actual_current")
    actual_current.state = "15"
    actual_current.last_updated = command_started_at + timedelta(seconds=1)
    confirmed = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_a,
            {},
            baseline,
            command_started_at,
            timeout_seconds=0,
        )
    )
    assert confirmed[0] is True
    assert "15.0A" in confirmed[1]


@pytest.mark.parametrize('case', [
    'newer_charging', 'newer_stopped', 'older_stopped', 'missing_cache',
    'wrong_vin', 'wrong_provider', 'wrong_entry', 'wrong_device', 'wrong_producer',
    'stale', 'future', 'pre_command', 'same_timestamp', 'no_draw',
])
def test_tesla_start_rechecks_same_source_cache_after_an_early_live_read(monkeypatch, case):
    from dataclasses import replace
    observation_module = importlib.import_module('power_sync.tesla_ev_observation')
    observation_type = observation_module.TeslaVehicleObservation
    hass, vin, other_vin = _tesla_confirmation_hass()
    now = datetime.now(timezone.utc)
    command_at = now - timedelta(seconds=10)
    captured = observation_type(
        vin=vin, domain='teslemetry', config_entry_id='native-entry', device_id='native-car',
        producer_identity='teslemetry:native-entry:native-car',
        source_charge_timestamp=(now-timedelta(seconds=8)).timestamp(),
        charge_state='Stopped', charger_actual_current=0, charger_power=0,
        charge_limit_soc=80, requested_current=5, origin='native_cloud',
    )
    cached = replace(captured, source_charge_timestamp=(now-timedelta(seconds=1)).timestamp(),
                     charge_state='Charging', charger_actual_current=5, charger_power=1.2,
                     origin='native_coordinator')
    if case in {'newer_stopped', 'older_stopped', 'missing_cache'}:
        captured = replace(captured, charge_state='Charging', charger_actual_current=5, charger_power=1.2)
        cached = replace(cached, charge_state='Stopped', charger_actual_current=0, charger_power=0)
    if case == 'older_stopped':
        captured = replace(captured, source_charge_timestamp=(now-timedelta(seconds=1)).timestamp())
        cached = replace(cached, source_charge_timestamp=(now-timedelta(seconds=8)).timestamp())
    if case == 'missing_cache': cached = None
    if case == 'wrong_vin': cached = replace(cached, vin=other_vin)
    if case == 'wrong_provider': cached = replace(cached, domain='tesla_fleet')
    if case == 'wrong_entry': cached = replace(cached, config_entry_id='other')
    if case == 'wrong_device': cached = replace(cached, device_id='other')
    if case == 'wrong_producer': cached = replace(cached, producer_identity='other')
    if case == 'stale': cached = replace(cached, source_charge_timestamp=(now-timedelta(seconds=100)).timestamp())
    if case == 'future': cached = replace(cached, source_charge_timestamp=(now+timedelta(seconds=5)).timestamp())
    if case == 'pre_command': cached = replace(cached, source_charge_timestamp=command_at.timestamp()-1)
    if case == 'same_timestamp': cached = replace(cached, source_charge_timestamp=captured.source_charge_timestamp)
    if case == 'no_draw': cached = replace(cached, charger_actual_current=0, charger_power=0)
    elapsed = [0.0]
    reads = []
    class Clock:
        def time(self): return elapsed[0]
    async def advance(seconds): elapsed[0] += seconds
    def read_cache(_hass, vehicle, **kwargs):
        assert _hass is hass and vehicle == vin
        assert kwargs['preferred_entity_id'] == 'switch.native_charge'
        assert kwargs['updated_after'] == command_at.timestamp()
        reads.append(elapsed[0])
        return cached if case != 'newer_charging' or elapsed[0] > 0 else captured
    monkeypatch.setattr(actions.asyncio, 'get_running_loop', lambda: Clock())
    monkeypatch.setattr(actions.asyncio, 'sleep', advance)
    monkeypatch.setattr(observation_module, 'get_tesla_vehicle_observation', read_cache)
    paid_read = AsyncMock(side_effect=AssertionError('cached recheck must not perform provider I/O'))
    monkeypatch.setattr(actions, '_fresh_tesla_command_observation', paid_read)
    # HA entity projections remain stopped/zero throughout this test.
    baseline = actions._tesla_physical_charging_snapshot(hass, _Entry(), vin, {})
    confirmed, _ = asyncio.run(actions._wait_for_tesla_physical_start(
        hass, _Entry(), vin,
        {'_tesla_command_entity_id': 'switch.native_charge', '_tesla_start_observation': captured},
        baseline, command_at, timeout_seconds=3))
    assert confirmed is (case in {'newer_charging', 'older_stopped', 'missing_cache'})
    paid_read.assert_not_awaited()


def test_tesla_physical_start_allows_delayed_cloud_draw(monkeypatch):
    """A real start must not be cancelled at the former 90-second boundary."""
    hass, vin_a, _vin_b = _tesla_confirmation_hass()
    command_started_at = datetime.now(timezone.utc)
    baseline = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )
    elapsed = [0.0]

    class _Clock:
        @staticmethod
        def time():
            return elapsed[0]

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 100:
            charging = hass.states.get("sensor.car_a_charging")
            charging.state = "charging"
            charging.last_updated = command_started_at + timedelta(
                seconds=elapsed[0]
            )
        if elapsed[0] >= 120:
            current = hass.states.get("sensor.car_a_charger_actual_current")
            current.state = "10"
            current.last_updated = command_started_at + timedelta(
                seconds=elapsed[0]
            )

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: _Clock())
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    confirmed = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_a,
            {},
            baseline,
            command_started_at,
        )
    )

    assert actions._TESLA_START_CONFIRMATION_TIMEOUT_SECONDS == 150
    assert confirmed[0] is True
    assert "10.0A" in confirmed[1]
    assert elapsed[0] == 120


def test_tesla_physical_start_rejects_stale_and_other_vin_telemetry():
    hass, vin_a, vin_b = _tesla_confirmation_hass()
    command_started_at = datetime.now(timezone.utc)

    # VIN B is actively drawing 15A, but cannot confirm VIN A's start.
    baseline_a = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )
    other_vin = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_a,
            {"tesla_charging_state_entity": "sensor.car_b_charging"},
            baseline_a,
            command_started_at,
            timeout_seconds=0,
        )
    )
    assert other_vin[0] is False

    # An unchanged pre-command charging/current record is stale evidence until
    # one of its VIN-scoped measurements refreshes after this request.
    baseline_b = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_b,
        {},
    )
    stale = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_b,
            {},
            baseline_b,
            command_started_at,
            timeout_seconds=0,
        )
    )
    assert stale[0] is False


def test_tesla_physical_start_rejects_fresh_state_with_stale_draw():
    hass, vin_a, _vin_b = _tesla_confirmation_hass()
    now = datetime.now(timezone.utc)
    stale_current = hass.states.get("sensor.car_a_charger_actual_current")
    stale_current.state = "32"
    stale_current.last_updated = now - timedelta(minutes=2)
    baseline = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )

    charging = hass.states.get("sensor.car_a_charging")
    charging.state = "charging"
    charging.last_updated = now + timedelta(seconds=1)

    confirmed = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_a,
            {},
            baseline,
            now,
            timeout_seconds=0,
        )
    )

    assert confirmed[0] is False


@pytest.mark.parametrize(
    ("physical_key_vin", "power_kw", "observed_offset", "expected"),
    [
        ("target", 1.6, 1, True),
        ("target", 1.6, -1, False),
        ("other", 7.2, 1, False),
        ("target", 0.58, 1, False),
    ],
)
def test_tesla_physical_start_exact_wall_connector_power_is_fail_closed(
    physical_key_vin,
    power_kw,
    observed_offset,
    expected,
):
    hass, vin_a, vin_b = _tesla_confirmation_hass()
    command_started_at = datetime.now(timezone.utc)
    baseline = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )
    keyed_vin = vin_a if physical_key_vin == "target" else vin_b
    physical_key = "vehicle:" + keyed_vin.lower()
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = SimpleNamespace(
        data={
            "ev_power_fallback_by_physical_key": {
                physical_key: power_kw,
            },
            "last_update": command_started_at
            + timedelta(seconds=observed_offset),
        }
    )

    confirmed, evidence = asyncio.run(
        actions._wait_for_tesla_physical_start(
            hass,
            _Entry(),
            vin_a,
            {},
            baseline,
            command_started_at,
            timeout_seconds=0,
        )
    )

    assert confirmed is expected
    if expected:
        assert physical_key in evidence
        assert "1.60kW" in evidence


def test_tesla_physical_snapshot_prefers_fresh_stopped_provider():
    """A stale cloud charging sample must not suppress a required restart."""
    hass, vin_a, _vin_b = _tesla_confirmation_hass()
    now = datetime.now(timezone.utc)

    stale_charging = hass.states.get("sensor.car_a_charging")
    stale_charging.state = "charging"
    stale_charging.last_updated = now - timedelta(seconds=30)
    stale_current = hass.states.get("sensor.car_a_charger_actual_current")
    stale_current.state = "32"
    stale_current.last_updated = now - timedelta(seconds=30)

    hass.device_registry.devices["car-a-fresh"] = SimpleNamespace(
        id="car-a-fresh",
        identifiers={("teslemetry", vin_a)},
    )
    for entity_id, value in (
        ("sensor.car_a_fresh_charging", "stopped"),
        ("sensor.car_a_fresh_charger_actual_current", "0"),
    ):
        hass.entity_registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            device_id="car-a-fresh",
        )
        hass.states._states[entity_id] = _State(
            entity_id,
            value,
            last_updated=now - timedelta(seconds=1),
        )

    snapshot = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )

    assert snapshot["charging"] is False
    assert "sensor.car_a_charger_actual_current=32.0A" in snapshot["measurements"]


def test_tesla_physical_snapshot_fails_closed_on_recent_provider_conflict():
    hass, vin_a, _vin_b = _tesla_confirmation_hass()
    now = datetime.now(timezone.utc)
    older_stopped = hass.states.get("sensor.car_a_charging")
    older_stopped.last_updated = now - timedelta(seconds=30)

    hass.device_registry.devices["car-a-fresh"] = SimpleNamespace(
        id="car-a-fresh",
        identifiers={("teslemetry", vin_a)},
    )
    fresh_charging_id = "sensor.car_a_fresh_charging"
    hass.entity_registry.entities[fresh_charging_id] = SimpleNamespace(
        entity_id=fresh_charging_id,
        device_id="car-a-fresh",
    )
    hass.states._states[fresh_charging_id] = _State(
        fresh_charging_id,
        "charging",
        last_updated=now,
    )

    snapshot = actions._tesla_physical_charging_snapshot(
        hass,
        _Entry(),
        vin_a,
        {},
    )

    assert snapshot["charging"] is False


def test_unconfirmed_tesla_dynamic_start_creates_no_runtime_or_ownership(
    monkeypatch,
):
    vin = "5YJTEST00000000A1"
    timer_calls: list[tuple] = []
    stop_calls: list[dict] = []

    async def active_capability(*args, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 15,
            "max_charge_amps_source": "active_charger",
            "voltage": 230,
            "phases": 1,
        }

    async def none_result(*args, **kwargs):
        return None

    async def true_result(*args, **kwargs):
        return True

    async def unconfirmed_result(*args, **kwargs):
        return False, "no fresh VIN-scoped charging state and measured draw"

    async def record_stop(_hass, _entry, params, *_args, **_kwargs):
        stop_calls.append(params)
        return True

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_capability,
    )
    monkeypatch.setattr(
        actions,
        "_resolve_tesla_charge_current_entity",
        none_result,
    )
    monkeypatch.setattr(
        actions,
        "_tesla_vehicle_away_location",
        none_result,
    )
    monkeypatch.setattr(
        actions,
        "_action_start_ev_charging",
        true_result,
    )
    monkeypatch.setattr(
        actions,
        "_set_vehicle_amps",
        true_result,
    )
    monkeypatch.setattr(
        actions,
        "_wait_for_tesla_physical_start",
        unconfirmed_result,
    )
    monkeypatch.setattr(
        actions,
        "_action_stop_ev_charging",
        record_stop,
    )
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *args, **kwargs: timer_calls.append((args, kwargs)),
    )

    hass = _Hass([])
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vin,
                "vehicle_vin": vin,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "min_charge_amps": 5,
                "max_charge_amps": 15,
                "fixed_charge_amps": 15,
                "require_physical_start_confirmation": True,
            },
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    assert timer_calls == []
    assert len(stop_calls) == 1
    assert stop_calls[0]["vehicle_id"] == vin
    assert stop_calls[0]["vehicle_vin"] == vin
    assert stop_calls[0]["_force_tesla_stop_request"] is True
    assert hass.data["power_sync"]["entry-1"].get("ev_ownership") in (None, {})
    command = hass.data["power_sync"]["entry-1"]["ev_last_command"][vin]
    assert command["success"] is False
    assert "physical charging was not confirmed" in command["reason"]
    assert "compensating stop request accepted" in command["reason"]


def test_manual_solar_policy_acceptance_can_wait_without_positive_commands(monkeypatch):
    """Solar policy success arms a controller, without proving vehicle Start."""
    from power_sync.ev_policy import build_ev_policy_action

    hass = _Hass([])
    vin = "5YJTEST00000000A1"
    start = AsyncMock(return_value=True)
    rate = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", rate)
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_resolve_tesla_charge_current_entity", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_resolve_tesla_active_charger_capability", AsyncMock(return_value={
        "association_known": True,
        "capability_known": True,
        "max_charge_amps": 32,
        "max_charge_amps_source": "active_charger",
        "voltage": 240,
        "phases": 1,
    }))
    monkeypatch.setattr(actions, "async_track_time_interval", lambda *_args, **_kwargs: lambda: None)
    action = build_ev_policy_action("solar_only", 60)

    accepted = asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, _Entry(), {
            **action.params,
            "charger_type": "tesla",
            "vehicle_id": vin,
            "vehicle_vin": vin,
        },
    ))

    assert accepted is True
    state = actions._dynamic_ev_state["entry-1"][vin]
    assert state["active"] is True
    assert state["charging_started"] is False
    assert state["current_amps"] == 0
    assert state["params"]["owner_mode"] == "manual_solar_surplus"
    start.assert_not_awaited()
    rate.assert_not_awaited()


@pytest.mark.parametrize(
    "outcome, expected",
    [
        ("refused", "could not pre-set the safe initial rate to 15A: site import admission refused: "
                    "Waiting for shared site charging headroom"),
        ("unconfirmed", "could not pre-set the safe initial rate to 15A: the rate command's outcome is unconfirmed"),
        ("silent", "could not pre-set the safe initial rate to 15A: no reason was reported by the rate path"),
    ],
)
def test_tesla_start_rate_preset_failure_always_states_why(monkeypatch, outcome, expected):
    """Field case: free-window Smart Schedule starts failed for two hours as
    "could not pre-set the safe initial rate to 16A" with nothing after it."""
    vin = "5YJTEST00000000A1"

    async def active_capability(*args, **kwargs):
        return {
            "association_known": True, "capability_known": True, "max_charge_amps": 15,
            "max_charge_amps_source": "active_charger", "voltage": 230, "phases": 1,
        }

    async def none_result(*args, **kwargs):
        return None

    async def failed_preset(_hass, _entry, _vehicle_id, _amps, params):
        if outcome == "refused":
            params["_rate_refusal_reason"] = (
                "site import admission refused: Waiting for shared site charging headroom"
            )
            return False
        return None if outcome == "unconfirmed" else False

    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_resolve_tesla_active_charger_capability", active_capability)
    monkeypatch.setattr(actions, "_resolve_tesla_charge_current_entity", none_result)
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", none_result)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", failed_preset)
    monkeypatch.setattr(actions, "async_track_time_interval", lambda *args, **kwargs: None)
    monkeypatch.setattr(actions, "_get_initial_smart_schedule_live_status", AsyncMock(return_value={
        "grid_power": 1000, "battery_power": -5000, "solar_power": 8000, "load_power": 2000,
    }))
    monkeypatch.setattr(actions, "_initial_smart_schedule_battery_target_amps",
                        lambda *args, **kwargs: 15)
    hass = _Hass([])
    params = {
        "vehicle_id": vin, "vehicle_vin": vin, "dynamic_mode": "battery_target",
        "owner_mode": "smart_schedule", "charger_type": "tesla",
        "min_charge_amps": 5, "max_charge_amps": 15,
        "_rate_refusal_reason": "stale reason from an earlier attempt",
    }

    assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, _Entry(), params)) is False

    start.assert_not_awaited()
    command = hass.data["power_sync"]["entry-1"]["ev_last_command"][vin]
    assert command["command"] == "start_smart_schedule"
    assert command["success"] is False
    assert command["reason"] == expected


@pytest.mark.parametrize("owner_mode", ["smart_schedule", "scheduled"])
def test_uncertain_tesla_dynamic_start_keeps_owned_pending_plan(monkeypatch, owner_mode):
    """An unknown BLE start keeps one managed plan for a bounded retry."""
    vin = "5YJTEST00000000A1"
    deadline = datetime.now(timezone.utc).timestamp() + 300
    timer_calls: list[tuple] = []
    start_params: list[dict] = []

    async def active_capability(*args, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 15,
            "max_charge_amps_source": "active_charger",
            "voltage": 230,
            "phases": 1,
        }

    async def none_result(*args, **kwargs):
        return None

    async def uncertain_start(_hass, _entry, params, context=None):
        start_params.append(params)
        params["_tesla_transport_recovery_pending"] = True
        return None

    async def preset_rate(*args, **kwargs):
        return True

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_capability,
    )
    monkeypatch.setattr(actions, "_resolve_tesla_charge_current_entity", none_result)
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", none_result)
    monkeypatch.setattr(actions, "_action_start_ev_charging", uncertain_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", preset_rate)
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *args, **kwargs: timer_calls.append((args, kwargs)),
    )

    manager = SimpleNamespace(start_session=AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(id=kw.get("session_id") or "test-session")
    ))
    session_module = types.ModuleType("power_sync.automations.ev_charging_session")
    session_module.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, session_module.__name__, session_module)
    hass = _Hass([])
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vin,
                "vehicle_vin": vin,
                "dynamic_mode": "battery_target",
                "owner_mode": owner_mode,
                "charger_type": "tesla",
                "min_charge_amps": 5,
                "max_charge_amps": 15,
                "fixed_charge_amps": 15,
                "_boost_start_deadline": deadline,
            },
        )
    )

    assert result is True
    assert len(timer_calls) == 1
    assert len(start_params) == 1
    state = actions._dynamic_ev_state["entry-1"][vin]
    assert state["active"] is True
    assert state["charging_started"] is False
    assert state["current_amps"] == state["target_amps"] == 15
    assert state["transport_recovery_pending"] is True
    assert state["physical_restart_required"] is True
    assert state["params"]["_boost_start_deadline"] == deadline
    ownership = hass.data["power_sync"]["entry-1"]["ev_ownership"][vin]
    assert ownership["owner_mode"] == owner_mode
    assert ownership["last_command"]["success"] is False

    # The recovery attempt reuses the same finite deadline and does not turn
    # the unknown result into a new start plan.
    retry_result = asyncio.run(
        actions._restart_owned_tesla(hass, _Entry(), vin, state, 15)
    )
    assert retry_result is False
    assert len(start_params) == 2
    assert start_params[-1]["_boost_start_deadline"] == deadline
    assert state["charging_started"] is False
    assert state["transport_recovery_pending"] is True

    if owner_mode == "scheduled":
        manager.start_session.assert_not_awaited()
        assert state["session_id"] is None
        reserved_id = ownership["session_id"]
        assert reserved_id
        confirmed = AsyncMock(side_effect=[(False, "no draw"), (True, "fresh draw")])
        monkeypatch.setattr(actions, "_wait_for_tesla_physical_start", confirmed)
        monkeypatch.setattr(actions, "_action_start_ev_charging", AsyncMock(return_value=True))
        assert not asyncio.run(actions._restart_owned_tesla(hass, _Entry(), vin, state, 15))
        manager.start_session.assert_not_awaited()
        assert state["transport_recovery_pending"] is True
        assert asyncio.run(actions._restart_owned_tesla(hass, _Entry(), vin, state, 15))
        assert state["session_id"] == ownership["session_id"] == reserved_id
        manager.start_session.assert_awaited_once()
        assert not state.get("transport_recovery_pending")


def test_pending_tesla_restart_respects_backoff_then_retries(monkeypatch):
    """A pending Tesla plan does not replay during backoff, then retries once."""
    vin = "5YJTEST00000000A1"
    set_calls: list[int] = []
    start_calls: list[int] = []

    async def keep_session(*args, **kwargs):
        return False

    async def live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 0,
            "solar_power": 0,
            "load_power": 0,
            "ev_power": 0,
            "battery_soc": 50,
        }

    async def keep_capability(*args, **kwargs):
        return True

    async def set_amps(_hass, _entry, selected_vin, amps, params):
        assert selected_vin == vin
        set_calls.append(amps)
        return True

    async def start(_hass, _entry, params, context=None):
        assert params["vehicle_vin"] == vin
        start_calls.append(params["amps"])
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", keep_session)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", keep_capability)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)

    state = {
        "active": True,
        "charging_started": False,
        "current_amps": 0,
        "target_amps": 0,
        "transport_recovery_pending": True,
        "physical_restart_required": True,
        "last_physical_restart_attempt_at": datetime.now(timezone.utc),
        "ownership": {"lease": vin},
        "params": {
            "vehicle_vin": vin,
            "dynamic_mode": "battery_target",
            "owner_mode": "smart_schedule",
            "charger_type": "tesla",
            "fixed_charge_amps": 16,
            "min_charge_amps": 5,
            "max_charge_amps": 32,
            "voltage": 230,
            "phases": 1,
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vin: state}
    hass = _Hass([])

    # The prior attempt is still inside the retry window, so no rate or start
    # command may be replayed.
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", vin))
    assert set_calls == []
    assert start_calls == []
    assert state["physical_restart_required"] is True
    assert state["transport_recovery_pending"] is True

    state["last_physical_restart_attempt_at"] = datetime.now(timezone.utc) - timedelta(
        seconds=actions._TESLA_DYNAMIC_RESTART_RETRY_SECONDS + 1
    )
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", vin))
    assert set_calls == [16]
    assert start_calls == [16]
    assert state["charging_started"] is True
    assert "physical_restart_required" not in state
    assert "transport_recovery_pending" not in state


@pytest.mark.parametrize(
    ("case", "expect_command"),
    (
        # Ticket 480: the mapped car finished at its own limit.
        ("complete", False),
        ("complete_without_start_stamp", False),
        ("complete_default_session", False),
        # The existing pending-restart recovery is unchanged otherwise.
        ("stopped", True),
        ("ble_draw", True),
        ("site_draw", True),
        ("complete_before_start", True),
        ("link_down", True),
        ("complete_before_link", True),
    ),
)
def test_dynamic_ev_holds_mapped_ble_car_at_charge_complete(monkeypatch, case, expect_command):
    """A Both-mode car whose paired bridge reports Complete is not retried."""
    vin = "LRWYTEST000003639"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "both",
        "tesla_ble_entity_prefix": "comet_ble,snoopy_ble",
        "tesla_ble_vehicle_mapping": f"{vin}=snoopy_ble,LRWYTEST000005058=comet_ble",
    })
    now = datetime.now(timezone.utc)
    started_at = now - timedelta(hours=4)
    linked_at = now - timedelta(hours=5)
    reported_at = now - timedelta(minutes=30)
    if case == "complete_before_start":
        reported_at = started_at - timedelta(minutes=5)
    if case == "complete_before_link":
        linked_at = now - timedelta(minutes=10)
    charge_power = "7.4" if case == "ble_draw" else "0"
    set_calls: list[int] = []
    start_calls: list[int] = []

    async def keep_session(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    async def live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 7700 if case == "site_draw" else 300,
            "solar_power": 0,
            "load_power": 7700 if case == "site_draw" else 300,
            "ev_power": 7400 if case == "site_draw" else 0,
            "battery_soc": 60,
        }

    async def import_limit(*args, **kwargs):
        return 12.5

    async def failed_rate(_hass, _entry, selected_vin, amps, params):
        set_calls.append(amps)
        return False

    async def start(_hass, _entry, params, context=None):
        start_calls.append(params["amps"])
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", keep_session)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", keep_capability)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", import_limit)
    monkeypatch.setattr(actions, "_set_vehicle_amps", failed_rate)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)

    hass = _Hass([
        _State(
            "binary_sensor.snoopy_ble_ble_status",
            "off" if case == "link_down" else "on",
            last_changed=linked_at,
        ),
        _State(
            "sensor.snoopy_ble_charging_state",
            "Stopped" if case == "stopped" else "Complete",
            last_changed=reported_at, last_reported=reported_at,
        ),
        _State("sensor.snoopy_ble_charge_power", charge_power, last_changed=reported_at),
        _State(
            "sensor.snoopy_ble_charge_current",
            "0" if charge_power == "0" else "31",
            last_changed=reported_at,
        ),
    ])
    # The state a failed recovery leaves: current reserved at the target,
    # waiting for a fresh confirmation, restart due again.
    state = {
        "active": True,
        "charging_started": False,
        "current_amps": 32,
        "target_amps": 32,
        "transport_recovery_pending": True,
        "physical_restart_required": True,
        "last_physical_restart_attempt_at": now - timedelta(
            seconds=actions._TESLA_DYNAMIC_RESTART_RETRY_SECONDS + 1
        ),
        "reason": "Charging plan waiting for transport recovery and fresh vehicle confirmation",
        "ownership": {"lease": vin},
        "params": {
            "vehicle_vin": vin,
            "dynamic_mode": "battery_target",
            "owner_mode": "price_level",
            "charger_type": "tesla",
            "min_charge_amps": 5,
            "max_charge_amps": 32,
            "voltage": 240,
            "phases": 1,
            "target_battery_charge_kw": 0,
            "reserve_battery_charge": False,
        },
    }
    if case != "complete_without_start_stamp":
        state["last_start_command_at"] = started_at.astimezone()
    session_id = actions.DEFAULT_VEHICLE_ID if case == "complete_default_session" else vin
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {session_id: state}

    asyncio.run(actions._dynamic_ev_update(hass, entry, "entry-1", session_id))

    if expect_command:
        assert set_calls == [32]
        assert "charge_complete_hold" not in state
        return
    assert set_calls == []
    assert start_calls == []
    assert state["reason"] == actions._CHARGE_COMPLETE_HOLD_REASON
    assert state["transport_recovery_pending"] is True

    # Repeated ticks while Complete stay silent.
    asyncio.run(actions._dynamic_ev_update(hass, entry, "entry-1", session_id))
    assert set_calls == []

    # Raising the limit makes the car charge again: the hold lifts, the prior
    # status returns and the pending recovery resumes through the normal path.
    resumed_at = datetime.now(timezone.utc)
    hass.states._states["sensor.snoopy_ble_charging_state"] = _State(
        "sensor.snoopy_ble_charging_state", "Charging",
        last_changed=resumed_at, last_reported=resumed_at,
    )
    asyncio.run(actions._dynamic_ev_update(hass, entry, "entry-1", session_id))
    assert set_calls == [32]
    assert "charge_complete_hold" not in state
    assert state["reason"] != actions._CHARGE_COMPLETE_HOLD_REASON


def test_expired_tesla_pending_plan_stops_before_restart(monkeypatch):
    """A finite Boost deadline turns pending recovery into a stop, never a retry."""
    vin = "5YJTEST00000000A1"
    restart_calls: list[dict] = []
    stop_calls: list[dict] = []

    async def unexpected_restart(*args, **kwargs):
        restart_calls.append(kwargs)
        raise AssertionError("an expired plan must not restart Tesla charging")

    async def stop(_hass, _entry, params):
        stop_calls.append(params)
        return True

    monkeypatch.setattr(actions, "_restart_owned_tesla", unexpected_restart)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    state = {
        "active": True,
        "charging_started": False,
        "current_amps": 16,
        "target_amps": 16,
        "transport_recovery_pending": True,
        "physical_restart_required": True,
        "params": {
            "vehicle_vin": vin,
            "dynamic_mode": "battery_target",
            "owner_mode": "smart_schedule",
            "charger_type": "tesla",
            "_boost_start_deadline": datetime.now(timezone.utc).timestamp() - 1,
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vin: state}

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", vin))
    assert restart_calls == []
    assert len(stop_calls) == 1
    assert stop_calls[0]["vehicle_id"] == vin
    assert stop_calls[0]["_expected_state"] is state


@pytest.mark.parametrize("fence", ["runtime", "manual_stop", "deadline"])
def test_tesla_restart_authority_fences_replaced_runtime_manual_stop_and_deadline(
    fence,
):
    """A pending retry loses authority when its owner, runtime, or deadline changes."""
    vin = "5YJTEST00000000A1"
    hass = _Hass([])
    entry = _Entry()
    params = {"vehicle_vin": vin}
    if fence == "deadline":
        params["_boost_start_deadline"] = datetime.now(timezone.utc).timestamp() - 1
    authority = actions._tesla_transport_authority(hass, entry, params)
    if fence == "deadline":
        assert authority() is False
        return
    assert authority() is True

    if fence == "runtime":
        hass.data["power_sync"][entry.entry_id] = {}
    elif fence == "manual_stop":
        hass.data["power_sync"][entry.entry_id]["ev_manual_stop_holds"] = {
            vin: {"reason": "manual stop"},
        }
    assert authority() is False


def test_already_charging_tesla_is_recovered_without_restart_or_stop(
    monkeypatch,
):
    vin = "5YJTEST00000000A1"
    timer_calls: list[tuple] = []
    start_calls: list[tuple] = []
    stop_calls: list[tuple] = []

    async def active_capability(*args, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 15,
            "max_charge_amps_source": "active_charger",
            "voltage": 230,
            "phases": 1,
        }

    async def none_result(*args, **kwargs):
        return None

    async def true_result(*args, **kwargs):
        return True

    async def unexpected_start(*args, **kwargs):
        start_calls.append((args, kwargs))
        return True

    async def unexpected_stop(*args, **kwargs):
        stop_calls.append((args, kwargs))
        return True

    async def unexpected_wait(*args, **kwargs):
        raise AssertionError("already-active telemetry must not wait for a transition")

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_capability,
    )
    monkeypatch.setattr(
        actions,
        "_resolve_tesla_charge_current_entity",
        none_result,
    )
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", none_result)
    monkeypatch.setattr(actions, "_action_start_ev_charging", unexpected_start)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", unexpected_stop)
    monkeypatch.setattr(actions, "_set_vehicle_amps", true_result)
    monkeypatch.setattr(
        actions,
        "_tesla_physical_charging_snapshot",
        lambda *args, **kwargs: {
            "charging": True,
            "measurements": frozenset({"sensor.car_a_charger_current=15.0A"}),
            "fresh_measurements": frozenset(),
        },
    )
    monkeypatch.setattr(
        actions,
        "_wait_for_tesla_physical_start",
        unexpected_wait,
    )
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *args, **kwargs: timer_calls.append((args, kwargs)),
    )

    hass = _Hass([])
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vin,
                "vehicle_vin": vin,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "min_charge_amps": 5,
                "max_charge_amps": 15,
                "fixed_charge_amps": 15,
                "require_physical_start_confirmation": True,
            },
        )
    )

    assert result is True
    assert start_calls == []
    assert stop_calls == []
    assert len(timer_calls) == 1
    assert actions._dynamic_ev_state["entry-1"][vin]["active"] is True
    ownership = hass.data["power_sync"]["entry-1"]["ev_ownership"]
    assert ownership[vin]["owner_mode"] == "smart_schedule"

    # A normal managed plan has no finite Boost authority. Its later rate
    # submission must pass the real deadline guard, rather than interpreting
    # an absent optional deadline as an expired Boost request.
    async def later_rate_submission():
        from power_sync.native_rate_admission import prepare_ev_submission
        from power_sync.teslemetry_solar import _ev_submission_scope
        stored = actions._dynamic_ev_state["entry-1"][vin]["params"]
        with _ev_submission_scope(hass, _Entry(), vin, stored):
            return await prepare_ev_submission(
                hass, "number.car_charge_current", operation="rate", amps=15)

    assert asyncio.run(later_rate_submission()) is True


def test_dynamic_tesla_capability_tracks_selected_current_and_state_in_both_mode(
    monkeypatch,
):
    vehicle_id = "LRW3F7FS1NC484342"
    state = _solar_surplus_state(current_amps=0)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}

    async def active_capability(*args, **kwargs):
        return {
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
            "association_known": True,
            "capability_known": True,
        }

    async def tesla_entity(_hass, pattern, _vin, **kwargs):
        if pattern.startswith("number"):
            return "number.n3bula_charge_current"
        if pattern.startswith("sensor"):
            return "sensor.n3bula_charging"
        return None

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_capability,
    )
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", tesla_entity)
    monkeypatch.setattr(
        actions,
        "_get_ev_config",
        lambda *_args: {"ev_provider": actions.EV_PROVIDER_BOTH},
    )

    result = asyncio.run(
        actions._refresh_dynamic_tesla_charger_capability(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_id,
            state,
        )
    )

    assert result is True
    assert state["params"]["tesla_charge_current_entity"] == (
        "number.n3bula_charge_current"
    )
    assert state["params"]["tesla_charging_state_entity"] == (
        "sensor.n3bula_charging"
    )


def _tesla_entry():
    return SimpleNamespace(
        entry_id="entry-1",
        data={"battery_system": "tesla"},
        options={},
    )


def test_tesla_fleet_charge_switch_starts_without_separate_wake_button(monkeypatch):
    """Fleet's charge switch owns wake-up when only charging scope is granted."""
    vin = "5YJTEST00000000A1"
    charge_switch = "switch.model_3_charge"
    hass = _Hass(
        [_State(charge_switch, "off")],
        registry_entities={
            charge_switch: SimpleNamespace(
                entity_id=charge_switch,
                device_id="fleet-car",
                config_entry_id="fleet-entry",
                platform="tesla_fleet",
                unique_id="fleet-charge",
                disabled_by=None,
            ),
        },
        registry_devices={
            "fleet-car": SimpleNamespace(
                id="fleet-car",
                name="Model 3",
                identifiers={("tesla_fleet", vin)},
            ),
        },
    )
    observed = []
    other_observed = []
    hass.data['power_sync_support'] = {
        'entry-1': SimpleNamespace(observe_preparation=observed.append),
        'entry-other': SimpleNamespace(observe_preparation=other_observed.append),
    }
    coordinator = SimpleNamespace(
        data={
            "state": "ONLINE",
            "charge_state_timestamp": datetime.now(timezone.utc).timestamp() - 300,
        },
        last_update_success=True,
    )

    async def refresh():
        coordinator.data = {"state": "ASLEEP"}

    coordinator.async_request_refresh = refresh
    fleet_entry = SimpleNamespace(
        entry_id="fleet-entry",
        runtime_data=SimpleNamespace(
            vehicles=[
                SimpleNamespace(
                    vin=vin,
                    coordinator=coordinator,
                    device=SimpleNamespace(
                        id="fleet-car",
                        identifiers={("tesla_fleet", vin)},
                    ),
                )
            ]
        ),
    )
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [fleet_entry] if domain == "tesla_fleet" else []
    )
    monkeypatch.setattr(
        actions,
        "_get_ev_config",
        lambda _entry: {"ev_provider": actions.EV_PROVIDER_FLEET_API},
    )

    async def unexpected_separate_wake(*_args, **_kwargs):
        raise AssertionError("official Tesla Fleet Charge must own wake-up")

    monkeypatch.setattr(actions, "_wake_tesla_ev", unexpected_separate_wake)
    native = types.ModuleType("power_sync.native_rate_telemetry")

    def vehicle_sources(hass_arg, requested_vin, *, include_tessie=False):
        matches = []
        for domain in ("teslemetry", "tesla_fleet"):
            for entry in hass_arg.config_entries.async_entries(domain):
                for vehicle in getattr(getattr(entry, "runtime_data", None), "vehicles", ()):
                    if str(getattr(vehicle, "vin", "")).upper() != str(requested_vin).upper():
                        continue
                    coordinator_arg = getattr(vehicle, "coordinator", None)
                    if coordinator_arg is not None:
                        matches.append((domain, entry, vehicle, coordinator_arg))
        return matches

    native.vehicle_sources = vehicle_sources
    monkeypatch.setitem(sys.modules, "power_sync.native_rate_telemetry", native)

    assert asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _tesla_entry(),
            {"charger_type": "tesla", "vehicle_vin": vin},
        )
    ) is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": charge_switch})
    ]

    assert len(observed) == 1
    assert observed[0]['reason'] == 'provider_wake'
    assert observed[0]['binding_result'] == 'verified'
    assert observed[0]['evidence_level'] == 'decision'
    assert other_observed == [], 'a different PowerSync entry must not receive the observation'


def test_non_fleet_command_keeps_existing_separate_wake_requirement(monkeypatch):
    command_entity = "switch.teslemetry_charge"
    hass = _Hass(
        [_State(command_entity, "off")],
        registry_entities={
            command_entity: SimpleNamespace(
                entity_id=command_entity,
                device_id="teslemetry-car",
                platform="teslemetry",
            ),
        },
    )
    wake_calls: list[tuple[object, object]] = []

    async def wake(hass_arg, vin_arg):
        wake_calls.append((hass_arg, vin_arg))
        return False

    monkeypatch.setattr(actions, "_wake_tesla_ev", wake)

    assert asyncio.run(
        actions._wake_tesla_ev_for_command(
            hass,
            "5YJTEST00000000A1",
            command_entity,
        )
    ) is False
    assert wake_calls == [(hass, "5YJTEST00000000A1")]


def test_tesla_preserve_charge_holds_current_soc_with_backup_reserve():
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = SimpleNamespace(
        data={"battery_level": 63.4}
    )

    result = asyncio.run(actions._action_preserve_charge(hass, _tesla_entry()))

    assert result is True
    assert hass.services.calls == [
        (
            "power_sync",
            "set_backup_reserve",
            {"percent": 63, "source": "automation_preserve_charge"},
        )
    ]


def test_tesla_preserve_charge_caps_unsupported_mid_80s_soc_to_80_percent():
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = SimpleNamespace(
        data={"battery_level": 91}
    )

    result = asyncio.run(actions._action_preserve_charge(hass, _tesla_entry()))

    assert result is True
    assert hass.services.calls == [
        (
            "power_sync",
            "set_backup_reserve",
            {"percent": 80, "source": "automation_preserve_charge"},
        )
    ]


def test_tesla_preserve_charge_uses_100_percent_when_already_full():
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = SimpleNamespace(
        data={"battery_level": 99}
    )

    result = asyncio.run(actions._action_preserve_charge(hass, _tesla_entry()))

    assert result is True
    assert hass.services.calls == [
        (
            "power_sync",
            "set_backup_reserve",
            {"percent": 100, "source": "automation_preserve_charge"},
        )
    ]


def test_tesla_preserve_charge_fails_without_home_battery_soc():
    hass = _Hass([])

    result = asyncio.run(actions._action_preserve_charge(hass, _tesla_entry()))

    assert result is False
    assert hass.services.calls == []


def test_tesla_grid_export_supports_legacy_entry_without_battery_system():
    """Pre-multi-brand Tesla entries implicitly use the Tesla battery system."""
    hass = _Hass([])
    legacy_entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

    result = asyncio.run(
        actions._action_set_grid_export(
            hass,
            legacy_entry,
            {"rule": "pv_only"},
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "power_sync",
            "set_grid_export",
            {"rule": "pv_only", "source": "automation"},
        )
    ]


def test_tesla_grid_export_respects_explicit_non_tesla_option():
    hass = _Hass([])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"battery_system": "sungrow"},
    )

    result = asyncio.run(
        actions._action_set_grid_export(
            hass,
            entry,
            {"rule": "pv_only"},
        )
    )

    assert result is None
    assert hass.services.calls == []


def test_tesla_stop_accepts_numbered_teslemetry_charge_switch(monkeypatch):
    vin = "5YJTEST0000000301"
    device = SimpleNamespace(
        id="device-yf88",
        name="",
        identifiers={("teslemetry", vin)},
    )
    hass = _Hass(
        [_State("switch.charge_2", "on")],
        registry_entities={
            "switch.charge_2": SimpleNamespace(
                entity_id="switch.charge_2",
                device_id="device-yf88",
            ),
            "binary_sensor.charge_cable": SimpleNamespace(
                entity_id="binary_sensor.charge_cable",
                device_id="device-yf88",
            ),
        },
    )

    monkeypatch.setattr(
        actions.dr,
        "async_get",
        lambda hass: SimpleNamespace(devices={"device-yf88": device}, async_get={"device-yf88": device}.get),
    )

    async def wake_success(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ev", wake_success)

    hass.device_registry.devices[device.id] = device
    _install_native_ha_writer(hass, vin, "switch.charge_2", platform="teslemetry")

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass,
            _tesla_entry(),
            {"charger_type": "tesla", "vehicle_vin": vin},
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.charge_2"})
    ]


def test_native_recovery_stop_uses_unresolved_producer_not_other_provider(monkeypatch):
    """Live 2026-12-11: an unknown native Start must not strand the Stop.

    The car has a Tesla Fleet and a Teslemetry device. Its unresolved Start was
    on Teslemetry; the generic lookup chose the Fleet switch, the journal
    refused that different producer, and no Stop was sent all evening.
    """
    from power_sync import tesla_ev_recovery

    vin = "5YJTEST0000000001"
    pinned = "switch.car_charge_2"
    other = "switch.car_charge"
    hass = _Hass([_State(pinned, "on"), _State(other, "on")])
    _install_native_ha_writer(hass, vin, other, platform="tesla_fleet")
    _install_native_ha_writer(hass, vin, pinned, platform="teslemetry")
    # Both providers publish the same VIN-derived unique ID.
    for entity_id in (other, pinned):
        hass.entity_registry.entities[entity_id].unique_id = (
            f"{vin}-charge_state_user_charge_enable_request"
        )
    identity = {
        key: getattr(hass.entity_registry.entities[pinned], key, None)
        for key in (
            "entity_id", "platform", "config_entry_id", "device_id",
            "unique_id", "disabled_by",
        )
    }
    route = {
        "kind": "blocked",
        "vehicle_id": vin,
        "reason": "native_recovery",
        "prefix": None,
        "entity_id": pinned,
        "entity_identity": identity,
    }
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", lambda *_args: route)
    entry = _tesla_entry()
    params = {"vehicle_vin": vin}

    assert asyncio.run(
        actions._tesla_ha_command_entity(hass, entry, params, "stop")
    ) == pinned
    # Positive work stays held until the recovery settles.
    assert asyncio.run(
        actions._tesla_ha_command_entity(hass, entry, params, "start")
    ) is None
    # A rebound producer fails closed instead of picking another provider.
    hass.entity_registry.entities[pinned].unique_id = "rebound-producer"
    assert asyncio.run(
        actions._tesla_ha_command_entity(hass, entry, params, "stop")
    ) is None


def test_cleanup_only_native_route_retries_exact_unavailable_stop(monkeypatch):
    """A retained exact route may retry Stop while its HA state is unavailable."""
    from power_sync import tesla_ev_recovery

    vin = "5YJTEST0000000301"
    entity_id = "switch.charge_2"
    device = SimpleNamespace(
        id="device-yf88",
        name="",
        identifiers={("teslemetry", vin)},
    )
    hass = _Hass(
        [_State(entity_id, "unavailable")],
        registry_entities={
            entity_id: SimpleNamespace(entity_id=entity_id, device_id=device.id),
        },
        registry_devices={device.id: device},
    )
    _install_native_ha_writer(hass, vin, entity_id, platform="teslemetry")
    expected_identity = {
        key: getattr(hass.entity_registry.entities[entity_id], key, None)
        for key in (
            "entity_id",
            "platform",
            "config_entry_id",
            "device_id",
            "unique_id",
            "disabled_by",
        )
    }
    route = {
        "kind": "ha",
        "entity_id": entity_id,
        "cleanup_only": True,
        "cleanup_obligation_id": "old-obligation",
        "entity_identity": expected_identity,
    }
    monkeypatch.setattr(
        tesla_ev_recovery,
        "get_vehicle_route",
        lambda *_args: route,
    )
    entry = _tesla_entry()
    params = {"vehicle_vin": vin}

    # Exact identity is enough to reach provider wake/settlement for Stop;
    # the stale unavailable state cannot veto the negative cleanup retry.
    assert asyncio.run(
        actions._tesla_ha_command_entity(hass, entry, params, "stop")
    ) == entity_id
    # The same stop-only route cannot authorize a positive mutation.
    assert asyncio.run(
        actions._tesla_ha_command_entity(hass, entry, params, "start")
    ) is None

    hass.entity_registry.entities[entity_id].unique_id = "rebound-producer"
    assert asyncio.run(
        actions._tesla_ha_command_entity(hass, entry, params, "stop")
    ) is None



@pytest.mark.parametrize("cached_state", ["Stopped", "Complete"])
@pytest.mark.parametrize(
    "user_params",
    [{"_user_initiated": True}, {"manual_stop": True}, {"quick_control": True}, {}],
)
@pytest.mark.parametrize("command_fails", [False, True])
def test_explicit_tesla_stop_dispatches_despite_cached_noncharging_state(
    monkeypatch, cached_state, user_params, command_fails
):
    """Ticket 141: cached status must not acknowledge a stop never dispatched."""
    vin = "5YJTEST00000000A1"
    states = [
        _State(
            "sensor.car_a_charging", cached_state,
            last_updated=datetime.now(timezone.utc) - timedelta(minutes=10),
        ),
        _State("switch.car_a_charge", "on"),
        _State("switch.car_b_charge", "on"),
    ]
    hass = _Hass(
        states,
        registry_entities={
            state.entity_id: SimpleNamespace(
                entity_id=state.entity_id,
                device_id="car-a" if "car_a" in state.entity_id else "car-b",
                platform="tesla_fleet",
            )
            for state in states
        },
        registry_devices={
            "car-a": SimpleNamespace(
                id="car-a", name="Car A", identifiers={("tesla_fleet", vin)},
            ),
            "car-b": SimpleNamespace(
                id="car-b", name="Car B",
                identifiers={("tesla_fleet", "5YJTEST00000000B2")},
            ),
        },
    )
    monkeypatch.setattr(
        actions, "_get_ev_config",
        lambda _entry: {"ev_provider": actions.EV_PROVIDER_FLEET_API},
    )
    for registration in hass.entity_registry.entities.values():
        registration.config_entry_id = "fleet-entry"
        registration.unique_id = registration.entity_id
        registration.disabled_by = None
    _install_fleet_observation_source(monkeypatch, hass, vin)
    calls = []

    async def command(domain, service, data, **_kwargs):
        calls.append((domain, service, data))
        if command_fails:
            raise RuntimeError("Vehicle command rejected")

    hass.services.async_call = command
    result = asyncio.run(actions._action_stop_ev_charging(
        hass, _tesla_entry(),
        {"charger_type": "tesla", "vehicle_vin": vin, **user_params},
    ))

    if user_params:
        assert calls == [("switch", "turn_off", {"entity_id": "switch.car_a_charge"})]
        assert result is (None if command_fails else True)
    else:
        assert calls == []
        assert result is True



# --- A stale cloud reading cannot skip a Stop ----------------------------


@pytest.mark.parametrize("bridge_available,ble_stops", [(True, 1), (False, 0)])
def test_cached_cloud_stopped_reading_does_not_skip_a_stop_when_the_bridge_is_first(
        monkeypatch, bridge_available, ble_stops):
    """A provider that stopped updating keeps showing its last state.

    With the car's own bridge connected, only the bridge's fresh idle proof
    may treat a Stop as already done; otherwise the Stop is sent over BLE.
    """
    states = [
        _State("sensor.car_a_charging", "stopped",
               last_updated=datetime.now(timezone.utc) - timedelta(hours=3)),
        _State("switch.car_a_charge", "on"),
    ]
    hass = _Hass(
        states,
        registry_entities={
            state.entity_id: SimpleNamespace(
                entity_id=state.entity_id, device_id="car-a", platform="teslemetry",
                config_entry_id="cloud-entry", unique_id=state.entity_id, disabled_by=None)
            for state in states
        },
        registry_devices={"car-a": SimpleNamespace(
            id="car-a", name="Car A", identifiers={("teslemetry", "5YJTEST00000000A1")})},
    )
    ble_calls = []

    async def no_route(*args, **kwargs):
        return None

    async def ble_command(hass, entry, params, prefix, operation, send, **kwargs):
        ble_calls.append((prefix, operation))
        return True, False

    monkeypatch.setattr(actions, "_get_ev_config",
                        lambda _entry: {"ev_provider": actions.EV_PROVIDER_BOTH})
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle",
                        lambda hass, entry, vin: "bridge_a")
    monkeypatch.setattr(actions, "_is_ble_available",
                        lambda hass, prefix: bridge_available)
    monkeypatch.setattr(actions, "_ble_reads_not_charging", lambda *args, **kwargs: None)
    monkeypatch.setattr(actions, "_tesla_transport_route", no_route)
    monkeypatch.setattr(actions, "_run_ble_transport_command", ble_command)

    result = asyncio.run(actions._action_stop_ev_charging(
        hass, _tesla_entry(), {"charger_type": "tesla", "vehicle_vin": "5YJTEST00000000A1"}))

    assert result is True
    assert ble_calls == [("bridge_a", "stop")] * ble_stops
    assert hass.services.calls == []


def test_tesla_reconciliation_stop_bypasses_stale_stopped_and_away_guards(
    monkeypatch,
):
    vin_a = "5YJTEST00000000A1"
    vin_b = "5YJTEST00000000B2"
    states = [
        _State("sensor.car_a_charging", "stopped"),
        _State("switch.car_a_charge", "on"),
        _State("sensor.car_b_charging", "charging"),
        _State("switch.car_b_charge", "on"),
    ]
    hass = _Hass(
        states,
        registry_entities={
            state.entity_id: SimpleNamespace(
                entity_id=state.entity_id,
                device_id="car-a" if "car_a" in state.entity_id else "car-b",
            )
            for state in states
        },
        registry_devices={
            "car-a": SimpleNamespace(
                id="car-a",
                name="Car A",
                identifiers={("tesla_fleet", vin_a)},
            ),
            "car-b": SimpleNamespace(
                id="car-b",
                name="Car B",
                identifiers={("tesla_fleet", vin_b)},
            ),
        },
    )
    _install_native_ha_writer(hass, vin_a, "switch.car_a_charge")
    _install_away_location_module(monkeypatch, "remote_charger")
    wake_calls: list[str] = []
    cancelled_stops: list[str] = []
    actions._ev_scheduled_stop["entry-1"] = {
        "cancel": lambda: cancelled_stops.append(vin_b),
        "vehicle_vin": vin_b,
    }

    async def wake_success(_hass, vehicle_vin):
        wake_calls.append(vehicle_vin)
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ev", wake_success)
    params = {
        "charger_type": "tesla",
        "vehicle_id": vin_a,
        "vehicle_vin": vin_a,
        "owner_mode": "smart_schedule",
        "dynamic_mode": "battery_target",
        "_force_tesla_stop_request": True,
    }

    result = asyncio.run(
        actions._action_stop_ev_charging(hass, _tesla_entry(), params)
    )

    assert result is True
    assert wake_calls == []
    assert cancelled_stops == []
    assert actions._ev_scheduled_stop["entry-1"]["vehicle_vin"] == vin_b
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.car_a_charge"})
    ]



def test_tesla_untracked_stop_bypasses_stale_stopped_state_but_checks_location(
    monkeypatch,
):
    vin = "5YJTEST00000000A1"
    states = [
        _State("sensor.car_a_charging", "stopped"),
        _State("switch.car_a_charge", "on"),
    ]
    hass = _Hass(
        states,
        registry_entities={
            state.entity_id: SimpleNamespace(
                entity_id=state.entity_id,
                device_id="car-a",
            )
            for state in states
        },
        registry_devices={
            "car-a": SimpleNamespace(
                id="car-a",
                name="Car A",
                identifiers={("tesla_fleet", vin)},
            ),
        },
    )
    _install_native_ha_writer(hass, vin, "switch.car_a_charge")
    _install_away_location_module(monkeypatch, None)
    wake_calls: list[str] = []

    async def wake_success(_hass, vehicle_vin):
        wake_calls.append(vehicle_vin)
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ev", wake_success)

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass,
            _tesla_entry(),
            {
                "charger_type": "tesla",
                "vehicle_id": vin,
                "vehicle_vin": vin,
                "owner_mode": "smart_schedule",
                "stop_untracked": True,
            },
        )
    )

    assert result is True
    assert wake_calls == []
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.car_a_charge"})
    ]



class _ZaptecClient:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def validate_charger_installation(self, charger_id: str, installation_id: str) -> bool:
        return (charger_id, installation_id) == ("charger-1", "installation-1")

    async def set_installation_current(self, installation_id: str, amps: int):
        self.calls.append(("set_installation_current", installation_id, amps))

    async def resume_charging(self, charger_id: str):
        self.calls.append(("resume_charging", charger_id))

    async def stop_charging(self, charger_id: str):
        self.calls.append(("stop_charging", charger_id))

    async def deauthorize_and_stop(self, charger_id: str):
        self.calls.append(("deauthorize_and_stop", charger_id))


class _SessionManager:
    def __init__(self) -> None:
        self.updates: list[dict] = []

    async def update_session(self, **kwargs):
        self.updates.append(kwargs)


class _OcppCentralSystem:
    def __init__(self, accepted: bool, state_accepted: bool = True) -> None:
        self.accepted = accepted
        self.state_accepted = state_accepted
        self.calls: list[tuple[str, float, int]] = []
        self.state_calls: list[tuple[str, str, bool, int]] = []

    async def set_max_charge_rate_amps(self, charger_id: str, amps: float, connector_id: int = 0):
        self.calls.append((charger_id, amps, connector_id))
        return self.accepted

    async def set_charger_state(
        self,
        charger_id: str,
        service_name: str,
        state: bool = True,
        connector_id: int = 1,
    ):
        self.state_calls.append((charger_id, service_name, state, connector_id))
        return self.state_accepted


class _OcppSessionCentralSystem(_OcppCentralSystem):
    def __init__(self, available: bool, accepted: bool = True) -> None:
        super().__init__(accepted=accepted)
        self.session_available = available
        self.session_calls: list[tuple[str, int, float]] = []

    def session_limit_available(self, charger_id: str, connector_id: int) -> bool:
        return self.session_available

    async def set_session_charge_rate_amps(
        self,
        charger_id: str,
        connector_id: int,
        amps: float,
    ) -> bool:
        self.session_calls.append((charger_id, connector_id, amps))
        return self.accepted


def _zaptec_entry(installation_id: str = ""):
    return SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
            "zaptec_installation_id_cloud": installation_id,
        },
    )


def _zaptec_hass(cached_state: dict):
    client = _ZaptecClient()
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"].update({
        "zaptec_client": client,
        "zaptec_cached_state": cached_state,
    })
    return hass, client


def test_zaptec_current_refuses_saved_installation_for_another_charger():
    zaptec_api = importlib.import_module("power_sync.zaptec_api")
    client = zaptec_api.ZaptecCloudClient("user@example.invalid", "unused")
    client._request = AsyncMock(return_value={"id": "charger-1", "installationId": "installation-1"})
    hass, _ = _zaptec_hass({})
    hass.data["power_sync"]["entry-1"]["zaptec_client"] = client

    result = asyncio.run(actions._set_zaptec_charging_amps(
        hass, _zaptec_entry("installation-2"), 16,
    ))

    assert result is False
    client._request.assert_awaited_once_with("GET", "/api/chargers/charger-1")


def _install_solar_surplus_runtime_stubs(
    monkeypatch,
    live_status: dict,
    ev_soc: float | None = None,
):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def get_ev_location(*args, **kwargs):
        return "home"

    async def get_ev_battery_level(*args, **kwargs):
        return ev_soc

    ev_planner.get_ev_location = get_ev_location
    ev_planner.get_ev_battery_level = get_ev_battery_level
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", ev_planner)

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: None
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_session", ev_session)

    async def fake_live_status(*args, **kwargs):
        return live_status

    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_observed_ev_power_kw(*args, **kwargs):
        return 0.0

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_get_observed_ev_power_kw", fake_observed_ev_power_kw)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    return set_amps_calls


def _solar_surplus_state(current_amps: int = 8) -> dict:
    return {
        "active": True,
        "current_amps": current_amps,
        "target_amps": current_amps,
        "charging_started": True,
        "entity_max_rechecked": True,
        "params": {
            "dynamic_mode": "solar_surplus",
            "charger_type": "tesla",
            "min_charge_amps": 1,
            "max_charge_amps": 32,
            "voltage": 240,
            "phases": 1,
            "household_buffer_kw": 0.5,
            "surplus_calculation": "grid_based",
            "sustained_surplus_minutes": 3,
            "stop_delay_minutes": 5,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
        },
    }


def test_solar_surplus_parallel_reserve_blocks_sigenergy_battery_charge_surplus():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 38,
            "grid_power": 30,
            "battery_power": -4530,
            "solar_power": 0,
            "load_power": 0,
        },
        current_ev_power_kw=1.68,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 2.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
        },
    )

    assert surplus_kw == 0


def test_solar_surplus_exported_power_is_not_held_for_a_tapering_battery():
    # Live 2026-12-03 15:30: Powerwall at 98.87% taking 0.4 kW, 7 kW exported,
    # car stopped. The 15 kW reserve kept surplus at 0 and the car off.
    live = {
        "battery_soc": 98.87,
        "grid_power": -7000,
        "battery_power": -400,
        "solar_power": 8330,
        "load_power": 930,
        "home_load_basis": "excludes_ev",
    }
    config = {
        "surplus_calculation": "direct",
        "household_buffer_kw": 1.0,
        "allow_parallel_charging": True,
        "max_battery_charge_rate_kw": 15.0,
        "min_battery_soc": 0,
    }
    surplus_kw = actions._calculate_solar_surplus(
        live, current_ev_power_kw=0, config=config, reserve_key="entry"
    )
    assert abs(surplus_kw - 6.0) < 1e-6

    # The car now takes ~6 kW and export falls to the buffer and below; the
    # battery's learned acceptance keeps the surplus instead of stopping it.
    live_charging = {**live, "grid_power": 0, "load_power": 930}
    surplus_kw = actions._calculate_solar_surplus(
        live_charging, current_ev_power_kw=6.0, config=config, reserve_key="entry"
    )
    assert abs(surplus_kw - 6.0) < 1e-6


def test_solar_surplus_parallel_reserve_allows_excess_above_battery_rate():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 38,
            "grid_power": -3000,
            "battery_power": -5000,
            "solar_power": 0,
            "load_power": 0,
        },
        current_ev_power_kw=0,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 1.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
        },
    )

    assert surplus_kw == 2.0


def test_active_solar_surplus_refreshes_threshold_with_hysteresis(monkeypatch):
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = types.SimpleNamespace(
        _data={
            "solar_surplus_config": {
                "enabled": True,
                "home_battery_minimum": 90,
                "allow_parallel_charging": False,
                "household_buffer_kw": 0.5,
            }
        }
    )
    vehicle_id = "generic_ev"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=10)
    state["params"].update(
        {
            "charger_type": "generic",
            "min_battery_soc": 80,
            "pause_below_soc": 70,
            "notify_on_error": False,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}

    live_status = {
        "battery_soc": 81,
        "grid_power": -2500,
        "battery_power": -500,
        "solar_power": 5000,
        "load_power": 2000,
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, live_status)

    async def not_unplugged(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["params"]["min_battery_soc"] == 90
    assert state["params"]["pause_below_soc"] == 80
    assert state.get("paused") is not True
    assert 0 not in set_amps_calls

    live_status["battery_soc"] = 79
    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state["paused"] is True
    assert set_amps_calls[-1] == 0


@pytest.mark.parametrize("charger_type, retained_amps", [
    ("generic", 0),
    ("tesla", 24),  # the car stopped by itself; the session kept its rate
])
def test_idle_solar_session_sends_nothing_during_another_cars_boost(
    monkeypatch, charger_type, retained_amps,
):
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = types.SimpleNamespace(
        _data={
            "home_power_settings": {
                "shared_circuit_enabled": True,
                "shared_circuit_limit_amps": 32,
            }
        }
    )
    vehicle_id = "generic_ev"
    solar = _solar_surplus_state(current_amps=retained_amps)
    solar["charging_started"] = retained_amps > 0
    # Surplus has already lasted long enough to start this car.
    solar["high_surplus_start"] = datetime.now() - timedelta(hours=1)
    solar["params"].update({"charger_type": charger_type, "notify_on_start": False})
    boost = {
        "active": True,
        "current_amps": 16,
        "params": {
            "owner_mode": "boost",
            "dynamic_mode": "battery_target",
            "charger_type": "generic",
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: solar, "boosted": boost}
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 90,
        "grid_power": -6000,
        "battery_power": 0,
        "solar_power": 11000,
        "load_power": 1000,
    })
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        AsyncMock(return_value=False),
    )

    if charger_type == "tesla":
        monkeypatch.setattr(
            actions, "_get_tesla_charging_state", lambda *args: "stopped"
        )
        monkeypatch.setattr(
            actions,
            "_get_observed_ev_power_reading_kw",
            AsyncMock(return_value=(0.0, True)),
        )
        monkeypatch.setattr(
            actions, "_refresh_dynamic_tesla_charger_capability",
            AsyncMock(return_value=True),
        )
        monkeypatch.setattr(
            actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False)
        )
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_restart_owned_tesla", start)

    def update():
        asyncio.run(
            actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
        )

    update()
    start.assert_not_awaited()
    assert set_amps_calls == []
    assert solar["active"] is True
    assert "Boost" in solar["reason"]

    # The Boost ends: spare solar starts this car after its usual wait.
    boost["active"] = False
    update()
    start.assert_not_awaited()
    solar["high_surplus_start"] -= timedelta(hours=1)
    update()
    start.assert_awaited_once()


def test_solar_surplus_curtailed_full_battery_keeps_active_ev_headroom():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 100,
            "grid_power": 50,
            "battery_power": -2350,
            "solar_power": 0,
            "load_power": 0,
            "is_curtailed": True,
        },
        current_ev_power_kw=3.31,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 1.5,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 3.0,
            "min_battery_soc": 20,
        },
    )

    assert surplus_kw == 5.61


def test_solar_surplus_keeps_idle_probe_separate_from_measured_capacity():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 100,
            "grid_power": 0,
            "battery_power": 0,
            "solar_power": 1200,
            "load_power": 1200,
            "is_curtailed": True,
        },
        current_ev_power_kw=0,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 1.2,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 3.0,
            "min_battery_soc": 20,
            "min_charge_amps": 5,
            "voltage": 240,
            "phases": 1,
        },
    )

    assert surplus_kw == 0


@pytest.mark.parametrize("potential_solar_kw,expect_charge", [(6.0, True), (1.35, False)])
@pytest.mark.parametrize("sustained_minutes", [0, 2])
def test_native_headroom_discovery_preserves_bootstrap_ramp_and_closes_export(
    monkeypatch, potential_solar_kw, expect_charge, sustained_minutes,
):
    """Real EV loop + native handler: strong PV ramps; ticket160 stays at zero."""
    import ast
    from power_sync.solar_ev_headroom import SolarEVHeadroom, candidate_token

    hass = _Hass([])
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={"sigenergy_dc_curtailment_enabled": True})
    entry_data = hass.data["power_sync"][entry.entry_id]
    entry_data["automation_store"]._data["solar_surplus_config"] = {
        "enabled": True, "household_buffer_kw": 1.0, "sustained_surplus_minutes": sustained_minutes,
    }
    vehicle_id = "sigenergy_charger"
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["params"].update(charger_type="sigenergy", min_charge_amps=6, max_charge_amps=16,
                           sustained_surplus_minutes=sustained_minutes, household_buffer_kw=1.0)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {vehicle_id: state}
    plant = {"export_limit": 0, "ev_kw": 0.0, "seconds": 0.0}
    base = datetime.now(timezone.utc)
    rates = []
    writes = []
    persisted = []

    def utcnow():
        return base + timedelta(seconds=plant["seconds"])

    class SimDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = utcnow()
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(actions, "datetime", SimDatetime)

    def snapshot():
        pv = min(potential_solar_kw, 1.2 + plant["ev_kw"]) if plant["export_limit"] == 0 else potential_solar_kw
        return {
            "battery_soc": 100, "solar_power": pv * 1000,
            "grid_power": (1.2 + plant["ev_kw"] - pv) * 1000,
            "battery_power": 0, "load_power": 1200,
            "is_curtailed": plant["export_limit"] == 0,
            "native_zero_export": plant["export_limit"] == 0,
            "site_observed_at": utcnow(),
        }

    _install_solar_surplus_runtime_stubs(monkeypatch, snapshot())
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(side_effect=lambda *_a: snapshot()))
    monkeypatch.setattr(actions, "_read_sigenergy_charger_power_kw", AsyncMock(side_effect=lambda *_a: plant["ev_kw"]))
    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw", AsyncMock(side_effect=lambda *_a, **_k: (plant["ev_kw"], True)))
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))

    async def start(*_args, **_kwargs):
        return True

    async def set_amps(_hass, _entry, _vehicle, amps, _params):
        rates.append(amps)
        plant["ev_kw"] = amps * 0.24
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)

    class Controller:
        async def restore(self):
            plant["export_limit"] = 12600
            writes.append("release")
            return True

        async def curtail(self):
            plant["export_limit"] = 0
            writes.append("zero-export")
            return True

    coordinator = SimpleNamespace(_controller=Controller(), data={"grid_power": 0})
    entry_data.update(sigenergy_coordinator=coordinator, sigenergy_curtailment_state="curtailed")
    source = (ROOT / "__init__.py").read_text()
    handler_node = next(n for n in ast.walk(ast.parse(source))
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_sigenergy_curtailment")
    runtime = None

    async def permits():
        return runtime.permits()

    ns = {
        "hass": hass, "entry": entry, "DOMAIN": "power_sync", "_LOGGER": logging.getLogger(__name__),
        "CONF_SIGENERGY_DC_CURTAILMENT_ENABLED": "sigenergy_dc_curtailment_enabled",
        "export_earnings_are_uneconomic": lambda value, *_args: value < 0,
        "_direct_dc_curtailment_write_allowed": lambda: True,
        "_active_solar_surplus_ev_needs_inverter_headroom": permits,
    }
    exec(ast.get_source_segment(source, handler_node), ns)

    async def persist(record):
        persisted.append(dict(record))

    async def eligible(candidate):
        return (actions._dynamic_ev_state[entry.entry_id].get(candidate[0]) is candidate[1]
                and candidate_token(candidate[1]) == candidate[2])

    async def reconcile(*, opening):
        await ns["handle_sigenergy_curtailment"](feedin_price=0.77)
        return plant["export_limit"] > 0 if opening else plant["export_limit"] == 0

    async def abort(lease):
        await set_amps(hass, entry, vehicle_id, 0, state["params"])
        state["current_amps"] = 0
        return True

    runtime = SolarEVHeadroom(
        identity=["sigenergy", "site", 502, 1], saved=None, persist=persist,
        eligible=eligible, reconcile=reconcile, abort=abort,
        schedule=lambda *_args: lambda: None, current=lambda: True,
        clock=lambda: plant["seconds"], utcnow=utcnow,
    )
    entry_data["solar_ev_headroom"] = runtime

    async def scenario():
        for _ in range(16):
            await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id)
            plant["seconds"] += 10
        if not expect_charge:
            assert rates == []
            plant["seconds"] = runtime.lease["deadline"]
            await runtime.expire()
        assert plant["export_limit"] == 0
        assert persisted[-1]["pending"] is False
        if expect_charge:
            assert max(rates) > 6
            accepted = plant["ev_kw"]
            await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id)
            assert plant["ev_kw"] == accepted
        else:
            assert rates == []  # Expiry cannot stop an EV we never started.
        assert writes == ["release", "zero-export"]

    asyncio.run(scenario())


def _run_blocked_export_plant(
    monkeypatch, *, export_rule, solar_at, minutes, raise_rate=False, car_max_amps=48,
    other_car=False, actual_voltage=240, extra_battery_kw=0.0,
):
    """Run the real update loop on a full Powerwall whose solar follows load.

    ``solar_at(seconds)`` is what the panels could make. Returns the commanded
    ``(seconds, amps)`` pairs, the plant and the worst battery discharge.
    """
    from power_sync.automations.live_status import coordinator_data_to_ev_live_status
    from power_sync.tesla_export_limit import export_limit_fields

    hass = _Hass([])
    entry = _Entry()
    vehicle_id = "5YJ3E1EA7KF000001"
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["params"].update(
        min_charge_amps=5, max_charge_amps=32, raise_rate_when_export_blocked=raise_rate,
    )
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {vehicle_id: state}
    if other_car:
        other = _solar_surplus_state(current_amps=8)
        actions._dynamic_ev_state[entry.entry_id]["5YJ3E1EA7KF000002"] = other
    plant = {"ev_kw": 0.0, "seconds": 0.0, "worst_battery_kw": 0.0}
    rates = []
    base = datetime.now(timezone.utc)

    def utcnow():
        return base + timedelta(seconds=plant["seconds"])

    class SimDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = utcnow()
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(actions, "datetime", SimDatetime)
    monkeypatch.setattr(actions.time, "monotonic", lambda: plant["seconds"])

    def snapshot():
        # Solar follows the load up to what the panels can make; the Powerwall
        # is full, so it covers any shortfall by discharging.
        load_kw = 2.3 + plant["ev_kw"]
        solar_kw = min(solar_at(plant["seconds"]), load_kw)
        data = {
            "battery_level": 99.5, "solar_power": solar_kw, "grid_power": 0.0,
            "battery_power": load_kw - solar_kw + (extra_battery_kw if plant["ev_kw"] else 0.0), "load_power": 2.3,
            "home_load_basis": "excludes_ev", "ev_power": plant["ev_kw"],
            "last_update": utcnow(),
        }
        data.update(export_limit_fields(
            SimpleNamespace(raw={"config": {"site_info": {"min_site_meter_power_ac": -16.0}}}),
            grid_kw=0.0, battery_kw=data["battery_power"], solar_kw=solar_kw,
            soc_pct=99.5, grid_connected=True, export_rule=export_rule,
        ))
        return coordinator_data_to_ev_live_status(data)

    _install_solar_surplus_runtime_stubs(monkeypatch, snapshot())
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(side_effect=lambda *_a: snapshot()))
    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw", AsyncMock(side_effect=lambda *_a, **_k: (plant["ev_kw"], True)))
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))

    async def set_amps(_hass, _entry, _vehicle, amps, _params):
        rates.append((plant["seconds"], amps))
        plant["ev_kw"] = min(amps, car_max_amps) * actual_voltage / 1000
        return True

    async def start(_hass, _entry, _vehicle, _state, amps):
        return await set_amps(None, None, None, amps, None)

    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_restart_owned_tesla", start)
    monkeypatch.setattr(actions, "_resolve_tesla_active_charger_capability", AsyncMock(return_value={
        "association_known": True, "capability_known": True, "max_charge_amps": 32,
        "max_charge_amps_source": "active_charger", "voltage": 240, "phases": 1,
    }))

    async def scenario():
        for _ in range(minutes * 6):
            await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id)
            plant["seconds"] += 10
            shortfall = 2.3 + plant["ev_kw"] - solar_at(plant["seconds"])
            plant["worst_battery_kw"] = max(plant["worst_battery_kw"], shortfall)

    asyncio.run(scenario())
    return rates, plant


@pytest.mark.parametrize(
    ("export_rule", "potential_solar_kw", "expect_start", "expect_hold"),
    [("never", 9.9, True, True), ("never", 2.3, True, False), ("battery_ok", 9.9, False, False)],
)
def test_tesla_never_export_rule_starts_and_holds_surplus_charging(
    monkeypatch, export_rule, potential_solar_kw, expect_start, expect_hold,
):
    """Discord #461: rule 'never' on a 16 kW gateway hid the solar for good."""
    # The start delay is 3 minutes and the stop delay 5.
    rates, plant = _run_blocked_export_plant(
        monkeypatch, export_rule=export_rule, solar_at=lambda _s: potential_solar_kw, minutes=15,
    )
    amps = [value for _at, value in rates]
    assert (max(amps, default=0) == 5) is expect_start
    assert (plant["ev_kw"] > 0) is expect_hold
    if expect_hold:
        assert 0 not in amps


def test_blocked_export_ramp_finds_hidden_solar_one_amp_at_a_time(monkeypatch):
    """Discord #461: 7.6 kW was spare, but the car stayed at its minimum."""
    rates, plant = _run_blocked_export_plant(
        monkeypatch, export_rule="never", solar_at=lambda _s: 9.9, minutes=50, raise_rate=True,
    )
    first = next(i for i, (_at, value) in enumerate(rates) if value == 5)
    steps = rates[first:]
    for (at, amps), (next_at, next_amps) in zip(steps, steps[1:]):
        if next_amps > amps:
            assert next_amps == amps + 1
            assert next_at - at >= 45
    assert 30 <= steps[-1][1] <= 32
    assert plant["worst_battery_kw"] <= 0.24
    assert 0 not in [value for _at, value in steps]


def test_blocked_export_ramp_does_not_hunt_when_the_voltage_is_higher(monkeypatch):
    """The car's own draw at 250 V must not read as spare solar at 240 V."""
    rates, _plant = _run_blocked_export_plant(
        monkeypatch, export_rule="never", solar_at=lambda _s: 2.3 + 14.2 * 0.25,
        minutes=45, raise_rate=True, actual_voltage=250,
    )
    first = next(i for i, (_at, value) in enumerate(rates) if value == 5)
    steps = rates[first:]
    raises = [(at, b) for (_t, a), (at, b) in zip(steps, steps[1:]) if b > a]
    assert all(later - earlier >= 45 for (earlier, _a), (later, _b) in zip(raises, raises[1:]))
    cuts = [at for (_t, a), (at, b) in zip(steps, steps[1:]) if b < a]
    for cut_at in cuts:
        assert not any(cut_at < at < cut_at + 20 * 60 for at, _value in raises)
    assert steps[-1][1] in (13, 14, 15)


@pytest.mark.parametrize("raise_rate", [False, True])
def test_blocked_export_small_steady_shortfall_still_stops_at_minimum(monkeypatch, raise_rate):
    rates, _plant = _run_blocked_export_plant(
        monkeypatch, export_rule="never", solar_at=lambda _s: 9.9, minutes=10,
        raise_rate=raise_rate, extra_battery_kw=0.21,
    )
    assert rates[-1][1] == 0


def test_blocked_export_ramp_backs_off_when_solar_falls_then_waits(monkeypatch):
    cloud_at = 20 * 60
    rates, plant = _run_blocked_export_plant(
        monkeypatch, export_rule="never", minutes=38, raise_rate=True,
        solar_at=lambda seconds: 9.9 if seconds < cloud_at else 4.7,
    )
    before = [value for at, value in rates if at < cloud_at][-1]
    after = [(at, value) for at, value in rates if at >= cloud_at]
    assert before > 15
    # One reading is enough for a large shortfall; 4.7 kW leaves 10 A.
    assert after[0][0] - cloud_at <= 10
    assert after[-1][1] in (10, 11)
    # The next step up waits out the 20 minute cooldown.
    assert all(later[1] <= earlier[1] for earlier, later in zip(after, after[1:]))
    assert plant["ev_kw"] > 0


@pytest.mark.parametrize(
    "options",
    [
        {"raise_rate": False},
        {"raise_rate": True, "car_max_amps": 3},  # the car limits itself
        {"raise_rate": True, "other_car": True},
    ],
)
def test_blocked_export_ramp_does_not_step_up_when_it_cannot_learn(monkeypatch, options):
    rates, _plant = _run_blocked_export_plant(
        monkeypatch, export_rule="never", solar_at=lambda _s: 9.9, minutes=15, **options,
    )
    assert max((value for _at, value in rates), default=0) <= 5


def test_solar_surplus_curtailed_full_battery_idle_probe_requires_solar():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 100,
            "grid_power": 0,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
            "is_curtailed": True,
        },
        current_ev_power_kw=0,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 1.2,
            "min_charge_amps": 5,
            "voltage": 240,
            "phases": 1,
        },
    )

    assert surplus_kw == 0


def test_solar_surplus_curtailed_full_battery_idle_probe_blocks_grid_import():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 100,
            "grid_power": 300,
            "battery_power": 0,
            "solar_power": 1200,
            "load_power": 1500,
            "is_curtailed": True,
        },
        current_ev_power_kw=0,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 1.2,
            "grid_import_tolerance_kw": 0.1,
            "min_charge_amps": 5,
            "voltage": 240,
            "phases": 1,
        },
    )

    assert surplus_kw == 0


@pytest.mark.parametrize("override", [
    {"battery_soc": float("nan")},
    {"battery_soc": float("inf")},
    {"grid_power": None},
    {"grid_power": float("nan")},
    {"battery_power": None},
    {"battery_power": 1000},
    {"solar_power": float("inf")},
])
def test_curtailment_idle_probe_requires_finite_non_battery_supported_site_data(override):
    status = {
        "battery_soc": 100, "grid_power": 0, "battery_power": 0,
        "solar_power": 100, "is_curtailed": True,
    }
    status.update(override)
    assert actions._curtailed_full_battery_idle_ev_probe_kw(
        status, 0, {"min_charge_amps": 6, "voltage": 240, "phases": 1}
    ) == 0


def test_solar_surplus_full_battery_topoff_does_not_reserve_battery_charge_rate():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 100,
            "grid_power": 50,
            "battery_power": -2350,
            "solar_power": 0,
            "load_power": 0,
        },
        current_ev_power_kw=3.31,
        config={
            "surplus_calculation": "grid_based",
            "household_buffer_kw": 1.5,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 3.0,
            "min_battery_soc": 20,
        },
    )

    assert surplus_kw == 4.11


def test_observed_wall_connector_power_does_not_probe_vehicle_sensor(monkeypatch):
    async def fail_tesla_entity_lookup(*args, **kwargs):
        raise AssertionError("Tesla vehicle power lookup should not run")

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fail_tesla_entity_lookup)

    hass = _Hass([
        _State(
            "sensor.tesla_wall_connector_power",
            "2.2",
            {"unit_of_measurement": "kW"},
            last_updated=datetime.now(timezone.utc),
        ),
        _State("sensor.tesla_wall_connector_phase_a_current", "9.1", {"unit_of_measurement": "A"}),
        _State("sensor.tesla_wall_connector_energy", "12.3", {"unit_of_measurement": "kWh"}),
    ])

    power_kw = asyncio.run(
        actions._get_observed_ev_power_kw(
            hass,
            "LRW3F7FS1NC484342",
            {"charger_type": "tesla"},
            allow_wall_connector_fallback=True,
        )
    )

    assert power_kw == 2.2


def test_optional_tesla_power_probe_does_not_warn_when_sensor_missing(caplog):
    caplog.set_level("WARNING")
    hass = _Hass([])

    power_kw = asyncio.run(
        actions._get_observed_ev_power_kw(
            hass,
            "LRW3F7FS1NC484342",
            {"charger_type": "tesla"},
        )
    )

    assert power_kw == 0.0
    assert "No Tesla EV devices found" not in caplog.text
    assert "No entity matching pattern" not in caplog.text


def test_tesla_entity_lookup_prefers_healthy_duplicate_vin_provider():
    """A stale Fleet device must not mask healthy Teslemetry controls."""
    vin = "LRW3F7FS1NC484342"
    stale_device = SimpleNamespace(
        id="fleet-device",
        name="Primary EV Fleet",
        identifiers={("tesla_fleet", vin)},
    )
    healthy_device = SimpleNamespace(
        id="teslemetry-device",
        name="Primary EV Teslemetry",
        identifiers={("teslemetry", vin)},
    )

    def registry_entity(entity_id: str, device_id: str):
        return SimpleNamespace(entity_id=entity_id, device_id=device_id)

    registry_entities = {
        "stale-wake": registry_entity("button.primary_ev_wake", stale_device.id),
        "stale-status": registry_entity(
            "binary_sensor.primary_ev_status", stale_device.id
        ),
        "stale-charge": registry_entity("switch.primary_ev_charge", stale_device.id),
        "stale-limit": registry_entity(
            "number.primary_ev_charge_limit", stale_device.id
        ),
        "stale-battery": registry_entity(
            "sensor.primary_ev_battery_level", stale_device.id
        ),
        "healthy-wake": registry_entity(
            "button.primary_ev_wake_2", healthy_device.id
        ),
        "healthy-status": registry_entity(
            "binary_sensor.primary_ev_status_2", healthy_device.id
        ),
        "healthy-cable": registry_entity(
            "binary_sensor.primary_ev_charge_cable_2", healthy_device.id
        ),
        "healthy-charge": registry_entity(
            "switch.primary_ev_charge_2", healthy_device.id
        ),
        "healthy-current": registry_entity(
            "number.primary_ev_charge_current_2", healthy_device.id
        ),
    }
    hass = _Hass(
        [
            _State("button.primary_ev_wake", "2026-08-03T00:06:05+00:00"),
            # Cached telemetry can remain usable even when command controls are not.
            _State("binary_sensor.primary_ev_status", "off"),
            _State("switch.primary_ev_charge", "unknown"),
            _State("number.primary_ev_charge_limit", "80"),
            _State("sensor.primary_ev_battery_level", "76"),
            _State("button.primary_ev_wake_2", "unknown"),
            _State("binary_sensor.primary_ev_status_2", "off"),
            _State("binary_sensor.primary_ev_charge_cable_2", "on"),
            _State("switch.primary_ev_charge_2", "off"),
            _State("number.primary_ev_charge_current_2", "16"),
        ],
        registry_entities=registry_entities,
        # Keep the stale integration first to reproduce HA registry ordering.
        registry_devices={
            stale_device.id: stale_device,
            healthy_device.id: healthy_device,
        },
    )

    charge_switch = asyncio.run(
        actions._get_tesla_ev_entity(
            hass,
            r"switch\..*(?<!dis)charge(?:_\d+)?$",
            vin,
        )
    )
    wake_button = asyncio.run(
        actions._get_tesla_ev_entity(
            hass,
            r"button\..*wake(_up)?(?:_\d+)?$",
            vin,
        )
    )

    assert charge_switch == "switch.primary_ev_charge_2"
    assert wake_button == "button.primary_ev_wake_2"


def test_tesla_charging_lookup_prefers_active_duplicate_vin_provider():
    """An active Tessie state must beat an idle duplicate VIN provider."""
    vin = "LRW3F7FS1NC484342"
    stale_device = SimpleNamespace(
        id="fleet-device",
        identifiers={("tesla_fleet", vin)},
    )
    healthy_device = SimpleNamespace(
        id="tessie-device",
        identifiers={("tessie", vin)},
    )

    def registry_entity(entity_id: str, device_id: str):
        return SimpleNamespace(entity_id=entity_id, device_id=device_id)

    hass = _Hass(
        [
            _State("sensor.primary_ev_charging_state", "stopped"),
            _State("sensor.n3bula_charging", "charging"),
        ],
        registry_entities={
            "stale-state": registry_entity(
                "sensor.primary_ev_charging_state", stale_device.id
            ),
            "healthy-state": registry_entity(
                "sensor.n3bula_charging", healthy_device.id
            ),
        },
        registry_devices={
            stale_device.id: stale_device,
            healthy_device.id: healthy_device,
        },
    )

    charging_state = asyncio.run(
        actions._get_tesla_ev_entity(
            hass,
            r"sensor\..*(charging_state|charging)(?:_\d+)?$",
            vin,
            warn_on_missing=False,
        )
    )

    assert charging_state == "sensor.n3bula_charging"


def _free_and_metered_tesla_hass(
    *, fleet_switch: str = "on", teslemetry_switch: str = "off"
):
    """Owner layout 2026-12-01: one car exposed by Teslemetry and Tesla Fleet."""
    vin = "5YJTEST0000000101"
    # Teslemetry registered first and is the healthier device, so neither the
    # registry order nor the health score can be what selects Fleet.
    metered = SimpleNamespace(id="teslemetry-device", identifiers={("teslemetry", vin)})
    free = SimpleNamespace(id="fleet-device", identifiers={("tesla_fleet", vin)})
    rows = [
        ("button.tessy_wake_2", "2026-11-30T12:57:24+00:00", metered),
        ("binary_sensor.tessy_status_2", "on", metered),
        ("binary_sensor.tessy_charge_cable_2", "on", metered),
        ("switch.tessy_charge_2", teslemetry_switch, metered),
        ("number.tessy_charge_current_2", "32", metered),
        ("number.tessy_charge_limit_2", "80", metered),
        ("sensor.tessy_battery_level_2", "66.9", metered),
        ("button.tessy_wake", "2026-11-23T06:47:06+00:00", free),
        ("binary_sensor.tessy_status", "on", free),
        ("switch.tessy_charge", fleet_switch, free),
        ("number.tessy_charge_current", "20", free),
        ("number.tessy_charge_limit", "80", free),
        ("sensor.tessy_battery_level", "66", free),
    ]
    platform = {metered.id: "teslemetry", free.id: "tesla_fleet"}
    hass = _Hass(
        [_State(entity_id, state) for entity_id, state, _device in rows],
        registry_entities={
            entity_id: SimpleNamespace(
                entity_id=entity_id, device_id=device.id, platform=platform[device.id]
            )
            for entity_id, _state, device in rows
        },
        registry_devices={metered.id: metered, free.id: free},
    )
    return hass, vin


@pytest.mark.parametrize(
    "pattern,expected",
    [
        (r"switch\..*(?<!dis)charge(?:_\d+)?$", "switch.tessy_charge"),
        (r"button\..*wake(_up)?(?:_\d+)?$", "button.tessy_wake"),
        (r"number\..*(charging_amps|charge_current)(?:_\d+)?$", "number.tessy_charge_current"),
        (r"number\..*charge_limit(?:_\d+)?$", "number.tessy_charge_limit"),
    ],
)
def test_tesla_control_lookup_prefers_free_fleet_over_teslemetry_credits(
    monkeypatch, pattern, expected
):
    """Live 2026-12-01: TESSY's stop and wakes spent Teslemetry credits.

    Both providers were usable, so the free Tesla Fleet control must win over
    the Teslemetry control that charges account credits per command and wake.
    """
    monkeypatch.setattr(actions, "_api_credit_exhausted", {})
    hass, vin = _free_and_metered_tesla_hass()

    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, vin)) == expected


def test_tesla_control_lookup_keeps_a_loaded_fleet_unknown_control_ahead_of_teslemetry(monkeypatch):
    """Live 2026-12-22: TESSY's Fleet number read "unknown" while the car slept,
    so Teslemetry (out of credits) was picked. A free provider whose
    integration is loaded still ranks first; Ben, 2026-12-21: HA Tesla Fleet is
    the car fallback."""
    loaded, setup_error = object(), object()
    monkeypatch.setattr(
        sys.modules["homeassistant.config_entries"], "ConfigEntryState",
        SimpleNamespace(LOADED=loaded, SETUP_ERROR=setup_error), raising=False)
    ConfigEntryState = sys.modules["homeassistant.config_entries"].ConfigEntryState
    monkeypatch.setattr(actions, "_api_credit_exhausted", {})
    hass, vin = _free_and_metered_tesla_hass(fleet_switch="unknown")
    pattern = r"switch\..*(?<!dis)charge(?:_\d+)?$"
    hass.device_registry.devices["fleet-device"].config_entries = {"fleet-entry"}
    entry = SimpleNamespace(state=ConfigEntryState.LOADED)
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda entry_id: entry if entry_id == "fleet-entry" else None)
    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, vin)) == "switch.tessy_charge"
    entry.state = ConfigEntryState.SETUP_ERROR
    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, vin)) == "switch.tessy_charge_2"


def test_tesla_control_lookup_skips_credit_exhausted_teslemetry(monkeypatch):
    """A Teslemetry control in credit cooldown cannot execute a command."""
    hass, vin = _free_and_metered_tesla_hass(fleet_switch="unknown")
    pattern = r"switch\..*(?<!dis)charge(?:_\d+)?$"

    monkeypatch.setattr(actions, "_api_credit_exhausted", {})
    # A stale free provider still must not mask usable Teslemetry controls.
    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, vin)) == (
        "switch.tessy_charge_2"
    )

    monkeypatch.setattr(actions, "_api_credit_exhausted", {"teslemetry": datetime.now()})
    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, vin)) == (
        "switch.tessy_charge"
    )


def test_tesla_control_lookup_skips_any_provider_in_credit_cooldown(monkeypatch):
    """A Fleet payment cooldown must hand commands to usable Teslemetry."""
    hass, vin = _free_and_metered_tesla_hass()
    pattern = r"switch\..*(?<!dis)charge(?:_\d+)?$"

    monkeypatch.setattr(actions, "_api_credit_exhausted", {"tesla_fleet": datetime.now()})

    assert asyncio.run(actions._get_tesla_ev_entity(hass, pattern, vin)) == (
        "switch.tessy_charge_2"
    )


def test_tesla_telemetry_lookup_keeps_health_selection_across_providers(monkeypatch):
    """The free-provider preference applies to controls, not to telemetry reads."""
    monkeypatch.setattr(actions, "_api_credit_exhausted", {})
    hass, vin = _free_and_metered_tesla_hass()

    assert asyncio.run(
        actions._get_tesla_ev_entity(hass, r"binary_sensor\..*_charge_cable(?:_\d+)?$", vin)
    ) == "binary_sensor.tessy_charge_cable_2"


def test_tesla_credit_cooldown_is_scoped_to_the_command_provider(monkeypatch):
    """A Teslemetry credit failure must not block Tesla Fleet commands."""
    monkeypatch.setattr(actions, "_api_credit_exhausted", {})
    hass, _vin = _free_and_metered_tesla_hass()
    monkeypatch.setattr(
        actions, "er", SimpleNamespace(async_get=lambda _hass: hass.entity_registry)
    )

    actions._mark_api_credits_exhausted(
        actions._tesla_credit_scope(hass, "switch.tessy_charge_2")
    )

    assert not actions._is_api_credit_available(
        actions._tesla_credit_scope(hass, "switch.tessy_charge_2")
    )
    assert actions._is_api_credit_available(
        actions._tesla_credit_scope(hass, "switch.tessy_charge")
    )
    # Unregistered entities keep the historical Teslemetry scope.
    assert actions._tesla_credit_scope(hass, "switch.unknown_charge") == "teslemetry"


def test_fleet_friendly_complete_state_is_resolved_for_exact_vin():
    """A Fleet device name must not make a completed vehicle startable."""
    vin = "LRW3F7FS1NC484342"
    vehicle = SimpleNamespace(
        id="fleet-device",
        identifiers={("tesla_fleet", vin)},
    )
    hass = _Hass(
        [_State("sensor.primary_ev_charging_state", "Complete")],
        registry_entities={
            "fleet-state": SimpleNamespace(
                entity_id="sensor.primary_ev_charging_state",
                device_id=vehicle.id,
            ),
        },
        registry_devices={vehicle.id: vehicle},
    )

    assert asyncio.run(actions._is_vehicle_charge_complete(hass, vin))
    assert not asyncio.run(
        actions._is_vehicle_charge_complete(hass, "5YJ3E1EA7JF000001")
    )


def test_observed_wall_connector_power_is_counted_for_solar_surplus_stop(monkeypatch):
    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 55,
            "grid_power": 700,
            "battery_power": -700,
            "solar_power": 9200,
            "load_power": 9100,
        }

    stop_calls = []

    async def fake_set_amps(hass, config_entry, vehicle_id, amps, params):
        stop_calls.append((vehicle_id, amps))
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_amps)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)

    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def home_location(*args, **kwargs):
        return "home"

    ev_planner.get_ev_location = home_location
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "LRW3F7FS1NC484342": {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "low_surplus_start": datetime.now() - timedelta(minutes=10),
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "tesla",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
                "household_buffer_kw": 2.0,
                "surplus_calculation": "grid_based",
                "allow_parallel_charging": True,
                "max_battery_charge_rate_kw": 5.0,
                "min_battery_soc": 20,
                "stop_delay_minutes": 5,
            },
        }
    }

    hass = _Hass([
        _State(
            "sensor.tesla_wall_connector_power",
            "5.4",
            {"unit_of_measurement": "kW"},
            last_updated=datetime.now(timezone.utc),
        ),
    ])

    asyncio.run(
        actions._dynamic_ev_update(
            hass,
            _Entry(),
            "entry-1",
            "LRW3F7FS1NC484342",
        )
    )

    assert stop_calls == [("LRW3F7FS1NC484342", 0)]
    assert actions._dynamic_ev_state["entry-1"]["LRW3F7FS1NC484342"]["current_amps"] == 0


def test_solar_surplus_active_tesla_uses_positive_measured_power_under_curtailment(
    monkeypatch,
):
    """A stale 30 A command must not mask a 3.11 kW measured Tesla load."""
    vehicle_id = "LRW3F7FS1NC484342"
    set_amps_calls: list[tuple[str, int]] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def home_location(*args, **kwargs):
        return "home"

    async def fake_live_status(*args, **kwargs):
        return {
            "solar_power": 5200,
            "grid_power": 0,
            "battery_power": 0,
            "load_power": 2090,
            "battery_soc": 100,
            "is_curtailed": True,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return True

    async def active_charger(*args, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
        }

    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    ev_planner.get_ev_location = home_location

    async def no_ev_soc(*args, **kwargs):
        return None

    ev_planner.get_ev_battery_level = no_ev_soc
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_charger,
    )

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 30,
            "target_amps": 30,
            "charging_started": True,
            "entity_max_rechecked": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "charger_power_entity": "sensor.tesla_charger_power",
                "min_charge_amps": 1,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
                "household_buffer_kw": 0.5,
                "surplus_calculation": "grid_based",
                "sustained_surplus_minutes": 3,
                "stop_delay_minutes": 5,
                "min_battery_soc": 20,
                "pause_below_soc": 10,
            },
        }
    }
    hass = _Hass(
        [
            _State(
                "sensor.tesla_charger_power",
                "3.11",
                {"unit_of_measurement": "kW"},
                last_updated=datetime.now(timezone.utc),
            ),
            _State(f"sensor.{vehicle_id}_charging_state", "charging"),
        ]
    )

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", vehicle_id))

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["allocated_surplus_kw"] == 3.11
    assert state["target_amps"] == 13
    assert set_amps_calls == [(vehicle_id, 13)]


def test_effective_ev_power_keeps_command_during_restart_telemetry_grace():
    assert actions._effective_ev_power_kw(
        7.2,
        3.11,
        True,
        charging_state="charging",
        restart_telemetry_pending=True,
    ) == 7.2


def test_effective_ev_power_prefers_positive_observation_after_restart_grace():
    assert actions._effective_ev_power_kw(
        7.2,
        3.11,
        True,
        charging_state="charging",
        restart_telemetry_pending=False,
    ) == 3.11


def test_solar_surplus_direct_parallel_reserve_tops_up_existing_battery_charge():
    surplus_kw = actions._calculate_solar_surplus(
        {
            "battery_soc": 38,
            "grid_power": 0,
            "battery_power": -4000,
            "solar_power": 12000,
            "load_power": 1000,
        },
        current_ev_power_kw=0,
        config={
            "surplus_calculation": "direct",
            "household_buffer_kw": 2.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
        },
    )

    assert surplus_kw == 4.0


def test_dynamic_ocpp_update_leaves_energy_to_ocpp_session_poll(monkeypatch):
    manager = _SessionManager()
    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_session", ev_session)

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 1500,
            "battery_soc": 50,
        }

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ocpp_charger": {
            "active": True,
            "current_amps": 32,
            "target_amps": 32,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "ocpp",
                "target_battery_charge_kw": 10.5,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "ocpp_charger"))

    assert manager.updates == []


def test_dynamic_battery_target_learns_early_powerwall_taper(monkeypatch):
    """Two consistent samples can establish taper below a fixed SOC cutoff."""
    set_amps_calls: list[int] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -10000,
            "grid_power": 11000,
            "battery_soc": 82.0,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 5,
            "target_amps": 5,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 14.7,
                "max_grid_import_kw": 16.0,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [6, 26]
    state = actions._dynamic_ev_state["entry-1"]["VIN123"]
    assert state["current_amps"] == 26
    assert state["_battery_acceptance_learner"]["learned_kw"] == 10.0


# Ticket 478, 2026-12-25: a Sigenergy battery charged past its commanded rate
# until import sat at the 12.1 kW limit, and the car was stepped down to 0 A.
@pytest.mark.parametrize("battery_kw,grid_kw,reserve_kw,expected", [
    (-6.2, 12.12, 1.4, 24),   # over its reserve, noise past the limit: hold
    (-1.5, 12.12, 1.4, 23),   # battery at its reserve: the car yields
    (-6.2, 12.8, 1.4, 21),    # real overshoot: the car yields
    (-6.2, 12.12, 8.0, 16),   # battery short of its reserve: the car yields
])
@pytest.mark.parametrize("group", [False, True])
def test_battery_past_its_reserve_does_not_walk_the_car_down(
    monkeypatch, battery_kw, grid_kw, reserve_kw, expected, group,
):
    sent = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def live_status(*args, **kwargs):
        return {"battery_power": battery_kw * 1000, "grid_power": grid_kw * 1000,
                "battery_soc": 34.0}

    async def set_amps(hass, config_entry, vehicle_id, amps, params):
        sent.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    params = {
        "dynamic_mode": "battery_target", "owner_mode": "smart_schedule",
        "charger_type": "tesla", "target_battery_charge_kw": reserve_kw,
        "max_grid_import_kw": 12.1, "min_charge_amps": 5, "max_charge_amps": 32,
        "voltage": 240, "phases": 1,
    }
    state = {"active": True, "current_amps": 24, "target_amps": 24,
             "charging_started": True, "params": params}
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"VIN123": state}
    if group:
        budgets = []
        monkeypatch.setattr(actions, "_smart_schedule_battery_target_states",
                            lambda entry_id: [("VIN123", state)])
        allocate = actions._allocate_dynamic_ev_site_budget
        monkeypatch.setattr(actions, "_allocate_dynamic_ev_site_budget",
                            lambda sessions, budget, **kw: budgets.append(budget)
                            or allocate(sessions, budget, **kw))
        asyncio.run(actions._update_smart_schedule_battery_target_group(
            _Hass([]), _Entry(), "entry-1", [("VIN123", state)]))
        held = budgets[0] >= 24 * 0.24 - 1e-6
        assert held is (expected == 24)
        return
    for _ in range(3 if expected == 24 else 1):
        asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert state["current_amps"] == expected
    assert sent == ([] if expected == 24 else [expected])


def test_dynamic_battery_target_uses_immediate_near_full_taper(monkeypatch):
    set_amps_calls: list[int] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -10000,
            "grid_power": 12000,
            "battery_soc": 95.2,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 5,
            "target_amps": 5,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "target_battery_charge_kw": 14.7,
                "max_grid_import_kw": 16.0,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [22]


_TESSIE_RATE_ENTITY = "number.n3bula_charge_current"


def _tessie_rate_readback_session(monkeypatch, *, reported_amps, power_kw=5.0,
                                  owner_mode="price_level_opportunity",
                                  reported_age=None, set_result=True,
                                  grid_power=1600, **state_extra):
    """Discord #410: a Price Level session that believes it holds 32 A."""
    set_amps_calls: list[int] = []
    now = datetime.now(timezone.utc)
    reported_at = now - reported_age if reported_age is not None else now
    hass = _Hass([
        _State(
            _TESSIE_RATE_ENTITY,
            str(reported_amps),
            {"unit_of_measurement": "A", "min": 0, "max": 32},
            last_updated=min(reported_at, now - timedelta(hours=2)),
            last_reported=reported_at,
        ),
    ])

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        # Price Level at 3c with plenty of site headroom: the target is 32 A.
        return {"battery_power": 0, "grid_power": grid_power, "solar_power": 6200,
                "battery_soc": 77.0}

    async def fake_set_ev_charging_amps(hass, config_entry, params):
        set_amps_calls.append(params["amps"])
        return set_result

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    # The real rate wrappers run, so they stamp the command time.
    monkeypatch.setattr(actions, "_action_set_ev_charging_amps", fake_set_ev_charging_amps)
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", AsyncMock(return_value=None))
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(
        actions, "_get_tesla_ev_number_entity", AsyncMock(return_value=_TESSIE_RATE_ENTITY)
    )
    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        AsyncMock(return_value=(power_kw, power_kw is not None)),
    )
    # A private session table, so these sessions never leak into later tests.
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 32,
            "target_amps": 32,
            "charging_started": True,
            "rate_command_at": time.time() - 3600,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": owner_mode,
                "charger_type": "tesla",
                "vehicle_vin": "VIN123",
                "target_battery_charge_kw": 0.0,
                "reserve_battery_charge": False,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
            **state_extra,
        }
    }
    return hass, set_amps_calls, actions._dynamic_ev_state["entry-1"]["VIN123"]


def _age_rate_readback_mismatch(state, seconds):
    mismatch = state.get("rate_readback_mismatch")
    if mismatch:
        mismatch["since"] -= seconds


def _run_rate_readback_ticks(hass, state, ticks=2):
    for _ in range(ticks):
        asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))
        _age_rate_readback_mismatch(state, 61)


def test_dynamic_ev_update_keeps_the_ev_control_guard():
    assert hasattr(actions._dynamic_ev_update, "__wrapped__")
    assert hasattr(actions._set_vehicle_amps, "__wrapped__")
    assert not hasattr(actions._reconcile_dynamic_tesla_rate_readback, "__wrapped__")
    assert not hasattr(actions._stamp_dynamic_rate_command, "__wrapped__")


def test_dynamic_battery_target_resends_rate_the_car_did_not_apply(monkeypatch):
    """Discord #410: Tessie accepted 32 A but the car stayed at 20 A for hours."""
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=20
    )

    # One fresh disagreeing sample is not enough: cloud readback can lag.
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))
    assert set_amps_calls == []
    assert state["current_amps"] == 32

    # The car still reports 20 A a minute later while drawing power.
    _age_rate_readback_mismatch(state, 61)
    before = time.time()
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [32]
    assert state["current_amps"] == 32
    assert state["rate_command_at"] >= before
    assert "rate_readback_mismatch" not in state


def test_dynamic_rate_readback_backs_off_when_the_car_keeps_ignoring_it(monkeypatch):
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=20
    )
    _run_rate_readback_ticks(hass, state)
    assert set_amps_calls == [32]

    # The car ignores the resend too. After it settles, the mismatch is seen
    # again, but the next resend waits for the retry interval.
    state["rate_command_at"] -= 120
    _run_rate_readback_ticks(hass, state)
    assert set_amps_calls == [32]

    state["rate_readback_corrected_at"] -= 300
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))
    assert set_amps_calls == [32, 32]
    assert state["rate_readback_corrections"] == 2


def test_refused_rate_resend_waits_for_the_backoff(monkeypatch):
    """A refused resend must not turn into a command every control cycle."""
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=20, set_result=False
    )
    _run_rate_readback_ticks(hass, state)
    assert set_amps_calls == [32]
    assert state["current_amps"] == 32

    _run_rate_readback_ticks(hass, state, ticks=4)
    assert set_amps_calls == [32]
    assert state["rate_readback_corrections"] == 1

    state["rate_readback_corrected_at"] -= 300
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))
    assert set_amps_calls == [32, 32]


def test_streamed_rate_reported_after_the_command_counts_when_old(monkeypatch):
    """Streaming integrations report only changes, so the reading ages."""
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=20, reported_age=timedelta(minutes=10),
        rate_command_at=time.time() - 900,
    )
    _run_rate_readback_ticks(hass, state)
    assert set_amps_calls == [32]


def test_adopted_rate_matching_the_target_needs_no_command(monkeypatch):
    # The site is at its import limit, so the target is whatever the car draws.
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=20, grid_power=12500
    )
    _run_rate_readback_ticks(hass, state)
    assert set_amps_calls == []
    assert state["current_amps"] == 20


def test_superseded_post_command_reading_is_not_adopted(monkeypatch):
    """A slow poll can catch the old rate just after a reduction to 20 A."""
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=32, power_kw=4.8, grid_power=12500,
        reported_age=timedelta(seconds=897), rate_command_at=time.time() - 900,
    )
    state["current_amps"] = state["target_amps"] = 20
    _run_rate_readback_ticks(hass, state, ticks=3)
    assert set_amps_calls == []
    assert state["current_amps"] == 20
    assert "rate_readback_mismatch" not in state


@pytest.mark.parametrize(
    "case",
    [
        "matching_readback",
        "recent_command",
        "recent_start",
        "no_measured_draw",
        "stale_pre_command_reading",
        "manual_fixed_rate",
        "transport_recovery",
        "ble_loadpoint",
    ],
)
def test_dynamic_rate_readback_does_not_resend_without_persistent_evidence(
    monkeypatch, case
):
    extra = {}
    reported = 20
    power_kw = 5.0
    reported_age = None
    if case == "matching_readback":
        reported = 32
    elif case == "recent_command":
        extra["rate_command_at"] = time.time() - 10
    elif case == "recent_start":
        extra["last_start_command_at"] = datetime.now().astimezone() - timedelta(seconds=10)
    elif case == "no_measured_draw":
        power_kw = 0.0
    elif case == "stale_pre_command_reading":
        reported_age = timedelta(hours=2)
    elif case == "transport_recovery":
        extra["transport_recovery_pending"] = True
    hass, set_amps_calls, state = _tessie_rate_readback_session(
        monkeypatch, reported_amps=reported, power_kw=power_kw,
        reported_age=reported_age, **extra,
    )
    if case == "manual_fixed_rate":
        # A user-started fixed rate keeps its existing hold semantics.
        state["params"].update(
            {"owner_mode": "manual", "dynamic_mode": "manual", "fixed_charge_amps": 32}
        )
    if case in ("recent_command", "recent_start"):
        _run_rate_readback_ticks(hass, state)
        assert "rate_readback_mismatch" not in state
        assert set_amps_calls == []
        return
    if case in ("ble_loadpoint", "transport_recovery"):
        # Recovery has its own resend path; reconciliation stays out of it.
        state["rate_readback_mismatch"] = {"commanded": 32, "reported": 20, "since": 0}
        result = asyncio.run(actions._reconcile_dynamic_tesla_rate_readback(
            hass, _Entry(), "ble_car" if case == "ble_loadpoint" else "VIN123",
            state, state["params"], 32,
        ))
        assert result == 32
        assert "rate_readback_mismatch" not in state
        return

    _run_rate_readback_ticks(hass, state)

    assert set_amps_calls == []
    assert state["current_amps"] == 32


def test_battery_acceptance_learner_rejects_a_single_transient_sample():
    learner: dict = {}

    first_reserve, first_learned = actions._effective_battery_charge_reserve_kw(
        learner,
        battery_power_kw=-9.7,
        battery_soc=88,
        target_battery_charge_kw=14.7,
        grid_headroom_kw=3.0,
    )
    second_reserve, second_learned = actions._effective_battery_charge_reserve_kw(
        learner,
        battery_power_kw=-9.8,
        battery_soc=88.2,
        target_battery_charge_kw=14.7,
        grid_headroom_kw=2.9,
    )

    assert first_reserve == 14.7
    assert first_learned is False
    assert second_reserve == pytest.approx(10.1)
    assert second_learned is True


def test_battery_acceptance_learner_reserves_recovered_demand_immediately():
    learner = {
        "target_kw": 14.7,
        "last_soc": 90.0,
        "learned_kw": 9.7,
    }

    reserve_kw, learned = actions._effective_battery_charge_reserve_kw(
        learner,
        battery_power_kw=-12.4,
        battery_soc=90.2,
        target_battery_charge_kw=14.7,
        grid_headroom_kw=0.0,
    )

    assert reserve_kw == pytest.approx(12.7)
    assert learned is True
    assert learner["learned_kw"] == 12.4


def test_battery_acceptance_learner_forgets_when_soc_falls():
    learner = {
        "target_kw": 14.7,
        "last_soc": 91.0,
        "learned_kw": 9.7,
    }

    reserve_kw, learned = actions._effective_battery_charge_reserve_kw(
        learner,
        battery_power_kw=-9.7,
        battery_soc=88.0,
        target_battery_charge_kw=14.7,
        grid_headroom_kw=0.0,
    )

    assert reserve_kw == 14.7
    assert learned is False
    assert "learned_kw" not in learner


def test_battery_acceptance_learner_needs_headroom_to_start_learning():
    learner: dict = {}

    for _ in range(3):
        reserve_kw, learned = actions._effective_battery_charge_reserve_kw(
            learner,
            battery_power_kw=-9.7,
            battery_soc=85.0,
            target_battery_charge_kw=14.7,
            grid_headroom_kw=0.0,
        )

    assert reserve_kw == 14.7
    assert learned is False
    assert "candidate_samples" not in learner


def test_dynamic_tesla_resumes_after_site_headroom_returns(monkeypatch):
    """A Tesla stopped at 0A must receive a new physical start command."""
    vehicle_id = "ble_tesla_flinn"
    live_status = {
        "battery_power": -15000,
        "grid_power": 11300,
        "solar_power": 9600,
        "ev_power": 0,
        "battery_soc": 68,
    }
    set_amps_calls: list[tuple[str, int]] = []
    start_calls: list[tuple[str | None, int]] = []
    takeover_during_set: set[str] = set()

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return live_status

    async def fake_set_vehicle_amps(hass, config_entry, requested_id, amps, params):
        set_amps_calls.append((requested_id, amps))
        if requested_id in takeover_during_set:
            actions._dynamic_ev_state["entry-1"][requested_id] = {
                "active": True,
                "current_amps": amps,
                "params": {
                    "dynamic_mode": "manual",
                    "owner_mode": "manual",
                    "charger_type": "tesla",
                },
            }
        return True

    async def fake_start_charging(hass, config_entry, params, context=None):
        start_calls.append((params["vehicle_vin"], params["amps"]))
        return len(start_calls) > 1

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: None
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_session",
        ev_session,
    )

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
    }

    # The reported 15kW battery charge and 12.5kW site limit leave only
    # 1.2kW for the EV, below the 3-phase 5A minimum, so staying stopped is valid.
    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )
    assert set_amps_calls == []
    assert start_calls == []

    # When solar later creates enough headroom, raising the amp limit alone is
    # insufficient because the previous 0A transition sent a physical stop.
    live_status.update(
        {
            "grid_power": 5000,
            "solar_power": 25000,
            # Site-wide EV power can belong to the other Tesla and must not
            # suppress this exact vehicle's idempotent restart command.
            "ev_power": 6900,
        }
    )
    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )

    # 11 A would draw 7,590 W against 7,500 W of available import.
    assert set_amps_calls == [(vehicle_id, 10)]
    assert start_calls == [(vehicle_id, 10)]
    assert actions._dynamic_ev_state["entry-1"][vehicle_id]["current_amps"] == 0

    # A failed physical start must leave state at 0A so the next update retries.
    # A further 100 W of headroom now allows the retry to command 11 A.
    live_status["grid_power"] = 4900
    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )
    assert set_amps_calls == [(vehicle_id, 10), (vehicle_id, 11)]
    assert start_calls == [(vehicle_id, 10), (vehicle_id, 11)]
    assert actions._dynamic_ev_state["entry-1"][vehicle_id]["current_amps"] == 11
    assert (
        actions._dynamic_ev_state["entry-1"][vehicle_id]["params"]["owner_mode"]
        == "smart_schedule"
    )

    # A default Fleet session must preserve an unspecified VIN instead of
    # passing the internal "_default" loadpoint identifier to entity lookup.
    default_id = actions.DEFAULT_VEHICLE_ID
    live_status.update(
        {
            "grid_power": 4900,
            "solar_power": 15000,
            "ev_power": 0,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {
        default_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": None,
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
    }
    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            default_id,
        )
    )

    assert set_amps_calls[-1] == (default_id, 11)
    assert start_calls[-1] == (None, 11)
    assert actions._dynamic_ev_state["entry-1"][default_id]["current_amps"] == 11

    # If another mode takes ownership while the amp write is awaiting, the
    # stale Smart Schedule callback must not physically restart the vehicle.
    takeover_during_set.add(vehicle_id)
    live_status.update(
        {
            "grid_power": 5000,
            "solar_power": 15000,
            "ev_power": 0,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
    }
    starts_before_takeover = len(start_calls)
    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )

    assert len(start_calls) == starts_before_takeover
    assert (
        actions._dynamic_ev_state["entry-1"][vehicle_id]["params"]["owner_mode"]
        == "manual"
    )


def test_dynamic_multi_tesla_group_learns_early_battery_taper(monkeypatch):
    vehicle_ids = ("ble_tesla_yf88", "ble_tesla_flinn")
    set_amps_calls: list[tuple[str, int]] = []
    start_calls: list[tuple[str | None, int]] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -9600,
            "grid_power": 8600,
            "solar_power": 2600,
            "ev_power": 0,
            "battery_soc": 82.0,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return True

    async def fake_start_charging(hass, config_entry, params, context=None):
        start_calls.append((params.get("vehicle_vin"), params["amps"]))
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)

    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
        for vehicle_id in vehicle_ids
    }

    group_leader = "ble_tesla_flinn"
    for _ in range(2):
        asyncio.run(
            actions._dynamic_ev_update(
                _Hass([]),
                _Entry(),
                "entry-1",
                group_leader,
            )
        )

    assert set_amps_calls == [(group_leader, 5)]
    assert start_calls == [(group_leader, 5)]
    learner = actions._dynamic_ev_state["entry-1"][group_leader][
        "_battery_acceptance_learner"
    ]
    assert learner["learned_kw"] == 9.6


def test_multi_tesla_budget_reallocates_around_exact_vehicle_lp_zero():
    sessions = [
        (
            vehicle_id,
            {
                "priority": 1,
                "params": {
                    "min_charge_amps": 1,
                    "max_charge_amps": 32,
                    "voltage": 230,
                    "phases": 1,
                },
            },
        )
        for vehicle_id in ("car-a", "car-b")
    ]

    targets = actions._allocate_dynamic_ev_site_budget(
        sessions,
        1.38,
        max_amps_by_vehicle={"car-a": 0, "car-b": 5},
    )

    assert targets == {"car-a": 0, "car-b": 5}


def test_dynamic_multi_tesla_site_headroom_is_not_granted_to_both(monkeypatch):
    """Concurrent Smart Schedules must share one site-import envelope."""
    # Match the reporter's callback order, where yf88 ran immediately before
    # flinn against the same cached site sample.
    vehicle_ids = ("ble_tesla_yf88", "ble_tesla_flinn")
    live_status = {
        "battery_power": -9600,
        "grid_power": 8600,
        "solar_power": 2600,
        "ev_power": 0,
        "battery_soc": 95.2,
    }
    set_amps_calls: list[tuple[str, int]] = []
    start_calls: list[tuple[str | None, int]] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return live_status

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return True

    async def fake_start_charging(hass, config_entry, params, context=None):
        start_calls.append((params.get("vehicle_vin"), params["amps"]))
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
        for vehicle_id in vehicle_ids
    }

    # The site has only 3.9 kW of aggregate headroom. Flooring the shared
    # allocation permits one Tesla at 5 A three-phase (3.45 kW), not two.
    for vehicle_id in vehicle_ids:
        asyncio.run(
            actions._dynamic_ev_update(
                _Hass([]),
                _Entry(),
                "entry-1",
                vehicle_id,
            )
        )

    assert set_amps_calls == [("ble_tesla_flinn", 5)]
    assert start_calls == [("ble_tesla_flinn", 5)]
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["current_amps"] == 5
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["current_amps"] == 0
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["target_amps"] == 5
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["charging_started"] is True
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["charging_started"] is False

    # If two sessions were already running from the old start path, one
    # over-limit sample must not make both controllers stop in lockstep.
    set_amps_calls.clear()
    start_calls.clear()
    for state in actions._dynamic_ev_state["entry-1"].values():
        state["current_amps"] = 6
    live_status.update({"grid_power": 17100, "ev_power": 8280})

    for vehicle_id in vehicle_ids:
        asyncio.run(
            actions._dynamic_ev_update(
                _Hass([]),
                _Entry(),
                "entry-1",
                vehicle_id,
            )
        )

    assert set_amps_calls == [
        ("ble_tesla_flinn", 5),
        ("ble_tesla_yf88", 0),
    ]
    assert start_calls == []
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["current_amps"] == 5
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["current_amps"] == 0
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["target_amps"] == 0
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["charging_started"] is False

    # Once the site can sustain both physical minimums, equal-priority cars
    # share the budget instead of one remaining starved for the whole window.
    set_amps_calls.clear()
    live_status.update({"grid_power": 5500, "ev_power": 3450})
    for vehicle_id in vehicle_ids:
        asyncio.run(
            actions._dynamic_ev_update(
                _Hass([]),
                _Entry(),
                "entry-1",
                vehicle_id,
            )
        )

    assert set_amps_calls == [
        ("ble_tesla_flinn", 7),
        ("ble_tesla_yf88", 7),
    ]
    assert start_calls == [("ble_tesla_yf88", 7)]
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["current_amps"] == 7
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["current_amps"] == 7


def test_dynamic_multi_tesla_caps_follow_each_vehicle_when_chargers_swap(monkeypatch):
    """Each VIN must retain its own active EVSE cap across a physical swap."""
    vehicle_ids = ("5YJTEST00000000D4", "5YJTEST00000000E5")
    caps = {vehicle_ids[0]: 32, vehicle_ids[1]: 10}
    set_amps_calls: list[tuple[str, int]] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 0,
            "solar_power": 0,
            "ev_power": 0,
            "battery_soc": 100,
        }

    async def active_charger(hass, config_entry, vehicle_vin, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": caps[vehicle_vin],
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return True

    async def fake_start_charging(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_charger,
    )
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
        }
        for vehicle_id in vehicle_ids
    }

    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_ids[0],
        )
    )

    assert set_amps_calls == [(vehicle_ids[0], 32), (vehicle_ids[1], 10)]
    assert [
        actions._dynamic_ev_state["entry-1"][vehicle_id]["current_amps"]
        for vehicle_id in vehicle_ids
    ] == [32, 10]

    set_amps_calls.clear()
    caps.update({vehicle_ids[0]: 10, vehicle_ids[1]: 32})
    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_ids[0],
        )
    )

    assert set_amps_calls == [(vehicle_ids[0], 10), (vehicle_ids[1], 32)]
    assert [
        actions._dynamic_ev_state["entry-1"][vehicle_id]["current_amps"]
        for vehicle_id in vehicle_ids
    ] == [10, 32]


def test_dynamic_multi_tesla_failed_decrease_withholds_other_increase(monkeypatch):
    """A failed release of site capacity must not fund another EV increase."""
    live_status = {
        "battery_power": -9600,
        "grid_power": 12740,
        "solar_power": 2600,
        "ev_power": 4140,
        "battery_soc": 95.2,
    }
    set_amps_calls: list[tuple[str, int]] = []
    start_calls: list[tuple[str | None, int]] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return live_status

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return vehicle_id != "ble_tesla_flinn"

    async def fake_start_charging(hass, config_entry, params, context=None):
        start_calls.append((params.get("vehicle_vin"), params["amps"]))
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ble_tesla_yf88": {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": "ble_tesla_yf88",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        },
        "ble_tesla_flinn": {
            "active": True,
            "current_amps": 6,
            "target_amps": 6,
            "priority": 2,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": "ble_tesla_flinn",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        },
    }

    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            "ble_tesla_yf88",
        )
    )

    assert set_amps_calls == [("ble_tesla_flinn", 0)]
    assert start_calls == []
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["current_amps"] == 6
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["target_amps"] == 6
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["current_amps"] == 0
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]["target_amps"] == 0


def test_dynamic_multi_tesla_takeover_during_live_status_cancels_plan(monkeypatch):
    """A group plan must retain the ownership that existed before telemetry."""
    set_amps_calls: list[tuple[str, int]] = []
    start_calls: list[str | None] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["params"][
            "owner_mode"
        ] = "manual"
        return {
            "battery_power": -9600,
            "grid_power": 8600,
            "solar_power": 2600,
            "ev_power": 0,
            "battery_soc": 95.2,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return True

    async def fake_start_charging(hass, config_entry, params, context=None):
        start_calls.append(params.get("vehicle_vin"))
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
        for vehicle_id in ("ble_tesla_flinn", "ble_tesla_yf88")
    }

    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            "ble_tesla_flinn",
        )
    )

    assert set_amps_calls == []
    assert start_calls == []
    assert actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["target_amps"] == 0
    assert (
        actions._dynamic_ev_state["entry-1"]["ble_tesla_flinn"]["params"][
            "owner_mode"
        ]
        == "manual"
    )


def test_dynamic_scheduled_full_battery_grid_cap_holds_min_amps(monkeypatch):
    set_amps_calls: list[int] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -15000,
            "grid_power": 18400,
            "solar_power": 4000,
            "load_power": 500,
            "ev_power": 2400,
            "battery_soc": 95.1,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 10,
            "target_amps": 10,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "tesla",
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 12.5,
                "no_grid_import": False,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [6]
    assert actions._dynamic_ev_state["entry-1"]["VIN123"]["current_amps"] == 6


def test_dynamic_scheduled_grid_shortfall_holds_min_amps(monkeypatch):
    set_amps_calls: list[int] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 17400,
            "solar_power": 0,
            "ev_power": 2400,
            "battery_soc": 70,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 10,
            "target_amps": 10,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "tesla",
                "target_battery_charge_kw": 5,
                "max_grid_import_kw": 12.5,
                "no_grid_import": False,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [6]
    assert actions._dynamic_ev_state["entry-1"]["VIN123"]["current_amps"] == 6


def test_dynamic_full_battery_grid_cap_can_stop_non_scheduled_session(monkeypatch):
    set_amps_calls: list[int] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -15000,
            "grid_power": 18400,
            "solar_power": 4000,
            "load_power": 500,
            "ev_power": 2400,
            "battery_soc": 95.1,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 10,
            "target_amps": 10,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 12.5,
                "no_grid_import": False,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [0]
    assert actions._dynamic_ev_state["entry-1"]["VIN123"]["current_amps"] == 0


def test_smart_schedule_obeys_zero_then_resumes_at_tesla_one_amp(monkeypatch):
    """An LP zero pauses the owned session; 230 W restarts it at 1 A."""
    set_amps_calls: list[int] = []
    start_calls: list[tuple[str | None, int]] = []
    planned_kw = [0.0]

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        current = actions._dynamic_ev_state["entry-1"]["VIN123"]["current_amps"]
        return {
            "battery_power": 0,
            "grid_power": 1000 + current * 230,
            "solar_power": 0,
            "load_power": 1000,
            "ev_power": current * 230,
            "battery_soc": 70,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_start_charging(hass, config_entry, params, context=None):
        start_calls.append((params.get("vehicle_vin"), params["amps"]))
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_charging)
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: planned_kw[0],
    )

    ownership = object()
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 8,
            "target_amps": 8,
            "ownership": ownership,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 12.5,
                "no_grid_import": False,
                "min_charge_amps": 1,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
                "tesla_charge_current_entity": "number.car_charging_amps",
            },
        }
    }

    hass = _Hass([
        _State("number.car_charging_amps", "1", {"min": 0, "max": 32}),
    ])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))

    state = actions._dynamic_ev_state["entry-1"]["VIN123"]
    assert set_amps_calls == [0]
    assert start_calls == []
    assert state["active"] is True
    assert state["ownership"] is ownership
    assert state["current_amps"] == 0

    planned_kw[0] = 0.230
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [0, 1]
    assert start_calls == [("VIN123", 1)]
    assert state["active"] is True
    assert state["ownership"] is ownership
    assert state["current_amps"] == 1


@pytest.mark.parametrize("grid_w,expected", [(30, 26), (-30, 26), (0, 26), (1000, 21)])
def test_scheduled_battery_supply_holds_rate_inside_grid_tolerance(monkeypatch, grid_w, expected):
    async def not_unplugged(*args, **kwargs):
        return False

    async def live_status(*args, **kwargs):
        return {"battery_power": 6500, "grid_power": grid_w,
                "solar_power": 0, "load_power": 300, "ev_power": 6240,
                "battery_soc": 60}

    calls = []

    async def set_amps(hass, entry, vehicle_id, amps, params):
        calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    state = {"active": True, "current_amps": 26, "target_amps": 26,
             "params": {"dynamic_mode": "battery_target", "owner_mode": "scheduled",
                        "charger_type": "tesla", "target_battery_charge_kw": 0,
                        "max_grid_import_kw": 14.9, "max_inverter_kw": 14.9,
                        "no_grid_import": True, "min_charge_amps": 5,
                        "max_charge_amps": 32, "voltage": 240, "phases": 1}}
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"VIN123": state}
    # Repeated controller ticks with a battery maintaining near-zero grid flow.
    for _ in range(4 if abs(grid_w) <= 100 else 1):
        asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
    assert state["current_amps"] == expected
    if abs(grid_w) <= 100:
        assert calls == []


@pytest.mark.parametrize("amps_entity,expected", [(None, 0), ("number.ev_current", 5)])
def test_dynamic_switch_only_charger_cannot_claim_reduced_current(monkeypatch, amps_entity, expected):
    calls = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def live_status(*args, **kwargs):
        return {"battery_power": -8200, "grid_power": 15900,
                "solar_power": 3000, "load_power": 3600,
                "ev_power": 7100, "battery_soc": 88.0}

    async def set_amps(hass, entry, vehicle, amps, params):
        calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    state = {"active": True, "current_amps": 32, "target_amps": 32,
             "params": {"dynamic_mode": "battery_target", "charger_type": "generic",
                        "charger_switch_entity": "switch.ev",
                        "charger_amps_entity": amps_entity,
                        "target_battery_charge_kw": 14.7, "max_grid_import_kw": 16.0,
                        "min_charge_amps": 5,
                        "max_charge_amps": 32, "voltage": 240, "phases": 1}}
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}
    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "generic_ev"))
    assert calls == [expected]
    assert state["current_amps"] == expected


@pytest.mark.parametrize(("solar_w", "expected"), [(0, 0), (2000, 6)])
def test_no_grid_import_car_stays_off_grid_while_home_battery_is_idle(monkeypatch, solar_w, expected):
    # The home battery is idle: at its floor or reserve, or held by the
    # optimizer or by preserve. No grid means the car keeps only the spare
    # solar (2.0 kW solar - 0.5 kW home = 6 A); it never moves onto grid.
    calls = []

    async def live_status(*args, **kwargs):
        return {"battery_power": 0, "grid_power": 500 + 3840 - solar_w,
                "solar_power": solar_w, "load_power": 500 + 3840,
                "ev_power": 3840, "battery_soc": 30}

    async def set_amps(hass, entry, vehicle_id, amps, params):
        calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    state = {"active": True, "current_amps": 16, "target_amps": 16,
             "params": {"dynamic_mode": "battery_target", "owner_mode": "smart_schedule",
                        "charger_type": "tesla", "target_battery_charge_kw": 0,
                        "max_grid_import_kw": 14.9, "max_inverter_kw": 10.0,
                        "no_grid_import": True, "min_charge_amps": 5,
                        "max_charge_amps": 32, "voltage": 240, "phases": 1}}
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"VIN123": state}
    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
    assert calls == [expected]
    assert state["current_amps"] == expected


def test_no_grid_import_paused_car_retries_home_battery_at_min_amps(monkeypatch):
    # A Powerwall only discharges for load it sees: a no-grid car paused at
    # 0 A asks again at the minimum rate once the retry interval has passed,
    # and only while it may use the battery (above its floor, no preserve).
    calls = []
    battery_soc = 60

    async def live_status(*args, **kwargs):
        return {"battery_power": 0, "grid_power": 0, "solar_power": 500,
                "load_power": 500, "ev_power": 0, "battery_soc": battery_soc}

    async def set_amps(hass, entry, vehicle_id, amps, params):
        calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_restart_owned_tesla", AsyncMock(return_value=True))

    def ticks(soc, floor):
        nonlocal battery_soc
        battery_soc = soc
        calls.clear()
        state = {"active": True, "current_amps": 0, "target_amps": 0,
                 "params": {"dynamic_mode": "battery_target", "owner_mode": "smart_schedule",
                            "charger_type": "tesla", "target_battery_charge_kw": 0,
                            "max_grid_import_kw": 14.9, "max_inverter_kw": 10.0,
                            "no_grid_import": True, "home_battery_floor": floor,
                            "min_charge_amps": 5, "max_charge_amps": 32,
                            "voltage": 240, "phases": 1}}
        actions._dynamic_ev_state.clear()
        actions._dynamic_ev_state["entry-1"] = {"VIN123": state}
        for _ in range(2):  # Not before the interval.
            asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
        before = list(calls)
        if "no_grid_battery_retry_at" in state:
            state["no_grid_battery_retry_at"] -= timedelta(
                seconds=actions._NO_GRID_BATTERY_RETRY_SECONDS)
        asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
        return before, calls[len(before):]

    assert ticks(60, 30) == ([], [5])
    assert ticks(30, 30) == ([], [])  # At the floor.
    assert ticks(60, None) == ([], [])  # Preserve: no battery for the car.


def test_home_battery_window_steps_a_reduced_car_back_up(monkeypatch):
    # Ticket 231: the battery kept the meter at 0 W, so a no-grid car reduced
    # to 5 A stayed there for a whole window planned at 11 kW.
    soc, held_kw = 60, 99.0

    def make_state(**overrides):
        return {"active": True, "current_amps": 5, "target_amps": 5,
                "params": {"dynamic_mode": "battery_target", "owner_mode": "smart_schedule",
                           "charger_type": "tesla", "target_battery_charge_kw": 0,
                           "max_grid_import_kw": 14.9, "max_inverter_kw": 11.5,
                           "no_grid_import": True, "home_battery_floor": 30,
                           "home_battery_window": True, "min_charge_amps": 5,
                           "max_charge_amps": 16, "voltage": 230, "phases": 3, **overrides}}

    state = {}

    async def live_status(*args, **kwargs):
        ev_w = state["current_amps"] * 690
        battery_w = min(ev_w - 500, held_kw * 1000)
        return {"battery_power": battery_w, "grid_power": ev_w - 500 - battery_w,
                "solar_power": 1000, "load_power": 500 + ev_w,
                "ev_power": ev_w, "battery_soc": soc}

    async def set_amps(hass, entry, vehicle_id, amps, params):
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_site_sample_predates_ev_rate_change", lambda *_: False)
    # The optimizer, unaware of the car, plans to charge the battery.
    monkeypatch.setattr(actions, "_optimizer_planned_battery_charge_kw", lambda *_: 2.5)

    def ticks(count=8, **overrides):
        state.clear()
        state.update(make_state(**overrides))
        actions._dynamic_ev_state.clear()
        actions._dynamic_ev_state["entry-1"] = {"VIN123": state}
        rates = []
        for _ in range(count):
            asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
            rates.append(state["current_amps"])
        return rates

    assert ticks() == [8, 11, 14, 16, 16, 16, 16, 16]
    assert ticks(max_inverter_kw=6.0)[-1] == 8  # 5.5 kW beside the home.
    assert ticks(home_battery_window=False)[-1] == 5
    assert ticks(home_battery_floor=None)[-1] == 5  # Preserve.
    assert ticks(home_battery_floor=59)[-1] == 5

    # The battery covers only 6 kW: the step that imports is cut back, then held.
    held_kw = 6.0
    rates = ticks()
    assert max(rates) <= 11 and len(set(rates[-4:])) == 1 and rates[-1] >= 8
    held = rates[-1]
    state["no_grid_battery_ramp_blocked_at"] -= timedelta(
        seconds=actions._NO_GRID_BATTERY_RETRY_SECONDS)
    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))
    assert state["current_amps"] > held


def test_no_grid_import_paused_switch_only_charger_retries_at_full_rate_within_inverter(monkeypatch):
    # A switch cannot run at the minimum rate, so the battery retry restarts
    # it at its full 32 A (7.68 kW), and only when the inverter can carry it
    # beside the home load (10 kW inverter).
    calls = []
    home_w = 0

    async def live_status(*args, **kwargs):
        return {"battery_power": 0, "grid_power": 0, "solar_power": home_w,
                "load_power": home_w, "ev_power": 0, "battery_soc": 60}

    async def set_amps(hass, entry, vehicle_id, amps, params):
        calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)

    def ticks(home_load_w, inverter_kw=10.0):
        nonlocal home_w
        home_w = home_load_w
        calls.clear()
        state = {"active": True, "current_amps": 0, "target_amps": 0,
                 "params": {"dynamic_mode": "battery_target", "owner_mode": "smart_schedule",
                            "charger_type": "generic", "charger_switch_entity": "switch.ev",
                            "target_battery_charge_kw": 0, "max_grid_import_kw": 14.9,
                            "max_inverter_kw": inverter_kw, "no_grid_import": True,
                            "home_battery_floor": 30, "min_charge_amps": 5,
                            "max_charge_amps": 32, "voltage": 240, "phases": 1}}
        actions._dynamic_ev_state.clear()
        actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}
        asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "generic_ev"))
        before = list(calls)
        state["no_grid_battery_retry_at"] -= timedelta(seconds=actions._NO_GRID_BATTERY_RETRY_SECONDS)
        asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "generic_ev"))
        return before, calls[len(before):]

    assert ticks(500) == ([], [32])  # 9.5 kW inverter headroom.
    assert ticks(3000) == ([], [])  # 7.0 kW headroom cannot carry 7.68 kW.
    # A 5 kW inverter caps the controller at 20 A (4.8 kW), but the switch
    # still runs the charger at its full 7.68 kW: never retry it.
    assert ticks(0, inverter_kw=5.0) == ([], [])


@pytest.mark.parametrize(
    ("prefer_ev", "phase_aware", "grid_w", "current_amps", "planned_ev_kw", "overrides", "expected"),
    [
        (False, False, 11300, 32, None, {}, 0),
        (True, False, 11300, 32, None, {}, None),
        (True, False, 14450, 32, None, {}, 0),
        (True, False, 11300, 32, 0, {}, 0),
        (True, False, 6700, 0, None, {}, 32),
        # 4.07 kW of remaining import capacity allows 5 A at 240 V on three phases.
        (False, False, 10330, 0, None,
         {"charger_amps_entity": "number.ev_current", "phases": 3,
          "reserve_battery_charge": False}, 5),
        (True, False, 6770, 0, None, {}, None),
        (True, False, None, 0, None, {}, None),
        (True, True, 11300, 32, None, {}, 0),
        (True, False, 11300, 32, None, {"no_grid_import": True}, 0),
        (True, False, 11300, 32, None, {"owner_mode": "scheduled"}, 0),
        (True, False, 11300, 32, None, {"charger_amps_entity": "number.ev_current"}, 22),
    ],
)
def test_price_level_switch_only_ev_can_leave_battery_taper_to_inverter(
    monkeypatch, prefer_ev, phase_aware, grid_w, current_amps, planned_ev_kw, overrides, expected
):
    entry = _Entry()
    entry.options = {"generic_charger_prioritise_price_level_ev": prefer_ev}
    live_status = {
        "battery_power": -4400, "grid_power": grid_w, "solar_power": 1700,
        "load_power": 1200, "ev_power": 7680 if current_amps else 0, "battery_soc": 64,
    }
    state = {
        "active": True, "current_amps": current_amps, "target_amps": current_amps,
        "params": {
            "dynamic_mode": "battery_target", "owner_mode": "price_level_opportunity",
            "charger_type": "generic", "charger_switch_entity": "switch.ev",
            "target_battery_charge_kw": 10, "max_grid_import_kw": 14.4,
            "min_charge_amps": 5, "max_charge_amps": 32, "voltage": 240, "phases": 1,
            **overrides,
        },
    }
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=live_status))
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_phase_load_management_enabled", lambda *_: phase_aware)
    monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *_: planned_ev_kw)
    monkeypatch.setattr(actions, "_dynamic_ev_state", {"entry-1": {"generic_ev": state}})

    asyncio.run(actions._dynamic_ev_update(_Hass([]), entry, "entry-1", "generic_ev"))

    if expected is None:
        set_amps.assert_not_awaited()
        assert state["current_amps"] == current_amps
    else:
        assert set_amps.await_args.args[3] == expected
        assert state["current_amps"] == expected


@pytest.mark.parametrize("last_charger_w", ["0", "7680"])
def test_price_level_switch_only_uses_site_import_while_charger_draw_lags(monkeypatch, last_charger_w):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now, raising=False)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    switch = _State("switch.garage_ev", "on")
    power = _State("sensor.garage_ev_power", last_charger_w, {"unit_of_measurement": "W"},
                   last_reported=now - timedelta(seconds=90))
    hass = _Hass([switch, power])
    entry = _Entry()
    entry.options = {"generic_charger_prioritise_price_level_ev": True}
    site = {"grid_power": 11.6, "battery_power": -4.4, "solar_power": 1.7,
            "load_power": 8.9, "battery_level": 64}
    hass.data["power_sync"][entry.entry_id]["goodwe_coordinator"] = SimpleNamespace(
        data=site, last_update_success=True, last_update_success_time=now,
        update_interval=timedelta(seconds=5),
    )
    state = {"active": True, "current_amps": 32, "target_amps": 32, "params": {
        "dynamic_mode": "battery_target", "owner_mode": "price_level_opportunity",
        "charger_type": "generic", "charger_switch_entity": switch.entity_id,
        "charger_power_entity": power.entity_id, "max_grid_import_kw": 14.4,
        "target_battery_charge_kw": 10, "max_charge_amps": 32, "min_charge_amps": 5,
        "phases": 1, "voltage": 240,
    }}
    actions._dynamic_ev_state[entry.entry_id] = {"generic_ev": state}
    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, "generic_ev"))
    assert hass.services.calls == []
    assert state["current_amps"] == 32

    site.update(grid_power=14.45, load_power=11.75)
    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, "generic_ev"))
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": switch.entity_id})]
    assert state["current_amps"] == 0


# With no grid the battery-target budget is capped too: all 7.1 kW of this
# car's draw is grid (solar 3.0 kW < home 3.6 kW, battery grid-charging).
@pytest.mark.parametrize(("no_grid_import", "expected"), [(False, 5), (True, 0)])
def test_dynamic_battery_target_uses_solar_and_home_load_to_preserve_grid_charge(
    monkeypatch, no_grid_import, expected,
):
    set_amps_calls: list[int] = []

    async def not_unplugged(*args, **kwargs):
        return False

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -8200,
            "grid_power": 15900,
            "solar_power": 3000,
            "load_power": 3600,
            "ev_power": 7100,
            "battery_soc": 88.0,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 32,
            "target_amps": 32,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "target_battery_charge_kw": 14.7,
                "max_grid_import_kw": 16.0,
                "no_grid_import": no_grid_import,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", "VIN123"))

    assert set_amps_calls == [expected]
    assert actions._dynamic_ev_state["entry-1"]["VIN123"]["current_amps"] == expected


def test_non_ev_home_load_uses_site_balance_when_load_power_is_already_adjusted():
    live_status = {
        "solar_power": 3000,
        "grid_power": 15900,
        "battery_power": -8200,
        "load_power": 3600,
    }

    assert round(actions._non_ev_home_load_kw(live_status, 7.1), 3) == 3.6


def test_direct_surplus_does_not_subtract_ev_from_normalized_home_load_twice():
    live_status = {
        "solar_power": 10_000,
        "grid_power": -5_000,
        "battery_power": 0,
        "load_power": 2_000,
        "home_load_basis": "excludes_ev",
    }

    assert actions._calculate_solar_surplus(
        live_status,
        current_ev_power_kw=3.0,
        config={"surplus_calculation": "direct", "household_buffer_kw": 0.0},
    ) == 8.0


def test_direct_surplus_fails_closed_when_home_load_is_unavailable():
    live_status = {
        "solar_power": 10_000,
        "grid_power": -5_000,
        "battery_power": 0,
        "load_power": None,
        "home_load_basis": "excludes_ev",
    }

    assert actions._calculate_solar_surplus(
        live_status,
        current_ev_power_kw=3.0,
        config={"surplus_calculation": "direct", "household_buffer_kw": 0.0},
    ) == 0.0


def test_grid_based_surplus_does_not_require_home_load():
    live_status = {
        "solar_power": 10_000,
        "grid_power": -5_000,
        "battery_power": 0,
        "load_power": None,
        "home_load_basis": "excludes_ev",
    }

    assert actions._calculate_solar_surplus(
        live_status,
        current_ev_power_kw=3.0,
        config={"surplus_calculation": "grid_based", "household_buffer_kw": 0.0},
    ) == 8.0


def test_non_ev_home_load_does_not_subtract_normalized_fallback_twice():
    live_status = {
        "load_power": 2_000,
        "home_load_basis": "excludes_ev",
    }

    assert actions._non_ev_home_load_kw(live_status, 3.0) == 2.0


def test_ocpp_amps_falls_back_to_hacs_number_entity():
    entity_id = "number.evse_1_maximum_current"
    hass = _Hass(
        [
            _State(entity_id, "16", {"min": 6, "max": 32}),
        ],
        {
            entity_id: SimpleNamespace(entity_id=entity_id, platform="ocpp"),
        },
    )

    assert asyncio.run(actions._set_ocpp_charging_amps(hass, "evse_1", 40)) is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": entity_id, "value": 32})
    ]


def test_ocpp_amps_uses_hacs_api_when_available():
    central = _OcppCentralSystem(accepted=True)
    hass = _Hass([
        _State("number.evse_1_maximum_current", "16", {"min": 6, "max": 32}),
    ])
    hass.data["ocpp"] = {"ocpp-entry": central}

    assert asyncio.run(actions._set_ocpp_charging_amps(hass, "evse_1", 16)) is True

    assert central.calls == [("evse_1", 16.0, 0)]
    assert hass.services.calls == []


def test_ocpp_amps_uses_hacs_api_connector_id_for_multi_connector_prefix():
    central = _OcppCentralSystem(accepted=True)
    hass = _Hass([
        _State("number.evse_1_connector_2_maximum_current", "16", {"min": 6, "max": 32}),
    ])
    hass.data["ocpp"] = {"ocpp-entry": central}

    assert asyncio.run(
        actions._set_ocpp_charging_amps(hass, "evse_1_connector_2", 16)
    ) is True

    assert central.calls == [("evse_1", 16.0, 2)]
    assert hass.services.calls == []


def test_ocpp_amps_prefers_transaction_session_api_for_active_connector():
    central = _OcppSessionCentralSystem(available=True)
    hass = _Hass([_State("number.evse_1_session_current_limit", "unknown")])
    hass.data["ocpp"] = {"ocpp-entry": central}

    assert asyncio.run(actions._set_ocpp_charging_amps(hass, "evse_1", 16)) is True

    assert central.session_calls == [("evse_1", 1, 16.0)]
    assert central.calls == []
    assert hass.services.calls == []


def test_ocpp_amps_fails_closed_before_transaction_without_station_fallback():
    central = _OcppSessionCentralSystem(available=False)
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    hass.data["ocpp"] = {"ocpp-entry": central}
    params = {"charger_type": "ocpp", "ocpp_charger_id": "evse_1"}

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "ocpp_evse_1", 16, params)
    ) is False

    assert central.session_calls == []
    assert central.calls == []
    assert central.state_calls == []
    assert hass.services.calls == []


def test_ocpp_amps_reports_hacs_api_rejection_without_optimistic_number_fallback():
    central = _OcppCentralSystem(accepted=False)
    hass = _Hass([
        _State("number.evse_1_maximum_current", "16", {"min": 6, "max": 32}),
    ])
    hass.data["ocpp"] = {"ocpp-entry": central}

    assert asyncio.run(actions._set_ocpp_charging_amps(hass, "evse_1", 16)) is False

    assert central.calls == [("evse_1", 16.0, 0)]
    assert hass.services.calls == []


def test_ocpp_amps_rejects_hacs_number_entity_capped_below_evse_minimum():
    entity_id = "number.evse_1_maximum_current"
    hass = _Hass(
        [
            _State(entity_id, "5", {"min": 0, "max": 5}),
        ],
        {
            entity_id: SimpleNamespace(entity_id=entity_id, platform="ocpp"),
        },
    )

    assert asyncio.run(actions._set_ocpp_charging_amps(hass, "evse_1", 7)) is False
    assert hass.services.calls == []


def test_ocpp_effective_minimum_amps_is_six():
    assert actions._effective_min_charge_amps({
        "charger_type": "ocpp",
        "min_charge_amps": 5,
    }) == 6


def test_ocpp_managed_start_fails_when_only_switch_control_exists():
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            "ocpp_evse_1",
            16,
            {"charger_type": "ocpp", "ocpp_charger_id": "evse_1"},
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_ocpp_direct_start_uses_hacs_api_result():
    central = _OcppCentralSystem(accepted=True, state_accepted=True)
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    hass.data["ocpp"] = {"ocpp-entry": central}

    assert asyncio.run(actions._start_ocpp_charging(hass, "evse_1")) is True

    assert central.state_calls == [("evse_1", "service_charge_start", True, 1)]
    assert hass.services.calls == []


def test_ocpp_direct_start_reports_hacs_rejection():
    central = _OcppCentralSystem(accepted=True, state_accepted=False)
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    hass.data["ocpp"] = {"ocpp-entry": central}

    assert asyncio.run(actions._start_ocpp_charging(hass, "evse_1")) is False

    assert central.state_calls == [("evse_1", "service_charge_start", True, 1)]
    assert hass.services.calls == []


def test_ocpp_start_skips_duplicate_remote_start_when_switch_already_on():
    hass = _Hass(
        [
            _State("switch.evse_1_charge_control", "on"),
            _State("sensor.evse_1_status_connector", "Charging"),
        ]
    )

    assert asyncio.run(actions._start_ocpp_charging(hass, "evse_1")) is True
    assert hass.services.calls == []


def test_ocpp_start_still_resets_when_switch_on_but_connector_finishing():
    hass = _Hass(
        [
            _State("switch.evse_1_charge_control", "on"),
            _State("sensor.evse_1_status_connector", "Finishing"),
        ]
    )

    assert asyncio.run(actions._start_ocpp_charging(hass, "evse_1")) is True
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.evse_1_charge_control"}),
        ("switch", "turn_on", {"entity_id": "switch.evse_1_charge_control"}),
    ]


def test_ocpp_current_limit_rejection_has_bounded_retry_backoff(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(actions.time, "time", lambda: now[0])
    calls = []

    async def reject_current_limit(hass, charger_id, amps):
        calls.append((charger_id, amps))
        return False

    monkeypatch.setattr(actions, "_set_ocpp_charging_amps", reject_current_limit)

    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    params = {"charger_type": "ocpp", "ocpp_charger_id": "evse_1"}

    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "ocpp_evse_1", 7, params)) is False
    assert hass.data["power_sync"]["entry-1"]["_ocpp_current_limit_retry_after"]["evse_1"] == 1060
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "ocpp_evse_1", 5, dict(params))) is False

    assert calls == [("evse_1", 7)]
    assert hass.services.calls == []
    now[0] += 61
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "ocpp_evse_1", 7, params)) is False
    assert calls == [("evse_1", 7), ("evse_1", 7)]
    assert hass.services.calls == []


def test_ocpp_current_limit_recovers_after_transaction_becomes_available(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(actions.time, "time", lambda: now[0])
    central = _OcppSessionCentralSystem(available=False)
    hass = _Hass([])
    hass.data["ocpp"] = {"entry": central}
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_ocpp_charging", start)
    params = {"charger_type": "ocpp", "ocpp_charger_id": "evse_1",
              "_ocpp_current_limit_unsupported": True}
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "ocpp_evse_1", 24, params)) is False
    start.assert_not_awaited()
    assert central.session_calls == []
    central.session_available = True
    now[0] += 61
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "ocpp_evse_1", 24, params)) is True
    assert central.session_calls == [("evse_1", 1, 24.0)]
    start.assert_awaited_once()
    assert central.calls == []
    assert hass.data["power_sync"]["entry-1"]["_ocpp_current_limit_retry_after"] == {}


def test_ocpp_retry_backoff_is_scoped_and_does_not_block_stop(monkeypatch):
    set_limit = AsyncMock(return_value=False)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_ocpp_charging_amps", set_limit)
    monkeypatch.setattr(actions, "_stop_ocpp_charging", stop)
    hass = _Hass([])
    for charger in ("station_connector_1", "station_connector_2"):
        params = {"charger_type": "ocpp", "ocpp_charger_id": charger}
        assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), f"ocpp_{charger}", 24, params)) is False
    assert set_limit.await_count == 2
    params = {"charger_type": "ocpp", "ocpp_charger_id": "station_connector_1"}
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "ocpp_station_connector_1", 0, params)) is True
    stop.assert_awaited_once_with(hass, "station_connector_1")
    other_entry = _Entry()
    other_entry.entry_id = "entry-2"
    assert asyncio.run(actions._set_vehicle_amps(hass, other_entry, "ocpp_station_connector_1", 24, params)) is False
    assert set_limit.await_count == 3


def test_ocpp_loadpoint_id_does_not_double_prefix():
    assert actions._ev_action_loadpoint_id({
        "charger_type": "ocpp",
        "ocpp_charger_id": "evse_1",
    }) == "ocpp_evse_1"

    assert actions._ev_action_loadpoint_id({
        "charger_type": "ocpp",
        "ocpp_charger_id": "ocpp_evse_1",
    }) == "ocpp_evse_1"


def test_generic_start_blocks_when_status_available_and_no_connector_present():
    hass = _Hass([
        _State("switch.garage_ev", "off"),
        _State("sensor.garage_ev_status", "Available"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "charger_status_entity": "sensor.garage_ev_status",
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_start_blocks_explicit_disconnected_status():
    hass = _Hass([
        _State("switch.garage_ev", "off"),
        _State("sensor.garage_ev_status", "not_plugged_in"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "charger_status_entity": "sensor.garage_ev_status",
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_start_blocks_missing_switch_entity():
    hass = _Hass([_State("sensor.garage_ev_status", "Preparing")])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "charger_status_entity": "sensor.garage_ev_status",
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_start_allows_available_status_when_connector_has_car():
    hass = _Hass([
        _State("switch.garage_ev", "off"),
        _State("sensor.garage_ev_status", "Available"),
        _State("sensor.garage_ev_status_connector", "Preparing"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": " switch.garage_ev ",
                "charger_status_entity": "sensor.garage_ev_status",
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.garage_ev"})
    ]


def test_generic_charger_input_boolean_switch_starts_and_stops():
    """Ticket 477: the form accepts an input_boolean helper as the charger switch.

    Start and stop must drive that helper's own domain instead of rejecting it
    as an invalid switch, while unsupported domains still fail closed.
    """
    params = {
        "charger_type": "generic",
        "charger_switch_entity": "input_boolean.garo_on_off",
        "charger_status_entity": "sensor.garo_status",
    }
    hass = _Hass([
        _State("input_boolean.garo_on_off", "off"),
        _State("sensor.garo_status", "Preparing"),
    ])
    assert asyncio.run(
        actions._action_start_ev_charging(hass, _Entry(), dict(params))
    ) is True
    assert hass.services.calls == [
        ("input_boolean", "turn_on", {"entity_id": "input_boolean.garo_on_off"})
    ]

    hass = _Hass([
        _State("input_boolean.garo_on_off", "on"),
        _State("sensor.garo_status", "Charging"),
    ])
    assert asyncio.run(
        actions._action_stop_ev_charging(hass, _Entry(), dict(params))
    ) is True
    assert hass.services.calls == [
        ("input_boolean", "turn_off", {"entity_id": "input_boolean.garo_on_off"})
    ]

    hass = _Hass([
        _State("light.garo_on_off", "off"),
        _State("sensor.garo_status", "Preparing"),
    ])
    rejected = dict(params, charger_switch_entity="light.garo_on_off")
    assert asyncio.run(
        actions._action_start_ev_charging(hass, _Entry(), rejected)
    ) is False
    assert asyncio.run(
        actions._action_stop_ev_charging(hass, _Entry(), dict(rejected))
    ) is False
    assert hass.services.calls == []


def test_generic_dynamic_start_without_physical_readback_stays_unmanaged():
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("switch.garage_ev", "off", last_updated=now),
        _State(
            "sensor.garage_ev_status",
            "Preparing",
            last_updated=now,
        ),
        _State(
            "sensor.garage_ev_power",
            "0",
            {"unit_of_measurement": "W"},
            last_updated=now,
        ),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "charger_status_entity": "sensor.garage_ev_status",
                "charger_power_entity": "sensor.garage_ev_power",
                "require_physical_start_confirmation": True,
                "_generic_start_confirmation_timeout_seconds": 0,
            },
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.garage_ev"}),
        ("switch", "turn_off", {"entity_id": "switch.garage_ev"}),
    ]
    assert hass.data["power_sync"]["entry-1"].get("ev_ownership") in (None, {})


def test_generic_dynamic_start_promotes_only_fresh_physical_readback():
    now = datetime.now(timezone.utc)
    status = _State("sensor.garage_ev_status", "Preparing", last_updated=now)
    power = _State(
        "sensor.garage_ev_power",
        "0",
        {"unit_of_measurement": "W"},
        last_updated=now,
    )
    hass = _Hass([
        _State("switch.garage_ev", "off", last_updated=now),
        status,
        power,
    ])

    async def turn_on_and_publish_readback(domain, service, data, blocking=True):
        hass.services.calls.append((domain, service, data))
        if service == "turn_on":
            fresh = datetime.now(timezone.utc)
            status.state = "Charging"
            status.last_updated = fresh
            power.state = "1800"
            power.last_updated = fresh

    hass.services.async_call = turn_on_and_publish_readback

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "charger_status_entity": "sensor.garage_ev_status",
                "charger_power_entity": "sensor.garage_ev_power",
                "require_physical_start_confirmation": True,
                "_generic_start_confirmation_timeout_seconds": 0,
            },
        )
    )

    assert result is True
    assert actions._dynamic_ev_state["entry-1"]["_default"]["active"] is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.garage_ev"}),
    ]


@pytest.mark.parametrize(
    ("grid_kw", "plan_kw", "already_on", "may_start"),
    [
        pytest.param(13.6, None, False, False, id="only-800-watts-free"),
        pytest.param(6.721, None, False, False, id="one-watt-short"),
        pytest.param(None, None, False, False, id="missing-grid"),
        pytest.param(5.0, 7.679, False, False, id="optimizer-one-watt-short"),
        pytest.param(6.72, 7.68, False, True, id="full-rate-fits-exactly"),
        pytest.param(13.6, 7.68, True, True, id="adopt-already-on-without-new-draw"),
    ],
)
def test_price_level_switch_only_initial_admission(
    monkeypatch, grid_kw, plan_kw, already_on, may_start,
):
    now = datetime.now(timezone.utc)
    switch = _State("switch.garage_ev", "on" if already_on else "off")
    # At a cloud-backed charger the last report can predate the current request.
    power = _State(
        "sensor.garage_ev_power", "7680" if already_on else "0",
        {"unit_of_measurement": "W"}, last_updated=now - timedelta(seconds=90),
    )
    hass = _Hass([switch, power])
    entry = _Entry()
    entry.options = {"generic_charger_prioritise_price_level_ev": True}
    entry_data = hass.data["power_sync"][entry.entry_id]

    async def refresh_site():
        # A charger update during admission precedes the physical switch write.
        # It cannot confirm that write even when it reports positive power.
        power.state = "7680"
        power.last_reported = datetime.now(timezone.utc)

    entry_data["goodwe_coordinator"] = SimpleNamespace(
        async_refresh=refresh_site,
        last_update_success=True, last_update_success_time=now,
        update_interval=timedelta(seconds=5),
        data={
            "grid_power": grid_kw, "solar_power": 0.0, "battery_power": 0.0,
            "load_power": grid_kw, "battery_level": 70,
        },
    )
    if plan_kw is not None:
        slot = SimpleNamespace(action="hold")
        entry_data["optimization_coordinator"] = SimpleNamespace(
            _get_current_action=lambda: slot,
            _current_schedule=SimpleNamespace(actions=[slot], last_updated=now),
            _last_ev_charge_schedule_updated=now,
            _last_ev_charge_by_vehicle_w={"generic_ev": [plan_kw * 1000]},
        )
    params = {
        "dynamic_mode": "battery_target", "owner_mode": "price_level_opportunity",
        "vehicle_id": "generic_ev", "vehicle_vin": "generic_ev",
        "charger_type": "generic", "charger_switch_entity": switch.entity_id,
        "charger_power_entity": power.entity_id, "require_physical_start_confirmation": True,
        "max_grid_import_kw": 14.4, "min_charge_amps": 5, "max_charge_amps": 32,
        "voltage": 240, "phases": 1,
    }
    elapsed = 0.0

    async def advance_cloud_poll(seconds):
        nonlocal elapsed
        assert not actions._dynamic_ev_state
        assert not entry_data.get("ev_ownership")
        elapsed += seconds
        if elapsed >= 90:
            power.state = "7680"
            power.last_reported = datetime.now(timezone.utc)

    async def run_start():
        with monkeypatch.context() as patch:
            patch.setattr(actions.dt_util, "utcnow", lambda: now, raising=False)
            patch.setattr(actions.dt_util, "now", lambda: now, raising=False)
            patch.setattr(actions.asyncio, "get_running_loop",
                          lambda: SimpleNamespace(time=lambda: elapsed))
            patch.setattr(actions.asyncio, "sleep", advance_cloud_poll)
            return await actions._action_start_ev_charging_dynamic(hass, entry, params)

    started = asyncio.run(run_start())
    expected_calls = (
        [("switch", "turn_on", {"entity_id": switch.entity_id})]
        if may_start and not already_on else []
    )
    assert hass.services.calls == expected_calls
    assert started is may_start
    if may_start:
        # A car already charging is adopted from its current reading; only a real
        # switch-on has to wait for the next cloud report.
        assert elapsed == (0 if already_on else 90)
        assert actions._dynamic_ev_state[entry.entry_id]["generic_ev"]["current_amps"] == 32
    else:
        assert elapsed == 0
        assert not actions._dynamic_ev_state
        assert not entry_data.get("ev_ownership")


@pytest.mark.parametrize(
    ("case", "adopted"),
    [
        ("slow_cloud", True),
        ("status_only", True),
        ("restarted_after_our_stop", True),
        ("after_our_stop", False),
        ("reported_again_after_our_stop", False),
        ("expired_reading", False),
        ("zero_power", False),
        ("suspended", False),
        ("no_reading", False),
    ],
)
def test_price_level_adopts_generic_car_that_is_already_charging(case, adopted):
    """A 30-minute vehicle cloud cannot answer a start that sends no command."""
    now = datetime.now(timezone.utc)
    reported = now - timedelta(minutes=90 if case == "expired_reading" else 25)
    if case == "reported_again_after_our_stop":
        reported = now - timedelta(minutes=2)
    switch = _State("switch.kona_ev_charging", "on", last_changed=(
        now - timedelta(minutes=1) if case == "restarted_after_our_stop"
        else now - timedelta(minutes=25)
    ))
    status = _State("sensor.kona_status", {
        "status_only": "Charging", "suspended": "SuspendedEV",
        "zero_power": "Charging",
    }.get(case, "on"), last_updated=reported)
    power = _State("sensor.kona_power", {
        "status_only": "unavailable", "zero_power": "0", "no_reading": "unknown",
    }.get(case, "3.4"), {"unit_of_measurement": "kW"}, last_updated=reported)
    hass = _Hass([switch, status, power])
    if case.endswith("after_our_stop"):
        async def stop():
            await actions._stop_generic_charger_switch(hass, switch.entity_id)
        asyncio.run(stop())
        stops = hass.data[actions._GENERIC_SWITCH_STOPS_KEY]
        assert list(stops) == [switch.entity_id]
        stops[switch.entity_id] = now - timedelta(minutes=3)
        hass.services.calls.clear()

    result = asyncio.run(actions._action_start_ev_charging_dynamic(hass, _Entry(), {
        "dynamic_mode": "battery_target",
        "owner_mode": "price_level_opportunity",
        "vehicle_id": "generic_ev",
        "charger_type": "generic",
        "charger_switch_entity": switch.entity_id,
        "charger_status_entity": status.entity_id,
        "charger_power_entity": power.entity_id,
        "require_physical_start_confirmation": True,
        "_generic_start_confirmation_timeout_seconds": 0,
    }))

    assert result is adopted
    if adopted:
        assert hass.services.calls == []
        assert actions._dynamic_ev_state["entry-1"]["generic_ev"]["active"] is True
    else:
        assert actions._dynamic_ev_state == {}
        assert hass.services.calls == [
            ("switch", "turn_off", {"entity_id": switch.entity_id}),
        ]


def test_price_level_switch_only_rechecks_import_after_wake(monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now, raising=False)
    charger = _State("switch.garage_ev", "off")
    wake = _State("switch.vehicle_wake", "off")
    power = _State("sensor.garage_ev_power", "0", {"unit_of_measurement": "W"})
    hass = _Hass([charger, wake, power])
    entry = _Entry()
    entry.options = {"generic_charger_prioritise_price_level_ev": True}
    site = {"grid_power": 6.0, "solar_power": 0.0, "battery_power": 0.0,
            "load_power": 6.0, "battery_level": 70}
    hass.data["power_sync"][entry.entry_id]["goodwe_coordinator"] = SimpleNamespace(
        data=site, last_update_success=True, last_update_success_time=now,
        update_interval=timedelta(seconds=5),
    )

    async def wake_and_increase_household_load(domain, service, data, blocking=True):
        hass.services.calls.append((domain, service, data))
        if data["entity_id"] == wake.entity_id and service == "turn_off":
            site.update(grid_power=13.6, load_power=13.6)

    hass.services.async_call = wake_and_increase_household_load
    started = asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, {
        "dynamic_mode": "battery_target", "owner_mode": "price_level_recovery",
        "charger_type": "generic", "charger_switch_entity": charger.entity_id,
        "charger_power_entity": power.entity_id, "max_grid_import_kw": 14.4,
        "max_charge_amps": 32, "voltage": 240, "phases": 1,
        "pre_charge_wake_entity": wake.entity_id, "pre_charge_wake_duration_seconds": 0,
        "require_physical_start_confirmation": True,
        "_generic_start_confirmation_timeout_seconds": 0,
    }))
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": wake.entity_id}),
        ("switch", "turn_off", {"entity_id": wake.entity_id}),
    ]
    assert started is False
    assert not actions._dynamic_ev_state


@pytest.mark.parametrize("readback", [
    "status", "power", "stale", "none", "cancel", "stop", "stop_all",
    "stop_other", "ownership", "ownership_timeout", "ownership_cancel",
    "options_timeout", "data_timeout",
    "manual_adoption", "newer_request",
])
def test_generic_cloud_start_settles_delayed_readback_safely(monkeypatch, readback):
    """Cloud feedback at 86s must settle before session/ownership promotion."""
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    status = _State("sensor.garage_ev_status", "Preparing", last_updated=now)
    power = _State("sensor.garage_ev_power", "0",
                   {"unit_of_measurement": "W"}, last_updated=now)
    hass = _Hass([_State("switch.garage_ev", "off"), status, power])
    params = {
        "dynamic_mode": "battery_target",
        "owner_mode": "price_level_recovery",
        "charger_type": "generic",
        "charger_switch_entity": "switch.garage_ev",
        "charger_status_entity": status.entity_id,
        "charger_power_entity": power.entity_id,
        "require_physical_start_confirmation": True,
    }
    entry = _Entry()
    if readback == "options_timeout":
        entry.data = {actions.CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT: 300}
        entry.options = {actions.CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT: 60}
    elif readback == "data_timeout":
        entry.data = {actions.CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT: 60}
    elapsed = 0.0

    async def advance_cloud_poll(seconds):
        nonlocal elapsed
        if readback not in ("manual_adoption",) or elapsed < 10:
            assert actions._dynamic_ev_state == {}
        if (
            not readback.startswith("ownership")
            and readback != "manual_adoption"
        ) or elapsed < 10:
            assert hass.data["power_sync"]["entry-1"].get("ev_ownership") in (None, {})
        assert hass.services.calls == [
            ("switch", "turn_on", {"entity_id": "switch.garage_ev"})
        ]
        elapsed += seconds
        if readback == "cancel":
            raise asyncio.CancelledError
        if elapsed == 10 and readback.startswith("stop"):
            stop_params = (
                {} if readback == "stop_all" else {
                    "vehicle_id": "other" if readback == "stop_other" else "_default"
                }
            )
            await actions._action_stop_ev_charging_dynamic(hass, _Entry(), stop_params)
        if elapsed == 10 and readback.startswith("ownership"):
            from power_sync.automations.ev_ownership import claim_ev_ownership
            claim_ev_ownership(hass, _Entry(), "_default", owner_mode="manual")
            if readback == "ownership_cancel":
                raise asyncio.CancelledError
        if elapsed == 10 and readback == "manual_adoption":
            await actions.record_manual_ev_charging_session(
                hass,
                entry,
                "_default",
                {
                    "charger_type": "generic",
                    "charger_switch_entity": "switch.garage_ev",
                },
            )
        if elapsed == 10 and readback == "newer_request":
            hass.data["power_sync"]["entry-1"][
                "_pending_generic_ev_starts"
            ]["_default"] = {"cancelled": False}
        if elapsed >= 86:
            if readback in ("status", "stale", "stop_other", "ownership"):
                status.state = "Charging"
                if readback != "stale":
                    status.last_reported = datetime.now(timezone.utc)
            elif readback == "power":
                power.state = "1800"
                power.last_reported = datetime.now(timezone.utc)

    async def run_start():
        with monkeypatch.context() as patch:
            patch.setattr(actions.asyncio, "get_running_loop",
                          lambda: SimpleNamespace(time=lambda: elapsed))
            patch.setattr(actions.asyncio, "sleep", advance_cloud_poll)
            return await actions._action_start_ev_charging_dynamic(hass, entry, params)

    if readback in ("cancel", "ownership_cancel"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run_start())
    else:
        result = asyncio.run(run_start())
        assert result is (readback in ("status", "power", "stop_other"))

    pending_starts = hass.data["power_sync"]["entry-1"].get(
        "_pending_generic_ev_starts"
    )
    if readback == "newer_request":
        assert pending_starts == {"_default": {"cancelled": False}}
    else:
        assert pending_starts == {}
    if readback.startswith("ownership"):
        from power_sync.automations.ev_ownership import get_ev_ownership
        assert get_ev_ownership(hass, _Entry(), "_default")[1]["owner_mode"] == "manual"
        assert actions._dynamic_ev_state == {}
        assert len(hass.services.calls) == 1
        assert elapsed == {"ownership": 86, "ownership_timeout": 150,
                           "ownership_cancel": 10}[readback]
    elif readback == "manual_adoption":
        from power_sync.automations.ev_ownership import get_ev_ownership
        assert get_ev_ownership(hass, entry, "_default")[1]["owner_mode"] == "manual"
        assert actions._dynamic_ev_state["entry-1"]["_default"]["active"] is True
        assert elapsed == 10
        assert len(hass.services.calls) == 1
    elif readback in ("status", "power", "stop_other"):
        assert elapsed == 86
        assert actions._dynamic_ev_state["entry-1"]["_default"]["active"] is True
        assert len(hass.services.calls) == 1
    elif readback != "newer_request":
        if readback in ("stop", "stop_all"):
            assert elapsed == 10
        elif readback in ("options_timeout", "data_timeout"):
            assert elapsed == 60
        elif readback != "cancel":
            assert elapsed == 150
        assert actions._dynamic_ev_state == {}
        assert hass.data["power_sync"]["entry-1"].get("ev_ownership") in (None, {})
        assert hass.services.calls == [
            ("switch", "turn_on", {"entity_id": "switch.garage_ev"}),
            ("switch", "turn_off", {"entity_id": "switch.garage_ev"}),
        ]


@pytest.mark.parametrize("configured, expected", [
    (30, 30), ("60", 60), (300, 300),
    (29, 150), (301, 150), (None, 150), (True, 150),
    ("invalid", 150), (float("nan"), 150), (float("inf"), 150),
])
def test_generic_start_confirmation_runtime_timeout_is_bounded(
    monkeypatch, configured, expected,
):
    """Invalid saved values retain a finite wait without confirming stale draw."""
    now = datetime.now(timezone.utc)
    hass = _Hass([_State(
        "sensor.garage_ev_power", "1800", {"unit_of_measurement": "W"},
        last_updated=now - timedelta(seconds=1),
    )])
    elapsed = 0.0

    async def advance_poll(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def wait():
        with monkeypatch.context() as patch:
            patch.setattr(actions.asyncio, "get_running_loop",
                          lambda: SimpleNamespace(time=lambda: elapsed))
            patch.setattr(actions.asyncio, "sleep", advance_poll)
            return await actions._wait_for_generic_physical_start(
                hass,
                {"charger_power_entity": "sensor.garage_ev_power",
                 actions.CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT: configured},
                now,
            )

    confirmed, _evidence = asyncio.run(wait())
    assert confirmed is False
    assert elapsed == expected


def test_generic_setup_telemetry_cannot_confirm_later_switch_start():
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    power = _State("sensor.garage_ev_power", "0",
                   {"unit_of_measurement": "W"}, last_updated=now)
    hass = _Hass([
        _State("switch.garage_ev", "off"),
        _State("sensor.garage_ev_status", "Preparing", last_updated=now),
        _State("number.garage_ev_current", "5", {"min": 0, "max": 32}),
        power,
    ])

    async def setup_only_readback(domain, service, data, blocking=True):
        hass.services.calls.append((domain, service, data))
        if service == "set_value":
            power.state = "1800"
            power.last_reported = datetime.now(timezone.utc)

    hass.services.async_call = setup_only_readback
    result = asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, _Entry(), {
            "dynamic_mode": "battery_target",
            "owner_mode": "price_level_recovery",
            "charger_type": "generic",
            "charger_switch_entity": "switch.garage_ev",
            "charger_amps_entity": "number.garage_ev_current",
            "charger_status_entity": "sensor.garage_ev_status",
            "charger_power_entity": power.entity_id,
            "require_physical_start_confirmation": True,
            "_generic_start_confirmation_timeout_seconds": 0,
        },
    ))
    assert result is False
    assert actions._dynamic_ev_state == {}
    assert [call[1] for call in hass.services.calls] == ["set_value", "turn_on", "turn_off"]


def test_generic_manual_switch_failure_keeps_safe_service_boundary():
    hass = _Hass([_State("switch.garage_ev", "off")])
    manual_failure = {}

    async def reject_switch(domain, service, data, blocking=True):
        hass.services.calls.append((domain, service, data))
        raise RuntimeError("Garo provider rejected the command")

    hass.services.async_call = reject_switch

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            "generic_ev",
            16,
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "_manual_command_failure": manual_failure,
            },
        )
    )

    assert result is False
    assert manual_failure == {
        "stage": "switch_service",
        "entity_id": "switch.garage_ev",
    }
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.garage_ev"})
    ]


def test_generic_start_runs_pre_charge_wake_before_switch_on():
    hass = _Hass([
        _State("switch.garage_ev", "off"),
        _State("sensor.garage_ev_status", "Preparing"),
        _State("switch.byd_aircon", "off"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "charger_status_entity": "sensor.garage_ev_status",
                "pre_charge_wake_entity": "switch.byd_aircon",
                "pre_charge_wake_duration_seconds": 0,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.byd_aircon"}),
        ("switch", "turn_off", {"entity_id": "switch.byd_aircon"}),
        ("switch", "turn_on", {"entity_id": "switch.garage_ev"}),
    ]


def test_generic_direct_start_skips_switch_that_is_already_on():
    hass = _Hass([_State("switch.charger_charge_control", "on")])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.charger_charge_control",
            },
        )
    )

    assert result is True
    assert hass.services.calls == []


def test_generic_ocpp_wrapper_resets_finishing_switch_before_start(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(actions.asyncio, "sleep", fake_sleep)
    hass = _Hass([
        _State("switch.charger_charge_control", "on"),
        _State("sensor.charger_status_connector", "Finishing"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.charger_charge_control",
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.charger_charge_control"}),
        ("switch", "turn_on", {"entity_id": "switch.charger_charge_control"}),
    ]
    assert sleeps == [1]


def test_generic_set_vehicle_amps_uses_input_number_and_skips_duplicate_start():
    hass = _Hass([
        _State("input_number.smart_charge_set_amps", "16"),
        _State("switch.charger_charge_control", "on"),
    ])

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            "generic_ev",
            12,
            {
                "charger_type": "generic",
                "charger_amps_entity": "input_number.smart_charge_set_amps",
                "charger_switch_entity": "switch.charger_charge_control",
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "input_number",
            "set_value",
            {"entity_id": "input_number.smart_charge_set_amps", "value": 12},
        )
    ]


def test_generic_direct_set_amps_uses_configured_entity_domain():
    hass = _Hass([_State("input_number.smart_charge_set_amps", "16")])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "input_number.smart_charge_set_amps",
                "amps": 10,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "input_number",
            "set_value",
            {"entity_id": "input_number.smart_charge_set_amps", "value": 10},
        )
    ]


def test_generic_switch_stop_does_not_require_zero_amp_write():
    hass = _Hass([
        _State("input_number.smart_charge_set_amps", "6", {"min": 6, "max": 32}),
        _State("switch.charger_charge_control", "on"),
    ])

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            "generic_ev",
            0,
            {
                "charger_type": "generic",
                "charger_amps_entity": "input_number.smart_charge_set_amps",
                "charger_switch_entity": "switch.charger_charge_control",
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.charger_charge_control"})
    ]


def test_generic_stop_fails_closed_when_the_configured_switch_is_missing():
    hass = _Hass([])

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.deleted_control",
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_amps_only_stop_sets_input_number_to_zero():
    hass = _Hass([_State("input_number.smart_charge_set_amps", "6")])

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            "generic_ev",
            0,
            {
                "charger_type": "generic",
                "charger_amps_entity": "input_number.smart_charge_set_amps",
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "input_number",
            "set_value",
            {"entity_id": "input_number.smart_charge_set_amps", "value": 0},
        )
    ]


def test_generic_effective_minimum_uses_authoritative_entity_floor():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "16",
            {"min": 6, "max": 32},
        )
    ])

    assert actions._effective_min_charge_amps(
        {
            "charger_type": "generic",
            "charger_amps_entity": "number.garage_ev_current",
            "min_charge_amps": 5,
        },
        hass,
    ) == 6


def test_generic_direct_current_clamps_to_authoritative_entity_bounds():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "16",
            {"min": 6, "max": 32},
        )
    ])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "amps": 5,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.garage_ev_current", "value": 6},
        )
    ]


def test_generic_read_only_entity_attributes_support_bounds_direct_and_dynamic_start():
    entity_id = "number.garage_ev_current"
    read_only_attributes = MappingProxyType({"min": 6, "max": 32})
    hass = _Hass([
        _State(entity_id, "16", read_only_attributes),
    ])

    assert actions._generic_charger_entity_bounds(hass, entity_id) == (6, 32, True)
    direct_result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": entity_id,
                "amps": 5,
            },
        )
    )

    assert direct_result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": entity_id, "value": 6},
        )
    ]

    actions._dynamic_ev_state.clear()
    dynamic_hass = _Hass([
        _State(entity_id, "16", read_only_attributes),
        _State("switch.garage_ev", "off"),
    ])
    dynamic_result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            dynamic_hass,
            _Entry(),
            {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "generic",
                "charger_amps_entity": entity_id,
                "charger_switch_entity": "switch.garage_ev",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
            },
        )
    )

    assert dynamic_result is True
    assert actions._dynamic_ev_state["entry-1"]["_default"]["active"] is True
    assert dynamic_hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": entity_id, "value": 32},
        ),
        ("switch", "turn_on", {"entity_id": "switch.garage_ev"}),
    ]


def test_generic_fractional_minimum_rounds_up_before_direct_write():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "16",
            {"min": 6.5, "max": 32},
        )
    ])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "amps": 5,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.garage_ev_current", "value": 7},
        )
    ]


def test_generic_fractional_maximum_rounds_down_before_direct_write():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "6",
            {"min": 1, "max": 6.5},
        )
    ])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "amps": 10,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.garage_ev_current", "value": 6},
        )
    ]


def test_generic_contradictory_entity_bounds_fail_closed():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "7",
            {"min": 9, "max": 7},
        )
    ])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "amps": 10,
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_invalid_entity_bounds_fail_closed():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "16",
            {"min": "invalid", "max": 32},
        )
    ])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "amps": 10,
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_non_dict_entity_attributes_fail_closed():
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "16",
            ["invalid attributes"],
        )
    ])

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "amps": 10,
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_generic_dynamic_start_rejects_no_positive_integer_range(monkeypatch):
    timer_calls: list[tuple] = []

    def fake_track_interval(*args, **kwargs):
        timer_calls.append((args, kwargs))
        return lambda: None

    monkeypatch.setattr(actions, "async_track_time_interval", fake_track_interval)
    actions._dynamic_ev_state.clear()
    hass = _Hass([
        _State(
            "number.garage_ev_current",
            "0",
            {"min": 0, "max": 0.5},
        ),
        _State("switch.garage_ev", "off"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "charger_switch_entity": "switch.garage_ev",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
            },
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    assert hass.services.calls == []
    assert timer_calls == []
    assert hass.data["power_sync"]["entry-1"].get("ev_ownership") in (None, {})


def test_solar_surplus_stays_paused_at_pause_soc_until_min_soc(monkeypatch):
    set_amps_calls: list[int] = []
    start_calls: list[dict] = []

    async def fake_clear_unplugged(*args, **kwargs):
        return False

    async def fake_full_soc_reason(*args, **kwargs):
        return None

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 70,
            "grid_power": -5000,
            "solar_power": 0,
            "battery_power": 0,
            "load_power": 0,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", fake_clear_unplugged)
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", fake_full_soc_reason)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "charging_started": True,
            "paused": True,
            "current_amps": 0,
            "target_amps": 0,
            "high_surplus_start": datetime.now() - timedelta(minutes=5),
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "min_battery_soc": 80,
                "pause_below_soc": 70,
                "stop_at_battery_floor": True,
                "household_buffer_kw": 0,
                "sustained_surplus_minutes": 2,
                "stop_delay_minutes": 5,
                "voltage": 240,
                "phases": 1,
            },
        }
    }
    hass = _Hass([
        _State("number.garage_ev_current", "16", {"min": 6, "max": 32}),
    ])

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert start_calls == []
    assert set_amps_calls == []


def test_solar_surplus_does_not_start_below_generic_entity_floor(monkeypatch):
    set_amps_calls: list[int] = []
    start_calls: list[dict] = []

    async def fake_clear_unplugged(*args, **kwargs):
        return False

    async def fake_full_soc_reason(*args, **kwargs):
        return None

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 80,
            # 5.5 A at 240 V: still below the entity's authoritative 6 A
            # floor and must not be rounded up into a charging start.
            "grid_power": -1320,
            "solar_power": 0,
            "battery_power": 0,
            "load_power": 0,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", fake_clear_unplugged)
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", fake_full_soc_reason)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "charging_started": False,
            "paused": False,
            "current_amps": 0,
            "target_amps": 0,
            "high_surplus_start": datetime.now() - timedelta(minutes=5),
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "min_battery_soc": 80,
                "pause_below_soc": 70,
                "household_buffer_kw": 0,
                "sustained_surplus_minutes": 2,
                "stop_delay_minutes": 5,
                "voltage": 240,
                "phases": 1,
            },
        }
    }
    hass = _Hass([
        _State("number.garage_ev_current", "16", {"min": 6, "max": 32}),
    ])

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert start_calls == []
    assert set_amps_calls == []
    state = actions._dynamic_ev_state["entry-1"]["generic_ev"]
    assert state["paused"] is False
    assert state["charging_started"] is False


def test_solar_surplus_stops_active_generic_session_with_invalid_entity_bounds(monkeypatch):
    set_amps_calls: list[int] = []

    async def fake_clear_unplugged(*args, **kwargs):
        return False

    async def fake_full_soc_reason(*args, **kwargs):
        return None

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", fake_clear_unplugged)
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", fake_full_soc_reason)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "charging_started": True,
            "current_amps": 0,
            "target_amps": 0,
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "notify_on_complete": False,
            },
        }
    }
    hass = _Hass([
        _State("number.garage_ev_current", "0", {"min": "nan", "max": 32}),
    ])

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert set_amps_calls == [0]
    assert "entry-1" not in actions._dynamic_ev_state


def test_solar_surplus_resumes_at_pause_threshold_when_floor_stop_disabled(monkeypatch):
    set_amps_calls: list[int] = []
    start_calls: list[dict] = []

    async def fake_clear_unplugged(*args, **kwargs):
        return False

    async def fake_full_soc_reason(*args, **kwargs):
        return None

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 70,
            "grid_power": -5000,
            "solar_power": 0,
            "battery_power": 0,
            "load_power": 0,
        }

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", fake_clear_unplugged)
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", fake_full_soc_reason)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "charging_started": True,
            "paused": True,
            "current_amps": 0,
            "target_amps": 0,
            "high_surplus_start": datetime.now() - timedelta(minutes=5),
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "generic",
                "charger_amps_entity": "number.garage_ev_current",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "min_battery_soc": 80,
                "pause_below_soc": 70,
                "stop_at_battery_floor": False,
                "household_buffer_kw": 0,
                "sustained_surplus_minutes": 2,
                "stop_delay_minutes": 5,
                "voltage": 240,
                "phases": 1,
            },
        }
    }
    hass = _Hass([
        _State("number.garage_ev_current", "16", {"min": 6, "max": 32}),
    ])

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert start_calls
    assert set_amps_calls
    assert actions._dynamic_ev_state["entry-1"]["generic_ev"]["paused"] is False


def test_ocpp_pre_charge_wake_blocks_when_connector_available():
    hass = _Hass([
        _State("switch.evse_1_charge_control", "off"),
        _State("sensor.evse_1_status_connector", "Available"),
        _State("switch.byd_aircon", "off"),
    ])

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "pre_charge_wake_entity": "switch.byd_aircon",
                "pre_charge_wake_duration_seconds": 0,
            },
        )
    )

    assert result is False
    assert hass.services.calls == []


def test_ocpp_set_vehicle_amps_runs_pre_charge_wake_before_start():
    central = _OcppCentralSystem(accepted=True, state_accepted=True)
    hass = _Hass([
        _State("switch.evse_1_charge_control", "off"),
        _State("sensor.evse_1_status_connector", "Preparing"),
        _State("switch.byd_aircon", "off"),
    ])
    hass.data["ocpp"] = {"ocpp-entry": central}

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            "ocpp_evse_1",
            16,
            {
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "pre_charge_wake_entity": "switch.byd_aircon",
                "pre_charge_wake_duration_seconds": 0,
            },
        )
    )

    assert result is True
    assert central.calls == [("evse_1", 16.0, 0)]
    assert central.state_calls == [("evse_1", "service_charge_start", True, 1)]
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.byd_aircon"}),
        ("switch", "turn_off", {"entity_id": "switch.byd_aircon"}),
    ]


def test_direct_ev_start_action_records_manual_ownership(monkeypatch):
    async def fake_start(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    hass = _Hass([_State("switch.garage_ev", "off")])

    result = asyncio.run(
        actions._execute_single_action(
            hass,
            _Entry(),
            "start_ev_charging",
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
            },
        )
    )

    assert result is True
    lease = hass.data["power_sync"]["entry-1"]["ev_ownership"]["generic_ev"]
    assert lease["owner_mode"] == "manual"
    # Manual starts run through the same dynamic controller as every other
    # mode, so they record the same start_<owner_mode> label. Nothing branches
    # on this value; it is surfaced through build_loadpoint_status.
    assert lease["last_command"]["command"] == "start_manual"


def test_direct_manual_start_preempts_solar_surplus_ownership(monkeypatch):
    from power_sync.automations import ev_ownership

    async def fake_start(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    hass = _Hass([_State("switch.garage_ev", "off")])
    cancelled = []
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "generic",
                "notify_on_complete": False,
            },
            "cancel_timer": lambda: cancelled.append(True),
            "session_id": None,
        }
    }
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        "generic_ev",
        owner_mode="solar_surplus",
    )

    result = asyncio.run(
        actions._execute_single_action(
            hass,
            _Entry(),
            "start_ev_charging",
            {
                "vehicle_id": "generic_ev",
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
            },
        )
    )

    assert result is True
    assert cancelled == [True]
    state = actions._dynamic_ev_state["entry-1"]["generic_ev"]
    assert state["params"]["owner_mode"] == "manual"
    lease = hass.data["power_sync"]["entry-1"]["ev_ownership"]["generic_ev"]
    assert lease["owner_mode"] == "manual"


def test_solar_surplus_disable_cannot_release_concurrent_manual_takeover(
    monkeypatch,
):
    from power_sync.automations import ev_ownership

    async def run_race():
        hass = _Hass([])
        actions._dynamic_ev_state.clear()
        actions._dynamic_ev_state["entry-1"] = {
            "generic_ev": {
                "active": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                    "charger_type": "generic",
                    "notify_on_complete": False,
                },
                "cancel_timer": lambda: None,
                "session_id": None,
            }
        }
        ev_ownership.claim_ev_ownership(
            hass,
            _Entry(),
            "generic_ev",
            owner_mode="solar_surplus",
        )

        start_entered = asyncio.Event()
        allow_start = asyncio.Event()

        # A generic manual start reaches the charger through _set_vehicle_amps
        # inside the dynamic controller's _start_dynamic_lock, so that is the
        # in-critical-section point to stall on. Only the start (amps > 0) is
        # held; the solar teardown's own 0A stop must stay free to proceed.
        async def delayed_start(hass_, entry_, vehicle_id_, amps_, params_):
            if amps_ > 0:
                start_entered.set()
                await allow_start.wait()
            return True

        monkeypatch.setattr(
            actions,
            "_set_vehicle_amps_unchecked",
            delayed_start,
        )

        manual_task = asyncio.create_task(
            actions._execute_single_action(
                hass,
                _Entry(),
                "start_ev_charging",
                {
                    "vehicle_id": "generic_ev",
                    "charger_type": "generic",
                    "charger_switch_entity": "switch.garage_ev",
                },
            )
        )
        await start_entered.wait()
        disable_task = asyncio.create_task(
            actions.stop_solar_surplus_ev_charging(hass, _Entry())
        )
        await asyncio.sleep(0)
        assert not disable_task.done()

        allow_start.set()
        assert await manual_task is True
        assert await disable_task is True
        return hass

    hass = asyncio.run(run_race())

    state = actions._dynamic_ev_state["entry-1"]["generic_ev"]
    assert state["params"]["owner_mode"] == "manual"
    lease = hass.data["power_sync"]["entry-1"]["ev_ownership"]["generic_ev"]
    assert lease["owner_mode"] == "manual"


def test_solar_surplus_disable_preserves_manual_solar_policy(monkeypatch):
    from power_sync.automations import ev_ownership

    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "automatic_ev": {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
            },
        },
        "manual_ev": {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "manual_solar_surplus",
            },
        },
    }
    for vehicle_id, owner_mode in (
        ("automatic_ev", "solar_surplus"),
        ("manual_ev", "manual_solar_surplus"),
    ):
        ev_ownership.claim_ev_ownership(
            hass,
            _Entry(),
            vehicle_id,
            owner_mode=owner_mode,
        )

    stopped = []

    async def fake_stop(hass, entry, params):
        vehicle_id = params["vehicle_id"]
        stopped.append(vehicle_id)
        actions._dynamic_ev_state["entry-1"].pop(vehicle_id)
        ev_ownership.release_ev_ownership(hass, entry, vehicle_id)
        return True

    monkeypatch.setattr(
        actions,
        "_action_stop_ev_charging_dynamic",
        fake_stop,
    )

    result = asyncio.run(
        actions.stop_solar_surplus_ev_charging(hass, _Entry())
    )

    assert result is True
    assert stopped == ["automatic_ev"]
    assert set(actions._dynamic_ev_state["entry-1"]) == {"manual_ev"}
    lease = hass.data["power_sync"]["entry-1"]["ev_ownership"]["manual_ev"]
    assert lease["owner_mode"] == "manual_solar_surplus"


@pytest.mark.parametrize(
    ("scenario", "expect_physical_stop"),
    [
        ("waiting", False),
        ("start_attempted", True),
        ("unknown_route", True),
        ("unresolved_history", True),
        ("observation_error", True),
        ("stale", True),
        ("wrong_producer", True),
        ("missing_current", True),
        ("nonzero_power", True),
        ("newer_exact_draw", True),
        ("older_exact_draw", False),
        ("other_vehicle_draw", False),
        ("both_paired_stopped", False),
        ("both_missing_packet", True),
        ("both_paired_charging", True),
        ("both_native_anchor", False),
        ("both_stale_anchor", True),
        ("both_stock_idle", True),
        ("both_stock_idle_bound_fleet", True),
        ("both_stock_foreign_fleet", True),
        ("both_stock_bound_recovery_required", True),
        ("both_stock_bound_newer_draw", True),
        ("both_stock_stale", True),
        ("both_stock_wrong_producer", True),
        ("both_stock_positive_current", True),
        ("both_stock_unsettled_stop", True),
    ],
)
@pytest.mark.parametrize("transition", ["global", "vehicle", "smart_schedule", "charge_ceiling", "boost"])
def test_solar_surplus_releases_only_verified_idle_tesla(
    monkeypatch, scenario, expect_physical_stop, transition,
):
    from power_sync import tesla_ev_observation, tesla_ev_recovery
    from power_sync.automations import ev_ownership

    vehicle_id = "LRW3F7FS1NC484342"
    charge_switch = "switch.test_tesla_charge"
    entry = _Entry()
    states = [_State(charge_switch, "off")]
    if scenario.startswith("both_"):
        entry.options = {
            "ev_provider": "both", "tesla_ble_entity_prefix": "car",
            "tesla_ble_vehicle_mapping": f"{vehicle_id}=car",
        }
        stamp = datetime.now(timezone.utc) - timedelta(seconds=1)
        charging = scenario == "both_paired_charging"
        power = 2.0 if charging else 0.0
        states.extend([
            _State("switch.car_charger", "off"),
            _State("switch.car_ble_connection", "on"),
            _State("binary_sensor.car_ble_status", "on", last_updated=stamp - timedelta(seconds=5)),
            _State("sensor.car_charging_state", "Charging" if charging else "Stopped", last_updated=stamp),
            _State("sensor.car_charger_power", str(power), {"unit_of_measurement": "kW"}, last_updated=stamp),
        ])
        if scenario in {"both_paired_stopped", "both_paired_charging"}:
            states.append(_State("sensor.car_charger_power_sample", json.dumps(
                {"v": 1, "t": stamp.isoformat(), "x": power}), last_updated=stamp))
        if transition not in {"smart_schedule", "boost"}:
            expect_physical_stop = True
    if scenario.startswith("both_stock_"):
        if scenario in {"both_stock_stale", "both_stock_unsettled_stop"}:
            for reading in states:
                if reading.entity_id.startswith("sensor.car_"):
                    reading.last_updated -= timedelta(minutes=10)
        current = "5" if scenario == "both_stock_positive_current" else "0"
        states.append(_State("sensor.car_charge_current", current, last_updated=stamp))
        if transition in {"boost", "charge_ceiling"} and scenario in {
            "both_stock_idle", "both_stock_idle_bound_fleet",
        }:
            expect_physical_stop = False
    # One bridge rule: a native power packet at 0 kW, or a stock bridge reporting
    # Stopped and 0 kW together, proves the stop. A current sensor is optional.
    bridge_proved = transition in {"boost", "charge_ceiling"} and scenario in {
        "both_paired_stopped", "both_missing_packet",
    }
    if bridge_proved or (transition == "smart_schedule" and scenario == "both_missing_packet"):
        expect_physical_stop = False
    hass = _Hass(states)
    if scenario == "both_stock_wrong_producer":
        hass.entity_registry.entities["sensor.car_charger_power"].device_id = "other-bridge"
    _install_native_ha_writer(hass, vehicle_id, charge_switch)
    binding = actions._tesla_native_binding_identity(
        actions._tesla_native_binding(hass, charge_switch, vehicle_id)
    )
    assert binding is not None
    now = datetime.now(timezone.utc)
    cancel_timer = Mock()
    state = {
        "active": True,
        "current_amps": 0,
        "target_amps": 0,
        "charging_started": False,
        "cancel_timer": cancel_timer,
        "params": {
            "owner_mode": "solar_surplus",
            "dynamic_mode": "solar_surplus",
            "charger_type": "tesla",
            "vehicle_vin": vehicle_id,
            "notify_on_complete": False,
        },
    }
    if scenario in {"both_native_anchor", "both_stale_anchor"}:
        state["params"].update(
            _tesla_command_entity_id=charge_switch,
            _tesla_native_command_identity=binding if scenario == "both_native_anchor" else {},
        )
    if scenario == "start_attempted":
        state["last_physical_restart_attempt_at"] = now - timedelta(seconds=5)
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {vehicle_id: state})
    ev_ownership.claim_ev_ownership(hass, entry, vehicle_id, owner_mode="solar_surplus")
    if scenario in {"newer_exact_draw", "older_exact_draw", "other_vehicle_draw", "both_stock_bound_newer_draw"}:
        observed_vehicle = "LRW3F7FS1NC484343" if scenario == "other_vehicle_draw" else vehicle_id
        measured_at = now - timedelta(seconds=3) if scenario == "older_exact_draw" else now
        hass.data["power_sync"][entry.entry_id]["tesla_coordinator"] = SimpleNamespace(data={
            "ev_power_fallback_by_physical_key": {f"vehicle:{observed_vehicle.lower()}": 4.2},
            "last_update": measured_at,
        })

    route = {"kind": "ha", "entity_id": charge_switch, "entity_identity": binding, "vehicle_id": vehicle_id}
    if scenario.startswith("both_") and scenario not in {
        "both_stock_idle_bound_fleet", "both_stock_foreign_fleet",
        "both_stock_bound_recovery_required", "both_stock_bound_newer_draw",
    }:
        route = None
    if scenario == "both_stock_foreign_fleet":
        route = {**route, "entity_identity": {**binding, "device_id": "other-fleet-device"}}
    if scenario == "unknown_route":
        route = {**route, "kind": "blocked", "reason": "native_recovery"}
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(return_value=route))
    monkeypatch.setattr(tesla_ev_recovery, "ev_recovery_status", Mock(return_value={
        "recovery_required": scenario in {"unresolved_history", "both_stock_bound_recovery_required"},
    }))
    monkeypatch.setattr(actions, "_tesla_ha_command_entity", AsyncMock(return_value=charge_switch))
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", AsyncMock(return_value=None))
    observed_device_id = (
        "different-fleet-device" if scenario == "wrong_producer" else binding["device_id"]
    )
    observation = tesla_ev_observation.TeslaVehicleObservation(
        vin=vehicle_id,
        domain="tesla_fleet",
        config_entry_id=binding["config_entry_id"],
        device_id=observed_device_id,
        producer_identity=f"tesla_fleet:{binding['config_entry_id']}:{observed_device_id}:{vehicle_id}",
        source_charge_timestamp=(now - timedelta(seconds=900 if scenario == "stale" else 1)).timestamp(),
        charge_state="Stopped",
        charger_actual_current=None if scenario == "missing_current" else 0,
        charger_power=1 if scenario == "nonzero_power" else 0,
        charge_limit_soc=70,
        requested_current=16,
    )
    observe = Mock(return_value=None if scenario.startswith("both_stock_") else observation)
    if scenario == "observation_error":
        observe.side_effect = RuntimeError("cache unavailable")
    monkeypatch.setattr(tesla_ev_observation, "get_tesla_vehicle_observation", observe)
    if transition in {"smart_schedule", "boost"}:
        start_calls = []
        real_snapshot = actions._tesla_physical_charging_snapshot
        _patch_handover_start(
            monkeypatch, start_calls=start_calls, stop_calls=[],
            wait_result=(True, "vehicle confirmed charging"),
        )
        monkeypatch.setattr(actions, "_tesla_physical_charging_snapshot", real_snapshot)
        monkeypatch.setattr(actions, "async_track_time_interval", lambda *args: None)
    failed_handoff = transition == "boost" and scenario == "both_stock_unsettled_stop"
    physical_stop = AsyncMock(return_value=not failed_handoff)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)

    if transition == "global":
        assert asyncio.run(actions.stop_solar_surplus_ev_charging(hass, entry)) is True
    elif transition == "vehicle":
        monkeypatch.setattr(actions, "_solar_surplus_vehicle_opted_out", lambda *args: True)
        asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id))
    elif transition == "charge_ceiling":
        assert asyncio.run(actions._action_stop_ev_charging_dynamic(hass, entry, {
            "vehicle_id": vehicle_id, "_expected_state": state, "stop_charging": True,
            "_solar_ceiling_stop": True, "stop_reason": "EV 70% reached Solar Surplus ceiling 70%",
        })) is True
    else:
        start_params = {**_handover_start_params(vehicle_id), "owner_mode": transition}
        if transition == "boost":
            start_params.pop("allow_ownership_takeover")
            start_params.pop("require_physical_start_confirmation")
            start_params["_user_initiated"] = True
        result = asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, start_params))
        if failed_handoff:
            assert result is False
            assert not start_calls
            physical_stop.assert_awaited_once()
            command = hass.data["power_sync"][entry.entry_id]["ev_last_command"][vehicle_id]
            assert command["command"] == "start_boost"
            assert command["success"] is False
            return
        assert result is True
        managed = actions._dynamic_ev_state[entry.entry_id][vehicle_id]
        assert managed["params"]["owner_mode"] == transition
        assert len(start_calls) == 1
    if transition not in {"smart_schedule", "boost"}:
        assert vehicle_id not in actions._dynamic_ev_state.get(entry.entry_id, {})
        assert vehicle_id not in ev_ownership.get_ev_ownerships(hass, entry)
    cancel_timer.assert_called_once_with()
    if expect_physical_stop:
        physical_stop.assert_awaited_once()
        assert physical_stop.await_args.args[2]["vehicle_vin"] == vehicle_id
    else:
        physical_stop.assert_not_awaited()
        if bridge_proved or scenario in {"both_stock_idle", "both_stock_idle_bound_fleet"}:
            observe.assert_not_called()
        else:
            assert observe.call_args.args == (hass, vehicle_id)
            assert observe.call_args.kwargs["preferred_entity_id"] == charge_switch


@pytest.mark.parametrize("scenario", [
    "idle", "stale", "wrong_bridge", "positive_draw", "start_attempted",
    "unresolved_history", "persistence_hold", "explicit_stop", "user_initiated",
    "lease_replaced", "unpaired_state", "newer_positive_current",
])
def test_smart_schedule_stop_releases_only_verified_waiting_ble(monkeypatch, scenario):
    from power_sync import tesla_ev_recovery
    from power_sync.automations import ev_ownership

    entry = _Entry()
    entry.options = {
        actions.CONF_EV_PROVIDER: actions.EV_PROVIDER_TESLA_BLE,
        actions.CONF_TESLA_BLE_ENTITY_PREFIX: "car,other",
    }
    stamp = datetime.now(timezone.utc)
    if scenario == "stale":
        stamp -= timedelta(minutes=10)
    states = [
        _State("switch.car_charger", "off"),
        _State("switch.car_ble_connection", "on"),
        _State("binary_sensor.car_ble_status", "on", last_updated=stamp - timedelta(seconds=5)),
    ]
    for entity, value, attributes in (
        ("sensor.car_charging_state", "Stopped", {}),
        ("sensor.car_charge_power", 1 if scenario == "positive_draw" else 0,
         {"unit_of_measurement": "kW"}),
    ):
        states.extend([
            _State(entity, str(value), attributes, last_updated=stamp),
            _State(entity + "_sample", json.dumps(
                {"v": 1, "t": stamp.isoformat(), "x": value}), last_updated=stamp),
        ])
    if scenario == "unpaired_state":
        states = [state for state in states if state.entity_id != "sensor.car_charging_state_sample"]
    if scenario == "newer_positive_current":
        newer_at = stamp - timedelta(seconds=1)
        for sample in states:
            if sample.entity_id.startswith("sensor.car_"):
                sample.last_updated -= timedelta(seconds=3)
                if sample.entity_id.endswith("_sample"):
                    reading = json.loads(sample.state)
                    reading["t"] = sample.last_updated.isoformat()
                    sample.state = json.dumps(reading)
        states.append(_State("sensor.car_charge_current", "8",
                             {"unit_of_measurement": "A"}, last_updated=newer_at))
    hass = _Hass(states)
    if scenario == "wrong_bridge":
        hass.entity_registry.entities["sensor.car_charge_power_sample"].device_id = "other-bridge"
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime[tesla_ev_recovery.RECOVERY_KEY] = {"vehicles": {}}
    if scenario == "unresolved_history":
        runtime[tesla_ev_recovery.RECOVERY_KEY] = {"vehicles": None}
    if scenario == "persistence_hold":
        runtime["_tesla_ev_recovery_sidecar_hold"] = "load_failed"

    state = {
        "active": True,
        "charging_started": False,
        "current_amps": 0,
        "target_amps": 0,
        "cancel_timer": Mock(),
        "params": {
            "vehicle_vin": "ble_car",
            "charger_type": "tesla",
            "owner_mode": "smart_schedule_solar_surplus",
            "dynamic_mode": "solar_surplus",
            "notify_on_complete": False,
        },
    }
    if scenario == "start_attempted":
        state["last_physical_restart_attempt_at"] = stamp
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {"ble_car": state})
    ev_ownership.claim_ev_ownership(
        hass, entry, "ble_car", owner_mode="smart_schedule_solar_surplus",
    )
    async def observe_location(*args):
        if scenario == "lease_replaced":
            leases = ev_ownership.get_ev_ownerships(hass, entry)
            leases["ble_car"] = {**leases["ble_car"], "owner_mode": "manual"}
        return None

    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", observe_location)
    stop = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)

    result = asyncio.run(actions._action_stop_ev_charging_dynamic(hass, entry, {
        "vehicle_id": "ble_car",
        "vehicle_vin": "ble_car",
        "charger_type": "tesla",
        "owner_mode": "smart_schedule",
        "stop_reason": "Smart Schedule disabled",
        "manual_stop": scenario == "explicit_stop",
        "_user_initiated": scenario == "user_initiated",
    }))

    if scenario == "lease_replaced":
        assert actions._dynamic_ev_state[entry.entry_id]["ble_car"] is state
        assert ev_ownership.get_ev_ownerships(hass, entry)["ble_car"]["owner_mode"] == "manual"
        state["cancel_timer"].assert_not_called()
        stop.assert_not_awaited()
        return
    if scenario in {"idle", "unpaired_state"}:
        # A Stopped state fresh since the bridge connected need not share the
        # power packet: the bridge does not resend an unchanged Stopped.
        assert result is True
        stop.assert_not_awaited()
    else:
        assert result is False
        stop.assert_awaited_once()
    state["cancel_timer"].assert_called_once_with()
    assert "ble_car" not in actions._dynamic_ev_state.get(entry.entry_id, {})
    assert not ev_ownership.get_ev_ownerships(hass, entry)
    assert not hass.services.calls


def test_direct_ev_start_action_can_skip_ownership(monkeypatch):
    async def fake_start(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    hass = _Hass([])

    result = asyncio.run(
        actions._execute_single_action(
            hass,
            _Entry(),
            "start_ev_charging",
            {
                "charger_type": "generic",
                "charger_switch_entity": "switch.garage_ev",
                "skip_ownership": True,
            },
        )
    )

    assert result is True
    assert "ev_ownership" not in hass.data["power_sync"]["entry-1"]


def test_untracked_dynamic_stop_is_passive_by_default():
    hass = _Hass([_State("switch.evse_1_charge_control", "on")])
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": "ocpp_evse_1",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
            },
        )
    )

    assert result is True
    assert hass.services.calls == []


def test_explicit_untracked_dynamic_stop_controls_ocpp_charger():
    hass = _Hass([_State("switch.evse_1_charge_control", "on")])
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": "ocpp_evse_1",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "stop_untracked": True,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.evse_1_charge_control"})
    ]
    assert (
        hass.data["power_sync"]["entry-1"]["ev_last_command"]["ocpp_evse_1"]["command"]
        == "stop"
    )


def test_dynamic_start_claims_business_owner_mode():
    central = _OcppCentralSystem(accepted=True, state_accepted=True)
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    hass.data["ocpp"] = {"ocpp-entry": central}
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "max_charge_amps": 16,
            },
            context=None,
        )
    )

    assert result is True
    assert central.calls == [("evse_1", 16.0, 0)]
    assert central.state_calls == [("evse_1", "service_charge_start", True, 1)]
    state = actions._dynamic_ev_state["entry-1"]["ocpp_evse_1"]
    assert state["params"]["dynamic_mode"] == "battery_target"
    assert state["params"]["owner_mode"] == "price_level_recovery"
    assert state["ownership"]["owner_mode"] == "price_level_recovery"
    assert (
        hass.data["power_sync"]["entry-1"]["ev_ownership"]["ocpp_evse_1"]["last_command"]["command"]
        == "start_price_level_recovery"
    )


@pytest.mark.parametrize(
    "home_phase_type, explicit_phases, live_phases, expected_phases, expected_amps",
    [
        ("three", None, None, 3, 11),
        ("single", None, None, 1, 16),
        ("three", 1, None, 1, 16),
        ("three", None, 1, 1, 16),
    ],
)
def test_manual_solar_only_preserves_configured_phase_fallback(
    monkeypatch, home_phase_type, explicit_phases, live_phases,
    expected_phases, expected_amps,
):
    """Ticket 141: 8.1 kW must target 11 A on configured three-phase AC."""
    vin = "5YJTEST00000000A1"
    states = [
        _State("number.car_charging_amps", "16", {"min": 1, "max": 16}),
        _State("binary_sensor.car_charge_cable", "on"),
    ]
    if live_phases is not None:
        states.append(_State("sensor.car_charger_phases", str(live_phases)))
    hass = _Hass(
        states,
        registry_entities={
            state.entity_id: SimpleNamespace(
                entity_id=state.entity_id, device_id="car", platform="tesla_fleet",
            )
            for state in states
        },
        registry_devices={
            "car": SimpleNamespace(id="car", identifiers={("tesla_fleet", vin)}),
        },
    )
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={"home_power_settings": {"phase_type": home_phase_type}}
    )
    commands = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 95, "grid_power": -(8600 - 8 * 240 * expected_phases),
        "solar_power": 10000,
        "battery_power": 0, "load_power": 1400,
    })
    params = {
        "charger_type": "tesla", "vehicle_vin": vin,
        "dynamic_mode": "solar_surplus", "owner_mode": "manual_solar_surplus",
    }
    if explicit_phases is not None:
        params["phases"] = explicit_phases

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, _tesla_entry(), params,
    )) is True
    state = actions._dynamic_ev_state["entry-1"][vin]
    assert state["params"]["phases"] == expected_phases
    state.update(current_amps=8, charging_started=True, entity_max_rechecked=True)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _tesla_entry(), "entry-1", vin))
    assert commands == [expected_amps]
    assert state["target_amps"] == expected_amps
    assert state["allocated_surplus_kw"] == pytest.approx(8.1)


def test_solar_surplus_dynamic_start_uses_home_power_max_over_idle_tesla_cap(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def plugged_in(*args, **kwargs):
        return True

    async def ev_soc(*args, **kwargs):
        return 50.0

    ev_planner.is_ev_plugged_in = plugged_in
    ev_planner.get_ev_battery_level = ev_soc
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return "number.car_charging_amps"

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    hass = _Hass([
        _State("number.car_charging_amps", "16", {"min": 5, "max": 16}),
    ])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "max_charge_speed_enabled": True,
                "max_amps_per_phase": 30,
            }
        }
    )
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "solar_surplus",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is True
    params = actions._dynamic_ev_state["entry-1"]["VIN123"]["params"]
    assert params["max_charge_amps"] == 30
    assert params["max_charge_amps_source"] == "home_power"
    assert params["allow_stale_entity_max_override"] is True


def test_solar_surplus_restart_reclaims_exact_recovered_session(monkeypatch):
    vehicle_id = "5YJTEST0000000001"
    current_entity = "number.car_charge_current"
    charging_entity = "sensor.car_charging"
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def plugged_in(*args, **kwargs):
        return True

    async def ev_soc(*args, **kwargs):
        return 50.0

    async def at_home(*args, **kwargs):
        return "home"

    ev_planner.is_ev_plugged_in = plugged_in
    ev_planner.get_ev_battery_level = ev_soc
    ev_planner.get_ev_location = at_home
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: None
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_session",
        ev_session,
    )

    async def active_charger(*args, **kwargs):
        return {
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
            "association_known": True,
            "capability_known": True,
        }

    async def charge_current(*args, **kwargs):
        return current_entity

    async def tesla_entity(hass, pattern, *args, **kwargs):
        return next((entity for entity in (charging_entity, current_entity) if re.search(pattern, entity)), None)

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_charger,
    )
    monkeypatch.setattr(
        actions,
        "_resolve_tesla_charge_current_entity",
        charge_current,
    )
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", tesla_entity)

    hass = _Hass([
        _State(current_entity, "1", {"min": 0, "max": 32}),
        _State(charging_entity, "charging"),
    ])
    hass.data["power_sync"]["entry-1"].update(
        {
            "ev_recovered_ownership": {
                vehicle_id: {
                    "owner": "powersync",
                    "owner_mode": "solar_surplus",
                    "charger_type": "tesla",
                    "session_id": "pre-restart-session",
                }
            },
            "ev_recovered_ownership_saved_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": vehicle_id,
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
                "min_charge_amps": 1,
                "max_charge_amps": 32,
            },
            context=None,
        )
    )

    assert result is True
    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 1
    assert state["charging_started"] is True
    assert state["external_start_detection_armed"] is False
    assert state["external_manual_override"] is False
    assert state["ownership"]["last_command"]["command"] == "resume_solar_surplus"
    assert state["ownership"]["last_commanded_amps"] == 1

    _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 90,
            "grid_power": 0,
            "battery_power": 0,
            "solar_power": 1000,
            "load_power": 1000,
        },
    )

    async def keep_resolved_capability(*args, **kwargs):
        return True

    async def observed_power(*args, **kwargs):
        return 0.24, True

    async def observed_power_kw(*args, **kwargs):
        return 0.24

    monkeypatch.setattr(
        actions,
        "_refresh_dynamic_tesla_charger_capability",
        keep_resolved_capability,
    )
    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        observed_power,
    )
    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_kw",
        observed_power_kw,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(
            hass,
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )

    assert state["external_manual_override"] is False
    assert state["charging_started"] is True
    assert state["current_amps"] > 0
    assert state["low_surplus_start"] is not None


@pytest.mark.parametrize("handoff_mode", ["reject", "cancel", "replace"])
def test_solar_native_resume_rejection_ends_new_session(monkeypatch, handoff_mode):
    """A rejected native resume cannot leave a tracked Solar session alive."""
    vehicle_id = "5YJTEST0000000001"
    current_entity = "number.car_charge_current"
    charging_entity = "sensor.car_charging"
    native_entity = "switch.native_car_charge"
    identity = {
        "entity_id": native_entity,
        "platform": "tesla_fleet",
        "config_entry_id": "tesla_fleet-entry",
        "device_id": "native-car",
        "unique_id": "native-car-charge",
        "disabled_by": None,
    }
    route = {
        "kind": "blocked",
        "reason": "route_identity_changed",
        "entity_id": native_entity,
        "entity_identity": identity,
    }
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def plugged_in(*args, **kwargs):
        return True

    async def ev_soc(*args, **kwargs):
        return 50.0

    async def at_home(*args, **kwargs):
        return "home"

    ev_planner.is_ev_plugged_in = plugged_in
    ev_planner.get_ev_battery_level = ev_soc
    ev_planner.get_ev_location = at_home
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    ended_sessions = []

    class _SessionManager:
        async def start_session(self, **kwargs):
            return SimpleNamespace(id="new-solar-session")

        async def end_session(self, **kwargs):
            ended_sessions.append(kwargs)

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: _SessionManager()
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_session",
        ev_session,
    )

    async def active_charger(*args, **kwargs):
        return {
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
            "association_known": True,
            "capability_known": True,
        }

    async def charge_current(*args, **kwargs):
        return current_entity

    async def tesla_entity(hass, pattern, *args, **kwargs):
        return next((entity for entity in (charging_entity, current_entity) if re.search(pattern, entity)), None)

    async def live_status(*args, **kwargs):
        return {"battery_soc": 50}

    async def reject_resume(_hass, _entry, vehicle_id, **kwargs):
        if handoff_mode == "cancel":
            raise asyncio.CancelledError
        if handoff_mode == "replace":
            from power_sync.automations.ev_ownership import claim_ev_ownership

            actions._dynamic_ev_state["entry-1"][vehicle_id] = {
                "active": True,
                "params": {"owner_mode": "boost", "charger_type": "tesla"},
                "session_id": "replacement-session",
            }
            claim_ev_ownership(
                _hass,
                _entry,
                vehicle_id,
                owner_mode="boost",
                session_id="replacement-session",
                reason="replacement during restore",
            )
        return False

    monkeypatch.setattr(actions, "_resolve_tesla_active_charger_capability", active_charger)
    monkeypatch.setattr(actions, "_resolve_tesla_charge_current_entity", charge_current)
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", tesla_entity)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    recovery = importlib.import_module("power_sync.tesla_ev_recovery")
    monkeypatch.setattr(recovery, "get_vehicle_route", lambda *_args: route)
    monkeypatch.setattr(recovery, "async_rebind_native_session_route", reject_resume)

    hass = _Hass([
        _State(current_entity, "1", {"min": 0, "max": 32}),
        _State(charging_entity, "charging"),
    ])
    hass.data["power_sync"]["entry-1"].update(
        {
            "ev_recovered_ownership": {
                vehicle_id: {
                    "owner": "powersync",
                    "owner_mode": "solar_surplus",
                    "charger_type": "tesla",
                    "session_id": "pre-restart-session",
                    "last_commanded_amps": 1,
                }
            },
            "ev_recovered_ownership_saved_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    actions._dynamic_ev_state.clear()
    entry = _Entry()

    action = actions._action_start_ev_charging_dynamic(
        hass,
        entry,
        {
            "vehicle_vin": vehicle_id,
            "dynamic_mode": "solar_surplus",
            "owner_mode": "solar_surplus",
            "charger_type": "tesla",
            "min_charge_amps": 1,
            "max_charge_amps": 32,
            "tesla_charge_current_entity": current_entity,
            "tesla_charging_state_entity": charging_entity,
        },
        context=None,
    )
    if handoff_mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(action)
    else:
        result = asyncio.run(action)
        assert result is False

    assert ended_sessions == [{
        "vehicle_id": vehicle_id,
        "reason": (
            "Solar native route handoff cancelled"
            if handoff_mode == "cancel"
            else "Solar native route handoff rejected"
        ),
        "expected_session_id": "new-solar-session",
    }]
    if handoff_mode == "replace":
        assert actions._dynamic_ev_state["entry-1"][vehicle_id]["active"] is True
        assert hass.data["power_sync"]["entry-1"]["ev_ownership"][vehicle_id][
            "owner_mode"
        ] == "boost"
    else:
        assert vehicle_id not in actions._dynamic_ev_state.get("entry-1", {})

def test_solar_surplus_restart_rejects_changed_charge_current():
    vehicle_id = "5YJTEST0000000001"
    current_entity = "number.car_charge_current"
    charging_entity = "sensor.car_charging"
    hass = _Hass([
        _State(current_entity, "1", {"min": 0, "max": 32}),
        _State(charging_entity, "charging"),
    ])
    hass.data["power_sync"]["entry-1"].update(
        {
            "ev_recovered_ownership": {
                vehicle_id: {
                    "owner": "powersync",
                    "owner_mode": "solar_surplus",
                    "charger_type": "tesla",
                    "session_id": "pre-restart-session",
                    "last_commanded_amps": 5,
                }
            },
            "ev_recovered_ownership_saved_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    recovered_amps = actions._consume_recovered_solar_surplus_continuation_amps(
        hass,
        _Entry(),
        vehicle_id,
        {
            "charger_type": "tesla",
            "max_charge_amps": 32,
            "tesla_charge_current_entity": current_entity,
            "tesla_charging_state_entity": charging_entity,
        },
    )

    assert recovered_amps is None
    assert hass.data["power_sync"]["entry-1"]["ev_recovered_ownership"] == {}


def test_solar_surplus_restart_preserves_exact_native_route_for_handoff(monkeypatch):
    """A restored native producer is carried by identity, never rediscovered."""
    vehicle_id = "5YJTEST0000000001"
    current_entity = "number.car_charge_current"
    charging_entity = "sensor.car_charging"
    native_entity = "switch.native_car_charge"
    identity = {
        "entity_id": native_entity,
        "platform": "tesla_fleet",
        "config_entry_id": "tesla_fleet-entry",
        "device_id": "native-car",
        "unique_id": "native-car-charge",
        "disabled_by": None,
    }
    hass = _Hass([
        _State(current_entity, "7", {"min": 0, "max": 32}),
        _State(charging_entity, "charging"),
    ])
    hass.data["power_sync"]["entry-1"].update(
        {
            "ev_recovered_ownership": {
                vehicle_id: {
                    "owner": "powersync",
                    "owner_mode": "solar_surplus",
                    "charger_type": "tesla",
                    "session_id": "pre-restart-session",
                    "last_commanded_amps": 7,
                }
            },
            "ev_recovered_ownership_saved_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    route = {
        "kind": "blocked",
        "reason": "route_identity_changed",
        "entity_id": native_entity,
        "entity_identity": identity,
    }
    recovery = importlib.import_module("power_sync.tesla_ev_recovery")
    monkeypatch.setattr(recovery, "get_vehicle_route", lambda *_args: route)
    params = {
        "charger_type": "tesla",
        "max_charge_amps": 32,
        "tesla_charge_current_entity": current_entity,
        "tesla_charging_state_entity": charging_entity,
    }

    recovered_amps = actions._consume_recovered_solar_surplus_continuation_amps(
        hass, _Entry(), vehicle_id, params
    )

    assert recovered_amps == 7
    assert params["_tesla_native_resume_route"] == {
        "entity_id": native_entity,
        "entity_identity": identity,
    }
    assert "_tesla_command_entity_id" not in params


@pytest.mark.parametrize("disabled_globally", [True, False])
def test_app_solar_surplus_start_rechecks_disabled_persisted_toggle(
    monkeypatch, disabled_globally,
):
    from power_sync.automations import ev_ownership

    def unexpected_admission(*args, **kwargs):
        pytest.fail("Disabled Solar Surplus reached vehicle admission")

    monkeypatch.setattr(ev_ownership, "manual_stop_hold_reason", unexpected_admission)
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "solar_surplus_config": {"enabled": not disabled_globally},
            "vehicle_charging_configs": [
                {"vehicle_id": "VIN123", "solar_charging_enabled": disabled_globally},
            ],
        }
    )
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["VIN123"]
    assert command["success"] is False
    assert "disabled before the session started" in command["reason"]


@pytest.mark.parametrize(
    "owner_mode,disabled_vehicle,should_stop",
    [
        ("solar_surplus", "vin123", True),
        ("solar_surplus", "vin456", False),
        ("manual_solar_surplus", "vin123", False),
        ("smart_schedule_solar_surplus", "vin123", False),
    ],
)
def test_solar_surplus_runtime_respects_only_its_own_vehicle_toggle(
    monkeypatch, owner_mode, disabled_vehicle, should_stop,
):
    hass = _Hass([])
    entry = _Entry()
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "solar_surplus_config": {"enabled": True},
            "vehicle_charging_configs": [
                {"vehicle_id": disabled_vehicle, "solar_charging_enabled": False},
            ],
        }
    )
    state = _solar_surplus_state()
    state["params"]["owner_mode"] = owner_mode
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {"VIN123": state})
    stop = AsyncMock(return_value=True)
    location_check = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", location_check)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "VIN123"))

    if should_stop:
        stop.assert_awaited_once()
        params = stop.await_args.args[2]
        assert params["vehicle_id"] == "VIN123"
        assert params["stop_charging"] is True
        assert params["_expected_state"] is state
        location_check.assert_not_awaited()
    else:
        stop.assert_not_awaited()
        location_check.assert_awaited_once()


@pytest.mark.parametrize(
    "vin_preference,expected",
    [(True, False), (False, True), (None, True)],
)
def test_solar_surplus_vehicle_toggle_prefers_the_vin_profile(
    vin_preference, expected,
):
    vin = "5YJ3E1EA7KF000001"
    entry = _Entry()
    entry.options = {
        "ev_provider": "both",
        "tesla_ble_entity_prefix": "bridge_alpha,bridge_beta",
        "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
    }
    profiles = [{"vehicle_id": "ble_bridge_alpha", "solar_charging_enabled": False}]
    if vin_preference is not None:
        profiles.append({"vehicle_id": vin, "solar_charging_enabled": vin_preference})
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={"vehicle_charging_configs": profiles}
    )

    assert actions._solar_surplus_vehicle_opted_out(hass, entry, vin) is expected


@pytest.mark.parametrize("ev_soc,ceiling", [(100.0, None), (70.0, 70)])
def test_solar_surplus_dynamic_start_blocks_full_ev(monkeypatch, ev_soc, ceiling):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def plugged_in(*args, **kwargs):
        return True

    async def full_ev_soc(*args, **kwargs):
        return ev_soc

    ev_planner.is_ev_plugged_in = plugged_in
    ev_planner.get_ev_battery_level = full_ev_soc
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        enabled_target_soc=lambda vehicle_id: ceiling,
    )
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["VIN123"]
    assert last_command["command"] == "start_solar_surplus"
    assert last_command["success"] is False
    if ceiling is None:
        assert last_command["reason"] == "EV 100.0% >= 100%, already full"
    else:
        assert "70" in last_command["reason"]


@pytest.mark.parametrize(
    "ev_soc,smart_enabled,same_vehicle,tesla_limit,expected_ceiling",
    [
        (70, True, True, 80, 70),
        (66, True, True, 65, 65),
        (69, True, True, 80, None),
        (70, False, True, 80, None),
        (70, True, False, 80, None),
        (65, False, True, 65, 65),
        (None, True, True, 80, 70),
    ],
)
def test_solar_surplus_uses_lower_exact_vehicle_ceiling(
    monkeypatch, ev_soc, smart_enabled, same_vehicle, tesla_limit, expected_ceiling,
):
    vin = "5YJTEST0000000001"
    schedule_vin = vin if same_vehicle else "5YJTEST0000000002"
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        enabled_target_soc=lambda candidate: 70 if smart_enabled and candidate == schedule_vin else None,
    )
    _install_solar_surplus_runtime_stubs(monkeypatch, {}, ev_soc=ev_soc)
    monkeypatch.setattr(actions, "_solar_surplus_tesla_charge_limit",
                        AsyncMock(return_value=tesla_limit))
    params = {"vehicle_vin": vin, "dynamic_mode": "solar_surplus",
              "owner_mode": "solar_surplus", "charger_type": "tesla"}

    reason = asyncio.run(actions._dynamic_ev_full_soc_reason(hass, _Entry(), vin, params))

    if expected_ceiling is None:
        assert reason is None
    else:
        assert reason and str(expected_ceiling) in reason


def test_solar_start_rechecks_target_before_tesla_dispatch(monkeypatch):
    vin = "5YJTEST0000000001"
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        enabled_target_soc=lambda vehicle: 70 if vehicle == vin else None,
    )
    _install_solar_surplus_runtime_stubs(monkeypatch, {}, ev_soc=70)
    params = {"charger_type": "tesla", "owner_mode": "solar_surplus", "vehicle_vin": vin}
    assert asyncio.run(actions._action_start_ev_charging(hass, _Entry(), params)) is False
    assert not hass.services.calls


def test_solar_surplus_reads_only_the_requested_teslas_charge_limit():
    vin = "5YJTEST0000000001"
    other_vin = "5YJTEST0000000002"
    this_limit = "number.blue_car_charge_limit"
    other_limit = "number.red_car_charge_limit"
    hass = _Hass([_State(other_limit, "50"), _State(this_limit, "85")])
    _install_native_ha_writer(hass, vin, this_limit)
    _install_native_ha_writer(hass, other_vin, other_limit)

    assert asyncio.run(actions._solar_surplus_tesla_charge_limit(hass, _Entry(), vin)) == 85
    hass.states._states[this_limit].state = "unavailable"
    assert asyncio.run(actions._solar_surplus_tesla_charge_limit(hass, _Entry(), vin)) is None


@pytest.mark.parametrize("charging_started", [False, True], ids=["waiting", "charging"])
def test_owned_solar_at_target_cannot_restart_or_notify(monkeypatch, charging_started):
    vin = "5YJTEST0000000001"
    hass = _Hass([_State("sensor.parked_ev_charging_state", "stopped")])
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        enabled_target_soc=lambda vehicle_id: 70 if vehicle_id == vin else None,
    )
    state = _solar_surplus_state(current_amps=6 if charging_started else 0)
    state.update(charging_started=charging_started,
                 high_surplus_start=datetime.now() - timedelta(minutes=5))
    state["params"].update(owner_mode="solar_surplus", vehicle_vin=vin,
                           tesla_charging_state_entity="sensor.parked_ev_charging_state")
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})
    _install_solar_surplus_runtime_stubs(
        monkeypatch, {"battery_soc": 100, "grid_power": -3000, "battery_power": 0,
                      "solar_power": 4000, "load_power": 1000}, ev_soc=70,
    )
    stop = AsyncMock(return_value=True)
    start = AsyncMock(return_value=True)
    notify = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_send_expo_push", notify)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin))

    stop.assert_awaited_once()
    assert stop.await_args.args[2]["vehicle_id"] == vin
    if charging_started:
        assert stop.await_args.args[2]["stop_charging"] is True
    start.assert_not_awaited()
    notify.assert_not_awaited()


def _held_solar_session_with_unknown_soc(monkeypatch, charging_state="stopped", **state_overrides):
    """A Solar Surplus session PowerSync already stopped, whose SoC then went unknown.

    Field case (2026-11-25 21:55): the car had been stopped at 0 A by the
    controller for hours, was asleep, and its bridge reported Stopped/0 kW.
    A transient cloud dropout made the SoC unavailable for one cycle.
    """
    vin = "5YJTEST0000000001"
    charging_entity = "sensor.parked_ev_charging"
    hass = _Hass([_State(charging_entity, charging_state)])
    _install_native_ha_writer(hass, vin, charging_entity)
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        enabled_target_soc=lambda vehicle_id: 70 if vehicle_id == vin else None,
    )
    stopped_at = datetime.now().astimezone() - timedelta(hours=3)
    state = _solar_surplus_state(current_amps=0)
    state.update(
        charging_started=False,
        last_start_command_at=stopped_at - timedelta(hours=4),
        last_stop_command_at=stopped_at,
    )
    state.update(state_overrides)
    state["params"].update(owner_mode="solar_surplus", vehicle_vin=vin)
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})
    set_amps = _install_solar_surplus_runtime_stubs(
        monkeypatch, {"battery_soc": 40, "grid_power": 500, "battery_power": 0,
                      "solar_power": 0, "load_power": 500}, ev_soc=None,
    )
    monkeypatch.setattr(actions, "_solar_surplus_tesla_charge_limit",
                        AsyncMock(return_value=None))
    stop = AsyncMock(return_value=True)
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    return hass, vin, state, stop, start, set_amps


def test_unknown_soc_does_not_stop_a_solar_session_already_held_at_zero(monkeypatch):
    """An unreadable SoC must not send a Stop to a car PowerSync already stopped.

    A Stop to a sleeping Tesla cannot be confirmed, and the unconfirmed BLE
    Stop is retained as recovery history that blocks every later command,
    including the next free-grid Smart Schedule window.
    """
    hass, vin, state, stop, start, set_amps = _held_solar_session_with_unknown_soc(monkeypatch)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin))

    stop.assert_not_awaited()
    start.assert_not_awaited()
    assert set_amps == []
    assert actions._dynamic_ev_state["entry-1"][vin] is state
    assert state["active"] is True
    assert "battery level unavailable" in state["reason"]


@pytest.mark.parametrize(
    "charging_state, overrides",
    [
        ("charging", {}),
        ("stopped", {"current_amps": 6, "target_amps": 6, "charging_started": True}),
        ("stopped", {"stop_outcome": {"status": "unconfirmed"}}),
        ("stopped", {"last_start_command_at": datetime.now().astimezone()}),
        ("stopped", {"transport_recovery_pending": True}),
        ("unavailable", {}),
    ],
    ids=[
        "observed-charging", "commanded-current", "stop-unconfirmed",
        "start-after-stop", "transport-recovery", "no-charge-state",
    ],
)
def test_unknown_soc_still_stops_when_the_car_may_be_charging(monkeypatch, charging_state, overrides):
    hass, vin, state, stop, start, _set_amps = _held_solar_session_with_unknown_soc(
        monkeypatch, charging_state=charging_state, **overrides,
    )

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin))

    if overrides.get("current_amps"):
        # Phase 2: a session PowerSync is actively charging rides out a short
        # gap in the car's level, then stops if it is still unknown.
        stop.assert_not_awaited()
        from power_sync.automations import stale_data
        state["_missing_data_since"]["ev_soc"] -= stale_data.STALE_DATA_GRACE_SECONDS
        asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin))

    stop.assert_awaited_once()
    params = stop.await_args.args[2]
    assert params["vehicle_id"] == vin
    assert params["stop_charging"] is True
    assert params["stop_reason"].startswith("EV battery level unavailable")
    start.assert_not_awaited()


@pytest.mark.parametrize(
    "scenario, handoff, expect_physical_stop",
    [
        ("confirmed_stop", "smart_schedule", False),
        ("confirmed_stop", "boost", False),
        ("confirmed_stop", None, True),
        ("never_started", "smart_schedule", True),
        ("start_after_stop", "smart_schedule", True),
        ("observed_charging", "smart_schedule", True),
        ("positive_current", "smart_schedule", True),
        ("no_charge_state", "smart_schedule", True),
    ],
)
def test_handoff_skips_redundant_stop_only_after_our_confirmed_stop(
    monkeypatch, scenario, handoff, expect_physical_stop,
):
    """Smart Schedule taking over a Solar session we already stopped sends no Stop.

    Field case: the next Start was refused for hours because an unconfirmed
    BLE Stop to the sleeping car had been retained as recovery history.
    """
    from power_sync import tesla_ev_recovery
    from power_sync.automations import ev_ownership

    vehicle_id = "LRW3F7FS1NC484342"
    charging_entity = "sensor.test_tesla_charging"
    current_entity = "sensor.test_tesla_charger_current"
    entry = _Entry()
    states = [_State(current_entity, "5" if scenario == "positive_current" else "0")]
    if scenario != "no_charge_state":
        states.append(_State(
            charging_entity, "charging" if scenario == "observed_charging" else "stopped",
        ))
    hass = _Hass(states)
    _install_native_ha_writer(hass, vehicle_id, charging_entity, current_entity)
    stopped_at = datetime.now().astimezone() - timedelta(hours=3)
    cancel_timer = Mock()
    state = {
        "active": True, "current_amps": 0, "target_amps": 0, "charging_started": False,
        "cancel_timer": cancel_timer,
        "params": {
            "owner_mode": "solar_surplus", "dynamic_mode": "solar_surplus",
            "charger_type": "tesla", "vehicle_vin": vehicle_id, "notify_on_complete": False,
        },
    }
    if scenario != "never_started":
        state["last_start_command_at"] = stopped_at - timedelta(hours=4)
        state["last_stop_command_at"] = stopped_at
    if scenario == "start_after_stop":
        state["last_start_command_at"] = stopped_at + timedelta(minutes=1)
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {vehicle_id: state})
    ev_ownership.claim_ev_ownership(hass, entry, vehicle_id, owner_mode="solar_surplus")
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vehicle_id)
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(return_value=None))
    monkeypatch.setattr(tesla_ev_recovery, "ev_recovery_status",
                        Mock(return_value={"recovery_required": False}))
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", AsyncMock(return_value=None))
    physical_stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    params = {
        "vehicle_id": vehicle_id, "_physical_stop_report": {},
        "_preserve_quick_control_obligation": True,
        "_expected_state": state, "_expected_lease": lease,
    }
    if handoff is not None:
        params["_waiting_solar_handoff"] = handoff

    assert asyncio.run(actions._action_stop_ev_charging_dynamic(hass, entry, params)) is True

    assert vehicle_id not in actions._dynamic_ev_state.get(entry.entry_id, {})
    assert vehicle_id not in ev_ownership.get_ev_ownerships(hass, entry)
    cancel_timer.assert_called_once_with()
    if expect_physical_stop:
        physical_stop.assert_awaited_once()
        assert physical_stop.await_args.args[2]["vehicle_vin"] == vehicle_id
    else:
        physical_stop.assert_not_awaited()


def _charging_smart_schedule_session_for_boost(monkeypatch, *, physically_charging=True,
                                               charging_started=True, owner_mode="smart_schedule_solar_surplus"):
    """A Smart Schedule solar session that is charging a Tesla when Boost is pressed."""
    from power_sync import tesla_ev_recovery
    from power_sync.automations import ev_ownership

    vehicle_id = "5YJTEST0000000202"
    charging_entity = "sensor.test_tesla_charging"
    current_entity = "sensor.test_tesla_charger_current"
    entry = _Entry()
    hass = _Hass([
        _State(charging_entity, "charging" if physically_charging else "stopped"),
        _State(current_entity, "16" if physically_charging else "0"),
    ])
    _install_native_ha_writer(hass, vehicle_id, charging_entity, current_entity)
    cancel_timer = Mock()
    dynamic_mode = "solar_surplus" if "solar_surplus" in owner_mode else "battery_target"
    state = {
        "active": True, "current_amps": 16 if charging_started else 0,
        "target_amps": 16 if charging_started else 0,
        "charging_started": charging_started, "cancel_timer": cancel_timer,
        "params": {
            "owner_mode": owner_mode, "dynamic_mode": dynamic_mode,
            "charger_type": "tesla", "vehicle_vin": vehicle_id, "notify_on_complete": False,
        },
    }
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {vehicle_id: state})
    ev_ownership.claim_ev_ownership(hass, entry, vehicle_id, owner_mode=owner_mode)
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(return_value=None))
    monkeypatch.setattr(tesla_ev_recovery, "ev_recovery_status",
                        Mock(return_value={"recovery_required": False}))
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_resolve_tesla_charge_current_entity", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_resolve_tesla_active_charger_capability", AsyncMock(return_value={
        "association_known": True, "capability_known": True, "max_charge_amps": 32,
        "max_charge_amps_source": "active_charger", "voltage": 230, "phases": 1,
    }))
    monkeypatch.setattr(actions, "async_track_time_interval", lambda *_args, **_kwargs: lambda: None)
    physical_stop = AsyncMock(return_value=True)
    physical_start = AsyncMock(return_value=True)
    set_amps = []

    async def record_amps(_hass, _entry, vid, amps, _params):
        set_amps.append((vid, amps))
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    monkeypatch.setattr(actions, "_action_start_ev_charging", physical_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", record_amps)
    return hass, entry, vehicle_id, state, physical_stop, physical_start, set_amps


def _boost_params(vehicle_id, *, user_initiated=True):
    params = {
        "vehicle_vin": vehicle_id, "charger_type": "tesla",
        "dynamic_mode": "battery_target", "owner_mode": "boost",
        "fixed_charge_amps": 32, "start_amps": 32, "max_charge_amps": 32,
        "phase_requested_amps": 32, "phase_load_management_required": True,
    }
    if user_initiated:
        params["_user_initiated"] = True
    return params


@pytest.mark.parametrize("owner_mode", ["smart_schedule_solar_surplus", "smart_schedule", "solar_surplus"])
def test_boost_adopts_a_charging_powersync_session_without_stopping_the_car(monkeypatch, owner_mode):
    """Live 2026-11-26 15:36: Boost on a car Smart Schedule was charging stopped it.

    The takeover teardown sent a physical Stop. That unconfirmed BLE Stop held
    the bridge, the Boost Start was refused, and the car was left stopped with
    the Boost lost. Boost must keep the running charge and raise it to 32A.
    """
    from power_sync.automations import ev_ownership

    hass, entry, vin, old_state, stop, start, set_amps = (
        _charging_smart_schedule_session_for_boost(monkeypatch, owner_mode=owner_mode))

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _boost_params(vin))) is True

    stop.assert_not_awaited()
    start.assert_not_awaited()
    state = actions._dynamic_ev_state[entry.entry_id][vin]
    if old_state["params"]["dynamic_mode"] == "solar_surplus":
        # A different controller replaces the solar session and applies 32A.
        assert set_amps == [(vin, 32)]
        old_state["cancel_timer"].assert_called_once_with()
        assert state is not old_state
    else:
        # The same battery-target controller is refreshed in place.
        assert state is old_state
    assert state["params"]["owner_mode"] == "boost"
    assert state["charging_started"] is True
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
    assert lease["owner_mode"] == "boost"


@pytest.mark.parametrize(
    "scenario",
    ["car_not_charging", "session_not_started", "automated_takeover"],
)
def test_boost_keeps_the_stop_then_start_takeover_without_proof_of_charging(monkeypatch, scenario):
    """Adoption needs a user Boost, a started session and live charging evidence."""
    hass, entry, vin, _old_state, stop, start, _set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch,
            physically_charging=scenario != "car_not_charging",
            charging_started=scenario != "session_not_started",
        ))

    result = asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, {
            **_boost_params(vin, user_initiated=scenario != "automated_takeover"),
            "allow_ownership_takeover": scenario == "automated_takeover",
        }))

    assert result is True
    stop.assert_awaited_once()
    assert stop.await_args.args[2]["vehicle_vin"] == vin
    start.assert_awaited_once()


def test_stop_waiting_behind_a_boost_start_leaves_the_boost_running(monkeypatch):
    """Live 2026-12-05 07:42: a Boost on W3RT1E was stopped 3 s after it started.

    Smart Schedule checked ownership and queued its "Waiting for 12:00" stop
    while the Boost start held the EV control lock. The Boost then claimed the
    car; the queued stop ran next, tore down the Boost session and stopped the
    car. Once the stop holds the lock it must check ownership again.
    """
    from power_sync import teslemetry_solar
    from power_sync.automations import ev_ownership

    hass, entry, vin, _old_state, stop, start, _set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch, physically_charging=False, charging_started=False))

    def smart_schedule_may_stop():
        _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
        return lease is None or ev_ownership.owner_family(lease["owner_mode"]) == "smart_schedule"

    async def scenario():
        gate = await teslemetry_solar.ownership(hass, entry.entry_id)
        await gate.lock.acquire()
        await gate.load()
        gate.owner = asyncio.current_task()
        try:
            # Smart Schedule's own check passes, then its stop queues on the lock.
            assert smart_schedule_may_stop()
            queued_stop = asyncio.create_task(actions._action_stop_ev_charging_dynamic(
                hass, entry, {
                    "vehicle_vin": vin, "vehicle_id": vin, "charger_type": "tesla",
                    "owner_mode": "smart_schedule", "stop_reason": "Waiting for 12:00",
                    "_ownership_recheck": smart_schedule_may_stop,
                }))
            for _ in range(5):
                await asyncio.sleep(0)
            assert not queued_stop.done()
            # The Boost start runs under the lock: takeover Stop, Start, claim.
            assert await actions._action_start_ev_charging_dynamic(
                hass, entry, _boost_params(vin)) is True
        finally:
            gate.owner = None
            gate.lock.release()
        return await queued_stop

    assert asyncio.run(scenario()) is False

    stop.assert_awaited_once()  # only the Boost's own takeover Stop
    start.assert_awaited_once()
    state = actions._dynamic_ev_state[entry.entry_id][vin]
    assert state["active"] is True
    assert state["params"]["owner_mode"] == "boost"
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
    assert lease["owner_mode"] == "boost"


def test_solar_surplus_completion_handoff_notifies_only_for_eligible_accepted_vehicle(monkeypatch):
    vin_done = "5YJTEST0000000001"
    vin_capped = "5YJTEST0000000002"
    vin_denied = "5YJTEST0000000003"
    vin_ready = "5YJTEST0000000004"
    vehicles = [
        {"vin": vin_done, "name": "Finished"},
        {"vin": vin_capped, "name": "At target"},
        {"vin": vin_denied, "name": "Busy"},
        {"vin": vin_ready, "name": "Ready"},
    ]
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        enabled_target_soc=lambda vehicle_id: 70 if vehicle_id == vin_capped else None,
    )
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.discover_all_tesla_vehicles = AsyncMock(return_value=vehicles)
    planner.is_ev_plugged_in = AsyncMock(return_value=True)
    planner.get_ev_battery_level = AsyncMock(
        side_effect=lambda _hass, _entry, vin: 70 if vin == vin_capped else 40,
    )
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", planner)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", AsyncMock(return_value=True))
    start = AsyncMock(side_effect=lambda _hass, _entry, params, context: params["vehicle_vin"] == vin_ready)
    notify = AsyncMock()
    monkeypatch.setattr(actions, "_action_start_ev_charging_dynamic", start)
    monkeypatch.setattr(actions, "_send_expo_push", notify)
    params = {"owner_mode": "solar_surplus", "dynamic_mode": "solar_surplus",
              "vehicle_vin": vin_done, "charger_type": "tesla"}

    asyncio.run(actions._solar_surplus_switch_to_next_vehicle(hass, _Entry(), "entry-1", vin_done, params))

    assert [call.args[2]["vehicle_vin"] for call in start.await_args_list] == [vin_denied, vin_ready]
    messages = [call.args[2] for call in notify.await_args_list]
    assert len(messages) == 2
    assert "charge complete" in messages[0]
    assert "Ready" in messages[1]


def test_solar_surplus_completion_notice_is_sent_once_per_completion(monkeypatch):
    vin_done = "5YJTEST0000000001"
    hass = _Hass([])
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.discover_all_tesla_vehicles = AsyncMock(return_value=[{"vin": vin_done, "name": "TESSY"}])
    planner.is_ev_plugged_in = AsyncMock(return_value=True)
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", planner)
    stop = AsyncMock(return_value=True)
    notify = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    monkeypatch.setattr(actions, "_send_expo_push", notify)
    params = {"owner_mode": "solar_surplus", "dynamic_mode": "solar_surplus",
              "vehicle_vin": vin_done, "charger_type": "tesla"}

    for _ in range(3):
        asyncio.run(actions._solar_surplus_switch_to_next_vehicle(hass, _Entry(), "entry-1", vin_done, params))

    assert stop.await_count == 3
    assert notify.await_count == 1
    assert "charge complete" in notify.await_args_list[0].args[2]

    # A later accepted charge makes the next completion notify again.
    actions._clear_charge_complete_notice("entry-1", vin_done)
    asyncio.run(actions._solar_surplus_switch_to_next_vehicle(hass, _Entry(), "entry-1", vin_done, params))
    assert notify.await_count == 2


def test_solar_surplus_dynamic_start_blocks_tesla_reporting_charge_complete(monkeypatch):
    vin = "5YJTEST0000000001"
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    ev_planner.is_ev_plugged_in = AsyncMock(return_value=True)
    # One percent under the limit: the SOC check alone would let it start.
    ev_planner.get_ev_battery_level = AsyncMock(return_value=79.0)
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", ev_planner)
    monkeypatch.setattr(actions, "_solar_surplus_tesla_charge_limit", AsyncMock(return_value=80))
    complete = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", complete)
    hass = _Hass([])

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": vin,
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    complete.assert_awaited()
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"][vin]
    assert last_command["command"] == "start_solar_surplus"
    assert last_command["reason"] == "Tesla reports charge complete"


def test_solar_surplus_dynamic_start_blocks_unplugged_ev(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def unplugged(*args, **kwargs):
        return False

    async def ev_soc(*args, **kwargs):
        return 50.0

    ev_planner.is_ev_plugged_in = unplugged
    ev_planner.get_ev_battery_level = ev_soc
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )
    hass = _Hass([])
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is False
    assert actions._dynamic_ev_state == {}
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["VIN123"]
    assert last_command["command"] == "start_solar_surplus"
    assert last_command["success"] is False
    assert last_command["reason"] == "vehicle is not plugged in"


def test_solar_surplus_active_default_session_debounces_resolved_vin_unplug(
    monkeypatch,
):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def unplugged(*args, **kwargs):
        return False

    async def ev_soc(*args, **kwargs):
        return 50.0

    ev_planner.is_ev_plugged_in = unplugged
    ev_planner.get_ev_battery_level = ev_soc
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )
    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        actions.DEFAULT_VEHICLE_ID: {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
            },
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is True
    assert set(actions._dynamic_ev_state["entry-1"]) == {
        actions.DEFAULT_VEHICLE_ID
    }


def test_dynamic_session_refreshes_optimizer_limit_and_keeps_home_power_limit(monkeypatch):
    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 0,
            "solar_power": 0,
            "load_power": 0,
            "ev_power": 0,
            "battery_soc": 100,
        }

    async def fake_start(*args, **kwargs):
        return True

    async def fake_set_vehicle_amps(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "phase_type": "single",
                "max_grid_import_amps": 80,
                "default_voltage": 240,
            }
        }
    )
    config = SimpleNamespace(max_grid_import_w=13000)
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=config
    )
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is True
    params = actions._dynamic_ev_state["entry-1"]["VIN123"]["params"]
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, _Entry(), params)) == 13.0
    config.max_grid_import_w = None
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, _Entry(), params)) == 19.2
    config.max_grid_import_w = 10000
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, _Entry(), params)) == 10.0


def test_dynamic_single_smart_schedule_start_waits_for_site_headroom(monkeypatch):
    """A first Smart Schedule EV must not worsen an existing site-cap breach."""
    start_calls: list[int | None] = []
    set_amps_calls: list[int] = []

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -15000,
            "grid_power": 13590,
            "solar_power": 7100,
            "load_power": 5690,
            "ev_power": 0,
            "battery_soc": 78,
        }

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params.get("amps"))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            _Hass([]),
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 16,
                "voltage": 240,
                "phases": 3,
            },
            context=None,
        )
    )

    assert result is False
    assert start_calls == []
    assert set_amps_calls == []
    assert actions._dynamic_ev_state == {}


def test_dynamic_single_smart_schedule_start_uses_safe_site_headroom(monkeypatch):
    """The first Tesla command must use the live site budget, not charger max."""
    command_order: list[tuple[str, int | None]] = []

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -15000,
            "grid_power": 13590,
            "solar_power": 7100,
            "load_power": 5690,
            "ev_power": 0,
            "battery_soc": 78,
        }

    async def fake_start(hass, config_entry, params, context=None):
        command_order.append(("start", params.get("amps")))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        command_order.append(("set_amps", amps))
        return True

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            _Hass([]),
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 20,
                "min_charge_amps": 5,
                "max_charge_amps": 16,
                "voltage": 240,
                "phases": 3,
            },
            context=None,
        )
    )

    assert result is True
    assert command_order == [("set_amps", 8), ("start", 8)]
    state = actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]
    assert state["current_amps"] == 8
    assert state["params"]["max_grid_import_kw"] == 20


def test_dynamic_single_smart_schedule_start_uses_measured_battery_taper_headroom(
    monkeypatch,
):
    """A taper below 95% must not strand proven site import headroom."""
    command_order: list[tuple[str, int | None]] = []

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": -9700,
            "grid_power": 10800,
            "solar_power": 1100,
            "load_power": 2200,
            "ev_power": 0,
            "battery_soc": 82,
        }

    async def fake_start(hass, config_entry, params, context=None):
        command_order.append(("start", params.get("amps")))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        command_order.append(("set_amps", amps))
        return True

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            _Hass([]),
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 14.7,
                "max_grid_import_kw": 16,
                "min_charge_amps": 5,
                "max_charge_amps": 15,
                "voltage": 230,
                "phases": 1,
            },
            context=None,
        )
    )

    assert result is True
    assert command_order == [("set_amps", 15), ("start", 15)]
    state = actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]
    assert state["current_amps"] == 15
    assert state["_battery_acceptance_learner"]["candidate_kw"] == 9.7
    assert state["_battery_acceptance_learner"]["candidate_samples"] == 1


def test_dynamic_single_smart_schedule_start_waits_for_live_site_status(monkeypatch):
    """Missing live telemetry must not permit an unbounded first Tesla start."""
    start_calls: list[bool] = []
    set_amps_calls: list[int] = []

    async def missing_live_status(*args, **kwargs):
        return None

    async def fake_start(*args, **kwargs):
        start_calls.append(True)
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_get_tesla_live_status", missing_live_status)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            _Hass([]),
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 20,
                "min_charge_amps": 5,
                "max_charge_amps": 16,
                "voltage": 240,
                "phases": 3,
            },
            context=None,
        )
    )

    assert result is False
    assert start_calls == []
    assert set_amps_calls == []
    assert actions._dynamic_ev_state == {}


def test_dynamic_single_smart_schedule_start_rejects_unusable_coordinator(monkeypatch):
    """Missing, failed, or stale cached telemetry must not authorize a start."""
    start_calls: list[bool] = []
    set_amps_calls: list[int] = []
    now = datetime(2026, 7, 31, 1, 30)

    async def fake_start(*args, **kwargs):
        start_calls.append(True)
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)

    complete_data = {
        "grid_power": 1.0,
        "solar_power": 7.0,
        "battery_power": -5.0,
        "load_power": 3.0,
        "battery_level": 78,
        "telemetry_ready": True,
    }
    cases = (
        SimpleNamespace(
            data={key: value for key, value in complete_data.items() if key != "grid_power"},
            last_update_success=True,
        ),
        SimpleNamespace(
            data=complete_data,
            last_update_success=True,
        ),
        SimpleNamespace(
            data=complete_data,
            last_update_success=False,
        ),
        SimpleNamespace(
            data=complete_data,
            last_update_success=True,
            last_update_success_time=now - timedelta(minutes=5),
            update_interval=timedelta(seconds=30),
        ),
    )

    for coordinator in cases:
        hass = _Hass([])
        hass.data["power_sync"]["entry-1"]["sungrow_coordinator"] = coordinator
        actions._dynamic_ev_state.clear()
        result = asyncio.run(
            actions._action_start_ev_charging_dynamic(
                hass,
                _Entry(),
                {
                    "vehicle_vin": "ble_tesla_yf88",
                    "dynamic_mode": "battery_target",
                    "owner_mode": "smart_schedule",
                    "charger_type": "tesla",
                    "target_battery_charge_kw": 15,
                    "max_grid_import_kw": 20,
                    "min_charge_amps": 5,
                    "max_charge_amps": 16,
                    "voltage": 240,
                    "phases": 3,
                },
                context=None,
            )
        )

        assert result is False
        assert actions._dynamic_ev_state == {}

    assert start_calls == []
    assert set_amps_calls == []


def test_dynamic_single_smart_schedule_start_refreshes_coordinator(monkeypatch):
    """A production-shaped coordinator must refresh before the first write."""
    command_order: list[tuple[str, int | None]] = []

    class Coordinator:
        data = {
            "grid_power": 13.59,
            "solar_power": 7.1,
            "battery_power": -15.0,
            "load_power": 5.69,
            "battery_level": 78,
            "telemetry_ready": True,
        }
        last_update_success = True
        update_interval = timedelta(seconds=30)

        def __init__(self):
            self.refresh_calls = 0

        async def async_refresh(self):
            self.refresh_calls += 1

    async def fake_start(hass, config_entry, params, context=None):
        command_order.append(("start", params.get("amps")))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        command_order.append(("set_amps", amps))
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    coordinator = Coordinator()
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = coordinator
    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 20,
                "min_charge_amps": 5,
                "max_charge_amps": 16,
                "voltage": 240,
                "phases": 3,
            },
            context=None,
        )
    )

    assert result is True
    assert coordinator.refresh_calls == 1
    assert command_order == [("set_amps", 8), ("start", 8)]


def test_dynamic_smart_schedule_start_keeps_lp_zero_owned_but_stopped(monkeypatch):
    start_calls: list[str | None] = []
    set_amps_calls: list[int] = []

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params.get("vehicle_vin"))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: 0.0,
    )

    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 20,
                "min_charge_amps": 5,
                "max_charge_amps": 16,
                "voltage": 230,
                "phases": 1,
            },
            context=None,
        )
    )

    assert result is True
    assert start_calls == []
    assert set_amps_calls == []
    state = actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]
    assert state["active"] is True
    assert state["charging_started"] is False
    assert state["current_amps"] == 0
    assert state["ownership"]["owner_mode"] == "smart_schedule"


def test_dynamic_smart_schedule_lp_zero_reconciles_fresh_physical_current(
    monkeypatch,
):
    """A deferred LP zero must not hide an already-charging owned Tesla."""
    start_calls: list[str | None] = []
    set_amps_calls: list[int] = []

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params.get("vehicle_vin"))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def observed_current(*args, **kwargs):
        return 32.0

    async def live_status(*args, **kwargs):
        return {
            "battery_power": -9000,
            "grid_power": 16000,
            "solar_power": 0,
            "load_power": 23360,
            "ev_power": 7360,
            "battery_soc": 50,
        }

    async def not_unplugged(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: 0.0,
    )
    monkeypatch.setattr(
        actions,
        "_observed_owned_charge_amps",
        observed_current,
    )
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        not_unplugged,
    )

    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 20,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
            },
            context=None,
        )
    )

    assert result is True
    assert start_calls == []
    assert set_amps_calls == []
    state = actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]
    assert state["active"] is True
    assert state["charging_started"] is True
    assert state["current_amps"] == 32
    assert state["target_amps"] == 32
    assert state["ownership"]["owner_mode"] == "smart_schedule"
    assert state["ownership"]["last_commanded_amps"] == 0

    asyncio.run(
        actions._dynamic_ev_update(
            hass,
            _Entry(),
            "entry-1",
            "ble_tesla_yf88",
        )
    )

    assert set_amps_calls == [0]
    assert state["current_amps"] == 0
    assert state["target_amps"] == 0


def test_dynamic_smart_schedule_free_grid_ignores_conflicting_lp_zero(
    monkeypatch,
):
    """A live free-price admission must not be stopped by a stale LP zero."""
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def observed_current(*args, **kwargs):
        return 32.0

    async def live_status(*args, **kwargs):
        return {
            "battery_power": -1000,
            "grid_power": 8500,
            "solar_power": 0,
            "load_power": 8500,
            "ev_power": 7360,
            "battery_soc": 99,
        }

    async def not_unplugged(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: 0.0,
    )
    monkeypatch.setattr(actions, "_observed_owned_charge_amps", observed_current)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(
        actions,
        "_refresh_dynamic_tesla_charger_capability",
        keep_capability,
    )
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        not_unplugged,
    )

    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    actions._smart_schedule_effective_authorizations.clear()
    vehicle_vin = "5YJTEST00000000F1"
    actions.record_smart_schedule_effective_authorization(
        _Entry(),
        vehicle_vin,
        allowed=True,
        source="grid_free",
    )
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_vin: {
            "active": True,
            "charging_started": True,
            "current_amps": 32,
            "target_amps": 32,
            "params": {
                "vehicle_vin": vehicle_vin,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 20,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    asyncio.run(
        actions._dynamic_ev_update(
            hass,
            _Entry(),
            "entry-1",
            vehicle_vin,
        )
    )

    assert set_amps_calls == []
    state = actions._dynamic_ev_state["entry-1"][vehicle_vin]
    assert state["current_amps"] == 32
    assert state["target_amps"] == 32


def test_free_grid_authorization_is_exact_vehicle_and_fresh(monkeypatch):
    first_vin = "5YJTEST00000000F1"
    second_vin = "5YJTEST00000000F2"
    now = 1000.0
    monkeypatch.setattr(actions.time, "monotonic", lambda: now)
    actions._smart_schedule_effective_authorizations.clear()

    actions.record_smart_schedule_effective_authorization(
        _Entry(),
        first_vin,
        allowed=True,
        source="grid_free",
    )

    assert actions._smart_schedule_overrides_optimizer_zero(
        _Entry(), first_vin
    )
    assert not actions._smart_schedule_overrides_optimizer_zero(
        _Entry(), second_vin
    )

    now += actions._SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS + 1
    assert not actions._smart_schedule_overrides_optimizer_zero(
        _Entry(), first_vin
    )


@pytest.mark.parametrize("must_reach, allowed, source, expected", [
    (True, True, "grid_peak", True),
    (True, True, "solar_surplus", False),
    (True, False, "grid_peak", False),
    (False, True, "grid_peak", False),
])
def test_only_a_must_reach_grid_decision_outranks_a_planned_zero(
    must_reach, allowed, source, expected,
):
    vin = "5YJTEST00000000F1"
    actions._smart_schedule_effective_authorizations.clear()
    actions.record_smart_schedule_effective_authorization(
        _Entry(), vin, allowed=allowed, source=source, must_reach=must_reach,
    )
    assert actions._smart_schedule_overrides_optimizer_zero(_Entry(), vin) is expected


def test_dynamic_start_defers_second_battery_target_vehicle(monkeypatch):
    """A second Smart Schedule must wait for aggregate site allocation."""
    start_calls: list[str | None] = []
    set_amps_calls: list[tuple[str, int]] = []

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params.get("vehicle_vin"))
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps))
        return True

    pushes: list[str] = []

    async def fake_push(hass, title, message, **kwargs):
        pushes.append(message)

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_send_expo_push", fake_push)

    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ble_tesla_flinn": {
            "active": True,
            "current_amps": 6,
            "target_amps": 6,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": "ble_tesla_flinn",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
            context=None,
        )
    )

    assert result is True
    assert start_calls == []
    assert set_amps_calls == []
    state = actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]
    assert state["current_amps"] == 0
    assert state["charging_started"] is False
    # Ticket 231: a car held at 0 A must not be announced as started.
    assert pushes == []


def test_dynamic_start_does_not_defer_no_grid_import_vehicle(monkeypatch):
    """No Grid Import retains its existing immediate-start behavior."""
    start_calls: list[str | None] = []

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append(params.get("vehicle_vin"))
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)

    hass = _Hass([])
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ble_tesla_flinn": {
            "active": True,
            "current_amps": 6,
            "target_amps": 6,
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": "ble_tesla_flinn",
                "no_grid_import": True,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ble_tesla_yf88",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "target_battery_charge_kw": 15,
                "max_grid_import_kw": 12.5,
                "no_grid_import": True,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "voltage": 230,
                "phases": 3,
            },
            context=None,
        )
    )

    assert result is True
    assert start_calls == ["ble_tesla_yf88"]
    state = actions._dynamic_ev_state["entry-1"]["ble_tesla_yf88"]
    assert state["current_amps"] > 0
    assert state["charging_started"] is True


def test_dynamic_start_prefers_tesla_site_meter_limit_over_home_power(monkeypatch):
    async def refresh_site():
        return None

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 0,
            "solar_power": 0,
            "load_power": 0,
            "ev_power": 0,
            "battery_soc": 100,
        }

    async def fake_start(*args, **kwargs):
        return True

    async def fake_set_vehicle_amps(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "phase_type": "single",
                "max_grid_import_amps": 80,
                "default_voltage": 240,
            }
        }
    )
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = SimpleNamespace(
        _site_info_cache={"max_site_meter_power_ac": 16.1},
        data={
            "battery_power": 0,
            "grid_power": 0,
            "solar_power": 0,
            "load_power": 0,
            "battery_level": 100,
        },
        last_update_success=True,
        async_refresh=refresh_site,
    )
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "VIN123",
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is True
    params = actions._dynamic_ev_state["entry-1"]["VIN123"]["params"]
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, _Entry(), params)) == 16.1

    hass.data["power_sync"]["entry-1"]["tesla_coordinator"]._site_info_cache = {}
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, _Entry(), params)) == 16.1


def test_dynamic_deadline_start_never_overrides_unknown_tesla_charger_cap(monkeypatch):
    vehicle_vin = "5YJTEST00000000C3"
    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return "number.car_charging_amps"

    async def fake_start(*args, **kwargs):
        return True

    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 5, "max": 5}),
    ])
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": vehicle_vin,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "max_charge_amps": 32,
                "fixed_charge_amps": 32,
                "allow_stale_entity_max_override": True,
            },
            context=None,
        )
    )

    assert result is True
    state = actions._dynamic_ev_state["entry-1"][vehicle_vin]
    assert state["current_amps"] == 5
    assert state["target_amps"] == 5
    assert state["params"]["max_charge_amps"] == 5
    assert state["params"]["allow_stale_entity_max_override"] is False
    assert set_amps_calls == [5]


def test_dynamic_session_history_records_vehicle_soc_at_start_and_stop(monkeypatch):
    vin = "5YJTEST00000000C3"
    hass = _Hass([])
    entry = _Entry()
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["live_status"] = {"battery_soc": 83}
    manager = SimpleNamespace(start_session=AsyncMock(return_value=SimpleNamespace(id="session")),
                              end_session=AsyncMock())
    module = types.ModuleType("power_sync.automations.ev_charging_session")
    module.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=runtime["live_status"]))
    monkeypatch.setattr(actions, "_get_dynamic_ev_battery_level", AsyncMock(return_value=0))
    monkeypatch.setattr(actions, "_action_start_ev_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_set_vehicle_amps", AsyncMock(return_value=True))

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, {"vehicle_vin": vin, "dynamic_mode": "battery_target",
                      "charger_type": "tesla", "fixed_charge_amps": 10},
    ))
    assert manager.start_session.await_args.kwargs["start_soc"] == 0
    monkeypatch.setattr(actions, "_get_dynamic_ev_battery_level", AsyncMock(return_value=65.0))
    assert asyncio.run(actions._action_stop_ev_charging_dynamic(
        hass, entry, {"vehicle_vin": vin, "stop_charging": False},
    ))
    assert manager.end_session.await_args.kwargs["end_soc"] == 65


def test_dynamic_deadline_start_uses_live_active_charger_cap(monkeypatch):
    vehicle_vin = "5YJTEST00000000C3"
    set_amps_calls: list[int] = []

    async def active_charger(*args, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 10,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
        }

    async def fake_start(*args, **kwargs):
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_charger,
    )
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            _Hass([]),
            _Entry(),
            {
                "vehicle_vin": vehicle_vin,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "max_charge_amps": 32,
                "fixed_charge_amps": 32,
            },
            context=None,
        )
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_vin]
    assert result is True
    assert set_amps_calls == [10]
    assert state["params"]["max_charge_amps"] == 10
    assert state["params"]["max_charge_amps_source"] == "active_charger"
    assert state["params"]["fixed_charge_amps"] == 10


def test_dynamic_deadline_start_preserves_exact_wall_connector_override(monkeypatch):
    """An exact Wall Connector association can command above stale BLE max."""
    vehicle_vin = "5YJTEST00000000C3"
    set_amps_calls: list[tuple[int, bool]] = []

    async def active_charger(*args, **kwargs):
        assert kwargs["configured_max_amps"] == 32
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_wall_connector_vehicle",
            "voltage": 240,
            "phases": 1,
            "allow_stale_entity_max_override": True,
            "prefer_vin_scoped_current_control": True,
        }

    async def fake_start(*args, **kwargs):
        return True

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(
            (amps, params["allow_stale_entity_max_override"])
        )
        return True

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_charger,
    )
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            _Hass([]),
            _Entry(),
            {
                "vehicle_vin": vehicle_vin,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "max_charge_amps": 32,
                "fixed_charge_amps": 32,
            },
            context=None,
        )
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_vin]
    assert result is True
    assert set_amps_calls == [(32, True)]
    assert state["params"]["configured_max_charge_amps"] == 32
    assert state["params"]["max_charge_amps"] == 32
    assert state["params"]["fixed_charge_amps"] == 32
    assert state["params"]["allow_stale_entity_max_override"] is True
    assert state["params"]["prefer_vin_scoped_current_control"] is True


def test_dynamic_session_follows_active_charger_cap_changes(monkeypatch):
    vehicle_vin = "5YJTEST00000000C3"
    set_amps_calls: list[int] = []
    charger_caps = iter((10, 32))

    async def active_charger(*args, **kwargs):
        max_charge_amps = next(charger_caps)
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": max_charge_amps,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
        }

    async def not_unplugged(*args, **kwargs):
        return False

    async def not_full(*args, **kwargs):
        return None

    async def no_live_status(*args, **kwargs):
        return None

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def home_location(*args, **kwargs):
        return "home"

    ev_planner.get_ev_location = home_location
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )
    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_charger,
    )
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        not_unplugged,
    )
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", not_full)
    monkeypatch.setattr(actions, "_get_tesla_live_status", no_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_vin: {
            "active": True,
            "current_amps": 32,
            "target_amps": 32,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_vin,
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "fixed_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
            },
        }
    }

    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_vin,
        )
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_vin]
    assert set_amps_calls == [10]
    assert state["current_amps"] == 10
    assert state["target_amps"] == 10
    assert state["params"]["fixed_charge_amps"] == 10
    assert state["params"]["requested_fixed_charge_amps"] == 32

    asyncio.run(
        actions._dynamic_ev_update(
            _Hass([]),
            _Entry(),
            "entry-1",
            vehicle_vin,
        )
    )

    assert set_amps_calls == [10, 32]
    assert state["current_amps"] == 32
    assert state["target_amps"] == 32
    assert state["params"]["fixed_charge_amps"] == 32


def test_scheduled_sigenergy_start_uses_fresh_site_headroom(monkeypatch):
    """A Scheduled Sigenergy start must not briefly exceed the site cap."""
    set_amps_calls: list[tuple[str, int, str]] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params["charger_type"]))
        return True

    async def fresh_live_status(*args, **kwargs):
        return {
            "battery_power": -7160,
            "grid_power": 7200,
            "solar_power": 0,
            "load_power": 40,
            "battery_soc": 78,
        }

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions, "_get_initial_smart_schedule_live_status", fresh_live_status
    )
    actions._dynamic_ev_state.clear()
    hass = _Hass([])

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": "sigenergy_charger",
                "vehicle_vin": "sigenergy_charger",
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "sigenergy",
                "target_battery_charge_kw": 7.16,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
            },
            context=None,
        )
    )

    assert result is True
    assert set_amps_calls == [("sigenergy_charger", 22, "sigenergy")]
    state = actions._dynamic_ev_state["entry-1"]["sigenergy_charger"]
    assert state["current_amps"] == 22
    assert state["params"]["target_battery_charge_kw"] == 7.16


def test_scheduled_sigenergy_start_uses_persisted_optimizer_import_limit(monkeypatch):
    """The configured optimizer cap, not the 12.5 kW fallback, governs EV headroom."""
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fresh_live_status(*args, **kwargs):
        return {
            "battery_power": -7160,
            "grid_power": 7200,
            "solar_power": 0,
            "load_power": 40,
            "battery_soc": 78,
        }

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions, "_get_initial_smart_schedule_live_status", fresh_live_status
    )
    actions._dynamic_ev_state.clear()

    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_grid_import_w=14900)
    )
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": "sigenergy_charger",
                "vehicle_vin": "sigenergy_charger",
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "sigenergy",
                "target_battery_charge_kw": 7.16,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
            },
            context=None,
        )
    )

    assert result is True
    assert set_amps_calls == [32]


def test_optimizer_import_limit_yields_to_lower_home_power_cap():
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "phase_type": "single",
                "max_grid_import_amps": 50,
                "default_voltage": 240,
            }
        }
    )

    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_grid_import_w=14900)
    )
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, _Entry())) == 12.0


@pytest.mark.parametrize('kind,expected', [('zero', 0.0), ('pending', 3.0), ('identity', 0.0)])
def test_dynamic_ev_import_resolver_keeps_recorded_hard_bounds(monkeypatch, kind, expected):
    native = importlib.import_module('power_sync.powerwall_local.native_site_limits')
    hass, entry = _Hass([]), _Entry()
    entry.data['tesla_energy_site_id'] = 'synthetic-site'
    identity = native.identity_for_entry(entry)
    record = {'identity': identity, 'operational': {'import_limit_w': 0 if kind == 'zero' else 7000}}
    if kind == 'pending':
        record['transaction'] = {'phase': 'recovery_required',
            'baseline': {'import_limit_w': {'supported': True, 'value_w': 7000}},
            'updates': {'site_info.max_site_meter_power_ac': 3}}
    if kind == 'identity':
        record['identity'] = {**identity, 'gateway': 'other-gateway'}
    hass.data['power_sync']['entry-1']['native_site_limits_state'] = record
    monkeypatch.setattr(actions, '_get_tesla_max_site_meter_power_kw', AsyncMock(return_value=None))
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_grid_import_w=14900)
    )
    assert asyncio.run(actions._resolve_max_grid_import_kw(hass, entry)) == expected


@pytest.mark.parametrize("force_max_rate", [False, True])
def test_smart_schedule_start_preserves_optimizer_import_limit(monkeypatch, force_max_rate):
    """Exercise the planner-to-action limit handoff, not just the resolver."""
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(ROOT / "optimization")]
    monkeypatch.setitem(sys.modules, "power_sync.optimization", optimization)
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions)
    monkeypatch.setattr(
        planner.dt_util, "now", lambda: SimpleNamespace(weekday=lambda: 0)
    )
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(
            max_charge_w=11000, max_discharge_w=11000, max_grid_import_w=13500
        )
    )
    monkeypatch.setattr(
        actions, "_get_tesla_max_site_meter_power_kw",
        AsyncMock(return_value=1000000.0),
    )
    limits = []

    async def start(hass, entry, params, context=None):
        limits.append(await actions._resolve_max_grid_import_kw(hass, entry, params))
        config = hass.data["power_sync"]["entry-1"]["optimization_coordinator"]._config
        config.max_grid_import_w = 0
        limits.append(await actions._resolve_max_grid_import_kw(hass, entry, params))
        config.max_grid_import_w = 10000
        limits.append(await actions._resolve_max_grid_import_kw(hass, entry, params))
        assert not params.get("fixed_charge_amps")
        assert params.get("reserve_battery_charge", True) is not force_max_rate
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging_dynamic", start)
    executor = object.__new__(planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = _Entry()
    executor._last_external_smart_schedule_stops = {}
    executor._resolve_vehicle_vin = lambda vehicle_id: None
    settings = planner.AutoScheduleSettings(
        enabled=True, vehicle_id="generic_ev", charger_type="generic"
    )
    state = planner.AutoScheduleState(vehicle_id="generic_ev")

    assert asyncio.run(executor._start_charging(
        "generic_ev", settings, state, "grid_offpeak", force_max_rate=force_max_rate
    )) is True
    assert limits == [13.5, 1000000.0, 10.0]


@pytest.mark.parametrize(
    ("explicit", "optimizer", "tesla", "expected"),
    [(1000000, 13.5, 1000000, 13.5), (10, 13.5, 1000000, 10),
     (20, 13.5, 12, 12), (20, None, 1000000, 15), (None, None, None, 15)],
)
def test_grid_import_constraints_cannot_be_widened(
    monkeypatch, explicit, optimizer, tesla, expected
):
    hass = _Hass([])
    monkeypatch.setattr(actions, "_get_tesla_max_site_meter_power_kw", AsyncMock(return_value=tesla))
    monkeypatch.setattr(actions, "_get_home_power_max_grid_import_kw", lambda *args: 15)
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(
            max_grid_import_w=optimizer * 1000 if optimizer is not None else None
        )
    )
    result = asyncio.run(actions._resolve_max_grid_import_kw(
        hass, _Entry(), {"max_grid_import_kw": explicit},
    ))
    assert result == expected


@pytest.mark.parametrize("charger_type", ["generic", "ocpp", "zaptec", "sigenergy", "ha_native"])
@pytest.mark.parametrize("live_grid_w, expected_amps", [(11500, 8), (13500, None), (None, None)])
def test_deadline_first_command_respects_site_headroom(monkeypatch, charger_type, live_grid_w, expected_amps):
    commands = []
    async def set_amps(hass, entry, vehicle_id, amps, params):
        commands.append(amps)
        return True
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_get_initial_smart_schedule_live_status", AsyncMock(return_value={
        "grid_power": live_grid_w, "battery_power": 0, "solar_power": 0, "battery_soc": 50,
    }))
    monkeypatch.setattr(actions, "_optimizer_planned_battery_charge_kw", lambda *args: 7.0)
    hass = _Hass([])
    result = asyncio.run(actions._action_start_ev_charging_dynamic(hass, _Entry(), {
        "vehicle_id": "deadline_ev", "charger_type": charger_type,
        "dynamic_mode": "battery_target", "owner_mode": "smart_schedule",
        "max_grid_import_kw": 13.5, "target_battery_charge_kw": 0,
        "reserve_battery_charge": False, "min_charge_amps": 6,
        "max_charge_amps": 32, "start_amps": 32, "voltage": 240, "phases": 1,
    }, context=None))
    assert commands == ([] if expected_amps is None else [expected_amps])
    assert result is (expected_amps is not None)
    if expected_amps is not None:
        reservations = []
        resolve = actions._resolve_battery_reservation_kw
        def capture_reservation(**kwargs):
            reservation = resolve(**kwargs)
            reservations.append(reservation)
            return reservation
        monkeypatch.setattr(actions, "_resolve_battery_reservation_kw", capture_reservation)
        monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value={
            "grid_power": 11500, "battery_power": 0, "solar_power": 0,
            "load_power": 11500, "ev_power": 1920, "battery_soc": 50,
        }))
        asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "deadline_ev"))
        assert reservations == [0.0]


def test_deadline_battery_reservation_ignores_optimizer_target():
    assert actions._resolve_battery_reservation_kw(
        session_target_kw=0, planned_charge_kw=7, reserve_battery_charge=False,
    ) == 0


def test_scheduled_sigenergy_start_waits_without_minimum_headroom(monkeypatch):
    """No Sigenergy register write is safe when the site has no EV budget."""
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fresh_live_status(*args, **kwargs):
        return {
            "battery_power": -7160,
            "grid_power": 12500,
            "solar_power": 0,
            "load_power": 5340,
            "battery_soc": 78,
        }

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions, "_get_initial_smart_schedule_live_status", fresh_live_status
    )
    hass = _Hass([])

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": "sigenergy_charger",
                "vehicle_vin": "sigenergy_charger",
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "sigenergy",
                "target_battery_charge_kw": 7.16,
                "max_grid_import_kw": 12.5,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
            },
            context=None,
        )
    )

    assert result is False
    assert set_amps_calls == []
    assert actions._dynamic_ev_state == {}


def test_dynamic_update_holds_fixed_deadline_rate(monkeypatch):
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "current_amps": 5,
            "target_amps": 5,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "fixed_charge_amps": 32,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    hass = _Hass([])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "VIN123"))

    state = actions._dynamic_ev_state["entry-1"]["VIN123"]
    assert state["current_amps"] == 32
    assert state["target_amps"] == 32
    assert set_amps_calls == [32]


@pytest.mark.parametrize("deadline", [False, True])
def test_dynamic_update_restarts_stopped_tesla_with_stale_commanded_amps(
    monkeypatch, deadline,
):
    """A 32 A command must not mask fresh stopped/0 A Tesla telemetry."""
    vehicle_id = "5YJTEST00000000R4"
    set_amps_calls: list[int] = []
    start_calls: list[int] = []

    async def keep_session(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    async def observed_current(*args, **kwargs):
        return 0.0

    async def live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 0,
            "solar_power": 0,
            "load_power": 0,
            "ev_power": 0,
            "battery_soc": 50,
        }

    async def fake_set_vehicle_amps(
        hass, config_entry, selected_vehicle_id, amps, params
    ):
        assert selected_vehicle_id == vehicle_id
        set_amps_calls.append(amps)
        return True

    async def fake_start(hass, config_entry, params, context=None):
        assert params["vehicle_vin"] == vehicle_id
        start_calls.append(params["amps"])
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        keep_session,
    )
    monkeypatch.setattr(
        actions,
        "_refresh_dynamic_tesla_charger_capability",
        keep_capability,
    )
    monkeypatch.setattr(actions, "_observed_owned_charge_amps", observed_current)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(
        actions, "_optimizer_planned_battery_charge_kw",
        lambda *args: 7.0 if deadline else 0.0,
    )
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: 7.36,
    )
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)

    stopped_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    hass = _Hass(
        [
            _State(
                "sensor.tessy_charging",
                "stopped",
                last_changed=stopped_at,
            )
        ]
    )
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "charging_started": True,
            "current_amps": 32,
            "target_amps": 32,
            "last_start_command_at": stopped_at - timedelta(minutes=10),
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "tesla_charging_state_entity": "sensor.tessy_charging",
                "reserve_battery_charge": not deadline,
                "min_charge_amps": 1,
                "max_charge_amps": 32,
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 12.5,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    asyncio.run(
        actions._dynamic_ev_update(
            hass,
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )

    assert set_amps_calls == [32]
    assert start_calls == [32]
    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 32
    assert state["target_amps"] == 32
    assert state["charging_started"] is True


@pytest.mark.parametrize(
    "evidence, should_restart",
    [
        ("stale_fleet", True),
        ("conflicting_fleet", False),
        ("positive_draw", False),
        ("stale_stopped", False),
        ("other_vehicle", False),
        ("no_draw_reading", False),
        ("start_not_settled", False),
        ("writable_limit_only", False),
    ],
)
def test_smart_schedule_restart_with_duplicate_tesla_providers(
    monkeypatch, evidence, should_restart,
):
    vehicle_id = "5YJTEST00000000R4"
    other_vehicle_id = "5YJTEST00000000R5"
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    started_at = now - timedelta(minutes=5)
    if evidence == "start_not_settled":
        started_at = now - timedelta(seconds=30)
    fleet_at = (
        now - timedelta(seconds=10)
        if evidence == "conflicting_fleet" else now - timedelta(minutes=4)
    )
    stopped_at = (
        now - timedelta(minutes=2)
        if evidence == "stale_stopped" else now - timedelta(seconds=15)
    )
    fleet = SimpleNamespace(id="fleet", identifiers={("tesla_fleet", vehicle_id)})
    teslemetry = SimpleNamespace(
        id="teslemetry",
        identifiers={(
            "teslemetry",
            other_vehicle_id if evidence == "other_vehicle" else vehicle_id,
        )},
    )
    states = [
        _State(
            "sensor.car_charging", "charging", last_updated=fleet_at, last_reported=now,
        ),
        _State("sensor.car_charging_2", "stopped", last_updated=stopped_at),
    ]
    if evidence not in {"no_draw_reading", "writable_limit_only"}:
        states.append(_State(
            "sensor.car_charger_power_2", "0", {"unit_of_measurement": "kW"},
            last_updated=now - timedelta(seconds=10),
        ))
    if evidence == "writable_limit_only":
        states.append(_State(
            "number.car_charge_current_2", "0", {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=5),
        ))
    if evidence == "positive_draw":
        states.append(_State(
            "sensor.car_charger_current", "16", {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=5),
        ))
    hass = _Hass(
        states,
        registry_entities={
            sample.entity_id: SimpleNamespace(
                entity_id=sample.entity_id,
                device_id=teslemetry.id if sample.entity_id.endswith("_2") else fleet.id,
            )
            for sample in states
        },
        registry_devices={fleet.id: fleet, teslemetry.id: teslemetry},
    )
    entry = _Entry()
    status_entity = asyncio.run(actions._get_tesla_ev_entity(
        hass, r"sensor\..*_(?:charging|charging_state)(?:_\d+)?$", vehicle_id,
    ))
    assert status_entity == "sensor.car_charging"
    state = {
        "active": True,
        "charging_started": True,
        "current_amps": 32,
        "target_amps": 32,
        "last_start_command_at": started_at,
        "params": {
            "dynamic_mode": "battery_target",
            "owner_mode": "smart_schedule",
            "charger_type": "tesla",
            "vehicle_vin": vehicle_id,
            "tesla_charging_state_entity": status_entity,
            "reserve_battery_charge": False,
            "min_charge_amps": 1,
            "max_charge_amps": 32,
            "target_battery_charge_kw": 0,
            "max_grid_import_kw": 12.5,
            "voltage": 230,
            "phases": 1,
        },
    }
    actions._dynamic_ev_state[entry.entry_id] = {vehicle_id: state}
    start_calls = AsyncMock(return_value=True)
    rate_calls = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start_calls)
    monkeypatch.setattr(actions, "_set_vehicle_amps", rate_calls)
    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value={
        "battery_power": 0, "grid_power": 0, "solar_power": 0,
        "load_power": 0, "ev_power": 0, "battery_soc": 50,
    }))
    monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *args, **kwargs: 7.36)

    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, vehicle_id))

    if should_restart:
        start_calls.assert_awaited_once()
        rate_calls.assert_awaited_once()
        start_params = start_calls.await_args.args[2]
        assert start_params["vehicle_vin"] == vehicle_id
        assert start_params["amps"] == 32
    else:
        start_calls.assert_not_awaited()


@pytest.mark.parametrize("deadline", [False, True])
def test_dynamic_multi_tesla_restarts_only_stopped_owned_loadpoint(monkeypatch, deadline):
    """Two Wall Connector sessions reconcile their own VIN telemetry."""
    vehicle_ids = ("5YJTEST00000000M1", "5YJTEST00000000M2")
    status_entities = {
        vehicle_ids[0]: "sensor.first_tesla_charging",
        vehicle_ids[1]: "sensor.second_tesla_charging",
    }
    observed_amps = {vehicle_ids[0]: 0.0, vehicle_ids[1]: 16.0}
    set_amps_calls: list[tuple[str, int]] = []
    start_calls: list[tuple[str, int]] = []

    async def keep_session(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    async def observed_current(hass, config_entry, vehicle_id, params):
        return observed_amps[vehicle_id]

    async def live_status(*args, **kwargs):
        return {
            "battery_power": 0,
            "grid_power": 3680,
            "solar_power": 0,
            "load_power": 3680,
            "ev_power": 3680,
            "battery_soc": 50,
        }

    async def fake_set_vehicle_amps(
        hass, config_entry, vehicle_id, amps, params
    ):
        set_amps_calls.append((vehicle_id, amps))
        return True

    async def fake_start(hass, config_entry, params, context=None):
        start_calls.append((params["vehicle_vin"], params["amps"]))
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(
        actions,
        "_refresh_dynamic_tesla_charger_capability",
        keep_capability,
    )
    monkeypatch.setattr(actions, "_observed_owned_charge_amps", observed_current)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: 7.36,
    )
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_battery_charge_kw",
        lambda *args, **kwargs: 16.0 if deadline else 0.0,
    )
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: None
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_session",
        ev_session,
    )

    stopped_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    hass = _Hass(
        [
            _State(
                status_entities[vehicle_ids[0]],
                "stopped",
                last_changed=stopped_at,
            ),
            _State(
                status_entities[vehicle_ids[1]],
                "charging",
                last_changed=stopped_at,
            ),
        ]
    )
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "charging_started": True,
            "current_amps": 32 if index == 0 else 16,
            "target_amps": 32 if index == 0 else 16,
            "last_start_command_at": stopped_at - timedelta(minutes=10),
            "ownership": {"lease": vehicle_id},
            "priority": 1,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "tesla_charging_state_entity": status_entities[vehicle_id],
                "reserve_battery_charge": not (deadline and index == 0),
                "min_charge_amps": 1,
                "max_charge_amps": 32,
                "target_battery_charge_kw": 0,
                "max_grid_import_kw": 20,
                "voltage": 230,
                "phases": 1,
            },
        }
        for index, vehicle_id in enumerate(vehicle_ids)
    }

    sessions = list(actions._dynamic_ev_state["entry-1"].items())
    asyncio.run(
        actions._update_smart_schedule_battery_target_group(
            hass,
            _Entry(),
            "entry-1",
            sessions,
        )
    )

    assert start_calls == [(vehicle_ids[0], 32)]
    assert (vehicle_ids[0], 32) in set_amps_calls
    assert actions._dynamic_ev_state["entry-1"][vehicle_ids[0]][
        "charging_started"
    ] is True
    assert "physical_restart_required" not in actions._dynamic_ev_state[
        "entry-1"
    ][vehicle_ids[0]]


def test_scheduled_dynamic_update_uses_solax_kilowatt_snapshot(monkeypatch):
    """Generic Scheduled dynamic control should consume the canonical SolaX coordinator."""
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_clear_unplugged(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        fake_clear_unplugged,
    )
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "current_amps": 5,
            "target_amps": 5,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "generic",
                "charger_amps_entity": "number.ev_current",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "target_battery_charge_kw": 0,
                "voltage": 240,
                "phases": 1,
            },
        }
    }
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["solax_coordinator"] = SimpleNamespace(
        last_update_success=True,
        data={
            "battery_level": 70,
            "grid_power": 0.0,
            "solar_power": 10.0,
            "battery_power": -5.0,
            "load_power": 3.0,
        }
    )

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert set_amps_calls == [26]

    hass.data["power_sync"]["entry-1"]["solax_coordinator"].data.update(
        {
            "grid_power": 12.5,
            "solar_power": 0.0,
            "battery_power": 1.2,
            "load_power": 13.7,
        }
    )

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert set_amps_calls == [26, 21]


def test_normalized_ev_live_data_rejects_unknown_failed_or_stale_health(monkeypatch):
    now = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    complete_data = {
        "battery_level": 70,
        "grid_power": 0.0,
        "solar_power": 10.0,
        "battery_power": -5.0,
        "load_power": 3.0,
    }

    coordinators = (
        SimpleNamespace(data=complete_data),
        SimpleNamespace(data=complete_data, last_update_success=False),
        SimpleNamespace(
            data=complete_data,
            last_update_success=True,
            last_update_success_time=now - timedelta(minutes=5),
            update_interval=timedelta(seconds=30),
        ),
    )

    assert all(
        not actions._coordinator_has_normalized_ev_live_data(coordinator)
        for coordinator in coordinators
    )


def test_scheduled_dynamic_update_does_not_write_without_solax_telemetry(monkeypatch):
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    async def fake_clear_unplugged(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        fake_clear_unplugged,
    )
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "generic_ev": {
            "active": True,
            "current_amps": 5,
            "target_amps": 5,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "generic",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "target_battery_charge_kw": 0,
                "voltage": 240,
                "phases": 1,
            },
        }
    }
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["solax_coordinator"] = SimpleNamespace(
        last_update_success=True,
        data={"battery_level": 70, "grid_power": 0.0}
    )

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert set_amps_calls == []


def test_dynamic_update_skips_sigenergy_evdc_rate_adjustment(monkeypatch):
    set_amps_calls: list[int] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "sigenergy_charger": {
            "active": True,
            "current_amps": 32,
            "target_amps": 32,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "sigenergy",
                "sigenergy_charger_type": "evdc",
                "supports_rate_control": False,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "fixed_charge_amps": 16,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    hass = _Hass([])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "sigenergy_charger"))

    state = actions._dynamic_ev_state["entry-1"]["sigenergy_charger"]
    assert set_amps_calls == []
    assert state["current_amps"] == 32
    assert state["target_amps"] == 32
    assert "rate control is unsupported" in state["reason"]


def test_dynamic_update_uses_detected_sigenergy_evdc_rate_entity(monkeypatch):
    set_amps_calls: list[tuple[int, dict]] = []

    async def fake_set_vehicle_amps(hass, config_entry, vehicle_id, amps, params):
        set_amps_calls.append((amps, dict(params)))
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "sigenergy_charger": {
            "active": True,
            "current_amps": 32,
            "target_amps": 32,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "sigenergy",
                "sigenergy_charger_type": "evdc",
                "supports_rate_control": False,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "fixed_charge_amps": 16,
                "voltage": 230,
                "phases": 1,
            },
        }
    }

    hass = _Hass([
        _State("number.sigen_inverter_dc_charger_max_charging_power_limit", "25")
    ])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "sigenergy_charger"))

    state = actions._dynamic_ev_state["entry-1"]["sigenergy_charger"]
    assert set_amps_calls == [
        (
            16,
            {
                "dynamic_mode": "battery_target",
                "charger_type": "sigenergy",
                "sigenergy_charger_type": "evdc",
                "supports_rate_control": True,
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "fixed_charge_amps": 16,
                "voltage": 230,
                "phases": 1,
                "supports_restart_while_plugged": False,
                "control_strategy": "one_shot",
                "solar_control_strategy": "dynamic_rate",
                "charger_capabilities": {
                    "charger_type": "evdc",
                    "supports_start_stop": True,
                    "supports_rate_control": True,
                    "supports_restart_while_plugged": False,
                    "control_strategy": "one_shot",
                    "solar_control_strategy": "dynamic_rate",
                    "sigenergy_charger_charge_power_limit_entity": (
                        "number.sigen_inverter_dc_charger_max_charging_power_limit"
                    ),
                    "sigenergy_charger_discharge_power_limit_entity": "",
                },
                "sigenergy_charger_charge_power_limit_entity": (
                    "number.sigen_inverter_dc_charger_max_charging_power_limit"
                ),
            },
        )
    ]
    assert state["current_amps"] == 16
    assert state["target_amps"] == 16


def test_dynamic_update_clears_unplugged_ble_session(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    plug_checks: list[str | None] = []

    async def is_ev_plugged_in(*args, vehicle_vin=None, **kwargs):
        plug_checks.append(vehicle_vin)
        return False

    ev_planner.is_ev_plugged_in = is_ev_plugged_in
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", ev_planner)

    cancelled = []
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ble_ble_slater": {
            "active": True,
            "current_amps": 10,
            "target_amps": 10,
            "cancel_timer": lambda: cancelled.append(True),
            "session_id": None,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": "ble_ble_slater",
                "vehicle_name": "Slater",
            },
        }
    }

    hass = _Hass([])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "ble_ble_slater"))

    assert actions._dynamic_ev_state == {}
    assert cancelled == [True]
    assert plug_checks == ["ble_ble_slater"]
    assert hass.services.calls == []
    assert (
        hass.data["power_sync"]["entry-1"]["ev_last_command"]["ble_ble_slater"]["command"]
        == "release"
    )
    assert (
        hass.data["power_sync"]["entry-1"]["ev_last_command"]["ble_ble_slater"]["reason"]
        == "vehicle unplugged"
    )


@pytest.mark.parametrize(
    ("confirmed", "owner_mode", "same_entry", "reconciled"),
    [
        (True, "price_level_opportunity", True, True),
        (False, "price_level_opportunity", True, False),
        (True, "solar_surplus", True, False),
        (True, "price_level_opportunity", False, False),
    ],
)
def test_evac_unplug_cleanup_notifies_only_its_price_level_executor(
    monkeypatch, confirmed, owner_mode, same_entry, reconciled,
):
    hass = _Hass([])
    entry = _Entry()
    vehicle_id = "sigenergy_charger"
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.is_ev_plugged_in = AsyncMock(return_value=False)
    observed = object() if confirmed else None
    controller = types.SimpleNamespace(
        read_state=AsyncMock(return_value=observed), disconnect=AsyncMock(),
    )
    create_controller = Mock(return_value=controller)
    monkeypatch.setattr(actions, "_new_sigenergy_charger", create_controller)
    planner._is_disconnected_sigenergy_evac = lambda state: state is not None
    reconcile = Mock()
    planner.get_price_level_executor = lambda: types.SimpleNamespace(
        hass=hass, config_entry=entry if same_entry else _Entry(),
        reconcile_evac_unplug=reconcile,
    )
    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    params = {
        "charger_type": "sigenergy", "owner_mode": owner_mode,
        "sigenergy_charger_host": "192.0.2.10", "sigenergy_charger_port": 1502,
        "sigenergy_charger_slave_id": 7, "sigenergy_charger_type": "evac",
    }
    state = {"active": True, "params": params}
    monkeypatch.setattr(
        actions, "_dynamic_ev_state", {entry.entry_id: {vehicle_id: state}},
    )

    async def unplug():
        return await actions._clear_ble_dynamic_session_if_unplugged(
            hass, entry, vehicle_id, params, expected_state=state,
        )

    assert not asyncio.run(unplug())
    reconcile.assert_not_called()
    cleaned_up = confirmed or owner_mode != "price_level_opportunity"
    assert asyncio.run(unplug())
    assert bool(actions._dynamic_ev_state) is not cleaned_up
    if owner_mode == "price_level_opportunity":
        create_controller.assert_called_once_with({
            "host": "192.0.2.10", "port": 1502, "slave_id": 7, "charger_type": "evac",
        })
        controller.read_state.assert_awaited_once()
    else:
        create_controller.assert_not_called()
    assert hass.services.calls == []
    if reconciled:
        reconcile.assert_called_once_with(vehicle_id)
    else:
        reconcile.assert_not_called()


def test_dynamic_update_keeps_plugged_ble_session(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def is_ev_plugged_in(*args, **kwargs):
        return True

    ev_planner.is_ev_plugged_in = is_ev_plugged_in
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", ev_planner)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ble_ble_phoenix": {
            "active": True,
            "current_amps": 10,
            "target_amps": 10,
            "params": {
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": "ble_ble_phoenix",
                "min_charge_amps": 5,
                "max_charge_amps": 32,
                "fixed_charge_amps": 10,
                "voltage": 240,
                "phases": 1,
            },
        }
    }

    hass = _Hass([])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "ble_ble_phoenix"))

    assert "ble_ble_phoenix" in actions._dynamic_ev_state["entry-1"]
    assert actions._dynamic_ev_state["entry-1"]["ble_ble_phoenix"]["current_amps"] == 10
    assert hass.services.calls == []


def test_tesla_set_amps_clamps_to_entity_max_by_default(monkeypatch):
    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return "number.car_charging_amps"

    async def fake_wake(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev", fake_wake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", fake_wake)
    hass = _Hass([
        _State("number.car_charging_amps", "16", {"min": 5, "max": 16}),
    ])

    _install_native_ha_writer(hass, "5YJTEST00000000A1", "number.car_charging_amps")

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {"vehicle_vin": "5YJTEST00000000A1", "amps": 30},
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 16})
    ]



def test_tesla_cloud_set_amps_honors_entity_positive_floor(monkeypatch):
    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return "number.car_charging_amps"

    async def fake_wake(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev", fake_wake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", fake_wake)
    hass = _Hass([
        _State("number.car_charging_amps", "1", {"min": 0, "max": 32}),
    ])

    _install_native_ha_writer(hass, "5YJTEST00000000A1", "number.car_charging_amps")

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {"vehicle_vin": "5YJTEST00000000A1", "amps": 1},
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 1})
    ]



def test_tesla_ble_set_amps_honors_entity_positive_floor(monkeypatch):
    async def fake_wake(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_is_ble_available", lambda *args: True)
    monkeypatch.setattr(actions, "_wake_tesla_ble", fake_wake)
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"ev_provider": "tesla_ble"},
    )
    hass = _Hass([
        _State("number.car_charging_amps", "1", {"min": 0, "max": 32}),
    ])
    _add_ble_session_snapshot(hass, current="1")

    original_call = hass.services.async_call
    async def confirmed_call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_updated = datetime.now(timezone.utc)
    hass.services.async_call = confirmed_call

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {"vehicle_vin": "ble_car", "amps": 1},
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 1})
    ]


def test_tesla_ble_stop_service_acceptance_requires_fresh_stopped_readback(monkeypatch):
    async def fake_wake(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", fake_wake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass = _Hass([
        _State("switch.car_charger", "on"),
        _State(
            "sensor.car_charging_state",
            "Charging",
            last_updated=datetime.now(timezone.utc) - timedelta(minutes=5),
        ),
    ])
    _add_ble_session_snapshot(hass, current="6")

    result = asyncio.run(actions._stop_ev_charging_ble(hass, "car"))

    assert result is None
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.car_charger"})
    ]


def test_tesla_ble_set_amps_uses_safe_floor_without_proven_bounds(monkeypatch):
    async def fake_wake(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_is_ble_available", lambda *args: True)
    monkeypatch.setattr(actions, "_wake_tesla_ble", fake_wake)
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"ev_provider": "tesla_ble"},
    )
    hass = _Hass([
        _State("number.car_charging_amps", "1", {"max": 32}),
    ])
    _add_ble_session_snapshot(hass, current="1")

    original_call = hass.services.async_call
    async def confirmed_call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_updated = datetime.now(timezone.utc)
    hass.services.async_call = confirmed_call

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {"vehicle_vin": "ble_car", "amps": 1},
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 5})
    ]


def test_teslemetry_bt_set_amps_honors_entity_positive_floor(monkeypatch):
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"ev_provider": "teslemetry_bt"},
    )
    hass = _Hass([
        _State("switch.lrw3f7fs1nc484342_charge", "off"),
        _State(
            "number.lrw3f7fs1nc484342_charge_current_request",
            "1",
            {"min": 0, "max": 32},
        ),
    ], _legacy_teslemetry_bt_registry(("lrw3f7fs1nc484342",)))

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {"vehicle_vin": "LRW3F7FS1NC484342", "amps": 1},
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.lrw3f7fs1nc484342_charge_current_request", "value": 1},
        )
    ]


def test_resolve_tesla_charge_current_entity_uses_ble_command_path(monkeypatch):
    monkeypatch.setattr(actions, "_is_ble_available", lambda *args: True)
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"ev_provider": "tesla_ble"},
    )

    entity_id = asyncio.run(
        actions._resolve_tesla_charge_current_entity(
            _Hass([]),
            entry,
            "ble_car",
        )
    )

    assert entity_id == "number.car_charging_amps"


def test_tesla_set_amps_refuses_current_entity_unavailable_after_wake(monkeypatch):
    entity_id = "number.car_charging_amps"

    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return entity_id

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    monkeypatch.setattr(actions, "_TESLA_ENTITY_AFTER_WAKE_TIMEOUT_SECONDS", 0)

    for post_wake_state in ("", "unavailable", "unknown", None):
        hass = _Hass([
            _State(entity_id, "16", {"min": 5, "max": 32}),
        ])

        async def fake_wake(*args, **kwargs):
            if post_wake_state is None:
                hass.states._states.pop(entity_id, None)
            else:
                hass.states.get(entity_id).state = post_wake_state
            return True

        monkeypatch.setattr(actions, "_wake_tesla_ev", fake_wake)

        result = asyncio.run(
            actions._action_set_ev_charging_amps(
                hass,
                _Entry(),
                {"vehicle_vin": "VIN123", "amps": 16},
            )
        )

        assert result is False
        # Only a read-only refresh of a still-"unknown" entity; never a command.
        assert all(
            call[:2] == ("homeassistant", "update_entity") for call in hass.services.calls
        )


def test_tesla_set_amps_waits_for_a_fleet_entity_value_after_wake(monkeypatch):
    """Live 2026-12-21: HA Tesla Fleet keeps a sleeping car's number "unknown"
    until its next poll, so the rate was refused right after a wake. PowerSync
    now asks HA to refresh it and sends the rate once the value arrives."""
    entity_id = "number.car_charging_amps"

    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return entity_id

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    hass = _Hass([_State(entity_id, "16", {"min": 5, "max": 32})])

    async def fake_wake(*args, **kwargs):
        hass.states.get(entity_id).state = "unknown"
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ev", fake_wake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", fake_wake)
    original_call = hass.services.async_call

    async def services_call(domain, service, data, **kwargs):
        if (domain, service) == ("homeassistant", "update_entity"):
            hass.states.get(entity_id).state = "6"
            hass.services.calls.append((domain, service, data))
            return None
        return await original_call(domain, service, data, **kwargs)

    hass.services.async_call = services_call
    asyncio.run(fake_wake())
    state = asyncio.run(actions._await_tesla_entity_value_after_wake(hass, entity_id, timeout=3))
    assert state.state == "6"
    assert hass.services.calls == [("homeassistant", "update_entity", {"entity_id": entity_id})]


def test_solar_surplus_tesla_set_amps_uses_configured_max_over_idle_entity_cap(monkeypatch):
    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return "number.car_charging_amps"

    async def fake_wake(*args, **kwargs):
        return True

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev", fake_wake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", fake_wake)
    hass = _Hass([
        _State("number.car_charging_amps", "16", {"min": 5, "max": 16}),
    ])

    _install_native_ha_writer(hass, "5YJTEST00000000A1", "number.car_charging_amps")

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                "vehicle_vin": "5YJTEST00000000A1",
                "amps": 30,
                "max_charge_amps": 30,
                "allow_stale_entity_max_override": True,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 30})
    ]



def test_solar_surplus_tesla_set_amps_falls_back_after_range_rejection(monkeypatch):
    async def fake_get_tesla_ev_entity(*args, **kwargs):
        return "number.car_charging_amps"

    async def fake_wake(*args, **kwargs):
        return True

    class _RejectFirstRangeServices(_Services):
        async def async_call(self, domain: str, service: str, data: dict, blocking: bool = True):
            self.calls.append((domain, service, data))
            if len(self.calls) == 1:
                raise _native_number_range_error(
                    monkeypatch, "number.car_charging_amps", 30
                )

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fake_get_tesla_ev_entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev", fake_wake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", fake_wake)
    hass = _Hass([
        _State("number.car_charging_amps", "16", {"min": 5, "max": 16}),
    ])
    _install_native_ha_writer(hass, "5YJTEST00000000A1", "number.car_charging_amps")
    hass.services = _RejectFirstRangeServices()
    params = {
        "vehicle_vin": "5YJTEST00000000A1",
        "amps": 30,
        "max_charge_amps": 30,
        "allow_stale_entity_max_override": True,
    }

    result = asyncio.run(actions._action_set_ev_charging_amps(hass, _Entry(), params))

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 30}),
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 16}),
    ]
    assert params["max_charge_amps"] == 16


def test_solar_surplus_retries_tessie_increase_after_temporary_entity_cap(monkeypatch):
    """A capped Tessie write cannot satisfy the original Solar Surplus target."""
    vin = "5YJTEST00000000A1"
    now = datetime.now(timezone.utc)
    rate = _State("number.car_charge_current", "12", {"min": 0, "max": 32})
    charging = _State("sensor.car_charging", "Charging", last_updated=now)
    power = _State(
        "sensor.car_charger_power", "2880", {"unit_of_measurement": "W"}, last_updated=now
    )
    hass = _Hass([rate, charging, power])
    _install_native_ha_writer(
        hass, vin, rate.entity_id, charging.entity_id, power.entity_id, platform="tessie"
    )
    state = _solar_surplus_state(current_amps=12)
    state["params"].update(vehicle_vin=vin, charger_power_entity=power.entity_id)
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})

    live_status = {
        "battery_soc": 100,
        "grid_power": -3380,
        "battery_power": 0,
        "solar_power": 0,
        "load_power": 0,
    }
    set_vehicle_amps = actions._set_vehicle_amps
    _install_solar_surplus_runtime_stubs(monkeypatch, live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_vehicle_amps)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", AsyncMock(return_value=True))
    resolve_command_entity = actions._tesla_ha_command_entity

    async def resolve_with_temporary_cap(hass, entry, params, operation):
        entity_id = await resolve_command_entity(hass, entry, params, operation)
        if operation == "rate" and not hass.services.calls:
            # The vehicle report arrives after the Solar Surplus calculation.
            rate.attributes["max"] = 16
        return entity_id

    monkeypatch.setattr(actions, "_tesla_ha_command_entity", resolve_with_temporary_cap)

    async def run_updates():
        await actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin)
        capped_amps = state["current_amps"], state["target_amps"]
        rate.state = "16"
        rate.attributes["max"] = 32
        power.state = "3840"
        live_status["grid_power"] = -2420
        await actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin)
        return capped_amps

    capped_amps = asyncio.run(run_updates())

    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": rate.entity_id, "value": 16}),
        ("number", "set_value", {"entity_id": rate.entity_id, "value": 24}),
    ]
    assert capped_amps == (16, 16)
    assert (state["current_amps"], state["target_amps"]) == (24, 24)
    assert state["params"]["max_charge_amps"] == 32



def test_exact_wall_connector_range_fallback_continues_to_vin_provider(monkeypatch):
    """An unhealthy BLE session goes directly to the exact-VIN write."""
    async def awake(*args, **kwargs):
        return True

    async def fleet_current_entity(*args, **kwargs):
        return "number.car_charging_amps"

    class _RejectBleOverrideServices(_Services):
        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict,
            blocking: bool = True,
        ):
            self.calls.append((domain, service, data))
            if data == {
                "entity_id": "number.teslable_charging_amps",
                "value": 32,
            }:
                raise Exception(
                    "Value 32.0 for number.teslable_charging_amps is outside "
                    "valid range 0.0 - 15.0"
                )
            if data.get("entity_id") == "number.teslable_charging_amps":
                state = hass.states.get(data["entity_id"])
                state.state = str(data["value"])
                state.last_updated = datetime.now(timezone.utc)

    monkeypatch.setattr(
        actions,
        "_get_ev_config",
        lambda _entry: {"ev_provider": actions.EV_PROVIDER_BOTH},
    )
    monkeypatch.setattr(
        actions,
        "_resolve_ble_prefix_for_vehicle",
        lambda *_args, **_kwargs: "teslable",
    )
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_args: True)
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(
        actions,
        "_resolve_teslemetry_bt_prefix",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        actions,
        "_is_teslemetry_bt_available",
        lambda *_args: False,
    )
    monkeypatch.setattr(actions, "_is_api_credit_available", lambda *_args: True)
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", fleet_current_entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev", awake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", awake)

    hass = _Hass([
        _State(
            "number.teslable_charging_amps",
            "5",
            {"min": 0, "max": 15},
        ),
        _State(
            "number.car_charging_amps",
            "15",
            {"min": 0, "max": 32},
        ),
    ])
    _install_native_ha_writer(hass, "5YJTEST00000000C3", "number.car_charging_amps")
    hass.services = _RejectBleOverrideServices()
    params = {
        "charger_type": "tesla",
        "max_charge_amps": 32,
        "allow_stale_entity_max_override": True,
        "prefer_vin_scoped_current_control": True,
    }

    result = asyncio.run(
        actions._set_vehicle_amps_unchecked(
            hass,
            _Entry(),
            "5YJTEST00000000C3",
            32,
            params,
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.car_charging_amps", "value": 32},
        ),
    ]
    assert params["max_charge_amps"] == 32
    assert "_tesla_entity_range_fallback_amps" not in params
    assert actions._phase_applied_amps(params, 32) == 32

    hass.services = _RejectBleOverrideServices()
    conservative_params = {
        "charger_type": "tesla",
        "max_charge_amps": 32,
        "allow_stale_entity_max_override": True,
    }
    conservative_result = asyncio.run(
        actions._set_vehicle_amps_unchecked(
            hass,
            _Entry(),
            "5YJTEST00000000C3",
            32,
            conservative_params,
        )
    )
    assert conservative_result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.car_charging_amps", "value": 32},
        ),
    ]
    assert conservative_params["max_charge_amps"] == 32
    assert actions._phase_applied_amps(conservative_params, 32) == 32



def test_dynamic_start_is_blocked_by_manual_owner():
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    actions._dynamic_ev_state.clear()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        "ocpp_evse_1": {"owner": "powersync", "owner_mode": "manual"}
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "allow_ownership_takeover": True,
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
            },
            context=None,
        )
    )

    assert result is False
    assert hass.services.calls == []
    assert actions._dynamic_ev_state == {}
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["ocpp_evse_1"]
    assert last_command["command"] == "start_price_level_recovery"
    assert last_command["success"] is False
    assert "manual already owns" in last_command["reason"]


def test_dynamic_start_updates_same_owner_family_without_restarting():
    hass = _Hass([_State("switch.evse_1_charge_control", "on")])
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ocpp_evse_1": {
            "active": True,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "charger_type": "ocpp",
            },
            "session_id": "sess-1",
        }
    }
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        "ocpp_evse_1": {
            "owner": "powersync",
            "owner_mode": "price_level_recovery",
            "session_id": "sess-1",
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_opportunity",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
            },
            context=None,
        )
    )

    assert result is True
    assert hass.services.calls == []
    state = actions._dynamic_ev_state["entry-1"]["ocpp_evse_1"]
    assert state["params"]["owner_mode"] == "price_level_opportunity"
    ownership = hass.data["power_sync"]["entry-1"]["ev_ownership"]["ocpp_evse_1"]
    assert ownership["owner_mode"] == "price_level_opportunity"
    assert ownership["last_command"]["command"] == "update_price_level_opportunity"


def test_dynamic_start_is_blocked_by_legacy_foreign_state():
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ocpp_evse_1": {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "ocpp",
            },
            "session_id": "sess-1",
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
            },
            context=None,
        )
    )

    assert result is False
    assert hass.services.calls == []
    assert "ocpp_evse_1" in actions._dynamic_ev_state["entry-1"]
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["ocpp_evse_1"]
    assert last_command["success"] is False
    assert "solar_surplus already owns" in last_command["reason"]


def test_dynamic_start_takes_over_legacy_solar_surplus_when_allowed():
    central = _OcppCentralSystem(accepted=True, state_accepted=True)
    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    hass.data["ocpp"] = {"ocpp-entry": central}
    cancelled = []
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "ocpp_evse_1": {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
            },
            "cancel_timer": lambda: cancelled.append(True),
            "session_id": "sess-1",
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "battery_target",
                "owner_mode": "price_level_recovery",
                "allow_ownership_takeover": True,
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "max_charge_amps": 16,
            },
            context=None,
        )
    )

    assert result is True
    assert central.calls == [("evse_1", 16.0, 0)]
    assert central.state_calls == [
        ("evse_1", "service_charge_stop", False, 1),
        ("evse_1", "service_charge_start", True, 1),
    ]
    assert cancelled == [True]
    state = actions._dynamic_ev_state["entry-1"]["ocpp_evse_1"]
    assert state["params"]["dynamic_mode"] == "battery_target"
    assert state["params"]["owner_mode"] == "price_level_recovery"
    ownership = hass.data["power_sync"]["entry-1"]["ev_ownership"]["ocpp_evse_1"]
    assert ownership["owner_mode"] == "price_level_recovery"


def test_inflight_solar_surplus_update_cannot_command_after_scheduled_takeover(
    monkeypatch,
):
    hass = _Hass([])
    vehicle_id = "ocpp_evse_1"
    cancelled = []
    live_status_requested = asyncio.Event()
    release_live_status = asyncio.Event()
    live_status_calls = 0
    set_amps_calls: list[int] = []

    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def get_ev_location(*args, **kwargs):
        return "home"

    async def get_ev_battery_level(*args, **kwargs):
        return None

    ev_planner.get_ev_location = get_ev_location
    ev_planner.get_ev_battery_level = get_ev_battery_level
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: None
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_session",
        ev_session,
    )

    async def not_unplugged(*args, **kwargs):
        return False

    async def gated_live_status(*args, **kwargs):
        nonlocal live_status_calls
        live_status_calls += 1
        if live_status_calls == 1:
            live_status_requested.set()
            await release_live_status.wait()
        return {
            "battery_soc": 100,
            "grid_power": -5000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        }

    async def fake_observed_ev_power_kw(*args, **kwargs):
        return 0.0

    async def fake_set_vehicle_amps(
        hass,
        config_entry,
        requested_vehicle_id,
        amps,
        params,
    ):
        set_amps_calls.append(amps)
        return True

    monkeypatch.setattr(
        actions,
        "_clear_ble_dynamic_session_if_unplugged",
        not_unplugged,
    )
    monkeypatch.setattr(actions, "_get_tesla_live_status", gated_live_status)
    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_kw",
        fake_observed_ev_power_kw,
    )
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)

    old_state = _solar_surplus_state(current_amps=8)
    old_state["params"].update(
        {
            "owner_mode": "solar_surplus",
            "charger_type": "ocpp",
            "ocpp_charger_id": "evse_1",
        }
    )
    old_state["cancel_timer"] = lambda: cancelled.append(True)
    old_state["session_id"] = "solar-session"
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: old_state}

    async def run_takeover():
        stale_update = asyncio.create_task(
            actions._dynamic_ev_update_surplus(
                hass,
                _Entry(),
                "entry-1",
                vehicle_id,
            )
        )
        await live_status_requested.wait()
        takeover_result = await actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": vehicle_id,
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "allow_ownership_takeover": True,
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "max_charge_amps": 16,
            },
            context=None,
        )
        replacement_state = actions._dynamic_ev_state["entry-1"][vehicle_id]
        release_live_status.set()
        await stale_update
        return takeover_result, replacement_state

    takeover_result, replacement_state = asyncio.run(run_takeover())

    assert takeover_result is True
    assert cancelled == [True]
    assert set_amps_calls == [0, 16]
    assert replacement_state["params"]["owner_mode"] == "scheduled"
    assert replacement_state["current_amps"] == 16


def test_dynamic_start_updates_solar_surplus_owner_when_same_mode_allowed(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def is_ev_plugged_in(*args, **kwargs):
        return True

    ev_planner.is_ev_plugged_in = is_ev_plugged_in
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    actions._dynamic_ev_state.clear()
    cancelled = []
    actions._dynamic_ev_state["entry-1"] = {
        "ocpp_evse_1": {
            "active": True,
            "paused": True,
            "paused_reason": "Waiting for battery to reach 95% (currently 75%)",
            "reason": "stale standalone solar policy",
            "cancel_timer": lambda: cancelled.append(True),
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "home_battery_minimum": 95,
                "min_battery_soc": 95,
                "pause_below_soc": 85,
                "household_buffer_kw": 1.25,
                "sustained_surplus_minutes": 7,
            },
            "session_id": "sess-1",
        }
    }
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        "ocpp_evse_1": {
            "owner": "powersync",
            "owner_mode": "solar_surplus",
            "session_id": "sess-1",
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "smart_schedule_solar_surplus",
                "allow_ownership_takeover": True,
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "home_battery_minimum": 20,
                "min_battery_soc": 20,
                "pause_below_soc": 10,
            },
            context=None,
        )
    )

    assert result is True
    assert hass.services.calls == []
    assert cancelled == []
    state = actions._dynamic_ev_state["entry-1"]["ocpp_evse_1"]
    assert state["params"]["owner_mode"] == "smart_schedule_solar_surplus"
    assert state["params"]["home_battery_minimum"] == 20
    assert state["params"]["min_battery_soc"] == 20
    assert state["params"]["pause_below_soc"] == 10
    assert state["params"]["household_buffer_kw"] == 1.25
    assert state["params"]["sustained_surplus_minutes"] == 7
    assert state["paused"] is False
    assert state["paused_reason"] is None
    assert state["reason"] == ""
    ownership = hass.data["power_sync"]["entry-1"]["ev_ownership"]["ocpp_evse_1"]
    assert ownership["owner_mode"] == "smart_schedule_solar_surplus"
    assert ownership["last_command"]["command"] == "update_smart_schedule_solar_surplus"


def test_solar_surplus_takeover_without_pause_uses_incoming_floor(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def is_ev_plugged_in(*args, **kwargs):
        return True

    ev_planner.is_ev_plugged_in = is_ev_plugged_in
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    actions._dynamic_ev_state["entry-1"] = {
        "ocpp_evse_1": {
            "active": True,
            "paused": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "home_battery_minimum": 95,
                "min_battery_soc": 95,
            },
        }
    }
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        "ocpp_evse_1": {
            "owner": "powersync",
            "owner_mode": "solar_surplus",
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "smart_schedule_solar_surplus",
                "allow_ownership_takeover": True,
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "min_battery_soc": 20,
            },
            context=None,
        )
    )

    assert result is True
    state = actions._dynamic_ev_state["entry-1"]["ocpp_evse_1"]
    assert state["params"]["home_battery_minimum"] == 20
    assert state["params"]["min_battery_soc"] == 20
    assert state["params"]["pause_below_soc"] == 10


def test_solar_surplus_takeover_preserves_default_runtime_identity(monkeypatch):
    ev_planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def is_ev_plugged_in(*args, **kwargs):
        return True

    ev_planner.is_ev_plugged_in = is_ev_plugged_in
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        ev_planner,
    )

    hass = _Hass([_State("switch.evse_1_charge_control", "off")])
    actions._dynamic_ev_state["entry-1"] = {
        "_default": {
            "active": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "owner_mode": "solar_surplus",
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "min_battery_soc": 95,
            },
        }
    }
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        "_default": {
            "owner": "powersync",
            "owner_mode": "solar_surplus",
        }
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": "ocpp_evse_1",
                "dynamic_mode": "solar_surplus",
                "owner_mode": "smart_schedule_solar_surplus",
                "allow_ownership_takeover": True,
                "charger_type": "ocpp",
                "ocpp_charger_id": "evse_1",
                "min_battery_soc": 20,
            },
            context=None,
        )
    )

    assert result is True
    assert set(actions._dynamic_ev_state["entry-1"]) == {"_default"}
    assert set(hass.data["power_sync"]["entry-1"]["ev_ownership"]) == {
        "_default"
    }
    assert (
        actions._dynamic_ev_state["entry-1"]["_default"]["params"]["owner_mode"]
        == "smart_schedule_solar_surplus"
    )


def test_smart_schedule_solar_refresh_preserves_owned_floor(monkeypatch):
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "solar_surplus_config": {
                "enabled": False,
                "home_battery_minimum": 95,
                "household_buffer_kw": 1.25,
            }
        }
    )
    params = {
        "dynamic_mode": "solar_surplus",
        "owner_mode": "smart_schedule_solar_surplus",
        "home_battery_minimum": 20,
        "min_battery_soc": 20,
        "pause_below_soc": 10,
        "household_buffer_kw": 0.5,
    }

    refreshed = actions._refresh_solar_surplus_runtime_params(
        hass,
        "entry-1",
        params,
    )

    assert refreshed["home_battery_minimum"] == 20
    assert refreshed["min_battery_soc"] == 20
    assert refreshed["pause_below_soc"] == 10
    assert refreshed["household_buffer_kw"] == 1.25


def test_manual_session_replaces_existing_owner_without_physical_stop():
    hass = _Hass([_State("switch.ev_charge", "on")])
    cancelled = []
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "params": {"dynamic_mode": "solar_surplus"},
            "cancel_timer": lambda: cancelled.append(True),
            "session_id": None,
        }
    }

    asyncio.run(
        actions.record_manual_ev_charging_session(
            hass,
            _Entry(),
            "VIN123",
            {"charger_type": "tesla"},
        )
    )

    state = actions._dynamic_ev_state["entry-1"]["VIN123"]
    assert state["active"] is True
    assert state["charging_started"] is True
    assert state["params"]["dynamic_mode"] == "manual"
    assert state["ownership"]["owner_mode"] == "manual"
    assert state["ownership"]["last_command"]["command"] == "start"
    assert hass.data["power_sync"]["entry-1"]["ev_ownership"]["VIN123"]["owner_mode"] == "manual"
    assert cancelled == [True]
    assert hass.services.calls == []


def test_manual_session_records_quick_control_metadata():
    hass = _Hass([_State("switch.ev_charge", "on")])
    actions._dynamic_ev_state.clear()

    asyncio.run(
        actions.record_manual_ev_charging_session(
            hass,
            _Entry(),
            "VIN123",
            {
                "charger_type": "tesla",
                "source_mode": "grid_allowed",
                "duration_minutes": 90,
                "expires_at": "2026-05-01T01:30:00+00:00",
                "quick_control": True,
            },
        )
    )

    state = actions._dynamic_ev_state["entry-1"]["VIN123"]
    ownership = hass.data["power_sync"]["entry-1"]["ev_ownership"]["VIN123"]
    assert state["params"]["source_mode"] == "grid_allowed"
    assert state["params"]["duration_minutes"] == 90
    assert state["params"]["expires_at"] == "2026-05-01T01:30:00+00:00"
    assert state["params"]["quick_control"] is True
    assert ownership["source_mode"] == "grid_allowed"
    assert ownership["duration_minutes"] == 90
    assert ownership["expires_at"] == "2026-05-01T01:30:00+00:00"
    assert ownership["quick_control"] is True


def test_recovered_session_cannot_replace_new_owner_while_loading_history():
    from power_sync.automations.ev_charging_session import ChargingSessionManager

    manager = object.__new__(ChargingSessionManager)
    manager._session_lock = asyncio.Lock()
    replacement = SimpleNamespace(id="replacement")
    manager.active_sessions = {"VIN-A": replacement}
    owner = {"current": True}

    async def load():
        owner["current"] = False

    manager._load_sessions = load
    manager._end_session_unlocked = AsyncMock()
    assert asyncio.run(manager.start_session(
        "VIN-A", "scheduled", session_id="old-reservation",
        still_current=lambda: owner["current"],
    )) is None
    assert manager.active_sessions["VIN-A"] is replacement
    manager._end_session_unlocked.assert_not_awaited()


def test_session_end_expected_id_preserves_replacement_session():
    """Rollback must not end a newer session that reused the same vehicle."""
    from power_sync.automations.ev_charging_session import ChargingSessionManager

    manager = object.__new__(ChargingSessionManager)
    manager._session_lock = asyncio.Lock()
    replacement = SimpleNamespace(id="replacement-session")
    manager.active_sessions = {"VIN-A": replacement}
    calls = []

    async def end_unlocked(vehicle_id, reason, end_soc=None):
        calls.append((vehicle_id, reason, end_soc))
        return replacement

    manager._end_session_unlocked = end_unlocked

    assert asyncio.run(
        manager.end_session(
            "VIN-A",
            "restore rollback",
            expected_session_id="old-session",
        )
    ) is None
    assert calls == []
    assert asyncio.run(
        manager.end_session(
            "VIN-A",
            "restore rollback",
            expected_session_id="replacement-session",
        )
    ) is replacement
    assert calls == [("VIN-A", "restore rollback", None)]


@pytest.mark.parametrize("handoff_ok", [True, False, "cancel", "replace"])
def test_restored_native_manual_session_handoffs_exact_route_before_rate(
    monkeypatch, handoff_ok
):
    """Reloaded native sessions cannot rate until their old producer is rebound."""
    vin = "5YJTEST00000000A1"
    entity = "switch.car_charge"
    hass = _Hass([_State(entity, "on")])
    _install_native_ha_writer(hass, vin, entity)
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"ev_provider": "tesla_fleet"},
    )
    identity = {
        "entity_id": entity,
        "platform": "tesla_fleet",
        "config_entry_id": "tesla_fleet-entry",
        "device_id": f"native-tesla_fleet-{vin[-4:]}",
        "unique_id": f"{vin}-charge",
        "disabled_by": None,
    }
    persisted_route = {
        "kind": "blocked",
        "reason": "route_identity_changed",
        "entity_id": entity,
        "entity_identity": identity,
    }
    recovery = importlib.import_module("power_sync.tesla_ev_recovery")
    events = []

    async def bind(
        _hass,
        _entry,
        vehicle_id,
        *,
        entity_id=None,
        expected_identity=None,
        mode=None,
    ):
        events.append(("bind", vehicle_id, entity_id, expected_identity))
        if handoff_ok == "cancel":
            raise asyncio.CancelledError
        if handoff_ok == "replace":
            from power_sync.automations.ev_ownership import claim_ev_ownership

            actions._dynamic_ev_state["entry-1"][vehicle_id] = {
                "active": True,
                "params": {"owner_mode": "boost", "charger_type": "tesla"},
                "session_id": "replacement-session",
            }
            claim_ev_ownership(
                _hass,
                _entry,
                vehicle_id,
                owner_mode="boost",
                session_id="replacement-session",
                reason="replacement during restore",
            )
            return False
        return handoff_ok

    monkeypatch.setattr(recovery, "get_vehicle_route", lambda *_args: persisted_route)
    monkeypatch.setattr(recovery, "async_rebind_native_session_route", bind)
    monkeypatch.setattr(actions, "_phase_load_management_applies", lambda *_args: True)
    ended_sessions = []

    class _SessionManager:
        async def start_session(self, **kwargs):
            return SimpleNamespace(id="restored-session")

        async def end_session(self, **kwargs):
            ended_sessions.append(kwargs)

    ev_session = types.ModuleType("power_sync.automations.ev_charging_session")
    ev_session.get_session_manager = lambda: _SessionManager()
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_session", ev_session)

    async def reconcile(*_args):
        events.append(("rate",))

    monkeypatch.setattr(actions, "_dynamic_ev_update", reconcile)
    actions._dynamic_ev_state.clear()

    params = {
        "charger_type": "tesla",
        "quick_control": True,
        "duration_minutes": 10,
        "expires_at": "2026-11-01T23:10:00+00:00",
        "_tesla_restored_native_route": persisted_route,
        "_tesla_command_entity_id": entity,
        "_tesla_native_command_identity": identity,
    }
    if handoff_ok == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                actions.record_manual_ev_charging_session(
                    hass,
                    entry,
                    vin,
                    params,
                    reason="reload",
                )
            )
    else:
        asyncio.run(
            actions.record_manual_ev_charging_session(
                hass,
                entry,
                vin,
                params,
                reason="reload",
            )
        )

    assert events[0][0] == "bind"
    if handoff_ok is True:
        assert [event[0] for event in events] == ["bind", "rate"]
        assert actions._dynamic_ev_state["entry-1"][vin]["active"] is True
        assert params["_manual_restore_native_route_bound"] is True
    else:
        assert [event[0] for event in events] == ["bind"]
        if handoff_ok == "replace":
            assert actions._dynamic_ev_state["entry-1"][vin]["active"] is True
            assert hass.data["power_sync"]["entry-1"]["ev_ownership"][vin][
                "owner_mode"
            ] == "boost"
        else:
            assert vin not in actions._dynamic_ev_state["entry-1"]
        if handoff_ok is False:
            assert params["_manual_restore_native_route_bound"] is False
            reason = "restored native producer handoff failed"
        elif handoff_ok == "cancel":
            reason = "restored native producer handoff cancelled"
        else:
            reason = "restored native producer handoff failed"
        assert ended_sessions == [{
            "vehicle_id": vin,
            "reason": reason,
            "expected_session_id": "restored-session",
        }]


def test_solar_surplus_stop_delay_reduces_to_minimum_on_first_low_sample(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: _solar_surplus_state(current_amps=8),
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 40,
            "grid_power": 2000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 5
    assert state["target_amps"] == 5
    assert state["low_surplus_start"] is not None
    assert set_amps_calls == [5]


def test_solar_surplus_high_export_value_pauses_before_rate_control(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=8)
    state["params"]["max_export_price_cents"] = 15.0
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": -3000,
            "battery_power": 0,
            "solar_power": 5000,
            "load_power": 2000,
        },
    )
    monkeypatch.setattr(
        actions,
        "_get_current_ev_export_price",
        lambda *args: 20.0,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state["paused"] is True
    assert state["paused_by_export_price"] is True
    assert state["current_amps"] == 0
    assert set_amps_calls == [0]
    assert state["paused_reason"] == (
        "Export value 20.0c/kWh exceeds Solar Surplus limit 15.0c/kWh"
    )


@pytest.mark.parametrize("export_price", [8.0, None])
def test_solar_surplus_export_pause_at_night_reports_no_solar(
    monkeypatch, export_price,
):
    """At night the export limit is not the reason; don't surface it as one."""
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["params"]["max_export_price_cents"] = 0.0
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 60,
            "grid_power": 500,
            "battery_power": 1000,
            "solar_power": 0,
            "load_power": 1500,
        },
    )
    monkeypatch.setattr(
        actions,
        "_get_current_ev_export_price",
        lambda *args: export_price,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state["paused"] is True
    assert state["paused_by_export_price"] is True
    assert state["paused_reason"] == "No solar generation right now"
    assert state["reason"] == "No solar generation right now"
    assert set_amps_calls == []


@pytest.mark.parametrize(
    ("solar_power", "expected"),
    [(0, True), (49.9, True), (50, False), (5000, False), (None, False),
     ("unknown", False), (float("nan"), False), (True, False)],
)
def test_no_solar_generation_requires_a_real_low_reading(solar_power, expected):
    assert actions._no_solar_generation({"solar_power": solar_power}) is expected
    assert actions._no_solar_generation(None) is False


def test_solar_surplus_missing_export_price_cannot_authorize_start(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": -3000,
            "battery_power": 0,
            "solar_power": 5000,
            "load_power": 2000,
        },
    )
    monkeypatch.setattr(
        actions,
        "_get_current_ev_export_price",
        lambda *args: None,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state["paused"] is True
    assert state["paused_by_export_price"] is True
    assert set_amps_calls == []


def test_solar_surplus_exact_lp_zero_bypasses_stop_delay(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: _solar_surplus_state(current_amps=8),
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": -5000,
            "battery_power": 0,
            "solar_power": 7000,
            "load_power": 2000,
        },
    )
    monkeypatch.setattr(
        actions,
        "_optimizer_planned_ev_charge_kw",
        lambda *args, **kwargs: 0.0,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["active"] is True
    assert state["current_amps"] == 0
    assert state["low_surplus_start"] is None
    assert set_amps_calls == [0]


def test_solar_surplus_update_stops_full_ev(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=8)
    state["params"].update({
        "charger_type": "generic",
        "notify_on_complete": False,
    })
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 40,
            "grid_power": -5000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        },
        ev_soc=100.0,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert actions._dynamic_ev_state == {}
    assert set_amps_calls == [0]
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"][vehicle_id]
    assert last_command["command"] == "stop"
    assert last_command["reason"] == "already full"


def test_solar_surplus_parallel_reserve_sheds_to_minimum_while_battery_charging(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["params"].update(
        {
            "household_buffer_kw": 2.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 38,
            "grid_power": 30,
            "battery_power": -4530,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 5
    assert state["low_surplus_start"] is not None
    assert set_amps_calls == [5]


def test_solar_surplus_full_battery_curtailment_ramps_from_visible_headroom(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["params"].update(
        {
            "household_buffer_kw": 1.5,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 3.0,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": 50,
            "battery_power": -2350,
            "solar_power": 0,
            "load_power": 0,
            "is_curtailed": True,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 17
    assert state.get("low_surplus_start") is None
    assert set_amps_calls == [17]


def test_solar_surplus_below_floor_can_start_with_strict_surplus(monkeypatch):
    start_calls = []

    async def fake_start(*args, **kwargs):
        start_calls.append((args, kwargs))
        return True

    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    state["params"].update(
        {
            "household_buffer_kw": 1.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
            "notify_on_start": False,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 15,
            "grid_power": -4000,
            "battery_power": -5000,
            "solar_power": 0,
            "load_power": 0,
        },
    )
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["charging_started"] is True
    assert state["parallel_charging_mode"] is True
    assert start_calls
    assert set_amps_calls[-1] > 0


def test_solar_surplus_below_floor_continues_with_strict_surplus(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["parallel_charging_mode"] = True
    state["params"].update(
        {
            "household_buffer_kw": 1.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 15,
            "grid_power": -4000,
            "battery_power": -5000,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state.get("paused") is not True
    assert state["parallel_charging_mode"] is True
    assert state["current_amps"] > 0
    assert set_amps_calls[-1] > 0


def test_solar_surplus_below_floor_no_reserved_surplus_uses_stop_delay(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=6)
    state["parallel_charging_mode"] = True
    state["params"].update(
        {
            "household_buffer_kw": 1.2,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 3.0,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
            "stop_delay_minutes": 10,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 8,
            "grid_power": 0,
            "battery_power": -1110,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 5
    assert state["low_surplus_start"] is not None
    assert set_amps_calls == [5]


def test_solar_surplus_below_floor_pauses_when_battery_discharges(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["parallel_charging_mode"] = True
    state["params"].update(
        {
            "household_buffer_kw": 1.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 15,
            "grid_power": -2000,
            "battery_power": 800,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["paused"] is True
    assert "battery is discharging" in state["paused_reason"]
    assert state["current_amps"] == 0
    assert set_amps_calls == [0]


def test_solar_surplus_below_floor_pauses_on_grid_import(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["parallel_charging_mode"] = True
    state["params"].update(
        {
            "household_buffer_kw": 1.0,
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 5.0,
            "grid_import_tolerance_kw": 0.1,
            "min_battery_soc": 20,
            "pause_below_soc": 10,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 15,
            "grid_power": 900,
            "battery_power": -5000,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["paused"] is True
    assert "grid import" in state["paused_reason"]
    assert state["current_amps"] == 0
    assert set_amps_calls == [0]


def test_solar_surplus_stop_delay_clamps_to_tesla_hardware_minimum(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: _solar_surplus_state(current_amps=8),
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 40,
            "grid_power": -10,
            "battery_power": 380,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 5
    assert state["low_surplus_start"] is not None
    assert set_amps_calls == [5]


def test_solar_surplus_stop_delay_uses_cloud_entity_positive_floor(monkeypatch):
    entity_id = "number.car_charging_amps"
    hass = _Hass([
        _State(entity_id, "7", {"min": 0, "max": 32}),
    ])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["params"].update({
        "min_charge_amps": 5,
        "tesla_charge_current_entity": entity_id,
    })
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 40,
            "grid_power": -10,
            "battery_power": 380,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["current_amps"] == 1
    assert state["low_surplus_start"] is not None
    assert set_amps_calls == [1]


@pytest.mark.parametrize(
    ("power_kw", "stop_calls"),
    [(0.095, []), (0.8, [0, 0])],
)
def test_waiting_tesla_solar_surplus_does_not_stop_for_standby_draw(
    monkeypatch, power_kw, stop_calls,
):
    vehicle_id = "5YJTEST0000000001"
    power_entity = "sensor.test_vehicle_charger_power"
    charging_entity = "sensor.test_vehicle_charging"
    hass = _Hass([_State(power_entity, str(power_kw), {"unit_of_measurement": "kW"})])
    state = _solar_surplus_state(current_amps=0)
    state.update(
        charging_started=False,
        low_surplus_start=datetime.now() - timedelta(minutes=10),
    )
    state["params"].update(
        owner_mode="solar_surplus",
        vehicle_vin=vehicle_id,
        charger_power_entity=power_entity,
        tesla_charging_state_entity=charging_entity,
    )
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vehicle_id: state})
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 86, "grid_power": 500, "battery_power": 0,
        "solar_power": 0, "load_power": 500,
    })
    monkeypatch.setattr(
        actions, "_get_observed_ev_power_reading_kw", AsyncMock(return_value=(power_kw, True)),
    )
    _set_external_policy(hass, vehicle_id, "override")
    entry = _Entry()

    async def solar_ticks():
        for _ in range(2):
            await actions._dynamic_ev_update_surplus(hass, entry, "entry-1", vehicle_id)

    asyncio.run(solar_ticks())
    assert set_amps_calls == stop_calls


@pytest.mark.parametrize(
    ("power_kw", "charging", "stopped_before", "blocked", "expected"),
    [
        # Ticket 231: 0.73-1.54 kW of climate draw on a stopped three-phase
        # car, with its commands held, was stopped again every 30 seconds.
        (0.73, "stopped", True, True, []),
        (1.54, "stopped", True, True, []),
        # A real charge, or one PowerSync has not stopped yet, still stops.
        (1.54, "charging", True, True, [0, 0]),
        (1.54, "stopped", False, True, [0]),
        (11.0, "stopped", True, True, [0, 0]),
        (1.54, "stopped", True, False, []),
    ],
)
def test_solar_surplus_does_not_repeat_stop_for_stopped_tesla_accessory_draw(
    monkeypatch, power_kw, charging, stopped_before, blocked, expected,
):
    vin = "5YJ3E1EA1JF000001"
    charging_entity = "sensor.test_vehicle_charging"
    hass = _Hass([_State(charging_entity, charging)])
    state = _solar_surplus_state(current_amps=0)
    state.update(charging_started=False,
                 low_surplus_start=datetime.now() - timedelta(minutes=10))
    if stopped_before:
        state["last_stop_command_at"] = datetime.now().astimezone()
    state["params"].update(
        owner_mode="smart_schedule_solar_surplus", vehicle_vin=vin,
        voltage=230, phases=3, tesla_charging_state_entity=charging_entity,
    )
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})
    calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 75, "battery_power": -10600 if blocked else 0,
        "grid_power": 2900, "solar_power": 9900 if blocked else 0,
    })
    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw",
                        AsyncMock(return_value=(power_kw, True)))
    monkeypatch.setattr(actions, "_ev_can_take_power", lambda *a, **k: not blocked)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability",
                        AsyncMock(return_value=True))
    _set_external_policy(hass, vin, "override")

    async def ticks():
        for _ in range(2):
            await actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin)

    asyncio.run(ticks())
    assert calls == expected


@pytest.mark.parametrize(
    ("current_amps", "power_kw", "charging", "starts", "expected_amps"),
    [
        # Ticket 231, 2026-12-22: cabin overheat protection drew 1.5-1.9 kW on
        # a stopped three-phase car. It was read as charging, so the session
        # moved between 13 A and 14 A and never sent a Start.
        (13, 1.52, "stopped", 1, []),
        (13, 1.88, "stopped", 1, []),
        # From 0 A the first tick writes the rate; the next one sees the car
        # is not following it.
        (0, 1.52, "stopped", 1, []),
        # A stopped car at 0 kW already started; a charging car needs no Start.
        (13, 0.0, "stopped", 1, []),
        (13, 1.52, "charging", 0, [14]),
        # Draw at a real charging rate outweighs a lagging stopped state.
        (13, 9.0, "stopped", 0, [24]),
    ],
)
def test_solar_surplus_starts_stopped_tesla_with_accessory_draw(
    monkeypatch, current_amps, power_kw, charging, starts, expected_amps,
):
    vin = "5YJ3E1EA1JF000001"
    charging_entity = "sensor.test_vehicle_charging"
    hass = _Hass([_State(charging_entity, charging)])
    state = _solar_surplus_state(current_amps=current_amps)
    state["params"].update(
        owner_mode="smart_schedule_solar_surplus", vehicle_vin=vin,
        voltage=240, phases=3, min_charge_amps=5, max_charge_amps=24,
        sustained_surplus_minutes=2, tesla_charging_state_entity=charging_entity,
    )
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})
    calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 93, "battery_power": -1260,
        "grid_power": -7515, "solar_power": 10908,
    })
    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw",
                        AsyncMock(return_value=(power_kw, True)))
    monkeypatch.setattr(actions, "_ev_can_take_power", lambda *a, **k: True)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability",
                        AsyncMock(return_value=True))
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_restart_owned_tesla", restart)
    _set_external_policy(hass, vin, "override")

    async def tick():
        await actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin)

    if not current_amps:
        asyncio.run(tick())
        assert state["current_amps"] >= 5
    asyncio.run(tick())
    assert restart.await_count == 0
    if starts:
        # The normal sustained-surplus delay still applies before the Start.
        assert state["high_surplus_start"] is not None
        state["high_surplus_start"] = datetime.now() - timedelta(minutes=3)
        asyncio.run(tick())
    assert restart.await_count == starts
    if not starts:
        assert calls == expected_amps


@pytest.mark.parametrize(
    "case,expected",
    [
        ("fresh", [0]),
        ("stale_power", []),
        ("stale_state", []),
        ("standby", []),
        ("stopped", []),
        ("different_vin", []),
        ("yield", []),
        ("manual", []),
        ("monitoring", []),
        ("retry", [0]),
    ],
)
def test_waiting_solar_surplus_checks_tesla_plugin_charge_below_battery_floor(
    monkeypatch, case, expected
):
    vin = "5YJ3E1EA1JF000001"
    charging_entity = f"sensor.{vin.lower()}_charging_state"
    now = datetime.now(timezone.utc)
    stale = now - timedelta(minutes=5)
    charging = _State(
        charging_entity,
        "stopped" if case == "stopped" else "charging",
        last_changed=stale if case == "stale_state" else now,
    )
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "monitoring_mode": case == "monitoring",
    })
    hass = _Hass([charging])
    _set_external_policy(hass, vin, "yield" if case == "yield" else "override")
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(
        hass, entry, vin, owner_mode="manual" if case == "manual" else "solar_surplus",
    )
    connector_vin = "5YJ3E1EA1JF000002" if case == "different_vin" else vin
    site_data = {
        "last_update": stale if case == "stale_power" else now,
        "ev_power_fallback_by_physical_key": {
            f"vehicle:{connector_vin.lower()}": 0.05 if case == "standby" else 1.19,
        },
    }
    hass.data["power_sync"][entry.entry_id]["tesla_coordinator"] = SimpleNamespace(data=site_data)
    state = _solar_surplus_state(current_amps=0)
    state.update(charging_started=False, paused=True)
    state["params"].update(
        owner_mode="solar_surplus",
        tesla_charging_state_entity=charging_entity,
    )
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {vin: state})
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 11.5,
        "grid_power": 0,
        "battery_power": 1590,
        "solar_power": 0,
    })
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability",
                        AsyncMock(return_value=True))
    monkeypatch.setattr(
        actions, "_get_observed_ev_power_reading_kw", AsyncMock(return_value=(0.0, False)),
    )
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", AsyncMock(return_value=None))
    stop = AsyncMock(return_value=case != "retry")
    monkeypatch.setattr(actions, "_set_vehicle_amps", stop)

    def tick():
        asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vin))

    tick()
    assert [call.args[3] for call in stop.await_args_list] == expected
    assert state["charging_started"] is False
    if not expected:
        assert "stop_outcome" not in state
        return

    outcome = state["stop_outcome"]
    assert outcome["status"] == ("failed" if case == "retry" else "unconfirmed")
    tick()
    assert stop.await_count == 1
    state["_battery_floor_stop_retry_at"] = 0
    site_data["last_update"] = stale
    tick()
    assert stop.await_count == 1
    assert state["stop_outcome"] == outcome
    site_data["last_update"] = outcome["requested_at"] + timedelta(microseconds=1)
    if case == "retry":
        stop.return_value = True
        tick()
        assert stop.await_count == 2
        outcome = state["stop_outcome"]
        assert outcome["status"] == "unconfirmed"
    calls_before_readback = stop.await_count
    site_data["ev_power_fallback_by_physical_key"][f"vehicle:{vin.lower()}"] = 0.0
    charging.state = "stopped"
    charging.last_changed = outcome["requested_at"] + timedelta(microseconds=1)
    charging.last_updated = charging.last_changed
    site_data["last_update"] = outcome["requested_at"] - timedelta(microseconds=1)
    tick()
    assert state["stop_outcome"] == outcome
    site_data["last_update"] = charging.last_changed
    tick()
    assert stop.await_count == calls_before_readback
    assert "stop_outcome" not in state


def test_solar_surplus_external_tesla_start_suspends_until_charge_ends(monkeypatch):
    stop_command_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    hass = _Hass([
        _State(
            "sensor.VIN123_charging_state",
            "charging",
            last_changed=stop_command_at + timedelta(seconds=30),
        ),
    ])
    vehicle_id = "VIN123"
    _set_external_policy(hass, vehicle_id)
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=11)
    state["params"]["notify_on_complete"] = False
    state["params"]["owner_mode"] = "solar_surplus"
    state["external_start_detection_armed"] = False
    state["last_stop_command_at"] = stop_command_at
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": 0,
            "battery_power": 1000,
            "solar_power": 600,
            "load_power": 1600,
        },
    )

    observation = {"power_kw": 0.24}

    async def observed_power(*args, **kwargs):
        return observation["power_kw"], True

    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        observed_power,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    override_state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert override_state["params"]["owner_mode"] == "solar_surplus"
    assert override_state["external_manual_override"] is True
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)[1]
    assert lease["owner"] == "external"
    assert lease["owner_mode"] == "external"
    assert "rate control suspended" in override_state["reason"]
    assert set_amps_calls == []

    hass.states._states["sensor.VIN123_charging_state"].state = "stopped"
    observation["power_kw"] = 0

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    resumed_state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert resumed_state["external_manual_override"] is False
    assert resumed_state["external_start_detection_armed"] is True
    assert resumed_state["charging_started"] is False
    assert set_amps_calls == []


def test_solar_surplus_external_tessie_start_uses_vin_device_entity(monkeypatch):
    stop_command_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    charging_entity = "sensor.n3bula_charging"
    hass = _Hass([
        _State(
            charging_entity,
            "charging",
            last_changed=stop_command_at + timedelta(seconds=30),
        ),
    ])
    vehicle_id = "LRW3F7FS1NC484342"
    _set_external_policy(hass, vehicle_id)
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=11)
    state["params"]["notify_on_complete"] = False
    state["params"]["owner_mode"] = "solar_surplus"
    state["params"]["tesla_charging_state_entity"] = charging_entity
    state["entity_max_rechecked"] = True
    state["external_start_detection_armed"] = False
    state["last_stop_command_at"] = stop_command_at
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": 0,
            "battery_power": 1000,
            "solar_power": 600,
            "load_power": 1600,
        },
    )

    async def observed_power(*args, **kwargs):
        return 0.24, True

    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        observed_power,
    )

    async def keep_resolved_capability(*args, **kwargs):
        return True

    monkeypatch.setattr(
        actions,
        "_refresh_dynamic_tesla_charger_capability",
        keep_resolved_capability,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    override_state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert override_state["external_manual_override"] is True
    assert "rate control suspended" in override_state["reason"]
    assert set_amps_calls == []


def test_solar_surplus_external_tesla_override_survives_power_telemetry_gap(
    monkeypatch,
):
    hass = _Hass([
        _State("sensor.VIN123_charging_state", "charging"),
    ])
    vehicle_id = "VIN123"
    _set_external_policy(hass, vehicle_id)
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["external_manual_override"] = True
    state["params"]["owner_mode"] = "solar_surplus"
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": -5000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    async def unavailable_power(*args, **kwargs):
        return 0.0, False

    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        unavailable_power,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state["external_manual_override"] is True
    assert "rate control suspended" in state["reason"]
    assert set_amps_calls == []


def test_solar_surplus_external_tesla_override_survives_state_telemetry_gap(
    monkeypatch,
):
    charging_entity = "sensor.n3bula_charging"
    hass = _Hass([
        _State(charging_entity, "unavailable"),
    ])
    vehicle_id = "VIN123"
    _set_external_policy(hass, vehicle_id)
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["external_manual_override"] = True
    state["params"]["owner_mode"] = "solar_surplus"
    state["params"]["tesla_charging_state_entity"] = charging_entity
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": -5000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    async def observed_power(*args, **kwargs):
        return 2.0, True

    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        observed_power,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state["external_manual_override"] is True
    assert "rate control suspended" in state["reason"]
    assert set_amps_calls == []


def test_solar_surplus_does_not_mistake_post_stop_lag_for_manual_start(monkeypatch):
    stop_command_at = datetime.now(timezone.utc)
    hass = _Hass([
        _State(
            "sensor.VIN123_charging_state",
            "charging",
            last_changed=stop_command_at - timedelta(seconds=30),
        ),
    ])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=11)
    state["external_start_detection_armed"] = False
    state["last_stop_command_at"] = stop_command_at
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": 0,
            "battery_power": 1000,
            "solar_power": 600,
            "load_power": 1600,
        },
    )

    async def observed_power(*args, **kwargs):
        return 0.24, True

    monkeypatch.setattr(
        actions,
        "_get_observed_ev_power_reading_kw",
        observed_power,
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert state.get("external_manual_override") is not True
    assert set_amps_calls == [0]


def test_solar_surplus_stop_delay_stops_after_elapsed_delay(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=8)
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=6)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 40,
            "grid_power": 2000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert actions._dynamic_ev_state["entry-1"][vehicle_id]["current_amps"] == 0
    assert set_amps_calls == [0]


@pytest.mark.parametrize("pending_start", [False, True])
def test_solar_surplus_restarts_start_delay_after_surplus_drops(monkeypatch, pending_start):
    vehicle_id = "VIN123"
    hass = _Hass([
        _State("sensor.VIN123_charging_state", "unavailable" if pending_start else "stopped"),
        _State(
            "sensor.VIN123_charger_power",
            "unavailable" if pending_start else "0",
            {"unit_of_measurement": "W"},
            last_updated=datetime.now(timezone.utc),
        ),
    ])
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=14 if pending_start else 0)
    if pending_start:
        actions._mark_tesla_plan_pending(state, 14)
    state["params"].update(
        vehicle_vin=vehicle_id,
        charger_power_entity="sensor.VIN123_charger_power",
        household_buffer_kw=0,
    )
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    live_status = {
        "battery_soc": 100,
        "grid_power": 0,
        "battery_power": 0,
        "solar_power": 0,
        "load_power": 0,
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, live_status)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    assert state["high_surplus_start"] is None

    # Low-surplus floor handling is independent from the new Start window.
    amps_after_dip = state["current_amps"]
    commands_after_dip = set_amps_calls.copy()
    live_status["grid_power"] = -3500
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    assert state["high_surplus_start"] is not None
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    start.assert_not_awaited()
    assert set_amps_calls == commands_after_dip
    assert state["current_amps"] == amps_after_dip
    if pending_start:
        assert state["transport_recovery_pending"]


def test_solar_surplus_restarts_tesla_when_stopped_observation_replaces_commanded_load(
    monkeypatch,
):
    """A stopped Tesla must not reserve its stale Solar Surplus amp target."""
    hass = _Hass([
        _State("sensor.VIN123_charging_state", "stopped"),
        _State(
            "sensor.VIN123_charger_power",
            "0",
            {"unit_of_measurement": "W"},
            last_updated=datetime.now(timezone.utc),
        ),
    ])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=24)
    state["params"]["vehicle_vin"] = vehicle_id
    state["params"]["charger_power_entity"] = "sensor.VIN123_charger_power"
    # A 1.5 kW export cap with no buffer is a reachable 240 V / 6 A start.
    state["params"]["household_buffer_kw"] = 0
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}

    start_calls: list[dict] = []

    async def fake_start_ev(hass, config_entry, params, context=None):
        start_calls.append(params)
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_ev)
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "grid_power": -1500,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        },
    )

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    assert start_calls and start_calls[0]["vehicle_vin"] == vehicle_id
    # A stopped Tesla with no prior charge rate needs the computed Solar
    # Surplus target during start settlement, before the later rate update.
    assert start_calls[0]["amps"] == 6
    assert set_amps_calls == [6]
    assert actions._dynamic_ev_state["entry-1"][vehicle_id]["current_amps"] == 6
    assert actions._dynamic_ev_state["entry-1"][vehicle_id]["target_amps"] == 6
    assert "Target: 6A" in actions._dynamic_ev_state["entry-1"][vehicle_id]["reason"]
    assert actions._dynamic_ev_state["entry-1"][vehicle_id]["high_surplus_start"] is None

    # Stale stopped telemetry after the restart must not replay the start
    # command forever once the short post-command grace period expires.
    state["last_start_command_at"] = datetime.now() - timedelta(seconds=91)
    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )
    assert len(start_calls) == 1
    assert set_amps_calls == [6]
    assert state["high_surplus_start"] is not None


def test_tesla_stopped_state_is_not_charge_complete_at_partial_soc():
    hass = _Hass([
        _State("sensor.VIN123_charging_state", "stopped"),
        _State("sensor.VIN123_battery_level", "69"),
    ])

    assert asyncio.run(actions._is_vehicle_charge_complete(hass, "VIN123")) is False


@pytest.mark.parametrize(
    ("scenario", "expect_start"),
    [
        ("open_contactor", True),
        ("closed_at_one_amp", False),
        ("stale_meter", False),
        ("meter_before_plug", False),
        ("different_vin", False),
        ("retained_previous_vin", False),
        ("newer_vehicle_charging", False),
        ("newer_charging_other_provider", False),
        ("newer_charging_other_car", True),
        ("contradictory_high_draw", False),
        ("contradictory_current", False),
        ("restart_grace", False),
    ],
)
def test_solar_surplus_uses_exact_wall_connector_contactor_for_standby_draw(
    monkeypatch, scenario, expect_start,
):
    vin = "5YJTEST0000000001"
    now = datetime.now(timezone.utc)
    serial = "GARAGE-WALL-CONNECTOR"
    power_entity = "sensor.tesla_wall_connector_total_power_2"
    charging_entity = "sensor.ev_charging_state"
    plug = _State("binary_sensor.tesla_wall_connector_vehicle_connected_2", "on",
                  last_changed=now - timedelta(seconds=60), last_reported=now)
    contactor = _State("binary_sensor.tesla_wall_connector_contactor_closed_2",
                       "on" if scenario == "closed_at_one_amp" else "off",
                       last_changed=now - timedelta(seconds=240),
                       last_reported=now - timedelta(seconds=240))
    identity = _State("sensor.wall_connector_2_vehicle",
                      "5YJTEST0000000002" if scenario == "different_vin" else vin,
                      last_changed=now - timedelta(seconds=70 if scenario == "retained_previous_vin" else 54))
    power_kw = {"closed_at_one_amp": "0.235", "contradictory_high_draw": "7.0"}.get(scenario, "0.1428")
    charging = scenario in {"closed_at_one_amp", "newer_vehicle_charging"}
    meter_age = {"stale_meter": 120, "meter_before_plug": 70}.get(scenario, 4)
    power = _State(power_entity, power_kw, {"unit_of_measurement": "kW"},
                   last_reported=now - timedelta(seconds=meter_age))
    current = _State("sensor.tesla_wall_connector_vehicle_current_2",
                     "1.0" if scenario in {"closed_at_one_amp", "contradictory_current"} else "0.6",
                     {"unit_of_measurement": "A"}, last_reported=now - timedelta(seconds=4))
    states = [
        plug, contactor, identity, power, current,
        _State("sensor.ev_reported_power", power_kw, {"unit_of_measurement": "kW"}, last_reported=now),
        _State(charging_entity, "charging" if charging else "stopped",
               last_changed=now - timedelta(seconds=1)),
    ]
    hass = _Hass(states, registry_entities={
        state.entity_id: SimpleNamespace(
            entity_id=state.entity_id, device_id=device_id, platform=platform,
        )
        for state, device_id, platform in (
            (plug, "local", "tesla_wall_connector"),
            (contactor, "local", "tesla_wall_connector"),
            (power, "local", "tesla_wall_connector"),
            (current, "local", "tesla_wall_connector"),
            (identity, "cloud", "teslemetry"),
        )
    }, registry_devices={
        "local": SimpleNamespace(id="local", serial_number=serial, identifiers={("tesla_wall_connector", serial)}),
        "cloud": SimpleNamespace(id="cloud", serial_number=serial, identifiers={("teslemetry", serial)}),
    })
    state = _solar_surplus_state(current_amps=0)
    state.update(charging_started=False, high_surplus_start=datetime.now() - timedelta(minutes=4))
    state["params"].update(owner_mode="smart_schedule_solar_surplus", vehicle_vin=vin,
                           tesla_charging_state_entity=charging_entity,
                           charger_power_entity="sensor.ev_reported_power")
    if scenario == "restart_grace":
        state["last_start_command_at"] = now
    if scenario in {"newer_charging_other_provider", "newer_charging_other_car"}:
        fleet_charging = _State("sensor.fleet_ev_charging", "charging",
                                last_changed=now - timedelta(seconds=1))
        hass.states._states[fleet_charging.entity_id] = fleet_charging
        hass.entity_registry.entities[fleet_charging.entity_id] = SimpleNamespace(
            entity_id=fleet_charging.entity_id, device_id="fleet", platform="tesla_fleet",
        )
        fleet_vin = vin if scenario == "newer_charging_other_provider" else "5YJTEST0000000002"
        hass.device_registry.devices["fleet"] = SimpleNamespace(id="fleet", identifiers={("tesla_fleet", fleet_vin)})
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", AsyncMock(return_value=True))
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100,
        "grid_power": -9000,
        "battery_power": 0,
        "solar_power": 9500,
        "load_power": 500,
    })

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin))

    if expect_start:
        start.assert_awaited_once()
        assert start.await_args.args[2]["vehicle_vin"] == vin
        assert start.await_args.args[2]["amps"] == 32
    else:
        start.assert_not_awaited()
    assert set_amps_calls == [32]


@pytest.mark.parametrize(
    ("charging", "amps", "age", "pending", "takeover", "release"),
    [
        ("Stopped", 0, 1, False, False, True),
        ("Charging", 0, 1, False, False, False),
        # Ticket 183: a car finished at its own limit is released without a
        # Stop; Scheduled then declines to restart it while it is Complete.
        ("Complete", 0, 1, False, False, True),
        ("Stopped", 8, 1, False, False, False),
        ("Stopped", 0, 900, False, False, False),
        ("Stopped", 0, 1, True, False, False),
        ("Stopped", 0, 1, False, True, False),
    ],
)
def test_scheduled_tesla_only_releases_fresh_stopped_zero_draw_session(
    monkeypatch, charging, amps, age, pending, takeover, release,
):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership

    vehicle = "5YJTEST00000000R4"
    now = datetime.now(timezone.utc)
    status_entity = "sensor.test_vehicle_charging"
    current_entity = "sensor.test_vehicle_charger_current"
    hass = _Hass([
        _State(status_entity, charging, last_reported=now - timedelta(seconds=age)),
        _State(current_entity, str(amps), {"unit_of_measurement": "A"}, last_reported=now),
    ])
    _install_native_ha_writer(hass, vehicle, status_entity, current_entity)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    physical_stop = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    entry = _Entry()
    lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="scheduled")
    cancel_timer = Mock()
    actions._dynamic_ev_state[entry.entry_id] = {vehicle: {
        "active": True,
        "current_amps": 32,
        "last_start_command_at": now - timedelta(minutes=10),
        "cancel_timer": cancel_timer,
        "transport_recovery_pending": pending,
        "params": {
            "owner_mode": "scheduled",
            "charger_type": "tesla",
        },
    }}
    if takeover:
        async def read_power_after_manual_takeover(*args):
            nonlocal lease
            lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="manual")
            return 0.0, True

        monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw", read_power_after_manual_takeover)

    assert asyncio.run(actions._release_stopped_scheduled_tesla(hass, entry, vehicle)) is release
    assert (vehicle in actions._dynamic_ev_state.get(entry.entry_id, {})) is not release
    assert get_ev_ownership(hass, entry, vehicle)[1] is (None if release else lease)
    assert cancel_timer.call_count == int(release)
    physical_stop.assert_not_awaited()


@pytest.mark.parametrize(
    ("observed_amps", "receipt_age", "configured_prefix", "released"),
    [(0, 2, "car", True), (7, 2, "car", False),
     (0, 900, "car", False), (0, 2, "other", False)],
)
def test_scheduled_ble_only_reconciles_from_exact_bridge_receipts(
    monkeypatch, observed_amps, receipt_age, configured_prefix, released,
):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership

    now = datetime.now(timezone.utc)
    receipt = (now - timedelta(seconds=receipt_age)).isoformat()
    hass = _Hass([
        _State("sensor.car_charging_state", "Stopped", last_reported=now),
        _State("sensor.car_charging_state_received", receipt),
        _State("sensor.car_charge_current", str(observed_amps),
               {"unit_of_measurement": "A"}, last_reported=now),
        _State("sensor.car_charge_current_received", receipt),
    ])
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    stop = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)
    entry = _Entry()
    entry.options = {
        "ev_provider": actions.EV_PROVIDER_TESLA_BLE,
        "tesla_ble_entity_prefix": configured_prefix,
    }
    vehicle = "ble_car"
    lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="scheduled")
    actions._dynamic_ev_state[entry.entry_id] = {vehicle: {
        "active": True,
        "current_amps": 32,
        "last_start_command_at": now - timedelta(minutes=10),
        "params": {"owner_mode": "scheduled", "charger_type": "tesla"},
    }}

    assert asyncio.run(actions._release_stopped_scheduled_tesla(hass, entry, vehicle)) is released
    assert get_ev_ownership(hass, entry, vehicle)[1] is (None if released else lease)
    stop.assert_not_awaited()


@pytest.mark.parametrize(
    ("native_state", "native_age", "native_amps", "native_watts", "ble_age", "mapped_prefix", "released"),
    [
        ("unavailable", 0, 0, 0, 2, "car", True),
        ("Charging", 900, 0, 0, 2, "car", True),
        ("Charging", 0, 0, 0, 2, "car", False),
        ("unavailable", 0, 9, 0, 2, "car", False),
        ("unavailable", 0, 0, 1200, 2, "car", False),
        ("unavailable", 0, 0, 0, 900, "car", False),
        ("unavailable", 0, 0, 0, 2, "other", False),
    ],
)
def test_scheduled_vin_reconciles_from_paired_ble_when_native_status_unusable(
    monkeypatch, native_state, native_age, native_amps, native_watts, ble_age, mapped_prefix, released,
):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership

    now = datetime.now(timezone.utc)
    receipt = (now - timedelta(seconds=ble_age)).isoformat()
    vehicle = "5YJTEST00000000R4"
    status_id = "sensor.test_vehicle_charging"
    current_id = "sensor.test_vehicle_charger_current"
    power_id = "sensor.test_vehicle_charger_power"
    hass = _Hass([
        _State(status_id, native_state, last_reported=now - timedelta(seconds=native_age)),
        _State(current_id, str(native_amps), {"unit_of_measurement": "A"}, last_reported=now),
        _State(power_id, str(native_watts), {"unit_of_measurement": "W"}, last_reported=now),
        _State("sensor.car_charging_state", "Stopped", last_reported=now),
        _State("sensor.car_charging_state_received", receipt),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_reported=now),
        _State("sensor.car_charge_current_received", receipt),
        _State("sensor.car_charge_power", "unavailable", last_reported=now),
        _State("sensor.car_charge_power_received", receipt),
    ])
    _install_native_ha_writer(hass, vehicle, status_id, current_id, power_id, platform="teslemetry")
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    stop = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)
    entry = _Entry()
    entry.options = {
        "ev_provider": actions.EV_PROVIDER_BOTH,
        "tesla_ble_entity_prefix": "car,other",
        "tesla_ble_vehicle_mapping": f"{vehicle}={mapped_prefix}",
    }
    lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="scheduled")
    actions._dynamic_ev_state[entry.entry_id] = {vehicle: {
        "active": True,
        "current_amps": 32,
        "last_start_command_at": now - timedelta(minutes=10),
        "params": {"owner_mode": "scheduled", "charger_type": "tesla"},
    }}

    assert asyncio.run(actions._release_stopped_scheduled_tesla(hass, entry, vehicle)) is released
    assert get_ev_ownership(hass, entry, vehicle)[1] is (None if released else lease)
    stop.assert_not_awaited()


@pytest.mark.parametrize(
    ("native_state", "native_age", "native_amps", "ble_state", "released"),
    [
        # Ticket 183: the car finished at its own charge limit mid-window.
        ("Charging", 900, 0, "Complete", True),
        ("Complete", 0, 0, "Complete", True),
        ("Complete", 0, 0, "Stopped", True),
        ("Complete", 0, 9, "Complete", False),
        ("Charging", 0, 0, "Complete", False),
        ("Charging", 900, 0, "Charging", False),
    ],
)
def test_scheduled_vin_releases_a_car_that_completed_at_its_limit(
    monkeypatch, native_state, native_age, native_amps, ble_state, released,
):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership

    now = datetime.now(timezone.utc)
    receipt = (now - timedelta(seconds=2)).isoformat()
    vehicle = "5YJTEST00000000R4"
    status_id = "sensor.test_vehicle_charging"
    current_id = "sensor.test_vehicle_charger_current"
    power_id = "sensor.test_vehicle_charger_power"
    hass = _Hass([
        _State(status_id, native_state, last_reported=now - timedelta(seconds=native_age)),
        _State(current_id, str(native_amps), {"unit_of_measurement": "A"}, last_reported=now),
        _State(power_id, "0", {"unit_of_measurement": "W"}, last_reported=now),
        _State("sensor.car_charging_state", ble_state, last_reported=now),
        _State("sensor.car_charging_state_received", receipt),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_reported=now),
        _State("sensor.car_charge_current_received", receipt),
        _State("sensor.car_charge_power", "unavailable", last_reported=now),
        _State("sensor.car_charge_power_received", receipt),
    ])
    _install_native_ha_writer(hass, vehicle, status_id, current_id, power_id, platform="teslemetry")
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    stop = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)
    entry = _Entry()
    entry.options = {
        "ev_provider": actions.EV_PROVIDER_BOTH,
        "tesla_ble_entity_prefix": "car",
        "tesla_ble_vehicle_mapping": f"{vehicle}=car",
    }
    lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="scheduled")
    actions._dynamic_ev_state[entry.entry_id] = {vehicle: {
        "active": True,
        "current_amps": 32,
        "last_start_command_at": now - timedelta(minutes=10),
        "params": {"owner_mode": "scheduled", "charger_type": "tesla"},
    }}

    assert asyncio.run(actions._release_stopped_scheduled_tesla(hass, entry, vehicle)) is released
    assert get_ev_ownership(hass, entry, vehicle)[1] is (None if released else lease)
    stop.assert_not_awaited()  # releasing control never sends Stop


@pytest.mark.parametrize(
    ("ble_state", "ble_age", "native_state", "complete", "status_id"),
    [
        ("Complete", 2, "Charging", True, "sensor.test_vehicle_charging"),    # a current bridge report wins
        ("Stopped", 2, "Complete", False, "sensor.test_vehicle_charging"),    # limit raised; bridge is current
        ("Complete", 900, "Charging", False, "sensor.test_vehicle_charging"),  # stale bridge falls back to native
        ("Complete", 900, "Complete", True, "sensor.test_vehicle_charging"),
        ("Complete", 900, "Complete", True, "sensor.test_vehicle_charge_state"),
        # Unplugging a finished car: the cloud saw it before the bridge did (ticket 206)
        ("Complete", 900, "Disconnected", True, "sensor.test_vehicle_charging"),
        ("Complete", 900, "Stopped", False, "sensor.test_vehicle_charging"),
    ],
)
def test_scheduled_charge_complete_prefers_a_current_paired_ble_report(
    monkeypatch, ble_state, ble_age, native_state, complete, status_id,
):
    now = datetime.now(timezone.utc)
    vehicle = "5YJTEST00000000R4"
    current_id = "sensor.test_vehicle_charger_current"
    hass = _Hass([
        _State(status_id, native_state, last_reported=now),
        _State(current_id, "0", {"unit_of_measurement": "A"}, last_reported=now),
        _State("sensor.car_charging_state", ble_state, last_reported=now),
        _State("sensor.car_charging_state_received", (now - timedelta(seconds=ble_age)).isoformat()),
    ])
    _install_native_ha_writer(hass, vehicle, status_id, current_id, platform="teslemetry")
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    entry = _Entry()
    entry.options = {
        "ev_provider": actions.EV_PROVIDER_BOTH,
        "tesla_ble_entity_prefix": "car",
        "tesla_ble_vehicle_mapping": f"{vehicle}=car",
    }

    assert asyncio.run(actions._scheduled_tesla_charge_complete(hass, entry, vehicle)) is complete


@pytest.mark.parametrize(
    ("ble_state", "linked_ago", "amps", "complete"),
    [
        ("Complete", 3600, "0", True),   # quiet since it finished, same link (ticket 480)
        ("Complete", 60, "0", False),    # link came up after the reading: check again
        ("Complete", None, "0", False),  # link down
        ("Complete", 3600, "9", False),  # a reading still shows draw
        ("Stopped", 3600, "0", False),
    ],
)
@pytest.mark.parametrize("link_entity", ["ble_status", "present"])
def test_scheduled_ble_only_car_stays_complete_on_the_same_link(
    monkeypatch, ble_state, linked_ago, amps, complete, link_entity,
):
    now = datetime.now(timezone.utc)
    reported = now - timedelta(seconds=900)
    hass = _Hass([
        _State("sensor.car_charging_state", ble_state, last_reported=reported),
        _State("sensor.car_charge_current", amps, {"unit_of_measurement": "A"}, last_reported=reported),
        _State(
            f"binary_sensor.car_{link_entity}",
            "off" if linked_ago is None else "on",
            last_changed=now - timedelta(seconds=linked_ago or 60),
        ),
    ])
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    entry = _Entry()
    entry.options = {
        "ev_provider": actions.EV_PROVIDER_TESLA_BLE,
        "tesla_ble_entity_prefix": "car",
    }

    assert asyncio.run(actions._scheduled_tesla_charge_complete(hass, entry, "ble_car")) is complete


@pytest.mark.parametrize("recovered", [False, True])
def test_solar_recovery_retries_with_possible_load_and_unavailable_telemetry(
    monkeypatch, caplog, recovered,
):
    """An unknown Start must reach recovery even while its possible amps stay reserved."""
    vehicle_id = "VIN123"
    hass = _Hass([
        _State("sensor.VIN123_charging_state", "unavailable"),
        _State("sensor.VIN123_charger_power", "unavailable", {"unit_of_measurement": "W"}),
    ])
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=14)
    state["params"].update(vehicle_vin=vehicle_id,
        charger_power_entity="sensor.VIN123_charger_power", household_buffer_kw=0)
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    actions._mark_tesla_plan_pending(state, 14)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": -3500, "battery_power": 0,
        "solar_power": 4000, "load_power": 500,
    })
    attempts = []

    async def start(_hass, _entry, params, context=None):
        attempts.append(dict(params))
        # The possible load must survive through recovery admission.
        assert state["current_amps"] == 14
        assert params["_tesla_plan_recovery_attempt"] is True
        params["_tesla_transport_recovery_pending"] = not recovered
        return True if recovered else None

    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    assert len(attempts) == 1
    # Possible load is an electrical reservation, not measured solar that
    # can fund a new Start. Only the 3.5 kW export can fund this retry.
    assert attempts[0]["amps"] <= round(3500 / 240)
    if recovered:
        assert not state.get("transport_recovery_pending")
    else:
        assert state["transport_recovery_pending"]
        assert "Tesla Start is waiting for fresh charging-state confirmation" in caplog.text
        assert "Failed to send start charging command" not in caplog.text
        assert state["current_amps"] >= 14
        assert set_calls == []
        # A 30s update must not spin another expensive recovery request.
        asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
        assert len(attempts) == 1


@pytest.mark.parametrize("current_suffix", ["charge_current", "charger_current"])
@pytest.mark.parametrize("charging_suffix", ["charging_state", "charging"])
def test_ble_solar_restart_uses_zero_current_without_power_sensor(monkeypatch, current_suffix, charging_suffix):
    """A BLE car reporting Stopped and 0 A must receive start, not only amps."""
    vehicle_id = "ble_snowflake"
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State(f"sensor.snowflake_{charging_suffix}", "Stopped", last_updated=now),
        _State(f"sensor.snowflake_{current_suffix}", "0", {"unit_of_measurement": "A"}, last_updated=now),
        _State("binary_sensor.snowflake_charger", "on"),
        _State("sensor.other_charging_state", "Charging", last_updated=now),
        _State("sensor.other_charge_current", "16", last_updated=now),
    ])
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=16)
    state["params"].update(vehicle_vin=vehicle_id, owner_mode="smart_schedule_solar_surplus", household_buffer_kw=0)
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 52, "grid_power": 0, "battery_power": -3840,
        "solar_power": 4500, "load_power": 660,
    })
    starts = []

    async def start(_hass, _entry, params, context=None):
        starts.append(params)
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    assert len(starts) == 1
    assert starts[0]["vehicle_vin"] == vehicle_id
    assert starts[0]["amps"] == 16
    assert set_calls == [16]
    assert state["high_surplus_start"] is None


@pytest.mark.parametrize("case", [
    "stale_current", "stale_state", "positive_current", "unknown_current",
    "wrong_unit", "other_vehicle", "writable_limit", "missing_timestamp",
])
def test_ble_zero_draw_fallback_requires_fresh_same_vehicle_measurements(case):
    now = datetime.now(timezone.utc)
    current_id = "sensor.snowflake_charge_current"
    current_value = "0"
    current_unit = "A"
    current_time = state_time = now
    if case == "stale_current":
        current_time = now - timedelta(minutes=5)
    elif case == "stale_state":
        state_time = now - timedelta(minutes=5)
    elif case == "positive_current":
        current_value = "16"
    elif case == "unknown_current":
        current_value = "unavailable"
    elif case == "wrong_unit":
        current_unit = "W"
    elif case == "other_vehicle":
        current_id = "sensor.other_charge_current"
    elif case == "writable_limit":
        current_id = "number.snowflake_charging_amps"
    elif case == "missing_timestamp":
        current_time = None
    hass = _Hass([
        _State("sensor.snowflake_charging_state", "Stopped", last_updated=state_time),
        _State(current_id, current_value, {"unit_of_measurement": current_unit}, last_updated=current_time),
    ])
    assert asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "ble_snowflake", {"charger_type": "tesla"},
    )) == (0.0, False)


@pytest.mark.parametrize("current_suffix", ["charge_current", "charger_current"])
def test_ble_grid_schedule_reconciles_stopped_current_without_power(monkeypatch, current_suffix):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    hass = _Hass([
        _State("sensor.snowflake_charging", "Stopped", last_updated=now),
        _State(f"sensor.snowflake_{current_suffix}", "0", {"unit_of_measurement": "A"}, last_updated=now),
        _State("sensor.other_charge_current", "16", {"unit_of_measurement": "A"}, last_updated=now),
    ])
    state = _solar_surplus_state(current_amps=16)
    state["params"].update(owner_mode="smart_schedule", dynamic_mode="battery_target")
    assert asyncio.run(actions._reconcile_stopped_smart_schedule_tesla(
        hass, _Entry(), "ble_snowflake", state,
    )) is True
    assert state["current_amps"] == state["target_amps"] == 0
    assert state["charging_started"] is False
    assert state["physical_restart_required"] is True


@pytest.mark.parametrize("bad_sample", ["current", "state"])
@pytest.mark.parametrize("offset_seconds", [-300, 300])
def test_ble_grid_recovery_rejects_stale_or_future_samples(monkeypatch, bad_sample, offset_seconds):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    invalid_time = now + timedelta(seconds=offset_seconds)
    hass = _Hass([
        _State("sensor.snowflake_charging", "Stopped", last_updated=invalid_time if bad_sample == "state" else now),
        _State("sensor.snowflake_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=invalid_time if bad_sample == "current" else now),
    ])
    state = _solar_surplus_state(current_amps=16)
    state["params"].update(owner_mode="smart_schedule", dynamic_mode="battery_target")
    assert asyncio.run(actions._reconcile_stopped_smart_schedule_tesla(
        hass, _Entry(), "ble_snowflake", state,
    )) is False
    assert state["current_amps"] == state["target_amps"] == 16
    assert "physical_restart_required" not in state


@pytest.mark.parametrize(
    ("owner_mode", "export_w", "expected_amps"),
    [
        ("manual_solar_surplus", 3840, 16),
        ("manual_solar_surplus", 0, None),
        ("smart_schedule_solar_surplus", 3840, None),
    ],
)
def test_solar_start_with_future_smart_schedule(
    monkeypatch, owner_mode, export_w, expected_amps
):
    vehicle_id = "ble_snowflake"
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.snowflake_charging_state", "Stopped", last_updated=now),
        _State("sensor.snowflake_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
        _State("binary_sensor.snowflake_charger", "on"),
    ])
    entry = _Entry()
    current_slot = SimpleNamespace()
    future_slot = SimpleNamespace(timestamp=now + timedelta(days=1))
    hass.data["power_sync"][entry.entry_id].update(
        auto_schedule_executor=SimpleNamespace(
            _settings={vehicle_id: SimpleNamespace(enabled=True)},
        ),
        optimization_coordinator=SimpleNamespace(
            _get_current_action=lambda: current_slot,
            _current_schedule=SimpleNamespace(
                actions=[current_slot, future_slot], last_updated=now,
            ),
            _last_ev_charge_schedule_updated=now,
            _last_ev_charge_by_vehicle_w={vehicle_id: [0, 3840]},
        ),
    )
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    assert actions._optimizer_planned_ev_charge_kw(hass, entry, vehicle_id) == 0.0

    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["params"].update(
        vehicle_vin=vehicle_id, owner_mode=owner_mode, household_buffer_kw=0,
    )
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    monkeypatch.setattr(actions, "_dynamic_ev_state", {entry.entry_id: {vehicle_id: state}})
    set_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 52, "grid_power": -export_w, "battery_power": 0,
        "solar_power": export_w + 660, "load_power": 660,
    })
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id))

    if expected_amps is None:
        start.assert_not_awaited()
        assert set_calls == []
    else:
        start.assert_awaited_once()
        assert start.await_args.args[2]["amps"] == expected_amps
        assert set_calls == [expected_amps]


@pytest.mark.parametrize(
    ("owner_mode", "window", "expected_amps"),
    [
        # Live W3RT1E case: Smart Schedule's only window is tomorrow 10:00,
        # the battery is full and solar is exporting.
        ("smart_schedule_solar_surplus", "tomorrow", 16),
        ("solar_surplus", "tomorrow", 16),
        # A zero inside a planned window stays an explicit LP pause.
        ("smart_schedule_solar_surplus", "now", None),
        # An away/unplugged gate is a described slot, not an absent plan.
        ("smart_schedule_solar_surplus", "unavailable_now", None),
    ],
)
def test_solar_surplus_ignores_optimizer_zero_outside_planned_windows(
    monkeypatch, owner_mode, window, expected_amps
):
    vehicle_id = "ble_snowflake"
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.snowflake_charging_state", "Stopped", last_updated=now),
        _State("sensor.snowflake_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
        _State("binary_sensor.snowflake_charger", "on"),
    ])
    entry = _Entry()
    current_slot = SimpleNamespace()
    future_slot = SimpleNamespace(timestamp=now + timedelta(days=1))
    if window == "tomorrow":
        segments = [{
            "start": (now + timedelta(hours=20)).isoformat(),
            "end": (now + timedelta(hours=24)).isoformat(),
            "window_source": "grid_offpeak", "max_power_kw": 7.36,
        }]
    else:
        segments = [{
            "start": (now - timedelta(minutes=5)).isoformat(),
            "end": (now + timedelta(minutes=30)).isoformat(),
            "window_source": "solar_surplus" if window == "now" else "unavailable_now",
            "max_power_kw": 3.0 if window == "now" else 0.0,
        }]
    hass.data["power_sync"][entry.entry_id].update(
        auto_schedule_executor=SimpleNamespace(
            _settings={vehicle_id: SimpleNamespace(enabled=True)},
            enabled_target_soc=lambda _vid: None,
        ),
        optimization_coordinator=SimpleNamespace(
            _get_current_action=lambda: current_slot,
            _current_schedule=SimpleNamespace(
                actions=[current_slot, future_slot], last_updated=now,
            ),
            _last_ev_charge_schedule_updated=now,
            _last_ev_charge_by_vehicle_w={vehicle_id: [0, 3840]},
            _last_ev_optimizer_policy={vehicle_id: {"segments": segments}},
        ),
    )
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    assert actions._optimizer_planned_ev_charge_kw(hass, entry, vehicle_id) == 0.0
    assert actions._optimizer_ev_slot_outside_planned_window(
        hass, entry, vehicle_id
    ) is (window == "tomorrow")

    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["params"].update(
        vehicle_vin=vehicle_id, owner_mode=owner_mode, household_buffer_kw=0,
    )
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    monkeypatch.setattr(actions, "_dynamic_ev_state", {entry.entry_id: {vehicle_id: state}})
    set_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": -3840, "battery_power": 0,
        "solar_power": 3840 + 660, "load_power": 660,
    })
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id))

    if expected_amps is None:
        start.assert_not_awaited()
        assert set_calls == []
    else:
        start.assert_awaited_once()
        assert start.await_args.args[2]["amps"] == expected_amps
        assert set_calls == [expected_amps]


def test_optimizer_window_policy_fails_closed_when_missing_or_malformed():
    entry = _Entry()
    hass = _Hass([])
    assert actions._optimizer_ev_slot_outside_planned_window(hass, entry, "v") is False
    for policy in (None, {}, {"v": {}}, {"v": {"segments": "x"}},
                   {"v": {"segments": [{"start": "bad", "end": "bad"}]}}):
        hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = (
            SimpleNamespace(_last_ev_optimizer_policy=policy)
        )
        assert actions._optimizer_ev_slot_outside_planned_window(hass, entry, "v") is False


@pytest.mark.parametrize("block", ["lp_zero", "no_surplus", "start_grace"])
def test_ble_stopped_recovery_preserves_solar_start_gates(monkeypatch, block):
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.snowflake_charging_state", "Stopped", last_updated=now),
        _State("sensor.snowflake_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
        _State("binary_sensor.snowflake_charger", "on"),
    ])
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=16)
    state["params"].update(vehicle_vin="ble_snowflake", owner_mode="smart_schedule_solar_surplus")
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    if block == "start_grace":
        state["last_start_command_at"] = datetime.now()
    actions._dynamic_ev_state["entry-1"] = {"ble_snowflake": state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 52, "grid_power": 0,
        "battery_power": 0 if block == "no_surplus" else -3840,
        "solar_power": 4500, "load_power": 660,
    })
    if block == "lp_zero":
        monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *args: 0.0)

    async def unexpected_start(*args, **kwargs):
        raise AssertionError("Stopped telemetry cannot bypass the solar start gates")

    monkeypatch.setattr(actions, "_action_start_ev_charging", unexpected_start)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_snowflake"))


def test_stopped_tesla_requires_available_numeric_zero_power_for_stale_load_override():
    missing_hass = _Hass([])
    unavailable_hass = _Hass([
        _State("sensor.VIN123_charger_power", "unavailable"),
    ])
    nonnumeric_hass = _Hass([
        _State("sensor.VIN123_charger_power", "not-a-number"),
    ])
    params = {
        "charger_type": "tesla",
        "charger_power_entity": "sensor.VIN123_charger_power",
    }

    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            missing_hass,
            "VIN123",
            params,
        )
    ) == (0.0, False)
    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            unavailable_hass,
            "VIN123",
            params,
        )
    ) == (0.0, False)
    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            nonnumeric_hass,
            "VIN123",
            params,
        )
    ) == (0.0, False)


def test_solar_surplus_rejects_stale_ev_power_that_home_load_would_reject():
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State(
            "sensor.VIN123_charger_power",
            "2000",
            {"unit_of_measurement": "W"},
            last_updated=now - timedelta(seconds=91),
        ),
        _State(
            "sensor.VIN456_charger_power",
            "2000",
            {"unit_of_measurement": "W"},
            last_updated=now - timedelta(seconds=89),
        ),
    ])

    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            hass,
            "VIN123",
            {"charger_power_entity": "sensor.VIN123_charger_power"},
        )
    ) == (0.0, False)
    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            hass,
            "VIN456",
            {"charger_power_entity": "sensor.VIN456_charger_power"},
        )
    ) == (2.0, True)


def test_solar_surplus_reads_fresh_power_for_a_synthetic_ble_loadpoint():
    hass = _Hass([
        _State(
            "sensor.tesla_ble_charge_power",
            "1000",
            {"unit_of_measurement": "W"},
            last_updated=datetime.now(timezone.utc),
        ),
    ])

    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            hass, "ble_tesla_ble", {"charger_type": "tesla"}
        )
    ) == (1.0, True)


def test_solar_surplus_stopped_tesla_keeps_commanded_fallback_without_power_source(
    monkeypatch,
):
    for power_state in (None, "unavailable"):
        states = [_State("sensor.VIN123_charging_state", "stopped")]
        if power_state is not None:
            states.append(_State("sensor.VIN123_charger_power", power_state))
        hass = _Hass(states)
        vehicle_id = "VIN123"
        actions._dynamic_ev_state.clear()
        state = _solar_surplus_state(current_amps=24)
        state["params"].update(
            {
                "vehicle_vin": vehicle_id,
                "charger_power_entity": "sensor.VIN123_charger_power",
                "household_buffer_kw": 0.3,
            }
        )
        state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
        actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
        start_calls: list[dict] = []

        async def fake_start_ev(hass, config_entry, params, context=None):
            start_calls.append(params)
            return True

        monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start_ev)
        set_amps_calls = _install_solar_surplus_runtime_stubs(
            monkeypatch,
            {
                "battery_soc": 100,
                "grid_power": -2100,
                "battery_power": 0,
                "solar_power": 0,
                "load_power": 0,
            },
        )

        asyncio.run(
            actions._dynamic_ev_update_surplus(
                hass,
                _Entry(),
                "entry-1",
                vehicle_id,
            )
        )

        assert start_calls == []
        assert set_amps_calls == [32]
        assert state["current_amps"] == 32


def test_tesla_restart_telemetry_pending_accepts_timezone_aware_timestamp():
    state = {"last_start_command_at": datetime.now(timezone.utc)}

    assert actions._tesla_restart_telemetry_pending(state) is True


def test_clear_tracked_session_does_not_send_physical_stop():
    hass = _Hass([_State("switch.ev_charge", "on")])
    cancelled = []
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "VIN123": {
            "active": True,
            "params": {"dynamic_mode": "manual", "charger_type": "tesla"},
            "cancel_timer": lambda: cancelled.append(True),
            "session_id": None,
        }
    }

    asyncio.run(actions.clear_tracked_ev_charging_session(hass, _Entry(), "VIN123"))

    assert actions._dynamic_ev_state == {}
    assert cancelled == [True]
    assert hass.data["power_sync"]["entry-1"]["ev_ownership"] == {}
    assert hass.data["power_sync"]["entry-1"]["ev_last_command"]["VIN123"]["command"] == "release"
    assert hass.services.calls == []


def test_zaptec_waiting_without_installation_current_fails_start():
    hass, client = _zaptec_hass({"charger_operation_mode": "connected_waiting"})

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _zaptec_entry(),
            {"charger_type": "zaptec"},
        )
    )

    assert result is False
    assert client.calls == []


def test_zaptec_waiting_sets_current_without_resume():
    hass, client = _zaptec_hass({"charger_operation_mode": "connected_waiting"})

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _zaptec_entry("installation-1"),
            {"charger_type": "zaptec"},
        )
    )

    assert result is True
    assert client.calls == [("set_installation_current", "installation-1", 16)]


def test_zaptec_waiting_start_records_pending_authorization():
    hass, _client = _zaptec_hass({"charger_operation_mode": "connected_waiting"})
    params = {"charger_type": "zaptec"}

    result = asyncio.run(
        actions._start_zaptec_charging(
            hass,
            _zaptec_entry("installation-1"),
            amps=16,
            params=params,
        )
    )

    assert result is True
    assert params["_zaptec_pending_start"] is True


def test_zaptec_charging_mode_at_zero_watts_arms_instead_of_reporting_started():
    hass, client = _zaptec_hass({
        "charger_operation_mode": "charging", "total_charge_power_w": 0,
        "phase_a_current": 0, "phase_b_current": 0, "phase_c_current": 0,
    })
    params = {"charger_type": "zaptec"}

    assert asyncio.run(actions._action_start_ev_charging(
        hass, _zaptec_entry("installation-1"), params,
    ))
    assert client.calls == [("set_installation_current", "installation-1", 16)]
    assert params["_zaptec_pending_start"] is True


@pytest.mark.parametrize("mode,scheduled", [("connected_finished", False), ("charging_paused", True)])
def test_zaptec_resume_avoids_finished_and_scheduled_sessions(mode, scheduled):
    hass, client = _zaptec_hass({
        "charger_operation_mode": mode, "total_charge_power_w": 0,
        "cable_locked": True, "schedule_active": scheduled,
    })

    assert not asyncio.run(actions._action_start_ev_charging(
        hass, _zaptec_entry("installation-1"), {"charger_type": "zaptec", "amps": 16},
    ))
    assert client.calls == []


def test_zaptec_waiting_stop_does_not_ignore_phase_current():
    hass, client = _zaptec_hass({
        "charger_operation_mode": "connected_waiting", "total_charge_power_w": 0,
        "phase_a_current": 12,
    })

    assert asyncio.run(actions._action_stop_ev_charging(
        hass, _zaptec_entry("installation-1"), {"charger_type": "zaptec"},
    ))
    assert client.calls == [("stop_charging", "charger-1")]


def test_zaptec_resume_reuses_only_freshly_verified_unchanged_allocation(monkeypatch):
    zaptec_api = importlib.import_module("power_sync.zaptec_api")
    clock = [10000.0]
    monkeypatch.setattr(
        zaptec_api, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
    )
    client = zaptec_api.ZaptecCloudClient("user@example.com", "password")
    client._request = AsyncMock(side_effect=[
        {}, {"id": "charger-1", "installationId": "installation-1"},
        {"availableCurrentPhase1": 16, "availableCurrentPhase2": 16, "availableCurrentPhase3": 16},
        {},
    ])
    hass, _ = _zaptec_hass({"charger_operation_mode": "charging_paused", "cable_locked": True})
    hass.data["power_sync"]["entry-1"]["zaptec_client"] = client

    async def replay():
        await client.set_installation_current("installation-1", 16)
        clock[0] += 30
        assert await actions._start_zaptec_charging(hass, _zaptec_entry("installation-1"), amps=16) is True

    asyncio.run(replay())
    assert [(call.args[0], call.args[1]) for call in client._request.await_args_list] == [
        ("POST", "/api/installation/installation-1/update"),
        ("GET", "/api/chargers/charger-1"),
        ("GET", "/api/installation/installation-1"),
        ("POST", "/api/chargers/charger-1/SendCommand/507"),
    ]


def test_zaptec_waiting_pending_start_pauses_without_deauthorizing():
    hass, client = _zaptec_hass({"charger_operation_mode": "connected_waiting"})

    result = asyncio.run(
        actions._set_vehicle_amps_unchecked(
            hass,
            _zaptec_entry("installation-1"),
            "zaptec_standalone",
            0,
            {
                "charger_type": "zaptec",
                "_zaptec_pending_start": True,
            },
        )
    )

    assert result is True
    assert client.calls == [("stop_charging", "charger-1")]


@pytest.mark.parametrize("stop_mode", ["connected_waiting", "charging"])
def test_zaptec_price_stop_keeps_authorization_for_next_resume(stop_mode):
    """Ticket 186: a price stop must not deauthorize the charger.

    DeauthorizeAndStop ends the authorized session, so a charger that
    requires authorization sits waiting for the app/RFID and the next
    price-level start cannot restart it.  The stop must be a reversible
    StopChargingFinal pause that the next start resumes.
    """
    hass, client = _zaptec_hass({
        "charger_operation_mode": stop_mode, "total_charge_power_w": 0,
        "cable_locked": True,
    })
    entry = _zaptec_entry("installation-1")

    assert asyncio.run(actions._set_vehicle_amps_unchecked(
        hass, entry, "zaptec_standalone", 0,
        {"charger_type": "zaptec", "_zaptec_pending_start": True},
    )) is True
    assert client.calls == [("stop_charging", "charger-1")]

    # The charger reports the final-stop pause; the next cheap price resumes it.
    hass.data["power_sync"]["entry-1"]["zaptec_cached_state"].update(
        charger_operation_mode="charging_paused", schedule_active=False,
    )
    client.calls.clear()
    assert asyncio.run(actions._action_start_ev_charging(
        hass, entry, {"charger_type": "zaptec", "amps": 16},
    ))
    assert ("resume_charging", "charger-1") in client.calls
    assert all(call[0] != "deauthorize_and_stop" for call in client.calls)


def test_zaptec_already_charging_updates_current_without_resume():
    hass, client = _zaptec_hass({"charger_operation_mode": "charging"})

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _zaptec_entry("installation-1"),
            {"charger_type": "zaptec", "amps": 12},
        )
    )

    assert result is True
    assert client.calls == [("set_installation_current", "installation-1", 12)]


@pytest.mark.parametrize("charger_mode", ["charging", "charging_paused"])
@pytest.mark.parametrize("amps", [6, 16])
def test_zaptec_rejected_current_is_not_a_successful_start(monkeypatch, charger_mode, amps):
    hass, client = _zaptec_hass({"charger_operation_mode": charger_mode, "cable_locked": True})
    monkeypatch.setattr(
        client, "set_installation_current",
        AsyncMock(side_effect=RuntimeError("installation current update rejected")),
    )

    assert asyncio.run(actions._set_vehicle_amps(
        hass, _zaptec_entry("installation-1"), "zaptec_standalone", amps,
        {"charger_type": "zaptec"},
    )) is False
    client.set_installation_current.assert_awaited_once_with("installation-1", amps)
    assert client.calls == []  # Failed rate assignment must not resume a paused charger.


def test_zaptec_dynamic_rate_rejection_keeps_acknowledged_current_and_retries(monkeypatch):
    """A three-phase rate drop must recover after the installation cooldown."""
    zaptec_api = importlib.import_module("power_sync.zaptec_api")
    clock = [10000.0]
    monkeypatch.setattr(
        zaptec_api, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
    )
    client = zaptec_api.ZaptecCloudClient("user@example.com", "password")
    client._request = AsyncMock(return_value={})
    hass, _ = _zaptec_hass({"charger_operation_mode": "charging"})
    hass.data["power_sync"]["entry-1"]["zaptec_client"] = client
    entry = _zaptec_entry("installation-1")
    live_status = {
        "battery_power": -10700,
        "grid_power": 14100,
        "solar_power": 5400,
        "home_load": 1200,
        "battery_soc": 96,
    }
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=live_status))
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    state = {
        "active": True,
        "current_amps": 11,
        "target_amps": 11,
        "params": {
            "dynamic_mode": "battery_target",
            "charger_type": "zaptec",
            "target_battery_charge_kw": 15,
            "max_grid_import_kw": 15,
            "min_charge_amps": 6,
            "max_charge_amps": 16,
            "voltage": 230,
            "phases": 3,
        },
    }
    actions._dynamic_ev_state["entry-1"] = {"zaptec_standalone": state}

    async def replay():
        client._request.return_value = {"Id": "charger-1", "InstallationId": "installation-1"}
        assert await actions._set_zaptec_charging_amps(hass, entry, 11)
        client._request.return_value = {}
        client._request.reset_mock()
        for grid_w in (14100, 14300, 6100):
            clock[0] += 30
            live_status["grid_power"] = grid_w
            await actions._dynamic_ev_update(hass, entry, "entry-1", "zaptec_standalone")
            assert state["current_amps"] == 11
            assert state["target_amps"] == 11
            client._request.assert_not_awaited()

        clock[0] = 10900.0
        await actions._dynamic_ev_update(hass, entry, "entry-1", "zaptec_standalone")
        assert state["current_amps"] == 16
        assert state["target_amps"] == 16
        client._request.assert_awaited_once_with(
            "POST", "/api/installation/installation-1/update",
            json_data={
                "AvailableCurrentPhase1": 16,
                "AvailableCurrentPhase2": 16,
                "AvailableCurrentPhase3": 16,
            },
        )

    asyncio.run(replay())


def test_zaptec_idle_stop_is_passive_success():
    hass, client = _zaptec_hass({
        "charger_operation_mode": "connected_waiting",
        "total_charge_power_w": 0,
    })

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass,
            _zaptec_entry("installation-1"),
            {"charger_type": "zaptec"},
        )
    )

    assert result is True
    assert client.calls == []


def test_sigenergy_charger_set_vehicle_amps_sets_limit_then_starts(monkeypatch):
    calls: list[tuple] = []

    class _SigenergyController:
        def __init__(self, **config):
            calls.append(("init", config))

        async def set_charging_amps(self, amps: int):
            calls.append(("set_charging_amps", amps))
            return True

        async def start_charging(self, amps=None):
            calls.append(("start_charging", amps))
            return True

        async def disconnect(self):
            calls.append(("disconnect",))

    monkeypatch.setattr(
        actions,
        "_new_sigenergy_charger",
        lambda config: _SigenergyController(**config),
    )
    hass = _Hass([])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        },
    )

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            entry,
            "sigenergy_charger",
            16,
            {"charger_type": "sigenergy"},
        )
    )

    assert result is True
    assert calls == [
        (
            "init",
            {
                "host": "192.0.2.10",
                "port": 502,
                "slave_id": 1,
                "charger_type": "evac",
            },
        ),
        ("set_charging_amps", 16),
        ("disconnect",),
        (
            "init",
            {
                "host": "192.0.2.10",
                "port": 502,
                "slave_id": 1,
                "charger_type": "evac",
            },
        ),
        ("start_charging", None),
        ("disconnect",),
    ]


def test_sigenergy_charger_stop_routes_to_modbus_controller(monkeypatch):
    calls: list[tuple] = []

    class _SigenergyController:
        def __init__(self, **config):
            calls.append(("init", config))

        async def stop_charging(self):
            calls.append(("stop_charging",))
            return True

        async def disconnect(self):
            calls.append(("disconnect",))

    monkeypatch.setattr(
        actions,
        "_new_sigenergy_charger",
        lambda config: _SigenergyController(**config),
    )
    hass = _Hass([])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={"sigenergy_modbus_host": "192.0.2.20"},
        options={
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        },
    )

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass,
            entry,
            {"charger_type": "sigenergy"},
        )
    )

    assert result is True
    assert calls == [
        (
            "init",
            {
                "host": "192.0.2.20",
                "port": 502,
                "slave_id": 2,
                "charger_type": "evdc",
            },
        ),
        ("stop_charging",),
        ("disconnect",),
    ]


def test_automation_stop_context_routes_to_charging_ble_tesla():
    """A BLE EV trigger must not report success from another stopped Tesla."""
    registry_entities = {
        "switch.tesla_yf88_charger": SimpleNamespace(
            entity_id="switch.tesla_yf88_charger", platform="esphome",
            config_entry_id="yf88-bridge-entry", device_id="yf88-bridge",
            unique_id="yf88-charger", disabled_by=None),
        "sensor.tesla_flinn_charging": SimpleNamespace(
            entity_id="sensor.tesla_flinn_charging",
            device_id="fleet-a",
        ),
        "switch.tesla_flinn_charge": SimpleNamespace(
            entity_id="switch.tesla_flinn_charge",
            device_id="fleet-a",
        ),
        "sensor.tesla_yf88_charging": SimpleNamespace(
            entity_id="sensor.tesla_yf88_charging",
            device_id="fleet-b",
        ),
        "sensor.tesla_yf88_charging_state": SimpleNamespace(
            entity_id="sensor.tesla_yf88_charging_state",
            platform="esphome", config_entry_id="yf88-bridge-entry",
            device_id="yf88-bridge", unique_id="yf88-charging-state",
            disabled_by=None,
        ),
        "sensor.tesla_yf88_charge_current": SimpleNamespace(
            entity_id="sensor.tesla_yf88_charge_current",
            platform="esphome", config_entry_id="yf88-bridge-entry",
            device_id="yf88-bridge", unique_id="yf88-charge-current",
            disabled_by=None,
        ),
        "switch.tesla_yf88_charge": SimpleNamespace(
            entity_id="switch.tesla_yf88_charge",
            device_id="fleet-b",
        ),
    }
    registry_devices = {
        "fleet-a": SimpleNamespace(
            id="fleet-a",
            name="Tesla Flinn",
            identifiers={("teslemetry", "XP7YHCEL7TB811704")},
        ),
        "fleet-b": SimpleNamespace(
            id="fleet-b",
            name="Tesla YF88",
            identifiers={("teslemetry", "5YJTEST0000000301")},
        ),
    }
    hass = _Hass(
        [
            _State("sensor.tesla_flinn_charging", "stopped"),
            _State(
                "sensor.tesla_yf88_charging_state", "Charging",
                last_updated=datetime.now(timezone.utc),
            ),
            _State(
                "sensor.tesla_yf88_charge_current", "8",
                {"unit_of_measurement": "A"},
                last_updated=datetime.now(timezone.utc),
            ),
            _State("binary_sensor.tesla_yf88_ble_status", "on"),
            _State("binary_sensor.tesla_yf88_asleep", "off", last_updated=datetime.now(timezone.utc)),
            _State("button.tesla_yf88_wake_up", "unknown"),
            _State("switch.tesla_yf88_charger", "on"),
        ],
        registry_entities=registry_entities,
        registry_devices=registry_devices,
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "tesla_yf88",
        },
    )

    original_call = hass.services.async_call

    async def stop_with_readback(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if (domain, service, data.get("entity_id")) == (
            "switch", "turn_off", "switch.tesla_yf88_charger"
        ):
            hass.states._states["sensor.tesla_yf88_charging_state"] = _State(
                "sensor.tesla_yf88_charging_state", "Stopped",
                last_updated=datetime.now(timezone.utc),
            )

    hass.services.async_call = stop_with_readback

    result = asyncio.run(
        actions._execute_single_action(
            hass,
            entry,
            "stop_ev_charging",
            {},
            {"ev_vehicle_id": "ble_tesla_yf88"},
        )
    )

    assert result is True
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.tesla_yf88_charger"})
    ]


def test_sigenergy_evdc_dynamic_start_skips_unsupported_current_limit(monkeypatch):
    calls: list[tuple] = []

    class _SigenergyController:
        def __init__(self, **config):
            calls.append(("init", config))

        async def set_charging_amps(self, amps: int):
            calls.append(("set_charging_amps", amps))
            return False

        async def start_charging(self, amps=None):
            calls.append(("start_charging", amps))
            return True

        async def disconnect(self):
            calls.append(("disconnect",))

    monkeypatch.setattr(
        actions,
        "_new_sigenergy_charger",
        lambda config: _SigenergyController(**config),
    )
    hass = _Hass([])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_host": "192.0.2.30",
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        },
    )

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            entry,
            "sigenergy_charger",
            24,
            {"charger_type": "sigenergy", "_sigenergy_start_after_rate_limit": True},
        )
    )

    assert result is True
    assert calls == [
        (
            "init",
            {
                "host": "192.0.2.30",
                "port": 502,
                "slave_id": 2,
                "charger_type": "evdc",
            },
        ),
        ("start_charging", None),
        ("disconnect",),
    ]


def test_sigenergy_evdc_one_shot_blocks_restart_until_unplug(monkeypatch):
    calls: list[tuple] = []

    class _SigenergyState:
        def __init__(self, connected: bool) -> None:
            self.is_connected = connected
            self.is_charging = False

    class _SigenergyController:
        connected = True

        def __init__(self, **config):
            calls.append(("init", config))

        async def read_state(self):
            calls.append(("read_state", self.connected))
            return _SigenergyState(self.connected)

        async def start_charging(self, amps=None):
            calls.append(("start_charging", amps))
            return True

        async def stop_charging(self):
            calls.append(("stop_charging",))
            return True

        async def disconnect(self):
            calls.append(("disconnect",))

    monkeypatch.setattr(
        actions,
        "_new_sigenergy_charger",
        lambda config: _SigenergyController(**config),
    )
    hass = _Hass([])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_host": "192.0.2.31",
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        },
    )
    params = {"charger_type": "sigenergy", "_sigenergy_start_after_rate_limit": True}

    assert asyncio.run(actions._set_vehicle_amps(hass, entry, "sigenergy_charger", 24, params))
    assert asyncio.run(actions._set_vehicle_amps(hass, entry, "sigenergy_charger", 0, params))
    assert not asyncio.run(actions._set_vehicle_amps(hass, entry, "sigenergy_charger", 24, params))

    _SigenergyController.connected = False
    assert asyncio.run(actions._set_vehicle_amps(hass, entry, "sigenergy_charger", 24, params))

    assert [call[0] for call in calls].count("start_charging") == 2
    assert ("read_state", True) in calls
    assert ("read_state", False) in calls


def test_sigenergy_evdc_rate_entity_sets_kw_then_starts(monkeypatch):
    calls: list[tuple] = []

    class _SigenergyController:
        def __init__(self, **config):
            calls.append(("init", config))

        async def start_charging(self, amps=None):
            calls.append(("start_charging", amps))
            return True

        async def disconnect(self):
            calls.append(("disconnect",))

    monkeypatch.setattr(
        actions,
        "_new_sigenergy_charger",
        lambda config: _SigenergyController(**config),
    )
    hass = _Hass([
        _State(
            "number.sigen_inverter_dc_charger_max_charging_power_limit",
            "25",
            {"min": 0, "max": 25.0},
        )
    ])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_host": "192.0.2.40",
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        },
    )

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            entry,
            "sigenergy_charger",
            24,
            {
                "charger_type": "sigenergy",
                "voltage": 230,
                "phases": 1,
                "_sigenergy_start_after_rate_limit": True,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {
                "entity_id": "number.sigen_inverter_dc_charger_max_charging_power_limit",
                "value": 5.52,
            },
        )
    ]
    assert calls == [
        (
            "init",
            {
                "host": "192.0.2.40",
                "port": 502,
                "slave_id": 2,
                "charger_type": "evdc",
            },
        ),
        ("start_charging", None),
        ("disconnect",),
    ]


def test_sigenergy_evdc_rate_entity_clamps_to_entity_max(monkeypatch):
    hass = _Hass([
        _State(
            "number.evdc_charge_limit",
            "7",
            {"min": 0, "max": 7.0},
        )
    ])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_host": "192.0.2.41",
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
            "sigenergy_charger_charge_power_limit_entity": "number.evdc_charge_limit",
        },
    )

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {
                "charger_type": "sigenergy",
                "amps": 40,
                "voltage": 230,
                "phases": 1,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.evdc_charge_limit", "value": 7.0},
        )
    ]


def test_sigenergy_evdc_rate_entity_uses_default_25kw_cap_without_entity_max(monkeypatch):
    hass = _Hass([
        _State(
            "number.sigen_inverter_dc_charger_max_charging_power_limit",
            "25",
            {},
        )
    ])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_host": "192.0.2.42",
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        },
    )

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {
                "charger_type": "sigenergy",
                "amps": 200,
                "voltage": 240,
                "phases": 1,
            },
        )
    )

    assert result is True
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {
                "entity_id": "number.sigen_inverter_dc_charger_max_charging_power_limit",
                "value": 25.0,
            },
        )
    ]


def test_sigenergy_evdc_solar_surplus_uses_native_handoff_without_amp_updates(monkeypatch):
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "battery_power": 0,
            "grid_power": -2000,
            "solar_power": 6000,
            "load_power": 2000,
        },
    )
    mode_calls: list[str] = []

    class _SigenergyController:
        async def set_self_consumption_mode(self):
            mode_calls.append("self_consumption")
            return True

        async def disconnect(self):
            mode_calls.append("disconnect")

    async def fake_controller(config_entry):
        return _SigenergyController()

    monkeypatch.setattr(actions, "_get_sigenergy_controller", fake_controller)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "sigenergy_charger": {
            "active": True,
            "current_amps": 0,
            "target_amps": 0,
            "charging_started": False,
            "entity_max_rechecked": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "sigenergy",
                "sigenergy_charger_type": "evdc",
                "supports_rate_control": False,
                "solar_control_strategy": "native_handoff",
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
                "household_buffer_kw": 0.5,
                "min_battery_soc": 80,
            },
        }
    }

    hass = _Hass([])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "sigenergy_charger"))

    state = actions._dynamic_ev_state["entry-1"]["sigenergy_charger"]
    assert set_amps_calls == []
    assert mode_calls == ["self_consumption", "disconnect"]
    assert state["native_solar_mode_set"] is True
    assert state["target_amps"] == 0
    assert "native solar handoff" in state["reason"]


def test_sigenergy_evdc_solar_surplus_uses_dynamic_rate_when_entity_detected(monkeypatch):
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch,
        {
            "battery_soc": 100,
            "battery_power": 0,
            "grid_power": -2000,
            "solar_power": 6000,
            "load_power": 2000,
        },
    )

    async def unexpected_controller(config_entry):
        raise AssertionError("EVDC with rate entity should not use native solar handoff")

    monkeypatch.setattr(actions, "_get_sigenergy_controller", unexpected_controller)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        "sigenergy_charger": {
            "active": True,
            "current_amps": 6,
            "target_amps": 6,
            "charging_started": True,
            "entity_max_rechecked": True,
            "params": {
                "dynamic_mode": "solar_surplus",
                "charger_type": "sigenergy",
                "sigenergy_charger_type": "evdc",
                "supports_rate_control": False,
                "solar_control_strategy": "native_handoff",
                "min_charge_amps": 6,
                "max_charge_amps": 32,
                "voltage": 240,
                "phases": 1,
                "household_buffer_kw": 0.5,
                "surplus_calculation": "grid_based",
                "min_battery_soc": 80,
                "pause_below_soc": 70,
            },
        }
    }

    hass = _Hass([
        _State("number.sigen_inverter_dc_charger_max_charging_power_limit", "25")
    ])
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "sigenergy_charger"))

    state = actions._dynamic_ev_state["entry-1"]["sigenergy_charger"]
    assert set_amps_calls == [12]
    assert state["target_amps"] == 12
    assert state["params"]["supports_rate_control"] is True
    assert state["params"]["solar_control_strategy"] == "dynamic_rate"


@pytest.mark.parametrize("stop_result", [True, False, None])
def test_dynamic_stop_notification_requires_physical_confirmation(
    monkeypatch, stop_result
):
    """Stop notifications wait for the actuator result at a schedule boundary."""
    vehicle_id = "5YJTEST00000000A1"
    events: list[object] = []
    hass = _Hass([])
    hass.bus = SimpleNamespace(async_fire=lambda name, data: events.append((name, data)))

    async def physical_stop(*_args, **_kwargs):
        events.append("physical_stop")
        return stop_result

    async def push(_hass, _title, message, *, notification_type):
        assert notification_type == "ev_charge_stopped"
        events.append(("push", message))

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    monkeypatch.setattr(actions, "_send_expo_push", push)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "cancel_timer": lambda: events.append("cancel_timer"),
            "params": {
                "owner_mode": "scheduled",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "vehicle_name": "donkey",
                "notify_on_complete": True,
            },
        }
    }

    result = asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "stop_reason": "Outside schedule (00:00-01:00)",
            },
        )
    )

    assert result is (True if stop_result else False)
    assert events.index("physical_stop") > events.index("cancel_timer")
    pushes = [event for event in events if isinstance(event, tuple) and event[0] == "push"]
    assert bool(pushes) is bool(stop_result)
    if pushes:
        assert events.index(pushes[0]) > events.index("physical_stop")
    alerts = [event for event in events if isinstance(event, tuple)
              and event[0] == "power_sync_ev_stop_failed"]
    assert len(alerts) == int(not stop_result)
    if alerts:
        assert events.index(alerts[0]) > events.index("physical_stop")
        assert alerts[0][1]["record_type"] == "command"
        assert alerts[0][1]["physical_confirmation"] is False


@pytest.mark.parametrize(("overrides", "stop_params", "announced"), [
    ({}, {}, False),
    ({"last_start_command_at": datetime(2026, 12, 8, 9, 0)}, {}, False),
    ({}, {"manual_stop": True}, True),
    ({"charging_started": True, "current_amps": 11, "target_amps": 11}, {}, True),
    ({"transport_recovery_pending": True}, {}, True),
    ({"stop_outcome": "unknown"}, {}, True),
    ({"external_manual_override": True}, {}, True),
], ids=["waiting", "paused", "manual", "charging", "uncertain-start",
        "uncertain-stop", "external"])
def test_dynamic_stop_is_not_announced_for_a_car_that_was_not_charging(
    monkeypatch, overrides, stop_params, announced
):
    """Ticket 231: Bluey and Ghaleth waited at 0 A while Betty charged."""
    vehicle_id = "5YJTEST00000000A1"
    state = _solar_surplus_state(current_amps=0)
    state.update({"charging_started": False, "cancel_timer": lambda: None, **overrides})
    state["params"].update(
        owner_mode="smart_schedule_solar_surplus",
        vehicle_vin=vehicle_id, vehicle_name="Bluey",
    )
    stop = AsyncMock(return_value=True)
    push = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)
    monkeypatch.setattr(actions, "_send_expo_push", push)
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vehicle_id: state})

    assert asyncio.run(actions._action_stop_ev_charging_dynamic(
        _Hass([]), _Entry(), {"vehicle_id": vehicle_id, "stop_charging": True, **stop_params},
    )) is True

    stop.assert_awaited_once()
    assert push.await_count == int(announced)


def test_dynamic_time_window_stop_failure_does_not_announce_success(monkeypatch):
    """The periodic time-window callback must honor a failed dynamic stop."""
    vehicle_id = "5YJTEST00000000A1"
    hass = _Hass([])
    entry = _Entry()
    stop_params = []
    pushes = []

    async def failed_stop(_hass, _entry, params):
        stop_params.append(params)
        return False

    async def push(_hass, _title, message):
        pushes.append(message)

    monkeypatch.setattr(actions, "_is_inside_time_window", lambda *_args: False)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", failed_stop)
    monkeypatch.setattr(actions, "_send_expo_push", push)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {
        vehicle_id: {
            "active": True,
            "params": {
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "stop_outside_window": True,
                "time_window_start": "00:00",
                "time_window_end": "01:00",
                "timezone": "UTC",
            },
        }
    }

    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, vehicle_id))

    assert pushes == []
    assert stop_params[0]["stop_reason"] == "time window ended"


def test_stale_finite_cleanup_token_cannot_stop_replacement_session(monkeypatch):
    """An expiry callback from session A must not stop session B for the VIN."""
    from power_sync.automations import ev_ownership

    vehicle_id = "5YJTEST00000000A1"
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"][
        ev_ownership.EV_QUICK_OBLIGATIONS_KEY
    ] = {
        vehicle_id: {
            "obligation_id": "session-b",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
            "params": {"vehicle_vin": vehicle_id, "charger_type": "tesla"},
        }
    }
    physical_stops = []

    async def physical_stop(*_args, **_kwargs):
        physical_stops.append(True)
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "params": {
                "owner_mode": "manual",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
            },
        }
    }

    result = asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "stop_untracked": True,
                "_quick_control_obligation_id": "session-a",
            },
        )
    )

    assert result is True
    assert physical_stops == []
    assert vehicle_id in actions._dynamic_ev_state["entry-1"]
    assert ev_ownership.get_ev_quick_control_obligation(
        hass, _Entry(), vehicle_id
    )["obligation_id"] == "session-b"


def test_replacement_teardown_preserves_new_finite_obligation(monkeypatch):
    """A successful old-session teardown must not clear the replacement timer."""
    from power_sync.automations import ev_ownership

    vehicle_id = "5YJTEST00000000A1"
    hass = _Hass([])
    hass.data["power_sync"]["entry-1"][
        ev_ownership.EV_QUICK_OBLIGATIONS_KEY
    ] = {
        vehicle_id: {
            "obligation_id": "session-b",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
            "params": {"vehicle_vin": vehicle_id, "charger_type": "tesla"},
        }
    }

    async def physical_stop(*_args, **_kwargs):
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "params": {
                "owner_mode": "manual",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
            },
        }
    }

    assert asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "_preserve_quick_control_obligation": True,
            },
        )
    ) is True
    assert ev_ownership.get_ev_quick_control_obligation(
        hass, _Entry(), vehicle_id
    )["obligation_id"] == "session-b"


def _install_away_location_module(monkeypatch, location: str = "work") -> None:
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def away_location(*args, **kwargs):
        return location

    planner.get_ev_location = away_location
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        planner,
    )


@pytest.mark.parametrize(
    "owner_mode,dynamic_mode",
    [
        ("solar_surplus", "solar_surplus"),
        ("scheduled", "battery_target"),
        ("smart_schedule", "battery_target"),
        ("price_level_recovery", "battery_target"),
    ],
)
def test_away_tesla_dynamic_stop_is_passive_for_every_smart_mode(
    monkeypatch,
    owner_mode,
    dynamic_mode,
):
    from power_sync.automations import ev_ownership

    vehicle_id = "LRW3F7FS1NC484342"
    hass = _Hass([])
    _install_away_location_module(monkeypatch)
    physical_stops = []
    cancelled = []

    async def physical_stop(*args, **kwargs):
        physical_stops.append((args, kwargs))
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 16,
            "target_amps": 16,
            "cancel_timer": lambda: cancelled.append(True),
            "params": {
                "owner_mode": owner_mode,
                "dynamic_mode": dynamic_mode,
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "notify_on_complete": False,
            },
        }
    }
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        owner_mode=owner_mode,
    )

    result = asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "stop_reason": "mode no longer active",
            },
        )
    )

    assert result is True
    assert physical_stops == []
    assert cancelled == [True]
    assert actions._dynamic_ev_state == {}
    assert ev_ownership.get_ev_ownerships(hass, _Entry()) == {}
    last_command = ev_ownership.get_ev_last_commands(hass, _Entry())[vehicle_id]
    assert last_command["command"] == "release"


def test_away_untracked_smart_stop_does_not_touch_external_tesla_session(
    monkeypatch,
):
    from power_sync.automations import ev_ownership

    vehicle_id = "LRW3F7FS1NC484342"
    hass = _Hass([])
    _install_away_location_module(monkeypatch, "remote_charger")
    physical_stops = []

    async def physical_stop(*args, **kwargs):
        physical_stops.append((args, kwargs))
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    actions._dynamic_ev_state.clear()
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        owner_mode="scheduled",
    )

    result = asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vehicle_id,
                "vehicle_vin": vehicle_id,
                "charger_type": "tesla",
                "owner_mode": "scheduled",
                "stop_charging": True,
                "stop_untracked": True,
                "stop_reason": "outside scheduled window",
            },
        )
    )

    assert result is True
    assert physical_stops == []
    assert ev_ownership.get_ev_ownerships(hass, _Entry()) == {}
    last_command = ev_ownership.get_ev_last_commands(hass, _Entry())[vehicle_id]
    assert last_command["command"] == "release"


def test_away_solar_surplus_timer_releases_without_rate_or_stop_command(monkeypatch):
    vehicle_id = "LRW3F7FS1NC484342"
    hass = _Hass([])
    _install_away_location_module(monkeypatch, "remote_charger")
    charger_commands = []

    async def charger_command(*args, **kwargs):
        charger_commands.append((args, kwargs))
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", charger_command)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", charger_command)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 12,
            "target_amps": 12,
            "params": {
                "owner_mode": "solar_surplus",
                "dynamic_mode": "solar_surplus",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "notify_on_complete": False,
            },
        }
    }

    asyncio.run(
        actions._dynamic_ev_update_surplus(
            hass,
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )

    assert charger_commands == []
    assert actions._dynamic_ev_state == {}


def test_away_battery_target_timer_releases_before_current_write(monkeypatch):
    vehicle_id = "LRW3F7FS1NC484342"
    hass = _Hass([])
    _install_away_location_module(monkeypatch)
    current_writes = []

    async def set_amps(*args, **kwargs):
        current_writes.append((args, kwargs))
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "current_amps": 24,
            "target_amps": 24,
            "params": {
                "owner_mode": "smart_schedule",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "notify_on_complete": False,
            },
        }
    }

    asyncio.run(
        actions._dynamic_ev_update(
            hass,
            _Entry(),
            "entry-1",
            vehicle_id,
        )
    )

    assert current_writes == []
    assert actions._dynamic_ev_state == {}


def test_smart_schedule_group_removes_away_vehicle_before_group_write(monkeypatch):
    home_vin = "5YJTEST00000000A1"
    away_vin = "5YJTEST00000000B2"
    hass = _Hass([])
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")

    async def vehicle_location(*args, vehicle_vin=None, **kwargs):
        return "work" if vehicle_vin == away_vin else "home"

    planner.get_ev_location = vehicle_location
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.ev_charging_planner",
        planner,
    )

    async def unexpected_live_status(*args, **kwargs):
        raise AssertionError("group telemetry must not run after an away session is found")

    monkeypatch.setattr(actions, "_get_tesla_live_status", unexpected_live_status)
    actions._dynamic_ev_state.clear()
    sessions = []
    for vehicle_id in (home_vin, away_vin):
        state = {
            "active": True,
            "current_amps": 16,
            "target_amps": 16,
            "params": {
                "owner_mode": "smart_schedule",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "notify_on_complete": False,
            },
        }
        sessions.append((vehicle_id, state))
    actions._dynamic_ev_state["entry-1"] = dict(sessions)

    asyncio.run(
        actions._update_smart_schedule_battery_target_group(
            hass,
            _Entry(),
            "entry-1",
            sessions,
        )
    )

    assert set(actions._dynamic_ev_state["entry-1"]) == {home_vin}


def test_away_tesla_dynamic_start_is_blocked_before_physical_command(monkeypatch):
    vehicle_id = "LRW3F7FS1NC484342"
    hass = _Hass([])
    _install_away_location_module(monkeypatch)
    physical_starts = []

    async def physical_start(*args, **kwargs):
        physical_starts.append((args, kwargs))
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", physical_start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", physical_start)
    actions._dynamic_ev_state.clear()

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_vin": vehicle_id,
                "owner_mode": "scheduled",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
            },
            context=None,
        )
    )

    assert result is False
    assert physical_starts == []
    assert actions._dynamic_ev_state == {}


@pytest.mark.parametrize("location", ["remote_charger", "unavailable"])
def test_automated_tesla_command_boundaries_block_explicit_away_location(
    monkeypatch,
    location,
):
    vehicle_id = "LRW3F7FS1NC484342"
    hass = _Hass([])
    _install_away_location_module(monkeypatch, location)
    params = {
        "vehicle_vin": vehicle_id,
        "vehicle_id": vehicle_id,
        "owner_mode": "smart_schedule",
        "dynamic_mode": "battery_target",
        "charger_type": "tesla",
    }

    start_result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            params,
            context=None,
        )
    )
    rate_result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            _Entry(),
            vehicle_id,
            16,
            params,
        )
    )
    stop_result = asyncio.run(
        actions._action_stop_ev_charging(
            hass,
            _Entry(),
            params,
        )
    )

    assert start_result is False
    assert rate_result is False
    assert stop_result is True
    assert hass.services.calls == []


def _handover_start_params(vin: str) -> dict:
    """Price Level taking over a loadpoint Solar Surplus currently owns."""
    return {
        "vehicle_id": vin,
        "vehicle_vin": vin,
        "dynamic_mode": "battery_target",
        "owner_mode": "price_level_opportunity",
        "charger_type": "tesla",
        "min_charge_amps": 1,
        "max_charge_amps": 32,
        "fixed_charge_amps": 32,
        "require_physical_start_confirmation": True,
        "allow_ownership_takeover": True,
    }


def _patch_handover_start(monkeypatch, *, start_calls, stop_calls, wait_result):
    """Stub the Tesla start path with pre-stop telemetry that has not settled."""

    async def active_capability(*args, **kwargs):
        return {
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_charger",
            "voltage": 240,
            "phases": 1,
        }

    async def none_result(*args, **kwargs):
        return None

    async def true_result(*args, **kwargs):
        return True

    async def record_start(*args, **kwargs):
        start_calls.append((args, kwargs))
        return True

    async def record_stop(hass, config_entry, params, *args, **kwargs):
        stop_calls.append(params)
        return True

    async def wait_for_start(*args, **kwargs):
        return wait_result

    monkeypatch.setattr(
        actions,
        "_resolve_tesla_active_charger_capability",
        active_capability,
    )
    monkeypatch.setattr(actions, "_resolve_tesla_charge_current_entity", none_result)
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", none_result)
    monkeypatch.setattr(actions, "_action_start_ev_charging", record_start)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", record_stop)
    monkeypatch.setattr(actions, "_set_vehicle_amps", true_result)
    monkeypatch.setattr(actions, "_send_expo_push", none_result)
    # Cloud EV telemetry lags the stop command by a poll interval, so the
    # baseline read straight after the teardown still says "charging".
    monkeypatch.setattr(
        actions,
        "_tesla_physical_charging_snapshot",
        lambda *args, **kwargs: {
            "charging": True,
            "measurements": frozenset({"sensor.n3bula_charger_current=26.0A"}),
            "fresh_measurements": frozenset(),
        },
    )
    monkeypatch.setattr(actions, "_wait_for_tesla_physical_start", wait_for_start)


@pytest.mark.parametrize(
    ("vehicle_state", "measured_amps", "requested_amps", "route_kind", "solar_only", "keep_charging"),
    [
        ("Charging", 8, 8, "ha", False, True),
        (None, None, None, "ha", False, False),
        ("Stopped", 0, 8, "ha", False, False),
        ("Charging", 33, 33, "ha", False, False),
        ("Charging", 8, 33, "ha", False, False),
        ("Charging", 8, None, "ha", False, False),
        ("Charging", 8, 8, "blocked", False, False),
        ("Charging", 8, 8, "ha", True, False),
    ],
)
def test_price_level_handover_keeps_confirmed_tessie_charging(
    monkeypatch, vehicle_state, measured_amps, requested_amps, route_kind,
    solar_only, keep_charging,
):
    """An eligible Price Level plan can take over a charging Solar loadpoint."""
    from power_sync import tesla_ev_observation, tesla_ev_recovery
    from power_sync.automations import ev_ownership

    vin = "5YJTEST0000000001"
    hass = _Hass([])
    entry = _Entry()
    start_calls = []
    stop_calls = []
    solar = _solar_surplus_state(current_amps=0)
    monkeypatch.setattr(actions, "_dynamic_ev_state", {"entry-1": {vin: solar}})
    ev_ownership.claim_ev_ownership(
        hass, entry, vin, owner_mode="solar_surplus", session_id="solar-session"
    )
    _patch_handover_start(
        monkeypatch, start_calls=start_calls, stop_calls=stop_calls,
        wait_result=(True, "Tessie confirmed charging after Start"),
    )
    monkeypatch.setattr(actions, "async_track_time_interval", lambda *args: None)
    command_entity = "switch.test_tessie_charge"
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", lambda *args: {
        "kind": route_kind, "entity_id": command_entity,
        "entity_identity": {"platform": "tessie"},
    })

    def current_observation(_hass, vehicle, *, preferred_entity_id):
        assert vehicle == vin
        assert preferred_entity_id == command_entity
        if vehicle_state is None:
            return None
        return SimpleNamespace(
            domain="tessie", charge_state=vehicle_state,
            charger_actual_current=measured_amps, charger_power=None,
            requested_current=requested_amps,
            producer_identity=("tessie", "test-entry", "test-device"),
        )

    monkeypatch.setattr(tesla_ev_observation, "get_tesla_vehicle_observation", current_observation)
    result = asyncio.run(actions._action_start_ev_charging_dynamic(
        hass,
        entry,
        {
            **_handover_start_params(vin),
            "owner_mode": "price_level_recovery",
            "no_grid_import": solar_only,
        },
    ))

    assert len(stop_calls) == (0 if keep_charging else 1)
    assert len(start_calls) == (0 if keep_charging else 1)
    assert result is True
    assert solar["active"] is False
    managed = actions._dynamic_ev_state["entry-1"][vin]
    assert managed["charging_started"] is True
    assert managed["params"]["owner_mode"] == "price_level_recovery"


@pytest.mark.parametrize("requested_amps", [None, 33])
def test_price_level_handover_preserves_solar_owner_if_tessie_evidence_changes(
    monkeypatch, requested_amps,
):
    from power_sync import tesla_ev_observation, tesla_ev_recovery
    from power_sync.automations import ev_charging_session, ev_ownership

    vin = "5YJTEST0000000001"
    hass = _Hass([])
    entry = _Entry()
    solar = _solar_surplus_state()
    solar.update(session_id="solar-session", cancel_timer=Mock())
    monkeypatch.setattr(actions, "_dynamic_ev_state", {"entry-1": {vin: solar}})
    lease = ev_ownership.claim_ev_ownership(
        hass, entry, vin, owner_mode="solar_surplus", session_id="solar-session"
    )
    start_calls = []
    stop_calls = []
    _patch_handover_start(
        monkeypatch, start_calls=start_calls, stop_calls=stop_calls,
        wait_result=(True, "Tessie confirmed charging"),
    )
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", lambda *args: {
        "kind": "ha", "entity_id": "switch.test_tessie_charge",
        "entity_identity": {"platform": "tessie"},
    })
    observation = SimpleNamespace(
        domain="tessie", charge_state="Charging",
        charger_actual_current=8, charger_power=None, requested_current=8,
        producer_identity=("tessie", "test-entry", "test-device"),
    )

    async def end_session(**kwargs):
        nonlocal observation
        await asyncio.sleep(0)
        if requested_amps is None:
            observation = None
        else:
            observation.requested_current = requested_amps

    monkeypatch.setattr(
        ev_charging_session, "get_session_manager",
        lambda: SimpleNamespace(end_session=end_session),
    )
    monkeypatch.setattr(
        tesla_ev_observation, "get_tesla_vehicle_observation",
        lambda *args, **kwargs: observation,
    )
    result = asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, {**_handover_start_params(vin), "owner_mode": "price_level_recovery"},
    ))

    assert result is False
    assert actions._dynamic_ev_state["entry-1"][vin] is solar
    assert solar["active"] is True
    assert ev_ownership.get_ev_ownership(hass, entry, vin)[1] is lease
    solar["cancel_timer"].assert_not_called()
    assert not start_calls and not stop_calls


def test_handover_after_self_stop_still_issues_a_physical_start(monkeypatch):
    """PowerSync's own stop must not read back as 'already charging'.

    Solar Surplus → Price Level handover tears the previous session down with a
    real charger stop.  Reading the pre-stop telemetry immediately afterwards
    used to satisfy the already-charging recovery branch, which skipped the
    start command entirely and then confirmed it from that same stale sample.
    """
    vin = "LRW3F7FS1NC484342"
    start_calls: list[tuple] = []
    stop_calls: list[dict] = []
    timer_calls: list[tuple] = []

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vin: _solar_surplus_state(current_amps=26)}

    _patch_handover_start(
        monkeypatch,
        start_calls=start_calls,
        stop_calls=stop_calls,
        wait_result=(True, "sensor.n3bula_charger_current=26.0A"),
    )
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *args, **kwargs: timer_calls.append((args, kwargs)),
    )

    hass = _Hass([])
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            _handover_start_params(vin),
        )
    )

    assert result is True
    # Exactly one physical stop (the teardown) and one physical start.
    assert len(stop_calls) == 1
    assert len(start_calls) == 1
    assert len(timer_calls) == 1
    assert actions._dynamic_ev_state["entry-1"][vin]["active"] is True


def test_late_dynamic_start_compensates_after_priority_authority_revoke(
    monkeypatch,
):
    """A Start accepted after a priority Stop gets an exact compensating Stop."""
    vin = "LRW3F7FS1NC484342"
    start_calls: list[tuple] = []
    stop_calls: list[dict] = []
    allowed = {"value": True}
    runtime_refs: dict[str, object] = {}
    from power_sync.automations import ev_ownership
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vin: _solar_surplus_state(current_amps=26)
    }

    _patch_handover_start(
        monkeypatch,
        start_calls=start_calls,
        stop_calls=stop_calls,
        wait_result=(True, "sensor.n3bula_charger_current=26.0A"),
    )

    async def late_start(*args, **kwargs):
        start_calls.append((args, kwargs))
        # Model the priority Stop revoking the captured owner while the
        # provider Start await is in flight.
        allowed["value"] = False
        ev_ownership.clear_ev_quick_control_obligation(
            runtime_refs["hass"], runtime_refs["entry"], vin
        )
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging", late_start)
    monkeypatch.setattr(
        actions,
        "_tesla_transport_authority",
        lambda *_args, **_kwargs: lambda: allowed["value"],
    )
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        sys.modules["homeassistant.helpers.event"],
        "async_track_point_in_utc_time",
        lambda *_args, **_kwargs: (lambda: None),
        raising=False,
    )
    hass = _Hass([])
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"ev_provider": "both"},
    )
    runtime_refs.update(hass=hass, entry=entry)
    original_begin = ev_ownership.async_begin_ev_quick_control_obligation
    begin_calls = {"count": 0}

    async def fail_compensation_persist(*args, **kwargs):
        begin_calls["count"] += 1
        if begin_calls["count"] >= 2:
            raise RuntimeError("simulated compensation save failure")
        return await original_begin(*args, **kwargs)

    monkeypatch.setattr(
        ev_ownership,
        "async_begin_ev_quick_control_obligation",
        fail_compensation_persist,
    )
    deadline = datetime.now(timezone.utc) + timedelta(minutes=3)
    params = {
        **_handover_start_params(vin),
        "quick_control": True,
        "duration_minutes": 3,
        "expires_at": deadline.isoformat(),
        "_boost_start_deadline": deadline.timestamp(),
    }

    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass, entry, params
        )
    )

    assert result is False
    assert len(start_calls) == 1
    # One teardown Stop and one exact compensating Stop; no post-Start rate
    # update or ownership registration is allowed after authority is revoked.
    assert len(stop_calls) == 2
    assert all(call["vehicle_vin"] == vin for call in stop_calls)
    assert vin not in actions._dynamic_ev_state.get("entry-1", {})


def test_handover_start_that_is_never_confirmed_creates_no_session_or_lease(
    monkeypatch,
):
    """An unconfirmed handover start must fail closed, not block Solar Surplus."""
    vin = "LRW3F7FS1NC484342"
    start_calls: list[tuple] = []
    stop_calls: list[dict] = []
    timer_calls: list[tuple] = []

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {vin: _solar_surplus_state(current_amps=26)}

    _patch_handover_start(
        monkeypatch,
        start_calls=start_calls,
        stop_calls=stop_calls,
        wait_result=(False, "no fresh VIN-scoped charging state and measured draw"),
    )
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *args, **kwargs: timer_calls.append((args, kwargs)),
    )

    hass = _Hass([])
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            _handover_start_params(vin),
        )
    )

    assert result is False
    assert len(start_calls) == 1
    assert timer_calls == []
    assert vin not in actions._dynamic_ev_state.get("entry-1", {})
    ownership = hass.data["power_sync"]["entry-1"].get("ev_ownership", {})
    assert ownership.get(vin, {}).get("owner_mode") != "price_level_opportunity"
    # Teardown stop plus the compensating stop for the unconfirmed start.
    assert len(stop_calls) == 2
    assert stop_calls[-1].get("_force_tesla_stop_request") is True


def test_self_stop_disqualification_is_scoped_to_the_stopped_vehicle(monkeypatch):
    """A stop for one VIN must not suppress another VIN's genuine recovery."""
    stopped_vin = "LRW3F7FS1NC484342"
    other_vin = "5YJTEST00000000B2"
    start_calls: list[tuple] = []
    stop_calls: list[dict] = []
    timer_calls: list[tuple] = []

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        stopped_vin: _solar_surplus_state(current_amps=26),
    }

    _patch_handover_start(
        monkeypatch,
        start_calls=start_calls,
        stop_calls=stop_calls,
        wait_result=(True, "sensor.car_b_charger_current=15.0A"),
    )
    monkeypatch.setattr(
        actions,
        "async_track_time_interval",
        lambda *args, **kwargs: timer_calls.append((args, kwargs)),
    )

    hass = _Hass([])
    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            _Entry(),
            _handover_start_params(other_vin),
        )
    )

    assert result is True
    # The other vehicle was never stopped, so its already-charging telemetry is
    # still trustworthy and the recovery branch is preserved.
    assert stop_calls == []
    assert start_calls == []
    assert len(timer_calls) == 1
    assert actions._dynamic_ev_state["entry-1"][stopped_vin]["active"] is True
    assert actions._dynamic_ev_state["entry-1"][other_vin]["active"] is True


def test_sigenergy_surplus_control_reads_the_charger_meter():
    """Ticket #38: Sigenergy has no power meter entity, only limit entities.

    Without a meter reading the control path falls back to commanded amps,
    which are zero after a reload while the charger keeps delivering.
    """
    hass = _Hass([])
    params = {"charger_type": "sigenergy", "sigenergy_charger_type": "evac"}

    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(hass, "sigenergy_charger", params)
    ) == (0.0, False)
    assert asyncio.run(
        actions._get_observed_ev_power_reading_kw(
            hass,
            "sigenergy_charger",
            params,
            charger_meter_power_kw=1.46,
        )
    ) == (1.46, True)


def test_sigenergy_charger_power_read_is_scoped_and_fails_closed(monkeypatch):
    """The Modbus read is Sigenergy-only and never invents a measured zero."""
    entry = _Entry()
    params = {
        "charger_type": "sigenergy",
        "sigenergy_charger_type": "evac",
        "sigenergy_charger_host": "192.168.0.234",
        "sigenergy_charger_port": 502,
        "sigenergy_charger_slave_id": 2,
    }

    class _Controller:
        def __init__(self, state):
            self._state = state

        async def read_state(self):
            if isinstance(self._state, Exception):
                raise self._state
            return self._state

        async def disconnect(self):
            return None

    def _install(state):
        monkeypatch.setattr(
            actions, "_new_sigenergy_charger", lambda config: _Controller(state)
        )

    _install(SimpleNamespace(power_kw=1.46))
    assert asyncio.run(
        actions._read_sigenergy_charger_power_kw(_Hass([]), entry, params)
    ) == 1.46

    # Not Sigenergy, no read at all.
    assert asyncio.run(
        actions._read_sigenergy_charger_power_kw(
            _Hass([]), entry, {"charger_type": "tesla"}
        )
    ) is None

    # Unavailable readings stay absent rather than becoming a measured zero.
    _install(SimpleNamespace(power_kw=None))
    assert asyncio.run(
        actions._read_sigenergy_charger_power_kw(_Hass([]), entry, params)
    ) is None
    _install(None)
    assert asyncio.run(
        actions._read_sigenergy_charger_power_kw(_Hass([]), entry, params)
    ) is None
    _install(OSError("modbus down"))
    assert asyncio.run(
        actions._read_sigenergy_charger_power_kw(_Hass([]), entry, params)
    ) is None


def test_sigenergy_solar_surplus_adds_back_the_live_charger_draw():
    """Ticket #38: the reporter's 15:47:31 site state, with and without a meter.

    Production logged ``available=1.17kW`` — export only — and the EV stayed
    pinned at the 6 A floor while the site exported 1.67 kW.
    """
    live_status = {
        "battery_soc": 100,
        "grid_power": -1670,
        "battery_power": 0,
        "solar_power": 3250,
        "load_power": 0,
        "is_curtailed": False,
    }
    config = {"surplus_calculation": "grid_based", "household_buffer_kw": 0.5}
    voltage, phases, min_amps = 240, 1, 6

    commanded_only_kw = actions._calculate_solar_surplus(
        live_status,
        current_ev_power_kw=0.0,
        config=config,
    )
    with_meter_kw = actions._calculate_solar_surplus(
        live_status,
        current_ev_power_kw=1.46,
        config=config,
    )

    assert commanded_only_kw == pytest.approx(1.17)
    assert (commanded_only_kw * 1000) / (voltage * phases) < min_amps

    assert with_meter_kw == pytest.approx(2.63)
    assert int(round((with_meter_kw * 1000) / (voltage * phases))) == 11

    # The meter is what makes the charger's own draw visible: with commanded
    # amps at zero after a reload, only an available reading recovers it.
    assert actions._effective_ev_power_kw(0.0, 1.46, True) == 1.46
    assert actions._effective_ev_power_kw(0.0, 0.0, False) == 0.0


def test_ble_wake_does_not_accept_bridge_status_as_vehicle_awake():
    hass = _Hass([
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
        _State("binary_sensor.car_status", "on"),
        _State("binary_sensor.car_ble_status", "on"),
    ])
    assert asyncio.run(actions._wake_tesla_ble(hass, "car", wait_timeout=0)) is False


def test_ble_start_does_not_send_charge_after_failed_wake(monkeypatch):
    async def failed_wake(*args, **kwargs):
        return False
    monkeypatch.setattr(actions, "_wake_tesla_ble", failed_wake)
    hass = _Hass([_State("switch.car_charger", "off")])
    assert asyncio.run(actions._start_ev_charging_ble(hass, "car")) is False
    assert hass.services.calls == []


@pytest.mark.parametrize("telemetry", ["Unknown", "Charging"])
def test_ble_start_requires_fresh_vehicle_readback(monkeypatch, telemetry):
    """Neither a service acknowledgement nor stale charging is success."""
    async def awake(*args, **kwargs):
        return True
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0, raising=False)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", telemetry,
               last_updated=datetime.now(timezone.utc) - timedelta(hours=1)),
        _State("sensor.other_charging_state", "Charging",
               last_updated=datetime.now(timezone.utc)),
    ])
    assert asyncio.run(actions._start_ev_charging_ble(hass, "car")) is False
    assert hass.services.calls == []


@pytest.mark.parametrize("state_suffix", ["charging_state", "charging"])
@pytest.mark.parametrize("draw", [0, 16])
def test_ble_start_accepts_fresh_vehicle_charging_state(monkeypatch, state_suffix, draw):
    async def awake(*args, **kwargs):
        return True
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0, raising=False)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, current=str(draw))
    async def confirmed_call(domain, service, data, **kwargs):
        hass.states._states[f"sensor.car_{state_suffix}"] = _State(
            f"sensor.car_{state_suffix}", "Charging", last_updated=datetime.now(timezone.utc)
        )
        hass.states._states["sensor.car_charge_current"] = _State(
            "sensor.car_charge_current", str(draw), last_updated=datetime.now(timezone.utc)
        )
    hass.services.async_call = confirmed_call
    assert asyncio.run(actions._start_ev_charging_ble(hass, "car")) is (True if draw else None)


@pytest.mark.parametrize("state_suffix", ["charging_state", "charging"])
@pytest.mark.parametrize("refresh", [False, True])
def test_ble_start_complete_vehicle_is_not_sent_or_quarantined(
    monkeypatch, state_suffix, refresh
):
    """Ticket #150: a completed car must not acquire an unknown Start hazard."""
    from power_sync import tesla_ev_recovery as recovery

    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Complete", current="0")
    state = hass.states._states.pop("sensor.car_charging_state")
    state.entity_id = f"sensor.car_{state_suffix}"
    hass.states._states[state.entity_id] = state
    if refresh:
        state.last_updated = datetime.now(timezone.utc) - timedelta(hours=1)
        _add_ble_force_data_update(hass)
        _ble_refresh_call(hass, charging_state="Complete", current="0")
    outcomes = []

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    monkeypatch.setattr(recovery, "async_begin_attempt", AsyncMock(return_value=object()))
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    admission = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "prepare_ev_submission", admission)
    result = asyncio.run(actions._run_ble_transport_command(
        hass, _Entry(), {"vehicle_vin": "5YJTEST0000000001"}, "car", "start",
        lambda: actions._start_ev_charging_ble(hass, "car"),
    ))

    assert result == (False, False)
    assert outcomes == ["not_sent"]
    admission.assert_not_awaited()
    assert not any(domain == "switch" for domain, _service, _data in hass.services.calls)
    assert hass.services.calls == (
        [("button", "press", {"entity_id": "button.car_force_data_update"})]
        if refresh else []
    )


def test_ble_start_refreshes_stale_complete_before_deciding(monkeypatch):
    """An old Complete report cannot suppress a newly permitted charging session."""
    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Complete", current="0")
    hass.states.get("sensor.car_charging_state").last_updated = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    )
    _add_ble_force_data_update(hass)
    _ble_refresh_call(hass, charging_state="Stopped", current="0")
    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "switch" and service == "turn_on":
            _add_ble_session_snapshot(hass, charging_state="Charging", current="16")

    hass.services.async_call = call
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    assert asyncio.run(actions._start_ev_charging_ble(hass, "car")) is True
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_force_data_update"}),
        ("switch", "turn_on", {"entity_id": "switch.car_charger"}),
    ]


def test_ble_start_complete_after_dispatch_keeps_unknown_history(monkeypatch):
    """A later Complete response cannot prove that a submitted Start was not sent."""
    from power_sync import tesla_ev_recovery as recovery

    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    _add_ble_session_snapshot(hass, prefix="other", charging_state="Complete", current="0")
    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "switch" and service == "turn_on":
            _add_ble_session_snapshot(hass, charging_state="Complete", current="0")

    hass.services.async_call = call
    outcomes = []

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    monkeypatch.setattr(recovery, "async_begin_attempt", AsyncMock(return_value=object()))
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    result = asyncio.run(actions._run_ble_transport_command(
        hass, _Entry(), {"vehicle_vin": "5YJTEST0000000001"}, "car", "start",
        lambda: actions._start_ev_charging_ble(hass, "car"),
    ))

    assert result == (None, False)
    assert outcomes == ["sent_unknown"]
    assert hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.car_charger"})]

_REFUSAL_SENSOR = "sensor.car_powersync_command_result"


def _add_ble_command_result(hass, value="1;7;setChargingSwitch;1;refused;requested", *,
                            device_id=None, age=timedelta(minutes=5)):
    """Register the companion refusal sensor on the Charger's ESPHome device."""
    anchor = hass.entity_registry.entities["switch.car_charger"]
    hass.entity_registry.entities[_REFUSAL_SENSOR] = SimpleNamespace(
        entity_id=_REFUSAL_SENSOR, platform="esphome",
        config_entry_id=anchor.config_entry_id,
        device_id=device_id or anchor.device_id,
        unique_id=_REFUSAL_SENSOR, disabled_by=None,
    )
    hass.states._states[_REFUSAL_SENSOR] = _State(
        _REFUSAL_SENSOR, value, last_updated=datetime.now(timezone.utc) - age)


def _run_ble_start_with_bridge_reply(monkeypatch, hass, reply):
    """Run a journaled BLE Start whose bridge publishes ``reply`` after the write."""
    from power_sync import tesla_ev_recovery as recovery

    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "switch" and service == "turn_on" and reply is not None:
            hass.states._states[_REFUSAL_SENSOR] = _State(
                _REFUSAL_SENSOR, reply, last_updated=datetime.now(timezone.utc))

    hass.services.async_call = call
    outcomes = []

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    monkeypatch.setattr(recovery, "async_begin_attempt", AsyncMock(return_value=object()))
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=True))
    params = {"vehicle_vin": "5YJTEST0000000001", "_boost_start_result": {}}
    result = asyncio.run(actions._run_ble_transport_command(
        hass, _Entry(), params, "car", "start",
        lambda: actions._start_ev_charging_ble(hass, "car"),
    ))
    return result, outcomes, params


def test_ble_start_refused_by_car_is_rejected_not_unknown(monkeypatch):
    """Ticket #150: the car answered Start with "requested"; no recovery hold."""
    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    _add_ble_command_result(hass, "1;6;setChargingSwitch;1;refused;requested")

    result, outcomes, params = _run_ble_start_with_bridge_reply(
        monkeypatch, hass, "1;7;setChargingSwitch;1;refused;requested")

    assert result == (False, False)
    assert outcomes == ["rejected"]
    assert params["_tesla_ble_car_refusal"] == "car refused Start: requested"
    # Boost sees a Start that did not take effect, not a pending unknown one.
    assert params["_boost_start_result"] == {"not_submitted": "car refused Start: requested"}
    assert actions._tesla_ble_start_refusal_backoff(hass, "car") == "car refused Start: requested"
    assert hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.car_charger"})]


@pytest.mark.parametrize("scenario", [
    "old_firmware", "no_report", "other_device", "unchanged", "stop_report",
    "other_command", "malformed", "disabled",
])
def test_ble_start_without_a_correlated_refusal_keeps_unknown_history(monkeypatch, scenario):
    """Only a fresh refusal of this Start from the Charger's own bridge counts."""
    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    previous = "1;7;setChargingSwitch;1;refused;requested"
    reply = "1;8;setChargingSwitch;1;refused;requested"
    if scenario != "old_firmware":
        _add_ble_command_result(
            hass, previous, device_id="other-bridge" if scenario == "other_device" else None)
    if scenario == "disabled":
        hass.entity_registry.entities[_REFUSAL_SENSOR].disabled_by = "user"
    reply = {
        "old_firmware": None,
        "no_report": None,
        "unchanged": previous,
        "stop_report": "1;8;setChargingSwitch;0;refused;requested",
        "other_command": "1;8;setChargingAmps;1;refused;requested",
        "malformed": "2;8;setChargingSwitch;1;refused;requested",
    }.get(scenario, reply)

    result, outcomes, params = _run_ble_start_with_bridge_reply(monkeypatch, hass, reply)

    assert result == (None, False)
    assert outcomes == ["sent_unknown"]
    assert "_tesla_ble_car_refusal" not in params
    assert actions._tesla_ble_start_refusal_backoff(hass, "car") is None


def test_ble_start_confirmed_charging_wins_over_a_refusal_report(monkeypatch):
    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    _add_ble_command_result(hass, "1;7;setChargingSwitch;1;refused;requested")
    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "switch" and service == "turn_on":
            _add_ble_session_snapshot(hass, charging_state="Charging", current="16")

    hass.services.async_call = call
    result, outcomes, _params = _run_ble_start_with_bridge_reply(
        monkeypatch, hass, "1;8;setChargingSwitch;1;refused;requested")

    assert result == (True, False)
    assert outcomes == ["confirmed"]


def test_ble_start_refusal_ends_the_readback_wait_early(monkeypatch):
    """A refused Start does not wait out the 35 s window or press Force Data Update."""
    hass = _Hass([_State("switch.car_charger", "off")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    _add_ble_force_data_update(hass)
    _add_ble_command_result(hass, "1;7;setChargingSwitch;1;refused;requested")
    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "switch" and service == "turn_on":
            hass.states._states[_REFUSAL_SENSOR] = _State(
                _REFUSAL_SENSOR, "1;8;setChargingSwitch;1;refused;requested",
                last_updated=datetime.now(timezone.utc))

    hass.services.async_call = call
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=True))
    sleep = AsyncMock()
    monkeypatch.setattr(actions.asyncio, "sleep", sleep)

    assert asyncio.run(actions._start_ev_charging_ble(hass, "car")) is False
    sleep.assert_not_awaited()
    assert hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.car_charger"})]


@pytest.mark.parametrize("user_initiated", [False, True])
def test_tesla_start_backs_off_after_car_refusal(monkeypatch, user_initiated):
    """Automatic control does not re-send a refused Start every cycle, on any route."""
    from power_sync.automations import ev_ownership

    hass = _Hass([_State("switch.car_charger", "off")])
    entry = _Entry()
    monkeypatch.setattr(actions, "_get_ev_config",
                        lambda _entry: {"ev_provider": actions.EV_PROVIDER_BOTH})
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle", lambda *_args: "car")
    monkeypatch.setattr(actions, "_tesla_reconcile_native_history", AsyncMock())
    monkeypatch.setattr(actions, "_tesla_transport_authority", lambda *_a, **_k: (lambda: True))
    monkeypatch.setattr(actions, "_tesla_transport_route", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_args: True)
    attempts = []

    async def ble_transport(_hass, _entry, params, prefix, operation, _send, **_kwargs):
        attempts.append(operation)
        if len(attempts) == 1:
            reason = "car refused Start: requested"
            params["_tesla_ble_car_refusal"] = reason
            actions._tesla_ble_note_start_refusal(_hass, prefix, reason)
            return False, False
        return True, False

    async def no_fallback(*_args, **_kwargs):
        raise AssertionError("a car refusal must not fall back to another route")

    monkeypatch.setattr(actions, "_run_ble_transport_command", ble_transport)
    monkeypatch.setattr(actions, "_run_modern_teslemetry_bluetooth", no_fallback)
    monkeypatch.setattr(actions, "_tesla_ha_command_entity", no_fallback)

    params = {"charger_type": "tesla", "vehicle_vin": "5YJTEST0000000001"}
    assert asyncio.run(actions._action_start_ev_charging(hass, entry, dict(params))) is False
    refusal = ev_ownership.latest_ev_refusal(hass, entry, "5YJTEST0000000001")
    assert refusal["reason"] == "car refused Start: requested"
    assert refusal["source"] == "vehicle"

    second = {**params, "_user_initiated": user_initiated}
    result = asyncio.run(actions._action_start_ev_charging(hass, entry, second))
    if user_initiated:
        assert result is True
        assert attempts == ["start", "start"]
        assert actions._tesla_ble_start_refusal_backoff(hass, "car") is None
    else:
        assert result is False
        assert attempts == ["start"]
        assert second["_tesla_ble_car_refusal"] == "car refused Start: requested"


def test_tesla_start_refusal_backoff_expires(monkeypatch):
    hass = _Hass([])
    clock = [1000.0]
    monkeypatch.setattr(actions.time, "monotonic", lambda: clock[0])
    actions._tesla_ble_note_start_refusal(hass, "car", "car refused Start: requested")
    assert actions._tesla_ble_start_refusal_backoff(hass, "car") == "car refused Start: requested"
    assert actions._tesla_ble_start_refusal_backoff(hass, "other") is None
    clock[0] += actions._TESLA_BLE_START_REFUSAL_BACKOFF_SECONDS
    assert actions._tesla_ble_start_refusal_backoff(hass, "car") is None


@pytest.mark.parametrize("kind", ["amps", "limit"])
def test_ble_number_commands_do_not_send_after_failed_wake(monkeypatch, kind):
    async def failed_wake(*args, **kwargs):
        return False
    monkeypatch.setattr(actions, "_wake_tesla_ble", failed_wake)
    hass = _Hass([
        _State("number.car_charging_amps", "unknown", {"min": 1, "max": 32}),
        _State("number.car_charging_limit", "unknown"),
    ])
    func = actions._set_ev_charging_amps_ble if kind == "amps" else actions._set_ev_charge_limit_ble
    assert asyncio.run(func(hass, "car", 16 if kind == "amps" else 70)) is False
    assert hass.services.calls == []


def test_ble_rate_update_uses_fresh_charging_telemetry_without_wake(monkeypatch):
    """Ticket #56: an already-charging BLE vehicle must reach the amps write."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "11", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Charging", last_updated=now),
        _State(
            "sensor.car_charge_power",
            "2.0",
            {"unit_of_measurement": "kW"},
            last_updated=now,
        ),
    ])

    async def must_not_wake(*args, **kwargs):
        raise AssertionError("fresh charging telemetry should bypass the wake gate")

    async def write(domain, service, data, **kwargs):
        assert (domain, service, data) == (
            "number",
            "set_value",
            {"entity_id": "number.car_charging_amps", "value": 13},
        )
        hass.states._states["number.car_charging_amps"] = _State(
            "number.car_charging_amps", "13", last_updated=datetime.now(timezone.utc)
        )

    monkeypatch.setattr(actions, "_wake_tesla_ble", must_not_wake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass.services.async_call = write

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 13)) is True


def _ble_equal_limit_hass(*, polled_age=30, limit="6", number="6"):
    now = datetime.now(timezone.utc)
    return _Hass([
        _State("number.car_charging_amps", number, {"min": 1, "max": 32}),
        _State("sensor.car_current_limit", limit, last_updated=now - timedelta(minutes=10)),
        _State("sensor.car_charging_state", "Stopped", last_updated=now - timedelta(minutes=10)),
        _State("sensor.car_last_update", "Fri Nov 27 12:20:41 2026",
               last_updated=now - timedelta(seconds=polled_age)),
    ])


def test_ble_rate_already_reported_by_the_car_is_not_rewritten(monkeypatch):
    """Live 2026-11-27: a 6 A write to a car already at 6 A was never read back.

    ESPHome suppresses the unchanged value, so the write stayed unknown and
    blocked the Smart Schedule start. A live bridge already reporting the
    target means the write would change nothing.
    """
    hass = _ble_equal_limit_hass()

    async def must_not_send(*args, **kwargs):
        raise AssertionError("an unchanged current limit must not be written")

    monkeypatch.setattr(actions, "_wake_tesla_ble", must_not_send)
    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", must_not_send)
    hass.services.async_call = must_not_send

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 6)) is True
    assert hass.services.calls == []


@pytest.mark.parametrize("changes", [
    {"polled_age": 600},          # the bridge has stopped polling the car
    {"limit": "8"},               # the car reports a different limit
    {"number": "8"},              # the requested value differs
])
def test_ble_rate_skip_needs_a_live_matching_car_report(monkeypatch, changes):
    hass = _ble_equal_limit_hass(**changes)
    reached = []

    async def prepare(*args, **kwargs):
        reached.append(True)
        return False

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepare)

    asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 6))
    assert reached == [True]


def test_ble_rate_update_uses_fresh_power_when_charging_state_is_unchanged(monkeypatch):
    """Ticket #56: unchanged BLE Charging state must not force a wake."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
        _State(
            "sensor.car_charging_state", "Charging",
            last_updated=now,
        ),
        _State(
            "sensor.car_charge_power", "1.0",
            {"unit_of_measurement": "kW"}, last_updated=now,
        ),
    ])

    async def must_not_wake(*args, **kwargs):
        raise AssertionError("fresh positive power should bypass the wake gate")

    async def write(domain, service, data, **kwargs):
        assert (domain, service, data) == (
            "number", "set_value",
            {"entity_id": "number.car_charging_amps", "value": 8},
        )
        hass.states._states["number.car_charging_amps"] = _State(
            "number.car_charging_amps", "8", last_updated=datetime.now(timezone.utc)
        )

    monkeypatch.setattr(actions, "_wake_tesla_ble", must_not_wake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass.services.async_call = write

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8)) is True


def test_ble_rate_update_rejects_newer_explicit_non_charging_state(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Stopped", last_updated=now),
        _State(
            "sensor.car_charge_power", "1.0",
            {"unit_of_measurement": "kW"},
            last_updated=now - timedelta(seconds=10),
        ),
    ])

    async def must_not_wake(*args, **kwargs):
        raise AssertionError("newer explicit stopped state must block the write")

    monkeypatch.setattr(actions, "_wake_tesla_ble", must_not_wake)

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8)) is False
    assert hass.services.calls == []


def test_ble_rate_update_does_not_use_stale_charging_telemetry(monkeypatch):
    """The rate-only exception retains fresh, vehicle-originated safeguards."""
    stale = datetime.now(timezone.utc) - timedelta(minutes=5)
    hass = _Hass([
        _State("number.car_charging_amps", "11", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Charging", last_updated=stale),
        _State(
            "sensor.car_charge_power",
            "2.0",
            {"unit_of_measurement": "kW"},
            last_updated=stale,
        ),
    ])
    wake_calls = []

    async def failed_wake(*args, **kwargs):
        wake_calls.append(args[1])
        return False

    monkeypatch.setattr(actions, "_wake_tesla_ble", failed_wake)

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 13)) is False
    assert wake_calls == ["car"]
    assert hass.services.calls == []


def test_ble_rate_update_does_not_use_unpowered_charging_telemetry(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "11", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Charging", last_updated=now - timedelta(seconds=121)),
        _State(
            "sensor.car_charge_power",
            "0",
            {"unit_of_measurement": "kW"},
            last_updated=now,
        ),
    ])

    async def failed_wake(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_wake_tesla_ble", failed_wake)

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 13)) is False
    assert hass.services.calls == []


@pytest.mark.parametrize("kind", ["amps", "limit"])
@pytest.mark.parametrize("confirmed", [False, True])
def test_ble_number_command_requires_matching_readback(monkeypatch, kind, confirmed):
    async def awake(*args, **kwargs):
        return True
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    entity_id = f"number.car_charging_{kind}"
    value = 16 if kind == "amps" else 70
    hass = _Hass([_State(entity_id, "unknown", {"min": 1, "max": 32})])
    _add_ble_session_snapshot(hass, current="6")
    async def write(domain, service, data, **kwargs):
        hass.states._states[entity_id] = _State(
            entity_id, str(value if confirmed else value - 1),
            last_updated=datetime.now(timezone.utc),
        )
    hass.services.async_call = write
    func = actions._set_ev_charging_amps_ble if kind == "amps" else actions._set_ev_charge_limit_ble
    assert asyncio.run(func(hass, "car", value)) is (True if confirmed else None)


@pytest.mark.parametrize("wake_confirmed", [False, True])
@pytest.mark.parametrize("settled", [False, True])
def test_both_mode_ble_start_distinguishes_preflight_and_unconfirmed_write(monkeypatch, wake_confirmed, settled):
    """Only a failed preflight permits immediate same-VIN provider fallback."""
    vin, other_vin = "5YJTEST0000000001", "5YJTEST0000000002"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "both", "tesla_ev_api_provider": "none",
        "tesla_ble_entity_prefix": "car,other",
        "tesla_ble_vehicle_mapping": f"{vin}=car,{other_vin}=other",
    })
    devices = {
        name: SimpleNamespace(id=name, name=name, identifiers={(provider, identity)})
        for name, provider, identity in [
            ("fleet", "tesla_fleet", vin),
            ("healthy", "teslemetry", vin),
            ("other", "teslemetry", other_vin),
        ]
    }
    registry = {
        entity: SimpleNamespace(entity_id=entity, device_id=device)
        for entity, device in [
            ("switch.car_charge", "fleet"),
            ("switch.car_charge_2", "healthy"),
            ("switch.other_charge", "other"),
        ]
    }
    registry["switch.car_charger"] = SimpleNamespace(
        entity_id="switch.car_charger", device_id="car-bridge", platform="esphome",
        config_entry_id="car-bridge-entry", unique_id="car-charger", disabled_by=None)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Unknown"),
        _State("switch.car_charge", "unknown"),
        _State("switch.car_charge_2", "off"),
        _State("switch.other_charge", "off"),
    ], registry, devices)
    _install_native_ha_writer(hass, vin, "switch.car_charge")
    _install_native_ha_writer(hass, vin, "switch.car_charge_2", platform="teslemetry")
    if wake_confirmed:
        _add_ble_session_snapshot(hass, current="0")
    async def awake(*args, **kwargs):
        return True
    async def ble_awake(*args, **kwargs):
        return wake_confirmed
    async def unconfirmed(*args, **kwargs):
        assert args[2] == vin
        return SimpleNamespace(charge_state="Charging", charger_actual_current=3, charger_power=1) if settled else None
    stops = []
    async def scoped_stop(_hass, _entry, params, *args, **kwargs):
        stops.append(params)
        return True
    monkeypatch.setattr(actions, "_fresh_tesla_command_observation", unconfirmed)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", scoped_stop)
    monkeypatch.setattr(actions, "_wake_tesla_ble", ble_awake)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", awake)
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix", lambda *args: None)
    monkeypatch.setattr(actions, "_is_api_credit_available", lambda *args: True)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    assert asyncio.run(actions._action_start_ev_charging(
        hass, entry, {"vehicle_vin": vin, "charger_type": "tesla"}, {}
    )) is (True if not wake_confirmed or settled else None)
    expected_entity = "switch.car_charger" if wake_confirmed else "switch.car_charge_2"
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": expected_entity}),
    ]

    assert len(stops) == 0
    if stops:
        assert stops[0]["vehicle_vin"] == vin
        assert stops[0]["_force_tesla_stop_request"] is True



def test_failed_ble_wake_cooldown_is_bridge_scoped():
    hass = _Hass([
        _State(f"button.{prefix}_wake_up", "unknown") for prefix in ("car", "other")
    ])
    async def check():
        assert not await actions._wake_tesla_ble(hass, "car", wait_timeout=0)
        assert not await actions._wake_tesla_ble(hass, "car", wait_timeout=0)
        assert not await actions._wake_tesla_ble(hass, "other", wait_timeout=0)
    asyncio.run(check())
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"}),
        ("button", "press", {"entity_id": "button.other_wake_up"}),
    ]


@pytest.mark.parametrize("producer_fence", [False, True])
def test_unknown_ble_command_keeps_radio_available_and_blocks_other_writers(monkeypatch, producer_fence):
    from power_sync import tesla_ev_recovery as recovery
    vin = "5YJ3E1EA7NF0000A1"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "both", "tesla_ble_entity_prefix": "car",
        "tesla_ble_vehicle_mapping": f"{vin}=car",
    })
    states = [
        _State("switch.car_charger", "off"),
        _State("switch.car_ble_connection", "on"),
        _State("binary_sensor.car_ble_status", "on"),
        _State("switch.exact_car_charge", "off"),
    ]
    fence = {"protocol": 1, "boot_id": "car-boot", "generation": 1, "request_id": "",
             "radio_enabled": True, "connected": True, "producer_stopped": False,
             "queued_commands": 1, "queued_reads": 0, "queued_writes": 1}
    if producer_fence:
        states.append(_State("sensor.car_transport_fence", json.dumps(fence),
                             last_reported=datetime.now(timezone.utc)))
        states.append(_State("text.car_transport_isolation_request", ""))
    hass = _Hass(states)
    native = hass.entity_registry.entities["switch.exact_car_charge"]
    native.platform, native.config_entry_id, native.device_id = "tesla_fleet", "fleet", "native-car"
    hass.device_registry.devices["native-car"] = SimpleNamespace(
        id="native-car", identifiers={("tesla_fleet", vin)},
    )
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", AsyncMock(return_value=native.entity_id))
    params = {"vehicle_vin": vin}
    result = asyncio.run(actions._run_ble_transport_command(
        hass, entry, params, "car", "start", AsyncMock(return_value=None)))

    assert result == (None, False)
    assert recovery.get_vehicle_route(hass, entry, vin)["kind"] == "blocked"
    assert hass.states.get("switch.car_ble_connection").state == "on"
    assert hass.services.calls == []
    assert recovery.ble_quarantined(hass, "car")
    # An inherited uncertainty also must not touch the connection switch.
    assert asyncio.run(actions._tesla_transport_route(hass, entry, params, "start"))["kind"] == "blocked"
    assert hass.services.calls == []



@pytest.mark.parametrize("profile", ["pedro", "yoziru"])
@pytest.mark.parametrize("scenario, expected", [
    ("stopped", "stopped"), ("charging", "charging"), ("stale", None),
    ("incoherent", None), ("missing_power_packet", None),
    ("contradictory", None), ("other_bridge", None), ("operator_off", None),
])
def test_ble_post_recovery_accepts_only_current_exact_vehicle_samples(monkeypatch, profile, scenario, expected):
    now = datetime.now(timezone.utc)
    stamp = now - timedelta(minutes=10) if scenario == "stale" else now
    charging = "Charging" if scenario == "charging" else "Stopped"
    amps = 8 if scenario in {"charging", "contradictory"} else 0
    power = 1.8 if scenario == "charging" else 0
    power_entity = f"sensor.car_{'charge' if profile == 'pedro' else 'charger'}_power"
    readings = {
        "sensor.car_charging_state": (charging, {}),
        power_entity: (power, {"unit_of_measurement": "kW"}),
    }
    if scenario == "contradictory":
        readings["sensor.car_charge_current"] = (amps, {"unit_of_measurement": "A"})
    states = [
        _State("switch.car_charger", "off"),
        _State("binary_sensor.car_ble_status", "on", last_updated=stamp - timedelta(seconds=5)),
        _State("switch.car_ble_connection", "off" if scenario == "operator_off" else "on"),
    ]
    for entity, (value, attrs) in readings.items():
        charging_state = entity.endswith("_charging_state")
        observed_at = stamp - timedelta(seconds=3) if charging_state and scenario == "incoherent" else stamp
        states.append(_State(entity, str(value), attrs, last_updated=observed_at))
        if (charging_state and profile == "yoziru") or (
            entity == power_entity and scenario == "missing_power_packet"
        ):
            continue
        states.append(_State(entity + "_sample", json.dumps(
            {"v": 1, "t": observed_at.isoformat(), "x": value}), last_updated=observed_at))
    hass = _Hass(states)
    if scenario == "other_bridge":
        hass.entity_registry.entities[power_entity + "_sample"].device_id = "other-bridge"
    assert actions._tesla_ble_recovery_start_state(hass, "car") == expected
    assert not hass.services.calls

    vin = "5YJ3E1EA7NF0000A1"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "tesla_ble", "tesla_ble_entity_prefix": "car",
        "tesla_ble_vehicle_mapping": f"{vin}=car",
    })

    async def submit(_hass, prefix, **_kwargs):
        await _hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{prefix}_charger"})
        return True

    monkeypatch.setattr(actions, "_start_ev_charging_ble", submit)
    cloud_read = AsyncMock(side_effect=AssertionError("BLE-only plan attempted a cloud read"))
    monkeypatch.setattr(actions, "_fresh_tesla_command_observation", cloud_read)
    params = {"vehicle_vin": vin, "_tesla_plan_recovery_attempt": True}
    assert asyncio.run(actions._action_start_ev_charging(hass, entry, params)) is (
        True if expected else None
    )
    assert hass.services.calls == (
        [("switch", "turn_on", {"entity_id": "switch.car_charger"})] if expected == "stopped" else []
    )
    cloud_read.assert_not_awaited()


def test_generic_charger_never_uses_renamed_tesla_connection_as_stop():
    state = _State("switch.car_radio", "on")
    hass = _Hass([state])
    hass.entity_registry.entities[state.entity_id].original_name = "BLE Connection"
    assert not asyncio.run(actions._stop_generic_charger_switch(hass, state.entity_id))
    assert not hass.services.calls


def test_solar_surplus_update_serializes_same_vehicle_callbacks(monkeypatch):
    hass = _Hass([])
    actions._dynamic_ev_state["entry-1"] = {
        "ble_car": {"active": True, "params": {"dynamic_mode": "solar_surplus"}}
    }
    first_entered = asyncio.Event()
    allow_first_to_finish = asyncio.Event()
    active = 0
    maximum_active = 0
    calls = 0

    async def slow_surplus(*_args):
        nonlocal active, maximum_active, calls
        calls += 1
        active += 1
        maximum_active = max(maximum_active, active)
        if calls == 1:
            first_entered.set()
            await allow_first_to_finish.wait()
        active -= 1

    monkeypatch.setattr(actions, "_dynamic_ev_update_surplus", slow_surplus)

    async def check():
        first = asyncio.create_task(
            actions._dynamic_ev_update(hass, _Entry(), "entry-1", "ble_car")
        )
        await first_entered.wait()
        second = asyncio.create_task(
            actions._dynamic_ev_update(hass, _Entry(), "entry-1", "ble_car")
        )
        await asyncio.sleep(0)
        assert calls == 1
        allow_first_to_finish.set()
        await asyncio.gather(first, second)

    asyncio.run(check())
    assert calls == 2
    assert maximum_active == 1


def test_tesla_entity_lookup_ignores_disabled_provider_entities():
    vin = "5YJTEST0000000001"
    hass = _Hass([
        _State("switch.car_charge", "on"),
        _State("switch.car_charge_2", "off"),
    ], {
        "a": SimpleNamespace(entity_id="switch.car_charge", device_id="a", disabled_by="user"),
        "b": SimpleNamespace(entity_id="switch.car_charge_2", device_id="b"),
    }, {
        key: SimpleNamespace(id=key, identifiers={(provider, vin)})
        for key, provider in [("a", "tesla_fleet"), ("b", "teslemetry")]
    })
    assert asyncio.run(actions._get_tesla_ev_entity(
        hass, r"switch\..*charge(?:_\d+)?$", vin
    )) == "switch.car_charge_2"


@pytest.mark.parametrize("kind", ["amps", "limit"])
def test_both_mode_unconfirmed_ble_number_does_not_fall_through(monkeypatch, kind):
    vin = "5YJTEST0000000001"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "both", "tesla_ble_entity_prefix": "car",
        "tesla_ble_vehicle_mapping": f"{vin}=car",
    })
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State(f"number.car_charging_{kind}", "unknown", {"min": 1, "max": 32}),
    ])
    _add_ble_session_snapshot(hass, current="6")
    async def awake(*args, **kwargs):
        return True
    async def unexpected_fallback(*args, **kwargs):
        if kwargs.get("warn_on_missing") is False:
            return None  # Preparing a fallback identity performs no command.
        raise AssertionError("An unconfirmed BLE write must not fall through")
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", unexpected_fallback)
    value = 16 if kind == "amps" else 70
    action = actions._action_set_ev_charging_amps if kind == "amps" else actions._action_set_ev_charge_limit
    params = {"vehicle_vin": vin, "charger_type": "tesla", "amps": value, "percent": value}
    assert asyncio.run(action(hass, entry, params)) is None
    assert len(hass.services.calls) == 1


@pytest.mark.parametrize("kind", ["start", "amps", "limit"])
@pytest.mark.parametrize("validation_error", [False, True])
def test_ble_dispatch_exception_is_indeterminate(monkeypatch, kind, validation_error):
    async def awake(*args, **kwargs):
        return True
    async def timed_out(*args, **kwargs):
        if validation_error:
            raise type("ServiceValidationError", (Exception,), {})("Entity cannot accept service")
        raise TimeoutError("HA service timed out after dispatch")
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("number.car_charging_amps", "16", {"min": 1, "max": 32}),
        _State("number.car_charging_limit", "70"),
    ])
    _add_ble_session_snapshot(hass, current="6")
    hass.services.async_call = timed_out
    if kind == "start":
        result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))
    else:
        func = actions._set_ev_charging_amps_ble if kind == "amps" else actions._set_ev_charge_limit_ble
        result = asyncio.run(func(hass, "car", 16 if kind == "amps" else 70))
    assert result is (False if validation_error else None)


def test_cancelled_ble_start_confirmation_compensates_exact_vehicle(monkeypatch):
    vin = "5YJTEST0000000001"
    hass = _Hass([_State("switch.car_charger", "off")])
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": "both", "tesla_ble_entity_prefix": "car",
        "tesla_ble_vehicle_mapping": f"{vin}=car",
    })
    async def accepted_without_readback(*args, **kwargs):
        return None
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError
    stops = []
    async def stop(_hass, _entry, params, *args, **kwargs):
        stops.append(params)
        return True
    monkeypatch.setattr(actions, "_start_ev_charging_ble", accepted_without_readback)
    monkeypatch.setattr(actions, "_fresh_tesla_command_observation", cancelled)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(actions._action_start_ev_charging(hass, entry, {"vehicle_vin": vin}))
    assert len(stops) == 1
    assert stops[0]["vehicle_vin"] == vin
    assert stops[0]["_force_tesla_stop_request"] is True


def _app_surplus_params(profile, entry, phases=1):
    """Execute the actual app startup resolution block without importing HA."""
    import ast
    import textwrap

    source = (ROOT / "__init__.py").read_text()
    start = source.index('                            vc_charger_type = vc.get("charger_type")')
    end = source.index('                            if vc.get("vehicle_id"):', start)
    block = ast.parse(textwrap.dedent(source[start:end]))
    namespace = {
        "__package__": "power_sync",
        "vc": dict(profile), "entry": entry, "vc_phases": phases,
        "surplus_config": {}, "min_battery_soc": 20, "allow_parallel": False,
    }
    exec(compile(block, str(ROOT / "__init__.py"), "exec"), namespace)
    return namespace["params"]


@pytest.mark.parametrize("missing", [None, ""])
def test_app_surplus_explicit_generic_inherits_enabled_defaults(missing):
    fields = ("switch", "amps", "status", "power")
    defaults = {f"generic_charger_{field}_entity": f"sensor.global_{field}" for field in fields}
    entry = SimpleNamespace(data={**defaults, "generic_charger_enabled": False},
                            options={"generic_charger_enabled": True,
                                     "generic_charger_power_entity": "sensor.current_power"})
    profile = {"charger_type": "generic", **{f"charger_{field}_entity": missing for field in fields}}
    params = _app_surplus_params(profile, entry)
    for field in fields:
        assert params[f"charger_{field}_entity"] == (
            "sensor.current_power" if field == "power" else f"sensor.global_{field}")
    assert profile["charger_power_entity"] == missing
    second_profile = {"charger_type": "generic", **{f"charger_{field}_entity": f"sensor.other_{field}" for field in fields}}
    other = _app_surplus_params(second_profile, entry)
    for field in fields:
        assert other[f"charger_{field}_entity"] == f"sensor.other_{field}"


@pytest.mark.parametrize("charger_type,enabled", [("generic", False), ("tesla", True), ("ocpp", True)])
def test_app_surplus_does_not_inherit_disabled_or_other_charger(charger_type, enabled):
    entry = SimpleNamespace(data={"generic_charger_enabled": True,
                                  "generic_charger_power_entity": "sensor.old_power"},
                            options={"generic_charger_enabled": enabled})
    params = _app_surplus_params({"charger_type": charger_type}, entry)
    assert params["charger_type"] == charger_type
    assert params["charger_power_entity"] is None


@pytest.mark.parametrize("phases", [1, 3])
@pytest.mark.parametrize("stale", [False, True])
def test_app_surplus_inherited_meter_controls_external_generic_charge(monkeypatch, phases, stale):
    now = datetime.now(timezone.utc)
    power = 16 * 240 * phases
    hass = _Hass([
        _State("sensor.charger_power", str(power), {"unit_of_measurement": "W"},
               last_updated=now - timedelta(seconds=600 if stale else 0)),
        _State("number.charger_amps", "16", {"min": 6, "max": 32}),
        _State("switch.charger", "on"),
    ])
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_power_entity": "sensor.charger_power",
        "generic_charger_amps_entity": "number.charger_amps",
        "generic_charger_switch_entity": "switch.charger",
    })
    set_amps = actions._set_vehicle_amps
    observed_power = actions._get_observed_ev_power_kw
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 80, "grid_power": 0, "battery_power": power,
        "solar_power": 500, "load_power": power + 500,
    })
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_get_observed_ev_power_kw", observed_power)
    state = _solar_surplus_state(current_amps=0)
    state["params"] = _app_surplus_params({"charger_type": "generic", "min_amps": 6}, entry, phases)
    state["charging_started"] = False
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}
    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))
    if stale:
        assert hass.services.calls == []
        assert state["current_amps"] == 0
        return
    assert hass.services.calls == [("number", "set_value", {"entity_id": "number.charger_amps", "value": 6})]
    assert state["current_amps"] == 6
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=6)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))
    assert hass.services.calls[-1] == ("switch", "turn_off", {"entity_id": "switch.charger"})
    assert state["current_amps"] == 0


@pytest.mark.parametrize("control", ["switch", "amps"])
@pytest.mark.parametrize("stale", [False, True])
def test_solar_surplus_reconciles_external_generic_below_floor(
    monkeypatch, control, stale
):
    """A fresh external Generic session must not bypass the battery-floor stop."""
    now = datetime.now(timezone.utc)
    power = _State(
        "sensor.charger_power",
        "3000",
        {"unit_of_measurement": "W"},
        last_updated=now - timedelta(seconds=120 if stale else 0),
    )
    states = [
        power,
        _State("number.charger_amps", "12", {"min": 6, "max": 32}),
    ]
    if control == "switch":
        states.append(_State("switch.charger", "on"))
    hass = _Hass(states)
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 20,
            "grid_power": 3000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        }

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)

    params = {
        "dynamic_mode": "solar_surplus",
        "owner_mode": "solar_surplus",
        "charger_type": "generic",
        "charger_power_entity": "sensor.charger_power",
        "charger_amps_entity": "number.charger_amps",
        "charger_switch_entity": "switch.charger" if control == "switch" else None,
        "min_charge_amps": 6,
        "max_charge_amps": 32,
        "min_battery_soc": 80,
        "pause_below_soc": 70,
        "stop_at_battery_floor": True,
        "household_buffer_kw": 0,
        "sustained_surplus_minutes": 2,
        "stop_delay_minutes": 5,
        "voltage": 240,
        "phases": 1,
        "notify_on_error": False,
        "notify_on_complete": False,
    }
    state = {
        "active": True,
        "current_amps": 0,
        "target_amps": 0,
        "charging_started": False,
        "paused": False,
        "params": params,
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))

    if stale:
        assert hass.services.calls == []
        assert state["charging_started"] is False
        return

    assert state["paused"] is True
    assert state["charging_started"] is True
    assert state["current_amps"] == 12
    assert state["stop_outcome"]["status"] == "unconfirmed"
    assert hass.services.calls == [
        (
            "switch" if control == "switch" else "number",
            "turn_off" if control == "switch" else "set_value",
            {"entity_id": "switch.charger"}
            if control == "switch"
            else {"entity_id": "number.charger_amps", "value": 0},
        )
    ]

    power.last_updated = datetime.now(timezone.utc)
    power.state = "0"
    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))

    assert state["current_amps"] == 0
    assert state["target_amps"] == 0
    assert state["charging_started"] is False
    assert state.get("stop_outcome") is None
    assert len(hass.services.calls) == 1


def test_solar_surplus_yields_external_generic_session_without_command(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State(
            "sensor.charger_power",
            "3000",
            {"unit_of_measurement": "W"},
            last_updated=now,
        ),
        _State("switch.charger", "on"),
    ])
    _set_external_policy(hass, "generic_ev", "yield")
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 20,
            "grid_power": 3000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        }

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    state = {
        "active": True,
        "current_amps": 0,
        "target_amps": 0,
        "charging_started": False,
        "paused": False,
        "params": {
            "dynamic_mode": "solar_surplus",
            "owner_mode": "solar_surplus",
            "charger_type": "generic",
            "charger_power_entity": "sensor.charger_power",
            "charger_switch_entity": "switch.charger",
            "min_battery_soc": 80,
            "pause_below_soc": 70,
            "voltage": 240,
            "phases": 1,
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))

    assert hass.services.calls == []
    assert state["external_manual_override"] is True
    assert "External manual charging active" in state["reason"]
    from power_sync.automations.ev_ownership import get_ev_ownership

    lease = get_ev_ownership(hass, entry, "generic_ev")[1]
    assert lease["owner"] == "external"


def test_solar_surplus_retries_failed_external_generic_stop(monkeypatch):
    now = datetime.now(timezone.utc)
    power = _State(
        "sensor.charger_power",
        "3000",
        {"unit_of_measurement": "W"},
        last_updated=now,
    )
    hass = _Hass([
        power,
        _State("switch.charger", "on"),
    ])
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    stop_results = iter([False, True])
    stop_calls: list[int] = []

    async def fake_live_status(*args, **kwargs):
        return {
            "battery_soc": 20,
            "grid_power": 3000,
            "battery_power": 0,
            "solar_power": 0,
            "load_power": 0,
        }

    async def fake_stop(*args):
        stop_calls.append(args[3])
        return next(stop_results)

    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_stop)
    state = {
        "active": True,
        "current_amps": 0,
        "target_amps": 0,
        "charging_started": False,
        "paused": False,
        "params": {
            "dynamic_mode": "solar_surplus",
            "owner_mode": "solar_surplus",
            "charger_type": "generic",
            "charger_power_entity": "sensor.charger_power",
            "charger_switch_entity": "switch.charger",
            "min_battery_soc": 80,
            "pause_below_soc": 70,
            "voltage": 240,
            "phases": 1,
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))
    assert stop_calls == [0]
    assert state["stop_outcome"]["status"] == "failed"
    assert state["current_amps"] == 12

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))
    assert stop_calls == [0, 0]
    assert state["stop_outcome"]["status"] == "unconfirmed"
    assert state["current_amps"] == 12

    power.state = "0"
    power.last_updated = datetime.now(timezone.utc)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, "entry-1", "generic_ev"))
    assert state.get("stop_outcome") is None
    assert state["charging_started"] is False


def test_generic_stop_requires_a_configured_control_entity():
    hass = _Hass([])
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            entry,
            "generic_ev",
            0,
            {"charger_type": "generic"},
        )
    )

    assert result is False
    assert hass.services.calls == []


@pytest.mark.parametrize("outcome, expected", [(False, "failed"), (None, "unconfirmed"), (True, None)])
def test_surplus_stop_outcome_replaces_expired_delay(monkeypatch, outcome, expected):
    """A stop request is not a completed stop or another grace period."""
    from power_sync.automations.loadpoint_status import build_loadpoint_status

    hass = _Hass([])
    state = _solar_surplus_state(current_amps=5)
    state["params"]["min_charge_amps"] = 5
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=6)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": 2000, "battery_power": 0,
        "solar_power": 0, "load_power": 0,
    })

    async def stop(*args):
        assert args[3] == 0
        # The UI must also be truthful while the actuator is awaiting readback.
        row = build_loadpoint_status({"ble_car": state})[0]
        assert row["stop_outcome"]["status"] == "pending"
        assert row["delay_timer"] is None
        return outcome

    monkeypatch.setattr(actions, "_set_vehicle_amps", stop)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))
    row = build_loadpoint_status({"ble_car": state})[0]
    assert row["delay_timer"] is None
    if expected:
        assert state["current_amps"] == 5
        assert state["charging_started"] is True
        assert row["stop_outcome"]["status"] == expected
        assert row["target_amps"] == 0
        assert row["commanded_power_kw"] == 1.2
        assert "retry" in row["blocking_reason"].lower()
    else:
        assert state["current_amps"] == 0
        assert state["charging_started"] is False
        assert row.get("stop_outcome") is None


@pytest.mark.parametrize("recovery", ["surplus", "fresh_stop", "stale_stop", "other_vehicle"])
def test_surplus_stop_outcome_lifecycle(monkeypatch, recovery):
    """Only a new own-vehicle stop observation or renewed demand retires the outcome."""
    now = datetime.now(timezone.utc)
    charging = _State("sensor.car_charging_state", "stopped")
    charging.last_changed = now if recovery == "fresh_stop" else now - timedelta(hours=1)
    power = _State("sensor.car_power", "0", {"unit_of_measurement": "W"}, last_updated=now)
    if recovery == "other_vehicle":
        charging.entity_id = "sensor.other_charging_state"
    hass = _Hass([charging, power])
    state = _solar_surplus_state(current_amps=5)
    state["params"].update({"min_charge_amps": 5, "vehicle_vin": "ble_car", "charger_power_entity": "sensor.car_power"})
    state["stop_outcome"] = {"status": "failed", "requested_at": now - timedelta(minutes=1), "reason": "Stop unsuccessful; retry pending"}
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=6)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": -4000 if recovery == "surplus" else 0,
        "battery_power": 0, "solar_power": 0, "load_power": 0,
    })
    monkeypatch.setattr(actions, "_set_vehicle_amps", AsyncMock(return_value=False))
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))
    if recovery in ("surplus", "fresh_stop"):
        assert state.get("stop_outcome") is None
        assert state.get("low_surplus_start") is None
    else:
        assert state["stop_outcome"]["status"] == "failed"
    # Status reconciliation must not manufacture a command/ownership settlement.
    assert state["current_amps"] == 5


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("outcome", [False, None])
@pytest.mark.parametrize("charger_type", ["tesla", "ocpp", "generic"])
def test_battery_floor_stop_retains_failed_command_and_retries(monkeypatch, parallel, outcome, charger_type):
    """Discord #364: a floor pause cannot turn a failed Tesla stop into 0 A."""
    from power_sync.automations.loadpoint_status import build_loadpoint_status

    hass = _Hass([])
    state = _solar_surplus_state(current_amps=5)
    state["params"].update(
        min_battery_soc=80, pause_below_soc=70,
        allow_parallel_charging=parallel, notify_on_error=False,
        charger_type=charger_type,
    )
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 46, "grid_power": 0, "battery_power": 2400,
        "solar_power": 0, "load_power": 2400,
    })
    stop = AsyncMock(return_value=outcome)
    monkeypatch.setattr(actions, "_set_vehicle_amps", stop)

    def tick():
        asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))

    tick()
    row = build_loadpoint_status({"ble_car": state})[0]
    assert state["current_amps"] == 5
    assert row["target_amps"] == 0
    assert row["commanded_power_kw"] == 1.2
    assert row["stop_outcome"]["status"] == ("failed" if outcome is False else "unconfirmed")
    assert "retry" in row["blocking_reason"].lower()
    assert row["delay_timer"] is None
    tick()
    assert stop.await_count == 1  # No repeated write on the next BLE tick.
    state["_battery_floor_stop_retry_at"] = 0
    tick()
    assert stop.await_count == 2
    stop.return_value = True
    state["_battery_floor_stop_retry_at"] = 0
    tick()
    assert state["current_amps"] == 0
    assert state.get("stop_outcome") is None
    tick()
    assert stop.await_count == 3


def test_battery_floor_stop_keeps_retrying_between_pause_and_resume_thresholds(monkeypatch):
    hass = _Hass([])
    state = _solar_surplus_state(current_amps=5)
    state["params"].update(min_battery_soc=80, pause_below_soc=70, notify_on_error=False)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    live = {
        "battery_soc": 46, "grid_power": 0, "battery_power": 2400,
        "solar_power": 0, "load_power": 2400,
    }
    _install_solar_surplus_runtime_stubs(monkeypatch, live)
    stop = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, "_set_vehicle_amps", stop)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))
    live["battery_soc"] = 75
    state["_battery_floor_stop_retry_at"] = 0
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))
    assert stop.await_count == 2
    assert all(call.args[3] == 0 for call in stop.await_args_list)
    assert state["current_amps"] == 5


@pytest.mark.parametrize("observation", [
    "fresh_own", "stale_own", "fresh_other", "still_charging", "stale_power", "positive_power",
])
def test_battery_floor_stop_reconciles_only_new_same_vehicle_readback(monkeypatch, observation):
    now = datetime.now(timezone.utc)
    charging = _State("sensor.car_charging_state", "stopped")
    charging.last_changed = now if observation != "stale_own" else now - timedelta(hours=1)
    if observation == "fresh_other":
        charging.entity_id = "sensor.other_charging_state"
    if observation == "still_charging":
        charging.state = "charging"
    hass = _Hass([
        charging,
        _State(
            "sensor.car_power", "1200" if observation == "positive_power" else "0",
            {"unit_of_measurement": "W"},
            last_updated=now - timedelta(hours=1) if observation == "stale_power" else now,
        ),
    ])
    state = _solar_surplus_state(current_amps=5)
    state.update(paused=True, stop_outcome={
        "status": "unconfirmed", "requested_at": now - timedelta(minutes=1),
        "reason": "Stop unconfirmed; retry pending", "battery_floor": True,
    }, _battery_floor_stop_retry_at=float("inf"))
    state["params"].update(
        min_battery_soc=80, pause_below_soc=70, vehicle_vin="ble_car",
        charger_power_entity="sensor.car_power", notify_on_error=False,
    )
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 46, "grid_power": 0, "battery_power": 2400,
        "solar_power": 0, "load_power": 2400,
    })
    stop = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, "_set_vehicle_amps", stop)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))
    if observation == "fresh_own":
        assert state.get("stop_outcome") is None
        assert state["current_amps"] == 0
    else:
        assert state["stop_outcome"]["status"] == "unconfirmed"
        assert state["current_amps"] == 5
    stop.assert_not_awaited()


@pytest.mark.parametrize("parallel", [False, True])
def test_battery_floor_stop_does_not_settle_a_replacement_session(monkeypatch, parallel):
    hass = _Hass([])
    state = _solar_surplus_state(current_amps=5)
    state["params"].update(
        min_battery_soc=80, pause_below_soc=70,
        allow_parallel_charging=parallel, notify_on_error=False,
    )
    replacement = _solar_surplus_state(current_amps=16)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 46, "grid_power": 0, "battery_power": 2400,
        "solar_power": 0, "load_power": 2400,
    })

    async def stop(*args):
        actions._dynamic_ev_state["entry-1"]["ble_car"] = replacement
        return True

    monkeypatch.setattr(actions, "_set_vehicle_amps", stop)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", "ble_car"))
    assert replacement["current_amps"] == replacement["target_amps"] == 16
    assert replacement.get("stop_outcome") is None
    assert state["current_amps"] == 5


@pytest.mark.parametrize("confirmation", ["fresh_own", "stale_own", "fresh_other"])
def test_ble_stop_confirmation_stays_prefix_and_timestamp_scoped(monkeypatch, confirmation):
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    hass = _Hass([
        _State("switch.car_charger", "on"),
        _State("sensor.car_charging_state", "stopped", last_updated=datetime.now(timezone.utc)),
        _State("sensor.car_charge_current", "6", {"unit_of_measurement": "A"}, last_updated=datetime.now(timezone.utc)),
        _State("sensor.other_charging_state", "stopped", last_updated=old),
    ])
    original = hass.services.async_call

    async def update(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if confirmation != "stale_own":
            prefix = "car" if confirmation == "fresh_own" else "other"
            hass.states.get(f"sensor.{prefix}_charging_state").last_updated = datetime.now(timezone.utc)

    hass.services.async_call = update
    result = asyncio.run(actions._stop_ev_charging_ble(hass, "car"))
    assert result is (True if confirmation == "fresh_own" else None)
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.car_charger"})]


class _WakeRespondingServices(_Services):
    """A BLE bridge that publishes a fresh awake observation when pressed."""

    def __init__(self, asleep_state: _State) -> None:
        super().__init__()
        self._asleep_state = asleep_state

    async def async_call(self, domain: str, service: str, data: dict, blocking: bool = True):
        await super().async_call(domain, service, data, blocking)
        if domain == "button" and service == "press":
            self._asleep_state.last_updated = datetime.now(timezone.utc) + timedelta(
                seconds=1
            )


def _stale_awake_ble_hass(services_factory=None):
    """Reporter's #56 snapshot: charging, 'awake', telemetry hours stale."""
    stale = datetime.now(timezone.utc) - timedelta(hours=3)
    asleep = _State("binary_sensor.car_asleep", "off", last_updated=stale)
    hass = _Hass([
        _State("switch.car_charger", "on", last_updated=stale),
        _State("button.car_wake_up", "unknown", last_updated=stale),
        asleep,
        _State("sensor.car_charging_state", "Charging", last_updated=stale),
    ])
    if services_factory is not None:
        hass.services = services_factory(asleep)
    return hass, asleep


def _arm_wake_backoff(hass, prefix: str = "car", seconds: float = 60.0) -> None:
    loop = asyncio.get_running_loop()
    hass.data.setdefault("power_sync", {})["_ev_ble_wake_retry_after"] = {
        prefix: loop.time() + seconds
    }


def _captured_actions_logs(level=logging.WARNING):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = actions._LOGGER
    old_level, old_propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return stream, handler, logger, old_level, old_propagate


def test_ble_wake_backoff_suppression_is_logged_for_an_automatic_request():
    """A suppressed automatic wake must leave a trace in the log."""
    hass, _asleep = _stale_awake_ble_hass()
    stream, handler, logger, old_level, old_propagate = _captured_actions_logs()

    async def run():
        _arm_wake_backoff(hass)
        return await actions._wake_tesla_ble(hass, "car", wait_timeout=0)

    try:
        result = asyncio.run(run())
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    assert result is False
    assert hass.services.calls == []
    assert "skipping wake" in stream.getvalue()
    assert "was not sent" in stream.getvalue()


def test_ble_wake_backoff_never_blocks_an_explicit_user_command():
    """The automatic loop's backoff must not discard a user command."""
    hass, _asleep = _stale_awake_ble_hass()

    async def run():
        _arm_wake_backoff(hass)
        return await actions._wake_tesla_ble(
            hass, "car", wait_timeout=0, allow_backoff=False
        )

    result = asyncio.run(run())

    assert result is False  # the bridge is still down, but it was attempted
    assert ("button", "press", {"entity_id": "button.car_wake_up"}) in hass.services.calls


def test_ble_user_stop_dispatches_switch_off_through_an_armed_backoff(monkeypatch):
    """Discord #56: a user stop was discarded before dispatch, unlogged."""
    monkeypatch.setattr(
        actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0, raising=False
    )
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    hass, _asleep = _stale_awake_ble_hass(_WakeRespondingServices)
    _add_ble_force_data_update(hass)
    original_call = hass.services.async_call

    async def with_refresh(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if (
            domain == "button"
            and service == "press"
            and data.get("entity_id") == "button.car_force_data_update"
        ):
            _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")

    hass.services.async_call = with_refresh

    async def run():
        _arm_wake_backoff(hass)
        return await actions._stop_ev_charging_ble(
            hass, "car", allow_backoff=False
        )

    result = asyncio.run(run())

    assert result is not False  # dispatched (confirmation is a separate gate)
    assert ("button", "press", {"entity_id": "button.car_wake_up"}) in hass.services.calls
    assert (
        "switch",
        "turn_off",
        {"entity_id": "switch.car_charger"},
    ) in hass.services.calls


def test_ble_automatic_stop_keeps_the_backoff_but_reports_the_block():
    """Automatic stops stay throttled, and the block is no longer silent."""
    hass, _asleep = _stale_awake_ble_hass(_WakeRespondingServices)
    stream, handler, logger, old_level, old_propagate = _captured_actions_logs()

    async def run():
        _arm_wake_backoff(hass)
        first = await actions._stop_ev_charging_ble(hass, "car")
        second = await actions._stop_ev_charging_ble(hass, "car")
        return first, second

    try:
        first, second = asyncio.run(run())
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    assert first is False and second is False
    assert hass.services.calls == []
    logged = stream.getvalue()
    assert "stop not dispatched" in logged
    # Reported, but not once per 10s optimizer tick.
    assert logged.count("stop not dispatched") == 1
    assert logged.count("skipping wake") == 1


def _awake_charging_ble_hass(
    *,
    current_amps: str = "26.0",
    power_kw: str = "6.0",
    telemetry_age_seconds: float = 5.0,
    charging_state: str = "Charging",
    charging_state_age_seconds: float = 10800.0,
):
    """Discord #56: a car that never slept, so ``asleep`` never republishes.

    The vehicle is awake and measurably drawing current, but the ESPHome
    bridge has no ``asleep`` transition to publish, so no wake acknowledgement
    can ever arrive.
    """
    now = datetime.now(timezone.utc)
    stale = now - timedelta(hours=3)
    measured_at = now - timedelta(seconds=telemetry_age_seconds)
    asleep = _State("binary_sensor.car_asleep", "off", last_updated=stale)
    states = [
        _State("switch.car_charger", "on", last_updated=stale),
        _State("button.car_wake_up", "unknown", last_updated=stale),
        asleep,
        _State(
            "sensor.car_charging_state",
            charging_state,
            last_updated=now - timedelta(seconds=charging_state_age_seconds),
        ),
        _State(
            "sensor.car_charge_current",
            current_amps,
            {"unit_of_measurement": "A"},
            last_updated=measured_at,
        ),
        _State(
            "sensor.car_charge_power",
            power_kw,
            {"unit_of_measurement": "kW"},
            last_updated=measured_at,
        ),
    ]
    return _Hass(states), asleep


def test_ble_user_stop_dispatches_when_an_awake_car_cannot_acknowledge_a_wake(
    monkeypatch,
):
    """Discord #56 retest: the stop died at a gate an awake car cannot pass."""
    monkeypatch.setattr(
        actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0, raising=False
    )
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass, _asleep = _awake_charging_ble_hass()
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=False))
    stream, handler, logger, old_level, old_propagate = _captured_actions_logs(
        logging.INFO
    )

    try:
        result = asyncio.run(
            actions._stop_ev_charging_ble(
                hass,
                "car",
                allow_backoff=False,
                allow_cleanup_without_session=True,
            )
        )
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    logged = stream.getvalue()
    assert result is not False  # dispatched; readback is a separate gate
    assert (
        "switch",
        "turn_off",
        {"entity_id": "switch.car_charger"},
    ) in hass.services.calls
    # The unobtainable wake is not waited on, so the user is not made to sit
    # through a 30s timeout before a stop that was always safe to send.
    assert ("button", "press", {"entity_id": "button.car_wake_up"}) not in hass.services.calls
    assert "stop not dispatched" not in logged


def test_ble_automatic_stop_also_dispatches_on_measured_charging_evidence(
    monkeypatch,
):
    """The same deadlock blocked the optimizer's own stop, not just the user."""
    monkeypatch.setattr(
        actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0, raising=False
    )
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass, _asleep = _awake_charging_ble_hass(charging_state_age_seconds=5)

    async def run():
        _arm_wake_backoff(hass)
        return await actions._stop_ev_charging_ble(hass, "car")

    result = asyncio.run(run())

    assert result is not False
    assert (
        "switch",
        "turn_off",
        {"entity_id": "switch.car_charger"},
    ) in hass.services.calls


def _failing_wake(monkeypatch):
    """Stub the wake so a blocked case asserts the gate, not a 30s timeout."""
    attempts = []

    async def _wake(
        hass,
        prefix,
        wait_timeout=120,
        *,
        target_entity=None,
        stock_token=None,
        allow_backoff=True,
        authorize=None,
    ):
        attempts.append(prefix)
        return False

    monkeypatch.setattr(actions, "_wake_tesla_ble", _wake)
    return attempts


@pytest.mark.parametrize("wake_after", [60, 90, 118])
def test_ble_wake_allows_two_minutes_after_one_request(monkeypatch, wake_after):
    """A slow BLE wake must not become a premature failed/fallback attempt."""
    asleep = _State("binary_sensor.car_asleep", "on")
    hass = _Hass([_State("button.car_wake_up", "unknown"), asleep])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= wake_after:
            asleep.state = "off"
            asleep.last_updated = datetime.now(timezone.utc)

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is True
    assert wake_after <= elapsed[0] <= 120
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


def test_ble_wake_times_out_after_two_minutes_without_requeue(monkeypatch):
    """Bridge presence and an old awake state cannot shorten or pass wake."""
    hass = _Hass([
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "off", last_updated=datetime.now(timezone.utc) - timedelta(hours=1)),
        _State("binary_sensor.car_ble_status", "on"),
    ])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is False
    assert elapsed[0] == 120
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


def test_ble_wake_retries_once_when_late_connection_reports_car_still_asleep(monkeypatch):
    """Stock bridges discard a Wake queued before their GATT link exists."""
    asleep = _State("binary_sensor.car_asleep", "on")
    hass = _Hass([_State("button.car_wake_up", "unknown"), asleep])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 40:
            asleep.last_updated = datetime.now(timezone.utc)
        if len(hass.services.calls) == 2 and elapsed[0] >= 80:
            asleep.state = "off"

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is True
    assert elapsed[0] == 82
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"}),
        ("button", "press", {"entity_id": "button.car_wake_up"}),
    ]


@pytest.mark.parametrize("evidence", ["stale", "different_device", "revoked"])
def test_ble_wake_does_not_retry_from_unbound_or_stale_asleep_state(monkeypatch, evidence):
    asleep = _State("binary_sensor.car_asleep", "on")
    hass = _Hass([_State("button.car_wake_up", "unknown"), asleep])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if evidence != "stale" and elapsed[0] >= 40:
            asleep.last_updated = datetime.now(timezone.utc)
            if evidence == "different_device":
                hass.entity_registry.entities[asleep.entity_id].device_id = "other-car"

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(
        hass, "car", authorize=lambda: evidence != "revoked" or elapsed[0] < 40,
    )) is False
    assert len(hass.services.calls) == 1


def test_ble_wake_retry_keeps_original_timeout_when_car_stays_asleep(monkeypatch):
    asleep = _State("binary_sensor.car_asleep", "on")
    hass = _Hass([_State("button.car_wake_up", "unknown"), asleep])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 40:
            asleep.last_updated = datetime.now(timezone.utc)

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is False
    assert elapsed[0] == 120
    assert len(hass.services.calls) == 2


@pytest.mark.parametrize("change", ["deadline", "asleep_binding", "asleep_state"])
def test_ble_wake_retry_rechecks_response_after_awaited_authority(monkeypatch, change):
    asleep = _State("binary_sensor.car_asleep", "on")
    hass = _Hass([_State("button.car_wake_up", "unknown"), asleep])
    elapsed = [0.0]
    authority_calls = [0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        asleep.last_updated = datetime.now(timezone.utc)

    async def authorize():
        authority_calls[0] += 1
        if authority_calls[0] == 4:
            if change == "deadline":
                elapsed[0] = 120
            elif change == "asleep_binding":
                hass.entity_registry.entities[asleep.entity_id].device_id = "other-car"
            else:
                asleep.state = "unknown"
        return True

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car", authorize=authorize)) is False
    assert elapsed[0] == 120
    assert len(hass.services.calls) == 1


def test_ble_wake_does_not_retry_on_first_asleep_report_at_timeout(monkeypatch):
    asleep = _State("binary_sensor.car_asleep", "on")
    hass = _Hass([_State("button.car_wake_up", "unknown"), asleep])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 120:
            asleep.last_updated = datetime.now(timezone.utc)

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is False
    assert elapsed[0] == 120
    assert len(hass.services.calls) == 1


@pytest.mark.parametrize("invalidate", ["authority", "wake_binding", "target_binding"])
def test_ble_wake_wait_aborts_before_start_when_scope_changes(monkeypatch, invalidate):
    """Stop, expiry or a rebound entity must end the long wait before write."""
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
    ])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 18 and invalidate != "authority":
            entity_id = "button.car_wake_up" if invalidate == "wake_binding" else "switch.car_charger"
            hass.entity_registry.entities[entity_id].device_id = "replacement-device"

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    result = asyncio.run(actions._start_ev_charging_ble(
        hass, "car", authorize=lambda: invalidate != "authority" or elapsed[0] < 18,
    ))

    assert result is False
    assert elapsed[0] == 18
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


def test_ble_wake_accepts_new_charge_receipts_without_asleep_transition(monkeypatch):
    """An unchanged asleep sensor need not hide a fresh vehicle charge read."""
    hass = _Hass([
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
    ])
    elapsed = [0.0]
    clock = SimpleNamespace(time=lambda: elapsed[0])

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 90:
            _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")

    monkeypatch.setattr(actions.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is True
    assert elapsed[0] == 92
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


@pytest.mark.parametrize(
    "snapshot_kwargs",
    [
        pytest.param(
            {
                "telemetry_age_seconds": 30.0,
                "charging_state": "stopped",
                "charging_state_age_seconds": 5.0,
            },
            id="newer_stopped_status_vetoes_the_bypass",
        ),
        pytest.param(
            {"telemetry_age_seconds": 600.0}, id="stale_draw_proves_nothing"
        ),
        pytest.param(
            {"current_amps": "0.0", "power_kw": "0.0"}, id="zero_draw_proves_nothing"
        ),
    ],
)
def test_ble_stop_stays_blocked_without_fresh_measured_charging(
    monkeypatch, snapshot_kwargs
):
    """Only fresh, positive, uncontradicted telemetry may stand in for a wake."""
    attempts = _failing_wake(monkeypatch)
    hass, _asleep = _awake_charging_ble_hass(**snapshot_kwargs)

    result = asyncio.run(
        actions._stop_ev_charging_ble(hass, "car", allow_backoff=False)
    )

    assert result is False
    assert attempts == ["car"]  # the normal wake requirement still applied
    assert hass.services.calls == []


def test_ble_start_still_requires_an_explicit_wake_acknowledgement(monkeypatch):
    """The bypass is stop/rate only; a start has no measured draw to trust."""
    attempts = _failing_wake(monkeypatch)
    hass, _asleep = _awake_charging_ble_hass()

    result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))

    assert result is False
    assert attempts == ["car"]  # not short-circuited by charging evidence
    assert hass.services.calls == []


@pytest.mark.parametrize(
    "params_extra, expected_allow_backoff",
    [
        ({"_user_initiated": True}, False),
        ({}, True),
    ],
)
def test_start_action_scopes_ble_backoff_bypass_to_explicit_commands(
    monkeypatch, params_extra, expected_allow_backoff
):
    recorded: list[bool] = []

    async def fake_start(_hass, _prefix, *, allow_backoff=True, authorize=None):
        recorded.append(allow_backoff)
        return False

    monkeypatch.setattr(
        actions,
        "_get_ev_config",
        lambda _entry: {"ev_provider": actions.EV_PROVIDER_TESLA_BLE},
    )
    monkeypatch.setattr(
        actions, "_resolve_ble_prefix_for_vehicle", lambda *_args: "donkey"
    )
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_args: True)
    monkeypatch.setattr(actions, "_start_ev_charging_ble", fake_start)

    result = asyncio.run(
        actions._action_start_ev_charging(
            _Hass([_State("switch.donkey_charger", "off")]),
            _tesla_entry(),
            {"vehicle_vin": "5YJTEST00000000A1", **params_extra},
        )
    )

    assert result is False
    assert recorded == [expected_allow_backoff]


@pytest.mark.parametrize(
    ("vehicle_id", "expected_prefix"),
    [("ble_car_a", "car_a"), ("ble_car_b", "car_b")],
)
@pytest.mark.parametrize("ble_result", [True, False])
def test_tesla_ble_alias_start_stop_routes_exact_prefix_without_fallback(
    monkeypatch, vehicle_id, expected_prefix, ble_result
):
    """Standalone BLE aliases stay on their requested local bridge."""
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": actions.EV_PROVIDER_TESLA_BLE,
            "tesla_ble_entity_prefix": "car_a,car_b",
        },
    )
    start_prefixes: list[str] = []
    stop_prefixes: list[str] = []

    async def fake_start(_hass, prefix, *, allow_backoff=True, authorize=None):
        start_prefixes.append(prefix)
        return ble_result

    async def fake_stop(_hass, prefix, *, allow_backoff=True, authorize=None):
        stop_prefixes.append(prefix)
        return ble_result

    async def no_charging_entity(*_args, **_kwargs):
        return None

    async def unexpected_async(*_args, **_kwargs):
        raise AssertionError("BLE-only routing must not invoke a cloud fallback")

    def unexpected_sync(*_args, **_kwargs):
        raise AssertionError("BLE-only routing must not invoke a cloud fallback")

    monkeypatch.setattr(actions, "_is_ble_available", lambda *_args: True)
    monkeypatch.setattr(actions, "_start_ev_charging_ble", fake_start)
    monkeypatch.setattr(actions, "_stop_ev_charging_ble", fake_stop)
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", no_charging_entity)
    monkeypatch.setattr(actions, "_start_ev_charging_teslemetry_bt", unexpected_async)
    monkeypatch.setattr(actions, "_stop_ev_charging_teslemetry_bt", unexpected_async)
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix", unexpected_sync)
    monkeypatch.setattr(actions, "_is_teslemetry_bt_available", unexpected_sync)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", unexpected_async)
    monkeypatch.setattr(actions, "_is_api_credit_available", unexpected_sync)

    hass = _Hass([_State(f"switch.{prefix}_charger", "off") for prefix in ("car_a", "car_b")])
    params = {"vehicle_vin": vehicle_id, "_user_initiated": True}
    start_result = asyncio.run(actions._action_start_ev_charging(hass, entry, dict(params)))
    stop_result = asyncio.run(actions._action_stop_ev_charging(hass, entry, dict(params)))

    assert start_result is ble_result
    assert stop_result is ble_result
    assert start_prefixes == [expected_prefix]
    assert stop_prefixes == [expected_prefix]
    assert hass.services.calls == []


@pytest.mark.parametrize("kind", ["amps", "limit"])
def test_explicit_ble_boost_prerequisite_writes_bypass_backoff(monkeypatch, kind):
    recorded: list[bool] = []

    async def fake_write(*args, allow_backoff=True, **kwargs):
        recorded.append(allow_backoff)
        return True

    monkeypatch.setattr(
        actions,
        "_get_ev_config",
        lambda _entry: {"ev_provider": actions.EV_PROVIDER_TESLA_BLE},
    )
    monkeypatch.setattr(
        actions, "_resolve_ble_prefix_for_vehicle", lambda *_args: "donkey"
    )
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_args: True)
    helper = (
        "_set_ev_charging_amps_ble"
        if kind == "amps"
        else "_set_ev_charge_limit_ble"
    )
    monkeypatch.setattr(actions, helper, fake_write)
    hass = _Hass([
        _State("number.donkey_charging_amps", "5", {"min": 1, "max": 32}),
        _State("number.donkey_charging_limit", "70", {"min": 50, "max": 100}),
    ])

    if kind == "amps":
        result = asyncio.run(
            actions._action_set_ev_charging_amps(
                hass,
                _tesla_entry(),
                {
                    "vehicle_vin": "5YJTEST00000000A1",
                    "amps": 29,
                    "_user_initiated": True,
                },
            )
        )
    else:
        result = asyncio.run(
            actions._action_set_ev_charge_limit(
                hass,
                _tesla_entry(),
                {
                    "vehicle_vin": "5YJTEST00000000A1",
                    "percent": 80,
                    "_user_initiated": True,
                },
            )
        )

    assert result is True
    assert recorded == [False]


def test_ble_backoff_is_vehicle_prefix_scoped_for_explicit_boost():
    hass = _Hass([
        _State("button.donkey_wake_up", "unknown"),
        _State("binary_sensor.donkey_asleep", "on"),
        _State("button.electric_bullet_wake_up", "unknown"),
        _State("binary_sensor.electric_bullet_asleep", "on"),
    ])

    async def run():
        loop = asyncio.get_running_loop()
        hass.data["power_sync"]["_ev_ble_wake_retry_after"] = {
            "electric_bullet": loop.time() + 60,
        }
        return await actions._wake_tesla_ble(
            hass,
            "donkey",
            wait_timeout=0,
            allow_backoff=False,
        )

    assert asyncio.run(run()) is False
    assert (
        "button",
        "press",
        {"entity_id": "button.donkey_wake_up"},
    ) in hass.services.calls
    assert all("electric_bullet" not in str(call) for call in hass.services.calls)


@pytest.mark.parametrize(
    "params_extra, expected_allow_backoff",
    [
        ({"_user_initiated": True}, False),
        ({"manual_stop": True}, False),
        ({"quick_control": True}, False),
        ({}, True),
    ],
)
def test_stop_action_bypasses_wake_backoff_only_for_user_commands(
    monkeypatch, params_extra, expected_allow_backoff
):
    recorded: list[bool] = []

    async def fake_stop_ble(_hass, _prefix, *, allow_backoff=True, authorize=None):
        recorded.append(allow_backoff)
        return True

    monkeypatch.setattr(
        actions,
        "_get_ev_config",
        lambda _entry: {"ev_provider": actions.EV_PROVIDER_TESLA_BLE},
    )
    monkeypatch.setattr(
        actions, "_resolve_ble_prefix_for_vehicle", lambda *_a, **_k: "car"
    )
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_a: True)

    async def no_charging_entity(*_args, **_kwargs):
        return None

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", no_charging_entity)
    monkeypatch.setattr(actions, "_stop_ev_charging_ble", fake_stop_ble)

    hass = _Hass([_State("switch.car_charger", "on")])
    params = {"charger_type": "tesla", **params_extra}

    assert asyncio.run(
        actions._action_stop_ev_charging(hass, _tesla_entry(), params)
    ) is True
    assert recorded == [expected_allow_backoff]


def test_ble_observed_power_reading_rejects_persisted_stopped_phantom_load():
    """Ticket #409: surplus accounting spent 7 kW the car was not drawing.

    The bridge kept re-reporting an unchanged 7.0 kW while the vehicle
    reported ``Stopped``, so the ``last_reported`` freshness gate never
    retired it.  The inflated reading raised computed solar surplus by 7 kW
    and drove repeated 32 A start attempts.
    """
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State(
            "sensor.snowflake_charging_state",
            "Stopped",
            last_updated=now - timedelta(minutes=10),
            last_reported=now,
        ),
        _State(
            "sensor.snowflake_charge_power",
            "7.0",
            {"unit_of_measurement": "kW"},
            last_updated=now - timedelta(minutes=5),
            last_reported=now,
        ),
    ])

    assert asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "ble_snowflake", {"charger_type": "tesla"},
    )) == (0.0, True)


def test_ble_observed_power_reading_keeps_a_live_charging_reading():
    """A charging vehicle's meter must still be spent on surplus accounting."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State(
            "sensor.snowflake_charging_state",
            "Charging",
            last_updated=now - timedelta(minutes=10),
            last_reported=now,
        ),
        _State(
            "sensor.snowflake_charge_power",
            "7.0",
            {"unit_of_measurement": "kW"},
            last_updated=now - timedelta(minutes=5),
            last_reported=now,
        ),
    ])

    assert asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "ble_snowflake", {"charger_type": "tesla"},
    )) == (7.0, True)


@pytest.mark.parametrize(
    "completed_seconds_ago,power_seconds_ago,state_attribute_seconds_ago,expected_kw",
    [(180, 120, 1, 0.0), (1, 120, 1, 0.0), (30, 1, 0, 7.0)],
)
def test_ble_completed_charge_attribute_refresh_does_not_feed_surplus(
    completed_seconds_ago, power_seconds_ago, state_attribute_seconds_ago, expected_kw,
):
    """#409: changing attributes must not renew phantom charging watts."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State(
            "sensor.snowflake_charging_state", "Complete",
            last_changed=now - timedelta(seconds=completed_seconds_ago),
            last_updated=now - timedelta(seconds=state_attribute_seconds_ago),
            last_reported=now,
        ),
        _State(
            "sensor.snowflake_charge_power", "7.0",
            {"unit_of_measurement": "kW"},
            last_changed=now - timedelta(seconds=power_seconds_ago),
            last_updated=now, last_reported=now,
        ),
    ])

    assert asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "ble_snowflake", {"charger_type": "tesla"},
    )) == (expected_kw, True)


# Discord #284: Tesla's cloud live_status caches the site aggregate for ~62s
# while wall_connector_power in the same payload refreshes every ~16s poll.
# Two real epochs from the reporter's 2026-09-20 capture, each held byte
# identical across four polls while the car ramped.
_T284_EPOCHS = {
    "13:51": {
        "site": {
            "battery_soc": 100,
            "solar_power": 7168,
            "grid_power": -852,
            "battery_power": 0,
            "load_power": 6316,
        },
        "sampled_ev_w": 5090.2,
        "observed_ev_w": [5090.2, 7707.5, 7707.5, 7707.5],
    },
    "14:06": {
        "site": {
            "battery_soc": 100,
            "solar_power": 6791,
            "grid_power": -2425,
            "battery_power": 0,
            "load_power": 4366,
        },
        "sampled_ev_w": 3148.5,
        "observed_ev_w": [3148.5, 7707.0, 7707.0, 7707.0],
    },
}

_T284_CONFIG = {
    "surplus_calculation": "grid_based",
    "household_buffer_kw": 0.10,
    "allow_parallel_charging": True,
    "max_battery_charge_rate_kw": 5.0,
    "min_battery_soc": 0,
}


def _t284_surplus(epoch, observed_ev_w, *, coherent=True):
    live_status = dict(epoch["site"])
    live_status["ev_power"] = observed_ev_w
    if coherent:
        live_status["ev_power_at_site_sample"] = epoch["sampled_ev_w"]
    return actions._calculate_solar_surplus(
        live_status,
        current_ev_power_kw=observed_ev_w / 1000,
        config=_T284_CONFIG,
    )


@pytest.mark.parametrize("epoch_name", sorted(_T284_EPOCHS))
def test_solar_surplus_is_stable_while_site_telemetry_is_unchanged(epoch_name):
    """Surplus is a property of the site, not of the EV's own draw.

    Every watt the car takes is a watt the meter stops exporting, so the grid
    term and the EV add-back cancel.  Mixing a fresh EV reading into a cached
    aggregate broke that: surplus tracked the car one-for-one, drove the amps
    up, and collapsed when the aggregate finally refreshed.
    """
    epoch = _T284_EPOCHS[epoch_name]
    values = [_t284_surplus(epoch, ev) for ev in epoch["observed_ev_w"]]

    assert max(values) - min(values) < 0.01


@pytest.mark.parametrize("epoch_name", sorted(_T284_EPOCHS))
def test_solar_surplus_never_exceeds_site_solar_with_an_idle_battery(epoch_name):
    """With the battery idle the site cannot offer more than it is producing."""
    epoch = _T284_EPOCHS[epoch_name]
    solar_kw = epoch["site"]["solar_power"] / 1000

    for ev in epoch["observed_ev_w"]:
        assert _t284_surplus(epoch, ev) <= solar_kw + 1e-9


@pytest.mark.parametrize("epoch_name", sorted(_T284_EPOCHS))
def test_solar_surplus_without_a_sample_vintage_is_left_alone(epoch_name):
    """Coordinators with single-vintage telemetry keep the original arithmetic.

    This is the shape the defect produced, pinned so the correction cannot be
    mistaken for a change of policy on brands that never had the split.
    """
    epoch = _T284_EPOCHS[epoch_name]
    values = [
        _t284_surplus(epoch, ev, coherent=False) for ev in epoch["observed_ev_w"]
    ]
    drift_kw = (epoch["observed_ev_w"][-1] - epoch["observed_ev_w"][0]) / 1000

    assert values[-1] - values[0] == pytest.approx(drift_kw, abs=0.01)


def test_solar_surplus_restores_a_downward_ev_ramp_symmetrically():
    """A car that ramped down since the sample under-reports the true surplus."""
    epoch = _T284_EPOCHS["14:06"]
    sampled = epoch["sampled_ev_w"]

    assert _t284_surplus(epoch, sampled) == pytest.approx(
        _t284_surplus(epoch, sampled - 2000), abs=0.01
    )


# Discord #481: 2026-11-30 17:24 on a Powerwall site whose generic charger
# wraps the Wall Connector. The aggregate was recorded while the connector
# still read 3.14 kW. The connector then read ~0 kW, the generic power sensor
# read 0.002 kW, and the commanded 5 A (1.20 kW) or 9 A (2.16 kW) stood in.
_T481_SITE = {
    "battery_soc": 84,
    "solar_power": 940,
    "grid_power": 0,
    "battery_power": 1710,
    "load_power": 2650,
    "ev_power": 2,
    "ev_power_at_site_sample": 3140,
}
_T481_CONFIG = {"surplus_calculation": "grid_based", "household_buffer_kw": 0.5}


@pytest.mark.parametrize("stand_in_kw", [1.20, 2.16])
def test_solar_surplus_does_not_count_a_stand_in_ev_draw_on_top_of_drift(stand_in_kw):
    """A commanded stand-in must not be added to the draw at the site sample.

    Before the fix the EV term was 4.34 kW (1.20 + 3.14) and offered 2.13 kW,
    so the controller raised 5 A to 9 A and then 13 A while the Powerwall
    discharged. The aggregate netted off at most the 3.14 kW it was sampled
    with, which leaves 0.93 kW.
    """
    measured = actions._calculate_solar_surplus(
        dict(_T481_SITE), current_ev_power_kw=0.002, config=_T481_CONFIG,
    )
    with_stand_in = actions._calculate_solar_surplus(
        dict(_T481_SITE), current_ev_power_kw=stand_in_kw, config=_T481_CONFIG,
    )

    assert measured == pytest.approx(0.93, abs=0.01)
    assert with_stand_in == pytest.approx(measured, abs=0.01)


def test_solar_surplus_keeps_a_stand_in_larger_than_the_sampled_draw():
    """The cap never drops below the present EV value itself."""
    site = dict(_T481_SITE, battery_power=0, ev_power_at_site_sample=1000)

    surplus = actions._calculate_solar_surplus(
        site, current_ev_power_kw=2.16, config=_T481_CONFIG,
    )

    # The EV term stays at 2.16 kW instead of 3.16 kW; minus the 0.5 kW buffer.
    assert surplus == pytest.approx(2.16 - 0.5, abs=0.01)


@pytest.fixture
def solar_credit_replay(monkeypatch):
    """Advance real surplus decisions without sleeping or contacting a car."""
    class Clock(datetime):
        elapsed = 0
        baseline = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            instant = cls.baseline + timedelta(seconds=cls.elapsed)
            instant = instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None)
            return cls.fromisoformat(instant.isoformat())

    monkeypatch.setattr(actions, "datetime", Clock)
    actions._dynamic_ev_state.clear()
    hass = _Hass([])
    entry = _Entry()
    live = dict(battery_soc=40, solar_power=8200, load_power=500,
                battery_power=-5000, grid_power=-2700)
    _install_solar_surplus_runtime_stubs(monkeypatch, live)
    observed = {"amps": 0, "charging": "stopped"}
    calls = []

    async def power(*args, **kwargs):
        return observed["amps"] * 0.240, True

    async def start(*args, **kwargs):
        calls.append((Clock.elapsed, "start"))
        observed["charging"] = "charging"
        return True

    async def rate(_hass, _entry, vehicle, amps, params):
        calls.append((Clock.elapsed, amps))
        live["grid_power"] += (amps - observed["amps"]) * 240
        observed["amps"] = amps
        observed["charging"] = "charging" if amps else "stopped"
        return True

    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw", power)
    monkeypatch.setattr(actions, "_get_tesla_charging_state", lambda *args: observed["charging"])
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_set_vehicle_amps", rate)
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["params"].update(
        vehicle_vin="VIN137", owner_mode="smart_schedule_solar_surplus",
        min_charge_amps=5, notify_on_start=False, notify_on_error=False,
        allow_parallel_charging=False, max_battery_charge_rate_kw=5,
    )
    actions._dynamic_ev_state[entry.entry_id] = {"VIN137": state}

    def tick(seconds):
        Clock.elapsed = seconds
        asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, "VIN137"))

    yield SimpleNamespace(hass=hass, entry=entry, live=live, state=state,
                          observed=observed, calls=calls, tick=tick, clock=Clock)
    actions._dynamic_ev_state.clear()


@pytest.mark.parametrize("soc,parallel,expected", [
    (6.6, False, []),
    (6.6, True, [(180, "start"), (180, 9)]),
    (40, False, [(180, "start"), (180, 30)]),
])
def test_solar_credit_replay_steady_conditions_do_not_repeat_commands(
    solar_credit_replay, soc, parallel, expected,
):
    """Forty cloud timer ticks must not replay an unchanged successful target."""
    replay = solar_credit_replay
    replay.live["battery_soc"] = soc
    replay.state["params"]["allow_parallel_charging"] = parallel
    for second in range(0, 1201, 30):
        replay.tick(second)
    assert replay.calls == expected


@pytest.mark.parametrize("change", ["grid_import", "battery_idle", "battery_discharge"])
def test_solar_credit_replay_31_second_stop_requires_changed_conditions(
    solar_credit_replay, change,
):
    """A safety stop is one transition, not an endless wake/start/stop cycle."""
    replay = solar_credit_replay
    replay.live["battery_soc"] = 6.6
    replay.state["params"]["allow_parallel_charging"] = True
    replay.tick(0)
    replay.tick(180)
    assert replay.calls == [(180, "start"), (180, 9)]
    if change == "grid_import":
        replay.live["grid_power"] = 500
    else:
        replay.live["battery_power"] = 0 if change == "battery_idle" else 500
    replay.tick(211)
    for second in range(240, 1201, 30):
        replay.tick(second)
    assert replay.calls == [(180, "start"), (180, 9), (211, 0)]
    assert replay.state["paused"] is True
    assert replay.state["current_amps"] == 0


@pytest.mark.parametrize("outcome", [None, False])
def test_solar_credit_replay_uncertain_start_obeys_recovery_interval(
    solar_credit_replay, monkeypatch, outcome,
):
    """A dispatched but unsettled start must not be submitted every 30 seconds."""
    replay = solar_credit_replay

    async def unsettled_start(_hass, _entry, params, context=None):
        replay.calls.append((replay.clock.elapsed, "start"))
        params["_tesla_allow_plan_recovery"] = True
        return outcome

    monkeypatch.setattr(actions, "_action_start_ev_charging", unsettled_start)
    for second in range(0, 481, 30):
        replay.tick(second)
    assert replay.calls == [(180, "start"), (480, "start")]
    assert replay.state["transport_recovery_pending"] is True
    assert replay.observed["amps"] == 0


@pytest.mark.parametrize("receipt_age,expected", [(5, (7.0, True)), (120, (0.0, False)), (-120, (0.0, False))])
def test_ble_surplus_power_uses_raw_receipt_not_api_replay(receipt_age, expected):
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.car_charging_state", "Charging", last_updated=now),
        _State("sensor.car_charge_power", "7.0", {"unit_of_measurement": "kW"},
               last_updated=now - timedelta(minutes=5), last_reported=now),
        _State("sensor.car_charge_power_received", (now - timedelta(seconds=receipt_age)).isoformat(),
               last_updated=now, last_reported=now),
    ])
    assert asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "ble_car", {"charger_type": "tesla"},
    )) == expected


@pytest.mark.parametrize("receipt_age,expected", [(5, True), (180, False), (-120, False)])
def test_ble_command_evidence_requires_actual_power_receipt(receipt_age, expected):
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.car_charging_state", "Charging", last_updated=now - timedelta(minutes=10)),
        _State("sensor.car_charge_power", "7.0", {"unit_of_measurement": "kW"},
               last_updated=now - timedelta(minutes=5), last_reported=now),
        _State("sensor.car_charge_power_received", (now - timedelta(seconds=receipt_age)).isoformat(),
               last_updated=now, last_reported=now),
    ])
    assert actions._ble_command_has_fresh_charging_evidence(hass, "car") is expected
    assert actions._ble_state_observed_after(
        hass.states.get("sensor.car_charge_power"), now - timedelta(seconds=120), hass=hass,
    ) is expected


def _add_ble_force_data_update(hass, prefix="car", *, device_id="ble-test-device"):
    """Add the exact registry-bound read probe used by BLE mutation admission."""
    entity_id = f"button.{prefix}_force_data_update"
    now = datetime.now(timezone.utc)
    hass.states._states[entity_id] = _State(entity_id, "unknown", last_updated=now)
    hass.entity_registry.entities[entity_id] = SimpleNamespace(
        entity_id=entity_id,
        platform="esphome",
        config_entry_id="ble-test-entry",
        device_id=device_id,
        unique_id=entity_id,
        disabled_by=None,
    )
    return entity_id


def _add_ble_charge_registry(hass, prefix="car"):
    """Register charge telemetry inserted after the lightweight HA fixture."""
    anchor = None
    for candidate in (
        f"switch.{prefix}_charger",
        f"number.{prefix}_charging_amps",
        f"number.{prefix}_charging_limit",
    ):
        anchor = hass.entity_registry.entities.get(candidate)
        if anchor is not None:
            break
    platform = getattr(anchor, "platform", None) or "esphome"
    config_entry_id = getattr(anchor, "config_entry_id", None) or "ble-test-entry"
    device_id = getattr(anchor, "device_id", None) or "ble-test-device"
    for entity_id in (
        f"sensor.{prefix}_charging_state",
        f"sensor.{prefix}_charging",
        f"sensor.{prefix}_charge_current",
        f"sensor.{prefix}_charger_current",
        f"sensor.{prefix}_charge_power",
        f"sensor.{prefix}_charger_power",
        f"sensor.{prefix}_last_update",
        f"sensor.{prefix}_charge_energy_added",
        f"sensor.{prefix}_range",
    ):
        hass.entity_registry.entities.setdefault(
            entity_id,
            SimpleNamespace(
                entity_id=entity_id,
                platform=platform,
                config_entry_id=config_entry_id,
                device_id=device_id,
                unique_id=entity_id,
                disabled_by=None,
            ),
        )


def _add_ble_session_snapshot(hass, prefix="car", *, charging_state="Charging", current="8"):
    """Seed fresh exact-prefix vehicle telemetry for mutation-focused tests."""
    _add_ble_charge_registry(hass, prefix)
    now = datetime.now(timezone.utc)
    state_id = f"sensor.{prefix}_charging_state"
    current_id = f"sensor.{prefix}_charge_current"
    hass.states._states[state_id] = _State(
        state_id, charging_state, last_updated=now
    )
    hass.states._states[current_id] = _State(
        current_id, current, {"unit_of_measurement": "A"}, last_updated=now
    )


def _ble_refresh_call(hass, prefix="car", *, charging_state="Stopped", current="0"):
    """Make a force-data-update service call publish fresh vehicle telemetry."""
    _add_ble_charge_registry(hass, prefix)
    force_entity = f"button.{prefix}_force_data_update"
    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "button" and service == "press" and data.get("entity_id") == force_entity:
            now = datetime.now(timezone.utc)
            state_id = f"sensor.{prefix}_charging_state"
            current_id = f"sensor.{prefix}_charge_current"
            hass.states._states[state_id] = _State(
                state_id, charging_state, last_updated=now
            )
            hass.states._states[current_id] = _State(
                current_id, current, {"unit_of_measurement": "A"}, last_updated=now
            )

    hass.services.async_call = call
    return force_entity


def _rebind_ble_charge_entities(hass, prefix="car", *, device_id="other-device"):
    """Rebind available exact-prefix charge evidence to another provider."""
    entity_ids = list(_tesla_ble_charge_entity_ids_for_test(prefix))
    entity_ids.extend(
        f"{entity_id}_received"
        for entity_id in tuple(entity_ids)
        if hass.states.get(f"{entity_id}_received") is not None
    )
    for entity_id in entity_ids:
        registration = hass.entity_registry.entities.get(entity_id)
        if registration is None:
            continue
        registration.device_id = device_id
        registration.config_entry_id = "other-entry"
        registration.platform = "esphome"
        registration.unique_id = f"{device_id}-{entity_id}"


def _tesla_ble_charge_entity_ids_for_test(prefix):
    return (
        f"sensor.{prefix}_charging_state",
        f"sensor.{prefix}_charging",
        f"sensor.{prefix}_charge_current",
        f"sensor.{prefix}_charger_current",
        f"sensor.{prefix}_charge_power",
        f"sensor.{prefix}_charger_power",
        f"sensor.{prefix}_last_update",
        f"sensor.{prefix}_charge_energy_added",
        f"sensor.{prefix}_range",
    )


def test_ble_mutation_blocks_after_wake_without_fresh_charge_snapshot(monkeypatch):
    """Fresh vehicle awake state alone must never dispatch a BLE mutation."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("button.car_wake_up", "unknown", last_updated=now),
        _State("binary_sensor.car_asleep", "off", last_updated=now),
    ])
    _add_ble_force_data_update(hass)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))

    assert result is False
    assert ("button", "press", {"entity_id": "button.car_force_data_update"}) in hass.services.calls
    assert not any(domain == "switch" for domain, _service, _data in hass.services.calls)


def test_ble_mutation_allows_fresh_zero_snapshot_after_force_refresh(monkeypatch):
    """A fresh stopped/zero-current receipt is valid session health evidence."""
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
    ])
    _add_ble_force_data_update(hass)
    _ble_refresh_call(hass, charging_state="Stopped", current="0")
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    refresh_call = hass.services.async_call

    async def write(domain, service, data, **kwargs):
        await refresh_call(domain, service, data, **kwargs)
        if domain != "number":
            return
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = write
    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert result is True
    assert hass.services.calls[0] == (
        "button", "press", {"entity_id": "button.car_force_data_update"}
    )
    assert hass.services.calls[-1] == (
        "number", "set_value", {"entity_id": "number.car_charging_amps", "value": 8}
    )


def test_ble_force_refresh_accepts_whole_second_bridge_sample(monkeypatch):
    """A bridge reply stamped to the whole second of the probe is fresh.

    Live 2026-11-30: force-data-update pressed at 19:37:08.73Z, the bridge
    answered with paired packets stamped 19:37:08Z, and Smart Schedule's
    Start was refused as "no fresh charge telemetry" every 15 minutes.
    """
    stale = datetime.now(timezone.utc) - timedelta(minutes=10)
    states = [_State("number.car_charging_amps", "5", {"min": 1, "max": 32})]
    for entity, value, attributes in (
        ("sensor.car_charging_state", "Stopped", {}),
        ("sensor.car_charge_power", 0, {"unit_of_measurement": "kW"}),
    ):
        states.extend([
            _State(entity, str(value), attributes, last_updated=stale),
            _State(entity + "_sample", json.dumps(
                {"v": 1, "t": stale.isoformat(), "x": value}), last_updated=stale),
        ])
    hass = _Hass(states)
    _add_ble_force_data_update(hass)
    _add_ble_charge_registry(hass)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    # The probe must start part-way through a second to reproduce truncation.
    while datetime.now(timezone.utc).microsecond < 200_000:
        time.sleep(0.01)
    original_call = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "button" and data.get("entity_id") == "button.car_force_data_update":
            now = datetime.now(timezone.utc)
            stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            for entity in ("sensor.car_charging_state", "sensor.car_charge_power"):
                state = hass.states.get(entity)
                state.last_updated = now
                sample = hass.states.get(entity + "_sample")
                packet = json.loads(sample.state)
                packet["t"] = stamp
                sample.state = json.dumps(packet)
                sample.last_updated = now
        elif domain == "number":
            state = hass.states.get(data["entity_id"])
            state.state = str(data["value"])
            state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = call
    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert hass.services.calls[0] == (
        "button", "press", {"entity_id": "button.car_force_data_update"}
    )
    assert (
        "number", "set_value", {"entity_id": "number.car_charging_amps", "value": 8}
    ) in hass.services.calls
    assert result is not False


def test_ble_start_reports_admission_refusal_before_dispatch(monkeypatch, caplog):
    """A Start refused before dispatch must say why (live 2026-11-30)."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=now),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    async def prepared(*_args, charge_binding_holder=None, **_kwargs):
        charge_binding_holder[:] = [(("sensor.car_charging_state", ()),)]
        return True

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepared)

    async def refuse(*_args, **_kwargs):
        return False

    monkeypatch.setattr(actions, "prepare_ev_submission", refuse)
    monkeypatch.setattr(
        actions, "last_ev_submission_refusal",
        lambda: "no fresh charge-current reading from switch.car_charger",
    )
    monkeypatch.setattr(
        actions, "_tesla_ble_charge_data_binding",
        lambda *_args, **_kwargs: (("sensor.car_charging_state", ()),),
    )

    async def no_fresh_reading(*_args, **_kwargs):
        return False

    monkeypatch.setattr(actions, "_await_fresh_ble_charge_setting", no_fresh_reading)
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))

    assert result is False
    assert not any(domain == "switch" for domain, _service, _data in hass.services.calls)
    assert (
        "start not sent - site charging admission refused: no fresh "
        "charge-current reading from switch.car_charger"
    ) in caplog.text


def test_ble_start_waits_for_a_woken_car_reading_then_retries_admission(monkeypatch):
    """Live 2026-12-01: the first Boost after the car slept always failed.

    The car had just woken and not reported its settings, so admission said
    "no fresh charge-current reading". The start now waits for that reading
    and asks admission once more.
    """
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=now),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)

    async def prepared(*_args, charge_binding_holder=None, **_kwargs):
        charge_binding_holder[:] = [(("sensor.car_charging_state", ()),)]
        return True

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepared)
    calls = []
    reasons = ["no fresh charge-current reading from switch.car_charger", "another refusal"]

    async def prepare(*_args, **_kwargs):
        calls.append("prepare")
        return False

    monkeypatch.setattr(actions, "prepare_ev_submission", prepare)
    monkeypatch.setattr(actions, "last_ev_submission_refusal", lambda: reasons[len(calls) - 1])
    monkeypatch.setattr(
        actions, "_tesla_ble_charge_data_binding",
        lambda *_args, **_kwargs: (("sensor.car_charging_state", ()),),
    )

    async def fresh_reading(*_args, **_kwargs):
        calls.append("wait")
        return True

    monkeypatch.setattr(actions, "_await_fresh_ble_charge_setting", fresh_reading)
    assert asyncio.run(actions._start_ev_charging_ble(hass, "car")) is False
    assert calls == ["prepare", "wait", "prepare"]


def test_await_fresh_ble_charge_setting_needs_a_reading_after_the_request(monkeypatch):
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hass = _Hass([
        _State("button.car_force_data_update", "unknown"),
        _State("sensor.car_current_limit", "16", last_updated=now),
        _State("sensor.car_current_limit_sample", '{"v":1,"t":"%s","x":16}' % stale, last_updated=now),
    ])

    async def press(domain, service, data, **_kwargs):
        hass.services.calls.append((domain, service, data))
        fresh = (datetime.now(timezone.utc) + timedelta(seconds=1)).replace(microsecond=0)
        hass.states._states["sensor.car_current_limit_sample"] = _State(
            "sensor.car_current_limit_sample",
            '{"v":1,"t":"%s","x":16}' % fresh.strftime("%Y-%m-%dT%H:%M:%SZ"), last_updated=now)

    hass.services.async_call = press
    assert asyncio.run(actions._await_fresh_ble_charge_setting(hass, "car", timeout=3))
    assert hass.services.calls == [("button", "press", {"entity_id": "button.car_force_data_update"})]


def test_ble_probe_cutoff_floors_only_to_the_whole_second():
    started = datetime(2026, 11, 29, 19, 37, 8, 730937, tzinfo=timezone.utc)
    cutoff = actions._tesla_ble_probe_cutoff(started)
    assert cutoff == datetime(2026, 11, 29, 19, 37, 8, tzinfo=timezone.utc)
    assert cutoff > started - timedelta(seconds=1)


def test_ble_healthy_snapshot_fast_path_does_not_wake_or_refresh(monkeypatch):
    """Fresh exact-prefix telemetry keeps the existing no-extra-probe path."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Charging", last_updated=now),
        _State("sensor.car_charge_current", "8", {"unit_of_measurement": "A"}, last_updated=now),
    ])
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(side_effect=AssertionError("healthy BLE must not wake")))
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    async def write(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = write
    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8)) is True
    assert hass.services.calls[0][0] == "number"


def test_ble_zero_snapshot_accepts_newer_stopped_state(monkeypatch):
    """A newer stopped state is valid when the measured receipt is zero."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Stopped", last_updated=now),
        _State(
            "sensor.car_charge_current",
            "0",
            {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=1),
        ),
    ])
    monkeypatch.setattr(
        actions,
        "_wake_tesla_ble",
        AsyncMock(side_effect=AssertionError("fresh zero receipt must not wake")),
    )
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    async def write(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = write
    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8)) is True
    assert hass.services.calls[0][0] == "number"


@pytest.mark.parametrize("charging_state,current", [("Error", "0"), ("Charging", "-1")])
def test_ble_snapshot_rejects_unsupported_or_negative_receipts(charging_state, current):
    """A non-enum state or negative measurement cannot admit a BLE write."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.car_charging_state", charging_state, last_updated=now),
        _State(
            "sensor.car_charge_current",
            current,
            {"unit_of_measurement": "A"},
            last_updated=now,
        ),
    ])
    assert actions._tesla_ble_has_fresh_charge_snapshot(hass, "car") is False


def test_ble_force_refresh_rejects_future_or_stale_raw_receipt(monkeypatch):
    """Raw receipt validation remains fail-closed even with fresh HA timestamps."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Charging", last_updated=now),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
        _State("sensor.car_charge_current_received", (now + timedelta(minutes=5)).isoformat(), last_updated=now),
    ])
    _add_ble_force_data_update(hass)
    _add_ble_charge_registry(hass)
    hass.entity_registry.entities["sensor.car_charge_current_received"] = SimpleNamespace(
        entity_id="sensor.car_charge_current_received",
        platform="esphome",
        config_entry_id="ble-test-entry",
        device_id="ble-test-device",
        unique_id="sensor.car_charge_current_received",
        disabled_by=None,
    )
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert result is False
    assert hass.services.calls == [("button", "press", {"entity_id": "button.car_force_data_update"})]
    assert not any(domain == "number" for domain, _service, _data in hass.services.calls)


def test_ble_force_refresh_rejects_rebound_other_device(monkeypatch):
    """A same-name force button on another ESPHome device cannot probe this car."""
    hass = _Hass([_State("number.car_charging_amps", "5", {"min": 1, "max": 32})])
    _add_ble_force_data_update(hass, device_id="other-device")
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert result is False
    assert hass.services.calls == []


def test_ble_force_refresh_rebind_is_known_not_sent(monkeypatch):
    """Telemetry rebinding during the probe cannot admit a mutation."""
    hass = _Hass([_State("number.car_charging_amps", "5", {"min": 1, "max": 32})])
    _add_ble_force_data_update(hass)
    _ble_refresh_call(hass, charging_state="Stopped", current="0")
    refresh_call = hass.services.async_call

    async def rebind_after_refresh(domain, service, data, **kwargs):
        await refresh_call(domain, service, data, **kwargs)
        if domain == "button" and service == "press":
            _rebind_ble_charge_entities(hass)

    hass.services.async_call = rebind_after_refresh
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert result is False
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_force_data_update"})
    ]


def test_ble_rebind_during_confirmation_is_sent_unknown(monkeypatch):
    """A telemetry rebind after dispatch cannot produce false confirmation."""
    from power_sync import tesla_ev_recovery as recovery

    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
    ])
    _add_ble_session_snapshot(hass, current="6")
    receipt_id = "number.car_charging_amps_received"
    now = datetime.now(timezone.utc)
    hass.states._states[receipt_id] = _State(receipt_id, now.isoformat(), last_updated=now)
    hass.entity_registry.entities[receipt_id] = SimpleNamespace(
        entity_id=receipt_id,
        platform="esphome",
        config_entry_id="ble-test-entry",
        device_id="ble-test-device",
        unique_id=receipt_id,
        disabled_by=None,
    )
    original_call = hass.services.async_call

    async def write_and_rebind(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "number" and service == "set_value":
            state = hass.states.get(data["entity_id"])
            state.state = str(data["value"])
            state.last_updated = datetime.now(timezone.utc)
            receipt = hass.entity_registry.entities[receipt_id]
            receipt.device_id = "other-device"
            receipt.config_entry_id = "other-entry"
            receipt.unique_id = "other-device-number-receipt"

    hass.services.async_call = write_and_rebind
    outcomes = []

    async def begin(*_args, **_kwargs):
        return object()

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    monkeypatch.setattr(recovery, "async_begin_attempt", begin)
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)

    async def send():
        return await actions._set_ev_charging_amps_ble(hass, "car", 8)

    result = asyncio.run(actions._run_ble_transport_command(
        hass,
        _Entry(),
        {"vehicle_vin": "5YJTEST0000000001"},
        "car",
        "rate",
        send,
    ))

    assert result == (None, False)
    assert outcomes == ["sent_unknown"]
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 8})
    ]


def test_ble_unavailable_charge_alias_does_not_mask_valid_alias(monkeypatch):
    """An unavailable compatibility alias may coexist with valid telemetry."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "5", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Charging", last_updated=now),
        _State(
            "sensor.car_charge_current",
            "6",
            {"unit_of_measurement": "A"},
            last_updated=now,
        ),
        _State("sensor.car_charger_current", "unavailable", last_updated=now),
    ])
    unavailable = hass.entity_registry.entities["sensor.car_charger_current"]
    unavailable.device_id = "other-device"
    unavailable.config_entry_id = "other-entry"
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    async def write(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = write

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8)) is True


def test_ble_force_refresh_requires_shared_config_entry(monkeypatch):
    """A matching device id from a different/unbound entry is not enough."""
    hass = _Hass([_State("number.car_charging_amps", "5", {"min": 1, "max": 32})])
    hass.entity_registry.entities["number.car_charging_amps"].config_entry_id = None
    _add_ble_force_data_update(hass)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert result is False
    assert hass.services.calls == []


def test_ble_force_refresh_requires_esphome_target_platform(monkeypatch):
    """A same-device target from another integration cannot share the probe."""
    hass = _Hass([_State("number.car_charging_amps", "5", {"min": 1, "max": 32})])
    hass.entity_registry.entities["number.car_charging_amps"].platform = "tesla_fleet"
    _add_ble_force_data_update(hass)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 8))

    assert result is False
    assert hass.services.calls == []


def test_ble_force_refresh_is_exact_prefix_for_two_cars(monkeypatch):
    """A second car's fresh force-update receipt cannot admit the first car."""
    hass = _Hass([
        _State("number.car_a_charging_amps", "5", {"min": 1, "max": 32}),
        _State("number.car_b_charging_amps", "5", {"min": 1, "max": 32}),
    ])
    _add_ble_force_data_update(hass, "car_a")
    _add_ble_force_data_update(hass, "car_b")
    _ble_refresh_call(hass, "car_b", charging_state="Stopped", current="0")
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car_a", 8))

    assert result is False
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_a_force_data_update"})
    ]


@pytest.mark.parametrize("action", ["start", "stop", "amps"])
@pytest.mark.parametrize("recognized", [True, False])
def test_manual_tesla_fleet_key_rejection_is_request_scoped_and_safe(monkeypatch, action, recognized):
    """An actual failed Fleet service records a safe code, never raw error text."""
    vin = "5YJTEST00000000A1"
    hass = _Hass([
        _State("switch.car_charge", "off"),
        _State("number.car_current", "10", {"min": 1, "max": 32}),
    ])
    _install_native_ha_writer(hass, vin, "switch.car_charge", "number.car_current")
    async def entity(_hass, pattern, _vin):
        return "number.car_current" if pattern.startswith("number") else "switch.car_charge"

    async def awake(*_args, **_kwargs):
        return True

    monkeypatch.setattr(actions, "_get_tesla_ev_entity", entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", awake)
    monkeypatch.setattr(actions, "_wake_tesla_ev", awake)
    monkeypatch.setattr(actions, "_get_ev_config", lambda _entry: {"ev_provider": actions.EV_PROVIDER_FLEET_API})
    message = (
        "Command failed: Vehicle did not recognize the key used to authorize command. "
        "Make sure your key is paired with the vehicle"
        if recognized else "Unknown provider failure containing a private diagnostic"
    )
    hass.services.async_call = AsyncMock(side_effect=RuntimeError(message))
    failure = {}
    params = {
        "charger_type": "tesla", "vehicle_vin": vin, "amps": 12,
        "_user_initiated": True, "_force_tesla_stop_request": True,
        "_manual_command_failure": failure,
    }
    handler = {
        "start": actions._action_start_ev_charging,
        "stop": actions._action_stop_ev_charging,
        "amps": actions._action_set_ev_charging_amps,
    }[action]
    assert asyncio.run(handler(hass, _tesla_entry(), params)) is None
    assert params["_tesla_transport_recovery_pending"] is True
    assert hass.services.async_call.await_count == 1
    assert failure == ({"provider": "tesla", "code": "key_not_paired"} if recognized else {})
    assert message not in str(failure)
    next_failure = {}
    hass.services.async_call = AsyncMock()
    result = asyncio.run(handler(
        hass, _tesla_entry(), {**params, "_manual_command_failure": next_failure},
    ))
    # A later request cannot replay an unresolved Start or rate. Cleanup Stop
    # remains available and does not clear the earlier uncertain attempt.
    assert result is (True if action == "stop" else None)
    assert hass.services.async_call.await_count == (1 if action == "stop" else 0)
    assert next_failure == {}



def test_boost_fleet_admission_denial_proves_start_was_not_submitted(monkeypatch):
    from power_sync.native_rate_admission import SiteImportAdmissionDenied

    vin = "LRW3F7FS1NC484342"
    entity = "switch.car_charge"
    hass = _Hass([_State(entity, "off")])
    entry = _tesla_entry()
    entry.options = {"ev_provider": "both"}
    _install_native_ha_writer(hass, vin, entity)
    route = {"kind": "ha", "entity_id": entity}
    monkeypatch.setattr(actions, "_tesla_transport_route", AsyncMock(return_value=route))
    monkeypatch.setattr(actions, "_tesla_transport_authority", lambda *_args, **_kwargs: lambda: True)
    monkeypatch.setattr(actions, "_tesla_ha_command_entity", AsyncMock(return_value=entity))
    monkeypatch.setattr(actions, "_is_api_credit_available", lambda *_: True)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_fresh_tesla_command_observation", AsyncMock(
        return_value=SimpleNamespace(charge_state="Stopped", charger_actual_current=0, charger_power=0),
    ))
    denial = SiteImportAdmissionDenied("Native Max coexistence authority is unavailable")
    prepare = AsyncMock(side_effect=denial)
    send = AsyncMock()
    monkeypatch.setattr(actions, "prepare_ev_submission", prepare)
    monkeypatch.setattr(actions, "_run_native_tesla_service_command", send)
    proof = {}
    params = {"vehicle_vin": vin, "owner_mode": "boost", "_user_initiated": True,
              "_boost_start_result": proof}

    try:
        result = asyncio.run(actions._action_start_ev_charging(hass, entry, params))
    finally:
        prepare.assert_awaited_once_with(hass, entity, operation="start")
        send.assert_not_awaited()
        assert hass.services.calls == []
    assert result is False and proof == {"not_submitted": str(denial)}


def test_legacy_teslemetry_bt_unavailable_switch_cannot_dispatch():
    """An unavailable native switch is not a usable legacy BT producer."""
    vin = "LRW3F7FS1NC484342"
    prefix = vin.lower()
    hass = _Hass(
        [
            _State(f"sensor.{prefix}_charging_state", "Stopped"),
            _State(f"switch.{prefix}_charge", "unavailable"),
        ],
        _legacy_teslemetry_bt_registry((prefix,)),
    )
    entry = SimpleNamespace(data={}, options={"ev_provider": "teslemetry_bt"})

    assert actions._resolve_teslemetry_bt_prefix_for_vehicle(hass, entry, vin) == prefix
    assert not actions._is_teslemetry_bt_available(hass, prefix)
    assert asyncio.run(actions._start_ev_charging_teslemetry_bt(hass, prefix)) is False
    assert hass.services.calls == []


def test_legacy_ble_rejects_registry_rebind_after_wake(monkeypatch):
    """A target entity rebound while waking cannot receive the late write."""
    hass = _Hass([_State("switch.car_charger", "off")])

    async def wake(*_args, **_kwargs):
        hass.entity_registry.entities["switch.car_charger"] = SimpleNamespace(
            entity_id="switch.car_charger",
            platform="tesla_fleet",
            config_entry_id="fleet-entry",
            device_id="fleet-device",
            unique_id="fleet-charge",
            disabled_by=None,
        )
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake)
    monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=True))
    result = asyncio.run(actions._run_tesla_legacy_with_authority(
        lambda: True,
        lambda: actions._start_ev_charging_ble(hass, "car"),
        hass=hass,
        entity_ids=("switch.car_charger",),
    ))

    assert result is False
    assert hass.services.calls == []


def test_ble_journal_persistence_rebind_is_rejected_before_send(monkeypatch):
    """A registry rebind during durable attempt creation cannot dispatch."""
    from power_sync import tesla_ev_recovery as recovery

    hass = _Hass([_State("switch.car_charger", "off")])
    outcomes = []

    async def begin(*_args, **_kwargs):
        hass.entity_registry.entities["switch.car_charger"] = SimpleNamespace(
            entity_id="switch.car_charger",
            platform="tesla_fleet",
            config_entry_id="fleet-entry",
            device_id="fleet-device",
            unique_id="fleet-charge",
            disabled_by=None,
        )
        return object()

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    send = AsyncMock(return_value=True)
    monkeypatch.setattr(recovery, "async_begin_attempt", begin)
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)

    result = asyncio.run(actions._run_ble_transport_command(
        hass,
        _Entry(),
        {"vehicle_vin": "5YJTEST0000000001"},
        "car",
        "start",
        send,
    ))

    assert result == (False, False)
    assert send.await_count == 0
    assert outcomes == ["not_sent"]


@pytest.mark.parametrize("admission_denied, expected_outcome", [(True, "not_sent"), (False, "sent_unknown")])
def test_ble_pre_dispatch_exception_classifies_admission_without_quarantine(
    monkeypatch, admission_denied, expected_outcome
):
    """Known admission refusals never become an unknown hardware attempt."""
    from power_sync import tesla_ev_recovery as recovery

    hass = _Hass([_State("switch.car_charger", "off")])
    outcomes = []

    async def begin(*_args, **_kwargs):
        return object()

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    async def send():
        error = RuntimeError("site import admission denied")
        if admission_denied:
            error.site_import_admission_denied = True
        raise error

    monkeypatch.setattr(recovery, "async_begin_attempt", begin)
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)

    with pytest.raises(RuntimeError, match="admission denied"):
        asyncio.run(actions._run_ble_transport_command(
            hass,
            _Entry(),
            {"vehicle_vin": "5YJTEST0000000001"},
            "car",
            "start",
            send,
        ))

    assert outcomes == [expected_outcome]
    assert hass.services.calls == []


@pytest.mark.parametrize(
    ("helper", "states", "revoke_stage"),
    [
        (
            "start_ble",
            [_State("switch.car_charger", "off")],
            "prepare",
        ),
        (
            "amps_ble",
            [_State("number.car_charging_amps", "16", {"min": 1, "max": 32})],
            "wake",
        ),
        (
            "limit_ble",
            [_State("number.car_charging_limit", "70")],
            "wake",
        ),
        (
            "start_tbt",
            [
                _State("sensor.lrw3f7fs1nc484342_charging_state", "Stopped"),
                _State("switch.lrw3f7fs1nc484342_charge", "off"),
            ],
            "prepare",
        ),
        (
            "amps_tbt",
            [
                _State("sensor.lrw3f7fs1nc484342_charging_state", "Stopped"),
                _State("switch.lrw3f7fs1nc484342_charge", "off"),
                _State("number.lrw3f7fs1nc484342_charge_amps", "16", {"min": 1, "max": 32}),
            ],
            "prepare",
        ),
    ],
)
def test_legacy_transport_rechecks_authority_before_write(
    monkeypatch, helper, states, revoke_stage
):
    """A reload/ownership revoke during wake or admission fences the write."""
    authorized = {"value": True}
    prefix = "car" if helper.endswith("ble") else "lrw3f7fs1nc484342"
    registry = (
        _legacy_teslemetry_bt_registry((prefix,))
        if helper.endswith("tbt")
        else None
    )
    hass = _Hass(states, registry)

    async def wake(*_args, **_kwargs):
        if revoke_stage == "wake":
            authorized["value"] = False
        return True

    async def prepare(*_args, **_kwargs):
        if revoke_stage == "prepare":
            authorized["value"] = False
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake)
    monkeypatch.setattr(actions, "prepare_ev_submission", prepare)

    authorize = lambda: authorized["value"]
    if helper == "start_ble":
        result = asyncio.run(actions._start_ev_charging_ble(
            hass, prefix, authorize=authorize
        ))
    elif helper == "amps_ble":
        result = asyncio.run(actions._set_ev_charging_amps_ble(
            hass, prefix, 16, authorize=authorize
        ))
    elif helper == "limit_ble":
        result = asyncio.run(actions._set_ev_charge_limit_ble(
            hass, prefix, 70, authorize=authorize
        ))
    elif helper == "start_tbt":
        result = asyncio.run(actions._start_ev_charging_teslemetry_bt(
            hass, prefix, authorize=authorize
        ))
    else:
        result = asyncio.run(actions._set_ev_charging_amps_teslemetry_bt(
            hass, prefix, 16, authorize=authorize
        ))

    assert result is False
    assert hass.services.calls == []


@pytest.mark.parametrize("helper", ["ble", "tbt"])
def test_legacy_rate_range_retry_rechecks_authority(monkeypatch, helper):
    """A range retry cannot write after authority is revoked by the first write."""
    import homeassistant.exceptions as exceptions

    prefix = "car" if helper == "ble" else "lrw3f7fs1nc484342"
    number_entity = (
        f"number.{prefix}_charging_amps"
        if helper == "ble"
        else f"number.{prefix}_charge_current_request"
    )
    switch_entity = (
        f"switch.{prefix}_charger"
        if helper == "ble"
        else f"switch.{prefix}_charge"
    )
    states = [_State(number_entity, "16", {"min": 1, "max": 16})]
    if helper == "tbt":
        states.extend([
            _State(f"sensor.{prefix}_charging_state", "Stopped"),
            _State(switch_entity, "off"),
        ])
    hass = _Hass(
        states,
        _legacy_teslemetry_bt_registry((prefix,)) if helper == "tbt" else None,
    )
    if helper == "ble":
        _add_ble_session_snapshot(hass, prefix, current="6")
    authorized = {"value": True}
    async def awake(*_args, **_kwargs):
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=True))

    class StructuredRangeError(Exception):
        translation_domain = "number"
        translation_key = "out_of_range"

        def __init__(self):
            super().__init__("structured range rejection")
            self.translation_placeholders = {
                "entity_id": number_entity,
                "value": "32",
                "min_value": "1",
                "max_value": "16",
            }

    monkeypatch.setattr(
        exceptions, "ServiceValidationError", StructuredRangeError, raising=False
    )

    async def first_write(*_args, **_kwargs):
        authorized["value"] = False
        raise StructuredRangeError()

    hass.services.async_call = AsyncMock(side_effect=first_write)
    kwargs = {
        "allow_stale_entity_max_override": True,
        "configured_max_amps": 32,
        "authorize": lambda: authorized["value"],
    }
    if helper == "ble":
        result = asyncio.run(actions._set_ev_charging_amps_ble(
            hass, prefix, 32, **kwargs
        ))
    else:
        result = asyncio.run(actions._set_ev_charging_amps_teslemetry_bt(
            hass, prefix, 32, **kwargs
        ))

    assert result is False
    assert hass.services.async_call.await_count == 1


@pytest.mark.parametrize(
    "radio_state", ["off", "unknown", "unavailable", "connecting"]
)
def test_ble_positive_mutation_blocks_explicit_radio_unusable_with_fresh_cache(
    radio_state,
):
    """Fresh cached vehicle data cannot bypass an explicitly disabled radio."""
    hass = _Hass([
        _State(
            "number.car_charging_amps",
            "5",
            {"min": 1, "max": 32},
        ),
        _State("switch.car_ble_connection", radio_state),
    ])
    _add_ble_session_snapshot(hass, "car", charging_state="Charging", current="8")

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 10))

    assert result is False
    assert not any(domain == "number" for domain, _service, _data in hass.services.calls)
    assert not actions._is_ble_available(hass, "car")


def test_ble_positive_mutation_blocks_registry_disabled_radio_even_when_on():
    """A disabled HA registry row is not made usable by a cached ``on`` state."""
    hass = _Hass([
        _State(
            "number.car_charging_amps",
            "5",
            {"min": 1, "max": 32},
        ),
        _State("switch.car_ble_connection", "on"),
    ])
    hass.entity_registry.entities["switch.car_ble_connection"].disabled_by = "user"
    _add_ble_session_snapshot(hass, "car", charging_state="Charging", current="8")

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 10))

    assert result is False
    assert not any(domain == "number" for domain, _service, _data in hass.services.calls)
    assert not actions._is_ble_available(hass, "car")


def test_ble_radio_block_reason_is_rate_limited():
    """Repeated automatic checks explain a radio block once per interval."""
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("switch.car_ble_connection", "off"),
    ])
    stream, handler, logger, old_level, old_propagate = _captured_actions_logs(
        logging.WARNING
    )
    try:
        assert not actions._is_ble_available(hass, "car")
        assert not actions._is_ble_available(hass, "car")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    assert stream.getvalue().count("BLE connection control is off") == 1


def test_ble_radio_disable_during_wake_blocks_followup_mutation(monkeypatch):
    """A radio switch disabled while waking cannot reach the charger write."""
    radio = _State("switch.car_ble_connection", "on")
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
        radio,
    ])
    _add_ble_force_data_update(hass, "car")

    async def wake_then_disable(*_args, **_kwargs):
        radio.state = "off"
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake_then_disable)

    result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))

    assert result is False
    assert hass.services.calls == []


def test_ble_radio_rebind_during_wake_blocks_followup_mutation(monkeypatch):
    """A connection switch rebound during Wake cannot authorize the write."""
    radio = _State("switch.car_ble_connection", "on")
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
        radio,
    ])
    _add_ble_force_data_update(hass, "car")

    async def wake_then_rebind(*_args, **_kwargs):
        hass.entity_registry.entities["switch.car_ble_connection"].unique_id = (
            "other-producer"
        )
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake_then_rebind)

    result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))

    assert result is False
    assert hass.services.calls == []


def test_ble_disconnected_gatt_status_does_not_block_wake():
    """A disconnected status sensor is not proof that the radio is disabled."""
    hass = _Hass([
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
        _State("binary_sensor.car_ble_status", "off"),
        _State("switch.car_ble_connection", "on"),
    ])

    assert asyncio.run(actions._wake_tesla_ble(hass, "car", wait_timeout=0)) is False
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


def test_ble_wake_rejects_radio_bound_to_different_producer():
    """Standalone Wake must pin the radio to the exact ESPHome bridge."""
    hass = _Hass([
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on"),
        _State("switch.car_ble_connection", "on"),
    ])
    hass.entity_registry.entities["switch.car_ble_connection"].device_id = (
        "other-bridge"
    )

    assert asyncio.run(actions._wake_tesla_ble(hass, "car", wait_timeout=0)) is False
    assert hass.services.calls == []


def test_legacy_bridge_without_radio_entity_remains_available():
    """Bridges predating the connection switch keep their existing route."""
    hass = _Hass([_State("switch.car_charger", "off")])

    assert actions._tesla_ble_radio_binding(hass, "car") is None
    assert actions._is_ble_available(hass, "car") is True


def test_owned_ble_stop_cleanup_remains_dispatchable_when_radio_is_off(monkeypatch):
    """A negative cleanup Stop may use its existing exact scope when radio is off."""
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    hass = _Hass([
        _State("switch.car_charger", "on"),
        _State("switch.car_ble_connection", "off"),
    ])

    result = asyncio.run(
        actions._stop_ev_charging_ble(
            hass,
            "car",
            allow_backoff=False,
            allow_cleanup_without_session=True,
        )
    )

    assert result is None
    assert (
        "switch",
        "turn_off",
        {"entity_id": "switch.car_charger"},
    ) in hass.services.calls


@pytest.mark.parametrize(
    "project_version,esphome_version",
    [("2026.2.0", "2026.1.5"), ("2026.8.0", "2026.6.5")],
)
def test_qualified_stock_sparse_charge_response_admits_health_only(
    project_version, esphome_version
):
    """A fresh charge response can omit unchanged current/power/state fields."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    _qualify_stock_sparse_fixture(
        hass,
        project_version=project_version,
        esphome_version=esphome_version,
    )
    config_entry = hass.config_entries.async_get_entry("ble-test-entry")
    source_token = actions._tesla_ble_stock_last_update_source_token(
        hass, "car", "switch.car_charger"
    )
    _advance_stock_sparse_last_update(hass, config_entry)

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass,
        "car",
        target_entity="switch.car_charger",
        stock_source_token=source_token,
    ) is True


def test_qualified_stock_sparse_response_admits_existing_prepare_path(monkeypatch):
    """Sparse health can admit preparation without weakening command readback."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)

    async def wake_and_advance(*_args, **_kwargs):
        _advance_stock_sparse_last_update(hass, config_entry)
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake_and_advance)

    assert asyncio.run(actions._tesla_ble_prepare_mutation(
        hass,
        "car",
        "switch.car_charger",
        allow_backoff=False,
        authorize=None,
        wake_first=False,
        expected_identity=actions._tesla_legacy_entity_identity(
            hass, ("switch.car_charger",)
        ),
    )) is True


def _qualify_stock_sparse_fixture(hass, *, project_version="2026.2.0", esphome_version="2026.1.5"):
    baseline = (datetime.now() - timedelta(minutes=5)).strftime(
        "%a %b %d %H:%M:%S %Y"
    )

    class TextSensorState:
        pass

    class TextSensorInfo:
        pass

    TextSensorState.__module__ = "aioesphomeapi.model"
    TextSensorInfo.__module__ = "aioesphomeapi.model"
    source_state = SimpleNamespace(
        key=7,
        device_id=0,
        state=baseline,
        missing_state=False,
    )
    source_info = SimpleNamespace(
        key=7,
        device_id=0,
        object_id="last_update",
        name="Last update",
    )
    runtime_data = SimpleNamespace(
        client=SimpleNamespace(
            _connection=SimpleNamespace(is_connected=True),
        ),
        device_info=SimpleNamespace(
            project_name="PedroKTFC.esphome-tesla-ble",
            project_version=project_version,
            esphome_version=esphome_version,
        ),
        state={TextSensorState: {(0, 7): source_state}},
        info={TextSensorInfo: {(0, 7): source_info}},
        stale_state=set(),
    )
    config_entry = SimpleNamespace(
        runtime_data=runtime_data,
    )
    for target_id in (
        "switch.car_charger",
        "number.car_charging_amps",
        "number.car_charging_limit",
    ):
        target_registration = hass.entity_registry.entities.get(target_id)
        if target_registration is not None:
            target_domain = target_id.split(".", 1)[0]
            target_registration.unique_id = (
                f"aabbccddeeff/0/{target_domain}/Tesla {target_domain}"
            )
    registration = hass.entity_registry.entities.get("sensor.car_last_update")
    if registration is not None:
        # ESPHome's HA unique-id identifies the native device index and the
        # TextSensorInfo name.  Sparse health must not select another virtual
        # device's ``last_update`` state by entity_id alone.
        registration.unique_id = "aabbccddeeff/0/text_sensor/Last update"
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda entry_id: config_entry,
    )
    return config_entry


def _advance_stock_sparse_last_update(hass, config_entry):
    runtime_data = config_entry.runtime_data
    state_type, state_by_key = next(iter(runtime_data.state.items()))
    source_state = next(iter(state_by_key.values()))
    source_state.state = datetime.now().strftime("%a %b %d %H:%M:%S %Y")
    last_update = hass.states.get("sensor.car_last_update")
    if last_update is not None:
        now = datetime.now(timezone.utc)
        last_update.last_updated = now
        last_update.last_reported = now


def test_sparse_health_does_not_qualify_an_unsupported_bridge_during_probe(monkeypatch):
    """A producer unsupported at admission cannot become sparse-qualified mid-await."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass, project_version="unsupported")

    async def wake_then_upgrade(*_args, **_kwargs):
        config_entry.runtime_data.device_info.project_version = "2026.2.0"
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake_then_upgrade)
    assert asyncio.run(actions._tesla_ble_prepare_mutation(
        hass,
        "car",
        "switch.car_charger",
        allow_backoff=False,
        authorize=None,
        wake_first=True,
        expected_identity=actions._tesla_legacy_entity_identity(
            hass, ("switch.car_charger",)
        ),
    )) is False
    assert hass.services.calls == []


@pytest.mark.parametrize(
    "replacement", ["config_entry", "runtime", "client", "device_info"]
)
def test_sparse_health_rejects_stock_producer_replacement_during_wake(
    monkeypatch, replacement
):
    """Fresh sparse fields cannot authorize a reloaded stock producer."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)

    async def wake_then_replace(*_args, **_kwargs):
        runtime = config_entry.runtime_data
        if replacement == "config_entry":
            hass.config_entries = SimpleNamespace(
                async_get_entry=lambda _entry_id: SimpleNamespace(
                    runtime_data=runtime,
                ),
            )
        elif replacement == "runtime":
            config_entry.runtime_data = SimpleNamespace(
                client=runtime.client,
                device_info=runtime.device_info,
            )
        elif replacement == "client":
            runtime.client = object()
        else:
            runtime.device_info = SimpleNamespace(
                project_name=runtime.device_info.project_name,
                project_version=runtime.device_info.project_version,
                esphome_version=runtime.device_info.esphome_version,
            )
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake_then_replace)
    assert asyncio.run(actions._tesla_ble_prepare_mutation(
        hass,
        "car",
        "switch.car_charger",
        allow_backoff=False,
        authorize=None,
        wake_first=True,
        expected_identity=actions._tesla_legacy_entity_identity(
            hass, ("switch.car_charger",)
        ),
    )) is False
    assert hass.services.calls == []


def test_sparse_health_pins_received_companion_identity():
    """A fresh range receipt from another producer cannot freshen this bridge."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
        _State("sensor.car_range_received", now.isoformat(), last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    hass.entity_registry.entities["sensor.car_range_received"] = SimpleNamespace(
        entity_id="sensor.car_range_received",
        platform="esphome",
        config_entry_id="ble-test-entry",
        device_id="other-device",
        unique_id="sensor.car_range_received",
        disabled_by=None,
    )
    _qualify_stock_sparse_fixture(hass)

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass, "car", target_entity="switch.car_charger"
    ) is False


def _stock_sparse_mutation_hass(target_entity):
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    states = [
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ]
    if target_entity.endswith("charging_amps"):
        states.append(_State(target_entity, "15", {"min": 1, "max": 32}))
    elif target_entity.endswith("charging_limit"):
        states.append(_State(target_entity, "70", {"min": 50, "max": 100}))
    hass = _Hass(states)
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)
    return hass, config_entry


@pytest.mark.parametrize("operation", ["start", "rate"])
def test_sparse_stock_token_is_rechecked_after_actual_admission_wait(
    monkeypatch, operation
):
    """A producer reload during admission cannot receive sparse-health writes."""
    target = "switch.car_charger" if operation == "start" else "number.car_charging_amps"
    hass, config_entry = _stock_sparse_mutation_hass(target)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    async def admission_then_reload(*_args, **_kwargs):
        runtime = config_entry.runtime_data
        config_entry.runtime_data = SimpleNamespace(
            client=runtime.client,
            device_info=runtime.device_info,
        )
        return True

    monkeypatch.setattr(actions, "prepare_ev_submission", admission_then_reload)
    if operation == "start":
        result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))
    else:
        result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 5))

    assert result is False
    assert hass.services.calls == []


@pytest.mark.parametrize("operation", ["limit", "rate"])
def test_sparse_stock_token_is_rechecked_after_prepare(monkeypatch, operation):
    """Limit and rate handoff reject a stock runtime replacement after preparation."""
    target = (
        "number.car_charging_limit"
        if operation == "limit"
        else "number.car_charging_amps"
    )
    hass, config_entry = _stock_sparse_mutation_hass(target)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    original_prepare = actions._tesla_ble_prepare_mutation

    async def prepare_then_reload(*args, **kwargs):
        result = await original_prepare(*args, **kwargs)
        runtime = config_entry.runtime_data
        config_entry.runtime_data = SimpleNamespace(
            client=runtime.client,
            device_info=runtime.device_info,
        )
        return result

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepare_then_reload)
    if operation == "limit":
        result = asyncio.run(actions._set_ev_charge_limit_ble(hass, "car", 72))
    else:
        result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 5))

    assert result is False
    assert hass.services.calls == []


def test_sparse_stock_token_is_rechecked_during_tracker_persistence(monkeypatch):
    """A producer connection replacement while metadata saves cannot reach HA."""
    from power_sync import tesla_ev_recovery as recovery

    hass, config_entry = _stock_sparse_mutation_hass("number.car_charging_amps")
    outcomes = []

    async def begin(*_args, **_kwargs):
        return object()

    async def finish(_ticket, outcome):
        outcomes.append(outcome)

    async def tracked(_hass, _entry, submit, *_args, **_kwargs):
        runtime = config_entry.runtime_data
        runtime.client._connection = SimpleNamespace(is_connected=True)
        await asyncio.sleep(0)
        return await submit()

    monkeypatch.setattr(recovery, "async_begin_attempt", begin)
    monkeypatch.setattr(recovery, "async_finish_attempt", finish)
    monkeypatch.setattr(recovery, "async_track_submission", tracked)
    monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=True))

    params = {"vehicle_vin": "5YJTEST0000000001"}

    async def send():
        return await actions._set_ev_charging_amps_ble(
            hass, "car", 5, params=params
        )

    result = asyncio.run(actions._run_ble_transport_command(
        hass,
        _Entry(),
        params,
        "car",
        "rate",
        send,
    ))

    assert result == (False, False)
    assert outcomes == ["not_sent"]
    assert hass.services.calls == []


def test_sparse_stock_token_survives_rate_native_preflight_wait(monkeypatch):
    """An unsupported entry token cannot qualify during the native no-write probe."""
    hass, config_entry = _stock_sparse_mutation_hass("number.car_charging_amps")
    config_entry.runtime_data.device_info.project_version = "unsupported"
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))

    async def native_preflight_then_upgrade(*_args, **_kwargs):
        config_entry.runtime_data.device_info.project_version = "2026.2.0"
        return False

    monkeypatch.setattr(
        actions, "_tesla_ble_native_current_satisfied", native_preflight_then_upgrade
    )
    result = asyncio.run(actions._set_ev_charging_amps_ble(
        hass,
        "car",
        5,
        params={"vehicle_vin": "5YJTEST0000000001"},
    ))

    assert result is False
    assert hass.services.calls == []


def test_sparse_response_accepts_advancing_last_update_without_charge_field():
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)
    source_token = actions._tesla_ble_stock_last_update_source_token(
        hass, "car", "switch.car_charger"
    )
    _advance_stock_sparse_last_update(hass, config_entry)

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass,
        "car",
        target_entity="switch.car_charger",
        stock_source_token=source_token,
    ) is True


def test_sparse_response_rejects_ha_republish_without_native_source_advance():
    """A newer HA timestamp alone cannot certify a cached bridge response."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=old),
    ])
    _add_ble_charge_registry(hass)
    _qualify_stock_sparse_fixture(hass)
    source_token = actions._tesla_ble_stock_last_update_source_token(
        hass, "car", "switch.car_charger"
    )
    last_update = hass.states.get("sensor.car_last_update")
    last_update.last_updated = datetime.now(timezone.utc)
    last_update.last_reported = last_update.last_updated

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass,
        "car",
        target_entity="switch.car_charger",
        stock_source_token=source_token,
    ) is False


def test_sparse_response_rejects_native_connection_epoch_replacement():
    """A fresh value from a reconnected client cannot satisfy the old probe."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)
    source_token = actions._tesla_ble_stock_last_update_source_token(
        hass, "car", "switch.car_charger"
    )
    config_entry.runtime_data.client._connection = SimpleNamespace(is_connected=True)
    _advance_stock_sparse_last_update(hass, config_entry)

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass,
        "car",
        target_entity="switch.car_charger",
        stock_source_token=source_token,
    ) is False


@pytest.mark.parametrize(
    "variant", ["wrong_unique_id", "wrong_native_mac", "duplicate_native_info"]
)
def test_sparse_response_rejects_wrong_or_duplicate_native_last_update(variant):
    """The HA entity must bind to exactly one native LastUpdate source."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)
    if variant == "wrong_unique_id":
        hass.entity_registry.entities["sensor.car_last_update"].unique_id = (
            "aabbccddeeff/1/text_sensor/Last update"
        )
    elif variant == "wrong_native_mac":
        hass.entity_registry.entities["sensor.car_last_update"].unique_id = (
            "112233445566/0/text_sensor/Last update"
        )
    else:
        runtime = config_entry.runtime_data
        duplicate_type = type("TextSensorInfo", (), {})
        duplicate_type.__module__ = "aioesphomeapi.model"
        runtime.info[duplicate_type] = {
            (0, 7): SimpleNamespace(
                key=7,
                device_id=0,
                object_id="last_update",
                name="Last update",
            )
        }

    assert actions._tesla_ble_stock_last_update_source_token(
        hass, "car", "switch.car_charger"
    ) is None


def test_sparse_response_rejects_unknown_stock_profile():
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    _qualify_stock_sparse_fixture(hass, project_version="unknown")

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass, "car", target_entity="switch.car_charger"
    ) is False


def test_sparse_response_rejects_future_charge_receipt():
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
        _State("sensor.car_range_received", (now + timedelta(minutes=5)).isoformat(), last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    hass.entity_registry.entities["sensor.car_range_received"] = SimpleNamespace(
        entity_id="sensor.car_range_received",
        platform="esphome",
        config_entry_id="ble-test-entry",
        device_id="ble-test-device",
        unique_id="sensor.car_range_received",
        disabled_by=None,
    )
    _qualify_stock_sparse_fixture(hass)

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass, "car", target_entity="switch.car_charger"
    ) is False


def test_sparse_response_rejects_charge_field_rebound():
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    _qualify_stock_sparse_fixture(hass)
    hass.entity_registry.entities["sensor.car_range"].device_id = "other-device"

    assert actions._tesla_ble_has_fresh_charge_snapshot(
        hass, "car", target_entity="switch.car_charger"
    ) is False


def test_sparse_stock_health_allows_ble_write_but_keeps_readback_strict(monkeypatch):
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("number.car_charging_amps", "15", {"min": 1, "max": 32}),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=now),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=now),
    ])
    _add_ble_charge_registry(hass)
    config_entry = _qualify_stock_sparse_fixture(hass)

    async def wake_and_advance(*_args, **_kwargs):
        _advance_stock_sparse_last_update(hass, config_entry)
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", wake_and_advance)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)

    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 5))

    assert result is None
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 5})
    ]


@pytest.mark.parametrize("mutation", ["rebind", "disable"])
def test_ble_wake_rejects_charge_evidence_binding_change(monkeypatch, mutation):
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("button.car_wake_up", "unknown"),
        _State("binary_sensor.car_asleep", "on", last_updated=old),
        _State("sensor.car_charging_state", "Stopped", last_updated=old),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=old),
        _State("sensor.car_charge_power", "0", {"unit_of_measurement": "W"}, last_updated=old),
        _State("sensor.car_last_update", "Sat Nov 1 05:49:48 2026", last_updated=old),
        _State("sensor.car_range", "318.6", {"unit_of_measurement": "mi"}, last_updated=old),
    ])
    _add_ble_charge_registry(hass)
    _qualify_stock_sparse_fixture(hass)
    original_call = hass.services.async_call

    async def mutate_after_wake(domain, service, data, **kwargs):
        await original_call(domain, service, data, **kwargs)
        if domain == "button" and service == "press":
            registration = hass.entity_registry.entities["sensor.car_range"]
            if mutation == "rebind":
                registration.device_id = "other-device"
            else:
                registration.disabled_by = "user"

    hass.services.async_call = mutate_after_wake
    assert asyncio.run(actions._wake_tesla_ble(hass, "car", wait_timeout=2)) is False
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


@pytest.mark.parametrize("outcome", ["delayed", "timeout", "preempt", "rebind", "other_car"])
def test_ble_confirmation_acquires_bounded_exact_bridge_readback(monkeypatch, caplog, outcome):
    """A late sample can confirm once; reads cannot renew authority or write."""
    clock = [0.0]
    since = datetime.now(timezone.utc) - timedelta(seconds=1)
    hass = _Hass([
        _State("switch.car_charger", "on"),
        _State("button.car_force_data_update", "unknown"),
        _State("sensor.car_charging_state", "Stopped", last_updated=since - timedelta(seconds=1)),
        _State("sensor.car_charge_current", "0", last_updated=since - timedelta(seconds=1)),
        _State("sensor.other_charging_state", "Charging", last_updated=datetime.now(timezone.utc)),
        _State("sensor.other_charge_current", "5", last_updated=datetime.now(timezone.utc)),
    ])
    identity = actions._tesla_legacy_entity_identity(hass, ("switch.car_charger",))
    binding = actions._tesla_ble_charge_data_binding(hass, "car", "switch.car_charger")
    authorized = [True]

    async def sleep(seconds):
        clock[0] += seconds
        if clock[0] >= 11:
            if outcome == "delayed":
                for suffix, value in (("charging_state", "Charging"), ("charge_current", "5")):
                    hass.states._states[f"sensor.car_{suffix}"] = _State(
                        f"sensor.car_{suffix}", value, last_updated=datetime.now(timezone.utc))
            elif outcome == "preempt":
                authorized[0] = False
            elif outcome == "rebind":
                hass.entity_registry.async_get("button.car_force_data_update").unique_id = "replaced"

    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]),
        sleep=sleep, timeout=asyncio.timeout,
    ))
    result = asyncio.run(actions._wait_for_ble_command_readback(
        hass, "sensor.car_charging_state", "Charging", since,
        charging_prefix="car", charge_binding=binding,
        charge_binding_target="switch.car_charger", charge_binding_prefix="car",
        authorize=lambda: authorized[0], expected_identity=identity,
    ))
    assert result is (outcome == "delayed")
    assert len(hass.services.calls) == (3 if outcome in {"timeout", "other_car"} else 1)
    assert all(call == ("button", "press", {"entity_id": "button.car_force_data_update"})
               for call in hass.services.calls)
    assert clock[0] <= 35
    assert ("Tesla BLE command not confirmed by fresh vehicle readback" in caplog.text) is (
        outcome in {"timeout", "other_car"}
    )


@pytest.mark.parametrize("handover_seconds,expected", [(0, True), (34, False)])
def test_ble_start_keeps_one_confirmation_deadline_and_never_repeats_write(monkeypatch, handover_seconds, expected):
    clock = [0.0]
    hass = _Hass([_State("switch.car_charger", "off"),
                  _State("button.car_force_data_update", "unknown")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    async def awake(*args, **kwargs):
        return True
    async def sleep(seconds):
        clock[0] += seconds
    async def call(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        if domain == "switch":
            clock[0] += handover_seconds
        elif clock[0] >= 12:
            _add_ble_session_snapshot(hass, charging_state="Charging", current="5")
    hass.services.async_call = call
    monkeypatch.setattr(actions, "_wake_tesla_ble", awake)
    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]),
        sleep=sleep, timeout=asyncio.timeout,
    ))
    result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))
    assert result is (True if expected else None)
    assert [c for c in hass.services.calls if c[0] == "switch"] == [
        ("switch", "turn_on", {"entity_id": "switch.car_charger"})]
    assert clock[0] <= 35


@pytest.mark.parametrize("proof", ["fresh", "stale", "mismatch", "other_device", "missing", "future", "rebind", "replace_alias"])
@pytest.mark.parametrize("renamed", [False, True])
def test_ble_same_rate_confirms_only_native_current_limit_sample(monkeypatch, proof, renamed):
    """Equal template-number reports may be suppressed after a native read."""
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    hass = _Hass([_State("number.car_charging_amps", "15", {"min": 1, "max": 32}, last_updated=old),
                  _State("button.car_force_data_update", "unknown")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    native = "sensor.car_current_limit"
    packet = ("sensor.garage_car_current_limit_sample" if renamed else native + "_sample")
    for entity in (native, packet):
        hass.entity_registry.entities[entity] = SimpleNamespace(
            entity_id=entity, platform="esphome", config_entry_id="ble-test-entry",
            device_id="ble-test-device", unique_id=entity, disabled_by=None)
    hass.states._states[native] = _State(native, "15", last_updated=old)
    hass.states._states[packet] = _State(packet, json.dumps({"v": 1, "x": 15, "t": old.isoformat()}))
    if proof == "other_device":
        hass.entity_registry.entities[native].device_id = "another-car"
    clock = [0.0]
    original = hass.services.async_call
    async def call(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "button" and proof != "missing":
            nonlocal packet
            if proof == "replace_alias" and packet in hass.entity_registry.entities:
                replacement = "sensor.replacement_car_current_limit_sample"
                entry = hass.entity_registry.entities.pop(packet)
                hass.states._states.pop(packet, None)
                entry.entity_id = replacement
                hass.entity_registry.entities[replacement] = entry
                packet = replacement
            stamp = old if proof == "stale" else datetime.now(timezone.utc)
            if proof == "future":
                stamp += timedelta(minutes=1)
            if proof == "rebind":
                hass.entity_registry.entities[packet].unique_id = "replacement"
            hass.states._states[packet] = _State(packet, json.dumps({
                "v": 1, "x": 14 if proof == "mismatch" else 15, "t": stamp.isoformat()}))
    async def sleep(seconds):
        clock[0] += seconds
    hass.services.async_call = call
    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]), sleep=sleep, timeout=asyncio.timeout))
    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 15))
    assert result is (True if proof == "fresh" else False if proof == "other_device" else None)
    writes = [c for c in hass.services.calls if c[0] == "number"]
    assert len(writes) == (0 if proof == "other_device" else 1)
    assert hass.states.get("number.car_charging_amps").last_updated == old
    assert clock[0] <= 35


@pytest.mark.parametrize(
    ("grid_w", "solar_w", "battery_w", "expected"),
    [(0, 500, 8210, None), (0, 7500, 0, True), (7300, 0, 0, False),
     (0, None, None, None)],
)
def test_dynamic_ev_history_uses_source_evidence(monkeypatch, grid_w, solar_w, battery_w, expected):
    """Low grid import cannot turn a battery-powered charge into solar energy."""
    from power_sync.automations import ev_charging_session as tracking

    now = datetime(2026, 11, 23, tzinfo=timezone.utc)
    monkeypatch.setattr(tracking.dt_util, "now", lambda: now)
    meter = {"grid_power": grid_w, "solar_power": solar_w, "battery_power": battery_w}
    is_solar = actions._is_ev_charging_from_solar(meter, 7.30)
    assert is_solar is expected

    manager = tracking.ChargingSessionManager(None)
    session = tracking.ChargingSession("session", "car", now.isoformat(), mode="scheduled")
    manager.active_sessions["car"] = session
    split = actions._ev_charging_source_split(meter, 7.30)
    asyncio.run(manager.update_session("car", 7.30, 32, is_solar, source_split=split))

    assert session.total_energy_kwh > 0
    assert session.solar_percentage == pytest.approx(100 if expected is True else 0)
    if expected is None:
        assert session.grid_energy_kwh == 0
        assert session.total_cost_cents == 0
        assert session.end_segment().source == "mixed"


@pytest.mark.parametrize(
    ("grid_w", "solar_w", "battery_w", "grid_kw", "solar_kw"),
    [
        # Ticket 250: ~7 kW charge from ~5.3 kW solar and ~2.3 kW grid.
        (2300, 5300, 0, 2.3, 4.7),
        # Below the 20% grid threshold with a discharging battery: grid is
        # still priced, battery energy is never credited as solar.
        (1000, 500, 6000, 1.0, 0.0),
        # House load also importing: grid never exceeds the EV draw.
        (9000, 0, 0, 7.0, 0.0),
    ],
)
def test_dynamic_ev_history_prices_partial_solar_by_metered_share(
    monkeypatch, grid_w, solar_w, battery_w, grid_kw, solar_kw
):
    """Only the metered grid share of an EV reading costs the import price."""
    from power_sync.automations import ev_charging_session as tracking

    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    monkeypatch.setattr(tracking.dt_util, "now", lambda: now)
    meter = {"grid_power": grid_w, "solar_power": solar_w, "battery_power": battery_w}
    split = actions._ev_charging_source_split(meter, 7.0)

    manager = tracking.ChargingSessionManager(None)
    session = tracking.ChargingSession("session", "car", now.isoformat(), mode="solar_surplus")
    manager.active_sessions["car"] = session
    asyncio.run(manager.update_session(
        "car", 7.0, 30, actions._is_ev_charging_from_solar(meter, 7.0),
        import_price_cents=7.2, export_price_cents=-1.0, source_split=split))

    energy = 7.0 * 30 / 3600
    assert session.total_energy_kwh == pytest.approx(energy)
    assert session.grid_energy_kwh == pytest.approx(energy * grid_kw / 7.0)
    assert session.solar_energy_kwh == pytest.approx(energy * solar_kw / 7.0)
    assert session.total_cost_cents == pytest.approx(
        energy * grid_kw / 7.0 * 7.2 + energy * solar_kw / 7.0 * -1.0)
    assert session.grid_cost_avoided_cents == pytest.approx(energy * solar_kw / 7.0 * 7.2)
    segment = session.end_segment()
    assert segment.cost_cents == pytest.approx(session.total_cost_cents)
    assert segment.grid_power_kwh == pytest.approx(session.grid_energy_kwh)


def _native_power_states(stale_at, power_kw=0.0, *, with_packet=True):
    """Awake, stopped Tesla BLE bridge whose equal values HA has suppressed."""
    states = [
        _State("button.car_wake_up", "unknown"),
        _State("switch.car_charger", "off"),
        _State("button.car_force_data_update", "unknown"),
        _State("binary_sensor.car_asleep", "off", last_updated=stale_at),
        _State("sensor.car_charging_state", "Stopped", last_updated=stale_at),
        _State("sensor.car_charger_power", str(power_kw),
               {"unit_of_measurement": "kW"}, last_updated=stale_at),
    ]
    if with_packet:
        states.append(_State("sensor.car_charger_power_sample", json.dumps(
            {"v": 1, "t": stale_at.isoformat(), "x": power_kw}), last_updated=stale_at))
    return states


def _publish_native_power(hass, power_kw):
    """The bridge stamps a new raw sample; the filtered HA value stays put."""
    hass.states._states["sensor.car_charger_power_sample"].state = json.dumps(
        {"v": 1, "t": datetime.now(timezone.utc).isoformat(), "x": power_kw})


def test_ble_wake_accepts_paired_native_power_for_awake_stopped_car(monkeypatch):
    """Discord #463: an awake, Stopped car never refreshes state or asleep."""
    stale_at = datetime.now(timezone.utc) - timedelta(hours=1)
    hass = _Hass(_native_power_states(stale_at))
    elapsed = [0.0]

    async def advance(seconds):
        elapsed[0] += seconds
        if elapsed[0] >= 12:
            _publish_native_power(hass, 0.0)

    monkeypatch.setattr(actions.asyncio, "get_running_loop",
                        lambda: SimpleNamespace(time=lambda: elapsed[0]))
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is True
    assert elapsed[0] < 20
    assert hass.services.calls == [
        ("button", "press", {"entity_id": "button.car_wake_up"})
    ]


def test_ble_wake_does_not_accept_ha_timestamped_power_without_packet(monkeypatch):
    """Without the paired packet, an HA re-report is not vehicle proof."""
    stale_at = datetime.now(timezone.utc) - timedelta(hours=1)
    hass = _Hass(_native_power_states(stale_at, with_packet=False))
    elapsed = [0.0]

    async def advance(seconds):
        elapsed[0] += seconds
        hass.states._states["sensor.car_charger_power"].last_reported = datetime.now(timezone.utc)

    monkeypatch.setattr(actions.asyncio, "get_running_loop",
                        lambda: SimpleNamespace(time=lambda: elapsed[0]))
    monkeypatch.setattr(actions.asyncio, "sleep", advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is False
    assert elapsed[0] == 120


@pytest.mark.parametrize("power_kw,idle_proof,expected", [
    (0.0, True, True),
    (7.2, True, False),
    (0.0, False, False),
])
def test_ble_stop_readback_accepts_unchanged_stopped_with_native_zero_power(
    monkeypatch, power_kw, idle_proof, expected,
):
    """A Stop sent to an already-stopped car confirms from a fresh 0 W packet."""
    clock = [0.0]
    stale_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    hass = _Hass(_native_power_states(stale_at, power_kw))
    since = datetime.now(timezone.utc) - timedelta(seconds=1)
    identity = actions._tesla_legacy_entity_identity(hass, ("switch.car_charger",))
    binding = actions._tesla_ble_charge_data_binding(hass, "car", "switch.car_charger")
    assert "sensor.car_charger_power_sample" in {item[0] for item in binding}

    async def sleep(seconds):
        clock[0] += seconds
        if clock[0] >= 3:
            _publish_native_power(hass, power_kw)

    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]),
        sleep=sleep, timeout=asyncio.timeout,
    ))
    result = asyncio.run(actions._wait_for_ble_command_readback(
        hass, ("sensor.car_charging_state",),
        ("stopped", "complete", "disconnected", "not charging"), since,
        charge_binding=binding, charge_binding_target="switch.car_charger",
        charge_binding_prefix="car", authorize=lambda: True,
        expected_identity=identity, idle_power_proof=idle_proof,
    ))
    assert result is expected


# --- BLE-only Solar Surplus: release a verified-stopped waiting car without Stop ---

@pytest.mark.parametrize("scenario", [
    "idle", "stale", "wrong_bridge", "positive_draw", "start_attempted",
    "unresolved_history", "unpaired_state", "charging_state",
])
def test_ble_only_solar_surplus_releases_only_verified_waiting_car(monkeypatch, scenario):
    from power_sync import tesla_ev_recovery
    from power_sync.automations import ev_ownership

    entry = _Entry()
    entry.options = {
        actions.CONF_EV_PROVIDER: actions.EV_PROVIDER_TESLA_BLE,
        actions.CONF_TESLA_BLE_ENTITY_PREFIX: "car",
    }
    stamp = datetime.now(timezone.utc)
    if scenario == "stale":
        stamp -= timedelta(minutes=10)
    states = [
        _State("switch.car_charger", "off"),
        _State("switch.car_ble_connection", "on"),
        _State("binary_sensor.car_ble_status", "on", last_updated=stamp - timedelta(seconds=5)),
    ]
    charging_state = "Charging" if scenario == "charging_state" else "Stopped"
    for entity, value, attributes in (
        ("sensor.car_charging_state", charging_state, {}),
        ("sensor.car_charge_power", 1 if scenario == "positive_draw" else 0,
         {"unit_of_measurement": "kW"}),
    ):
        states.extend([
            _State(entity, str(value), attributes, last_updated=stamp),
            _State(entity + "_sample", json.dumps(
                {"v": 1, "t": stamp.isoformat(), "x": value}), last_updated=stamp),
        ])
    if scenario == "unpaired_state":
        states = [s for s in states if s.entity_id != "sensor.car_charging_state_sample"]
    hass = _Hass(states)
    if scenario == "wrong_bridge":
        hass.entity_registry.entities["sensor.car_charge_power_sample"].device_id = "other-bridge"
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime[tesla_ev_recovery.RECOVERY_KEY] = {"vehicles": {}}
    if scenario == "unresolved_history":
        runtime[tesla_ev_recovery.RECOVERY_KEY] = {"vehicles": None}

    state = {
        "active": True,
        "charging_started": False,
        "current_amps": 0,
        "target_amps": 0,
        "cancel_timer": Mock(),
        "params": {
            "vehicle_vin": "ble_car",
            "charger_type": "tesla",
            "owner_mode": "solar_surplus",
            "dynamic_mode": "solar_surplus",
            "notify_on_complete": False,
        },
    }
    if scenario == "start_attempted":
        state["last_physical_restart_attempt_at"] = stamp
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {"ble_car": state})
    ev_ownership.claim_ev_ownership(hass, entry, "ble_car", owner_mode="solar_surplus")
    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", AsyncMock(return_value=None))
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)

    result = asyncio.run(actions._action_stop_ev_charging_dynamic(hass, entry, {
        "vehicle_id": "ble_car",
        "stop_charging": True,
        "stop_reason": "Solar Surplus disabled",
        "_expected_state": state,
        "_automatic_solar_disable": True,
    }))

    assert result is True
    if scenario in {"idle", "unpaired_state"}:
        stop.assert_not_awaited()
    else:
        stop.assert_awaited_once()
    state["cancel_timer"].assert_called_once_with()
    assert "ble_car" not in actions._dynamic_ev_state.get(entry.entry_id, {})
    assert not ev_ownership.get_ev_ownerships(hass, entry)


# --- One bridge rule for "the waiting car is already stopped" -------------------

def _bridge_states(*, native, stamp, connected_at, state="Stopped", power=0,
                   current=None, current_at=None, state_at=None):
    states = [
        _State("switch.car_charger", "off"),
        _State("switch.car_ble_connection", "on"),
        _State("binary_sensor.car_ble_status", "on", last_updated=connected_at),
        _State("sensor.car_charging_state", state, last_updated=state_at or stamp),
        _State("sensor.car_charge_power", str(power), {"unit_of_measurement": "kW"}, last_updated=stamp),
    ]
    if native:
        states.append(_State("sensor.car_charge_power_sample", json.dumps(
            {"v": 1, "t": stamp.isoformat(), "x": power}), last_updated=stamp))
    if current is not None:
        states.append(_State("sensor.car_charge_current", str(current),
                             {"unit_of_measurement": "A"}, last_updated=current_at or stamp))
    return states


@pytest.mark.parametrize(("case", "proved"), [
    ("native", True),
    ("native_state_older_than_power", True),
    ("native_state_before_connect", False),
    ("native_stale_power", False),
    ("native_drawing", False),
    ("native_charging_state", False),
    ("native_newer_positive_current", False),
    ("stock", True),
    ("stock_zero_current", True),
    ("stock_positive_current", False),
    ("stock_stale_current", False),
    ("stock_state_not_with_power", False),
    ("wrong_bridge", False),
    ("disconnected", False),
])
def test_one_bridge_rule_proves_a_waiting_car_stopped(case, proved):
    now = datetime.now(timezone.utc)
    stamp = now - timedelta(seconds=2)
    connected_at = now - timedelta(minutes=5)
    native = case.startswith("native") or case in {"wrong_bridge", "disconnected"}
    kwargs = {}
    if case == "native_state_older_than_power":
        kwargs["state_at"] = now - timedelta(seconds=60)
    if case == "native_state_before_connect":
        kwargs["state_at"] = connected_at - timedelta(seconds=1)
    if case == "native_stale_power":
        stamp = now - timedelta(minutes=10)
        connected_at = now - timedelta(minutes=20)
    if case == "native_drawing":
        kwargs["power"] = 1.2
    if case == "native_charging_state":
        kwargs["state"] = "Charging"
    if case == "native_newer_positive_current":
        kwargs.update(current=8, current_at=now - timedelta(seconds=1))
    if case == "stock_zero_current":
        kwargs["current"] = 0
    if case == "stock_positive_current":
        kwargs["current"] = 6
    if case == "stock_stale_current":
        kwargs.update(current=0, current_at=now - timedelta(minutes=10))
    if case == "stock_state_not_with_power":
        kwargs["state_at"] = now - timedelta(seconds=60)
    hass = _Hass(_bridge_states(native=native, stamp=stamp, connected_at=connected_at, **kwargs))
    if case == "wrong_bridge":
        hass.entity_registry.entities["sensor.car_charge_power"].device_id = "other-bridge"
    if case == "disconnected":
        hass.states._states["binary_sensor.car_ble_status"].state = "off"

    assert (actions._ble_bridge_proves_stopped(hass, "car") is not None) is proved


def test_every_skip_stop_path_uses_the_one_bridge_rule():
    source = (ROOT / "automations" / "actions.py").read_text()
    for name in ("_waiting_ble_tesla_is_stopped", "_waiting_solar_bridge_is_stopped",
                 "_waiting_solar_tesla_is_stopped"):
        start = source.index(f"def {name}(")
        body = source[start:source.index("\n\n\n", start)]
        assert "_ble_bridge_proves_stopped(" in body, name
        assert "_tesla_ble_recovery_start_state(" not in body, name


# --- Home battery floor: an unknown level never stops a running session --------

@pytest.mark.parametrize(("live_battery", "pauses"), [
    ({"battery_soc": None}, False),  # telemetry gap
    ({"battery_soc": 5}, True),      # real low reading
])
def test_solar_surplus_running_session_pauses_only_on_a_real_low_reading(
    monkeypatch, live_battery, pauses,
):
    async def no(*args, **kwargs):
        return None

    async def fake_live_status(*args, **kwargs):
        return {"grid_power": -5000, "solar_power": 6000, "battery_power": 0,
                "load_power": 1000, **live_battery}

    async def fake_set_vehicle_amps(*args, **kwargs):
        return True

    floor_stops = []

    async def fake_stop(*args, **kwargs):
        floor_stops.append(args)
        return True

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", no)
    monkeypatch.setattr(actions, "_get_tesla_live_status", fake_live_status)
    monkeypatch.setattr(actions, "_set_vehicle_amps", fake_set_vehicle_amps)
    monkeypatch.setattr(actions, "_action_start_ev_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_action_stop_ev_charging", fake_stop)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: 8.0)
    actions._dynamic_ev_state.clear()
    state = {
        "active": True, "charging_started": True, "paused": False,
        "current_amps": 16, "target_amps": 16,
        "high_surplus_start": datetime.now() - timedelta(minutes=5),
        "params": {
            "dynamic_mode": "solar_surplus", "charger_type": "generic",
            "charger_amps_entity": "number.garage_ev_current",
            "min_charge_amps": 5, "max_charge_amps": 32,
            "min_battery_soc": 80, "pause_below_soc": 70, "stop_at_battery_floor": True,
            "household_buffer_kw": 0, "sustained_surplus_minutes": 2,
            "stop_delay_minutes": 5, "voltage": 240, "phases": 1,
        },
    }
    actions._dynamic_ev_state["entry-1"] = {"generic_ev": state}
    hass = _Hass([_State("number.garage_ev_current", "16", {"min": 6, "max": 32})])

    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", "generic_ev"))

    assert bool(state.get("paused")) is pauses
    if not pauses:
        assert not (state.get("stop_outcome") or {}).get("battery_floor")


@pytest.mark.parametrize("stop_ok", [True, None, False])
def test_fresh_stopped_report_settles_an_uncertain_start(monkeypatch, stop_ok):
    """An uncertain Start must not keep solar discovery refused after a real Stop."""
    # The car reports Stopped, so its retained command is not counted as surplus.
    hass = _Hass([_State("sensor.VIN123_charging_state", "stopped",
                         last_changed=datetime.now(timezone.utc) - timedelta(minutes=2))])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=8)
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=11)
    state["transport_recovery_pending"] = True
    state["params"]["notify_on_complete"] = False
    state["params"]["owner_mode"] = "solar_surplus"
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": 0, "battery_power": 0,
        "solar_power": 0, "load_power": 500,
    })

    async def set_amps(hass, config_entry, vid, amps, params):
        return stop_ok if amps == 0 else True

    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)

    async def observed_power(*args, **kwargs):
        return 0.0, True

    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw", observed_power)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    # The car's fresh Stopped report settles the uncertain Start on its own.
    assert "transport_recovery_pending" not in state
    assert state["current_amps"] == 0



def _uncertain_start_tick(monkeypatch, *, hass, stop_ok=True, observed=(0.0, True), **state_extra):
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=8)
    state["low_surplus_start"] = datetime.now() - timedelta(minutes=11)
    state["transport_recovery_pending"] = True
    state["params"]["notify_on_complete"] = False
    state["params"]["owner_mode"] = "solar_surplus"
    state.update(state_extra)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": 0, "battery_power": 0,
        "solar_power": 0, "load_power": 500,
    })
    stops = []

    async def set_amps(hass, config_entry, vid, amps, params):
        stops.append(amps)
        return stop_ok if amps == 0 else True

    async def observed_power(*args, **kwargs):
        return observed

    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw", observed_power)
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    return state, stops


def test_uncertain_start_is_kept_during_the_post_command_grace(monkeypatch):
    hass = _Hass([_State("sensor.VIN123_charging_state", "stopped",
                         last_changed=datetime.now(timezone.utc))])
    state, _stops = _uncertain_start_tick(
        monkeypatch, hass=hass, last_start_command_at=datetime.now(),
    )
    assert state.get("transport_recovery_pending") is True


@pytest.mark.parametrize(("stop_ok", "settled"), [(True, True), (None, False), (False, False)])
def test_confirmed_zero_amp_stop_settles_an_uncertain_start(monkeypatch, stop_ok, settled):
    """Without a Stopped report, only a successful Stop settles the uncertain Start."""
    state, stops = _uncertain_start_tick(
        monkeypatch, hass=_Hass([]), stop_ok=stop_ok, observed=(None, False),
    )
    assert stops and stops[-1] == 0
    assert ("transport_recovery_pending" not in state) is settled


def test_tesla_rate_refusal_reason_reaches_the_start_caller(monkeypatch):
    """The reason a provider gave for not sending a rate survives the params copy."""
    async def home(*args, **kwargs):
        return None

    async def refuse(hass, config_entry, command_params):
        return actions._refuse_rate(command_params, "no fresh charge-current reading")

    monkeypatch.setattr(actions, "_tesla_vehicle_away_location", home)
    monkeypatch.setattr(actions, "_action_set_ev_charging_amps", refuse)
    params = {
        "charger_type": "tesla",
        "owner_mode": "smart_schedule",
        "_rate_refusal_reason": "stale reason from an earlier command",
    }

    result = asyncio.run(
        actions._set_vehicle_amps_unchecked(_Hass([]), _Entry(), "VIN123", 13, params)
    )

    assert result is False
    assert params["_rate_refusal_reason"] == "no fresh charge-current reading"

    async def accept(hass, config_entry, command_params):
        return True

    monkeypatch.setattr(actions, "_action_set_ev_charging_amps", accept)
    assert asyncio.run(
        actions._set_vehicle_amps_unchecked(_Hass([]), _Entry(), "VIN123", 13, params)
    ) is True
    assert "_rate_refusal_reason" not in params


def test_calibration_drain_credits_tesla_discharge_as_ev_surplus():
    # Night-time Tesla calibration: no solar, the gateway exports its own
    # discharge. Normally battery export is never EV surplus.
    live_status = {
        "battery_soc": 60,
        "grid_power": -2500,
        "battery_power": 3000,
        "solar_power": 0,
        "load_power": 500,
    }
    grid_based = {"surplus_calculation": "grid_based", "household_buffer_kw": 0.5}
    direct = {"surplus_calculation": "direct", "household_buffer_kw": 0.5}

    assert actions._calculate_solar_surplus(live_status, 0.0, grid_based) == 0
    assert actions._calculate_solar_surplus(live_status, 0.0, direct) == 0
    assert actions._calculate_solar_surplus(
        live_status, 0.0, grid_based, calibration_drain=True
    ) == pytest.approx(2.0)
    assert actions._calculate_solar_surplus(
        live_status, 0.0, direct, calibration_drain=True
    ) == pytest.approx(2.0)

    # The grid term still caps the EV at energy that is really exported.
    importing = dict(live_status, grid_power=400)
    assert actions._calculate_solar_surplus(
        importing, 0.0, grid_based, calibration_drain=True
    ) == 0
    assert actions._calculate_solar_surplus(
        importing, 0.0, direct, calibration_drain=True
    ) == 0


def test_calibration_drain_requires_explicit_local_alert_source():
    def hass_with(sources):
        return types.SimpleNamespace(
            data={"power_sync": {"entry-1": {"_calibration_sources": sources}}}
        )

    assert actions._calibration_drain_active(hass_with(["local_alert"]), "entry-1")
    assert not actions._calibration_drain_active(hass_with(["mode_stick"]), "entry-1")
    assert not actions._calibration_drain_active(hass_with([]), "entry-1")
    assert not actions._calibration_drain_active(hass_with(["local_alert"]), "entry-2")
    assert not actions._calibration_drain_active(None, "entry-1")


@pytest.mark.parametrize("calibrating", [False, True])
def test_solar_surplus_charges_ev_from_calibration_drain_below_battery_floor(
    monkeypatch, calibrating,
):
    hass = _Hass([])
    entry_data = hass.data["power_sync"]["entry-1"]
    entry_data["automation_store"] = types.SimpleNamespace(
        _data={
            "solar_surplus_config": {
                "enabled": True,
                "home_battery_minimum": 80,
                "allow_parallel_charging": False,
                "household_buffer_kw": 0.5,
            }
        }
    )
    if calibrating:
        entry_data["_calibration_sources"] = ["local_alert"]
    vehicle_id = "generic_ev"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=10)
    state["params"].update(
        {
            "charger_type": "generic",
            "min_battery_soc": 80,
            "pause_below_soc": 70,
            "notify_on_error": False,
        }
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}

    # Battery well below the floor, Tesla draining it and the EV absorbing
    # most of the drain; only the remainder still reaches the grid.
    live_status = {
        "battery_soc": 40,
        "grid_power": -500,
        "battery_power": 3400,
        "solar_power": 0,
        "load_power": 500,
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, live_status)

    async def not_unplugged(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    if calibrating:
        assert state.get("paused") is not True
        assert state["calibration_drain"] is True
        assert 0 not in set_amps_calls
    else:
        assert state["paused"] is True
        assert set_amps_calls[-1] == 0


def test_calibration_drain_still_respects_export_value_limit(monkeypatch):
    hass = _Hass([])
    entry_data = hass.data["power_sync"]["entry-1"]
    entry_data["automation_store"] = types.SimpleNamespace(
        _data={
            "solar_surplus_config": {
                "enabled": True,
                "household_buffer_kw": 0.5,
                "max_export_price_cents": 5.0,
            }
        }
    )
    entry_data["_calibration_sources"] = ["local_alert"]
    vehicle_id = "generic_ev"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=10)
    state["params"].update(
        {"charger_type": "generic", "notify_on_error": False}
    )
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    live_status = {
        "battery_soc": 40,
        "grid_power": -2500,
        "battery_power": 3000,
        "solar_power": 0,
        "load_power": 500,
    }
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, live_status)
    # Exporting at 8c beats the owner's 5c limit, so the drain is exported.

    async def not_unplugged(*args, **kwargs):
        return False

    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", not_unplugged)

    asyncio.run(
        actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id)
    )

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert state["paused"] is True
    assert state["paused_by_export_price"] is True
    assert set_amps_calls[-1] == 0


# --- Boost tells "refused before any writer" from "outcome unknown" ----------

def test_boost_start_is_marked_submitted_only_when_a_writer_opens_a_start():
    result = {}
    actions._mark_boost_start_submitted({"_boost_start_result": result}, "stop", object())
    actions._mark_boost_start_submitted({"_boost_start_result": result}, "start", None)
    assert result == {}
    actions._mark_boost_start_submitted({"_boost_start_result": result}, "start", object())
    assert result == {"submitted": True}
    actions._mark_boost_start_submitted({}, "start", object())  # not a Boost


def test_every_tesla_writer_marks_boost_after_opening_its_journal_attempt():
    source = (ROOT / "automations" / "actions.py").read_text()
    for name in ("_run_ble_transport_command", "_run_teslemetry_bt_transport_command",
                 "_run_native_tesla_service_command", "_run_modern_teslemetry_bluetooth"):
        start = source.index(f"async def {name}(")
        body = source[start:source.index("\nasync def ", start + 1)]
        begin = body.index("await async_begin_attempt(")
        assert body.index("_mark_boost_start_submitted(params, operation, ticket)") > begin, name


# Phase 2: an unknown home-battery level is not 0%.


@pytest.mark.parametrize("missing", ["absent", None, "nan", 140])
def test_running_solar_surplus_keeps_charging_when_home_battery_level_is_unknown(monkeypatch, missing):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    state["params"].update({"household_buffer_kw": 1.0, "min_battery_soc": 80, "pause_below_soc": 70})
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    status = {"grid_power": -4000, "battery_power": 0, "solar_power": 0, "load_power": 0}
    if missing != "absent":
        status["battery_soc"] = float("nan") if missing == "nan" else missing
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, status)
    floor_stops = []
    monkeypatch.setattr(actions, "_request_battery_floor_stop", lambda *a, **k: floor_stops.append(a),
                        raising=False)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    # Read as 0% this used to pause the car below the 70% floor.
    assert state.get("paused") is not True
    assert state["current_amps"] > 0 and set_amps_calls and set_amps_calls[-1] > 0
    assert state["home_battery_soc_unknown_logged"] is True


def test_waiting_solar_surplus_does_not_start_while_home_battery_level_is_unknown(monkeypatch):
    start_calls = []

    async def fake_start(*args, **kwargs):
        start_calls.append(args)
        return True

    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    state["charging_started"] = False
    state["high_surplus_start"] = datetime.now() - timedelta(minutes=4)
    state["params"].update({"household_buffer_kw": 1.0, "min_battery_soc": 20, "notify_on_start": False})
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(
        monkeypatch, {"grid_power": -6000, "battery_power": 0, "solar_power": 0, "load_power": 0})
    monkeypatch.setattr(actions, "_action_start_ev_charging", fake_start)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))

    state = actions._dynamic_ev_state["entry-1"][vehicle_id]
    assert start_calls == [] and set_amps_calls == []
    assert state["paused"] is True
    assert state["paused_reason"] == "Waiting for the home battery level (currently unknown)"


def test_known_home_battery_soc_rejects_missing_and_invalid_levels():
    from power_sync.automations.live_status import known_home_battery_soc as known
    assert known({"battery_soc": 0}) == 0.0
    assert known({"battery_soc": 55.5}) == 55.5
    for bad in ({}, {"battery_soc": None}, {"battery_soc": True}, {"battery_soc": "50"},
                {"battery_soc": float("inf")}, {"battery_soc": -1}, {"battery_soc": 101}):
        assert known(bad) is None


# Phase 2: a short gap in a price or the car's level does not end a running
# Solar Surplus charge; a gap that lasts the whole grace period still does.

_PHASE2_SURPLUS = {"battery_soc": 90, "grid_power": -4000, "battery_power": 0,
                   "solar_power": 4000, "load_power": 0}


def _age_grace_clock(state, key):
    from power_sync.automations import stale_data
    state["_missing_data_since"][key] -= stale_data.STALE_DATA_GRACE_SECONDS


def test_running_solar_surplus_rides_out_an_unknown_car_level_then_stops(monkeypatch, caplog):
    caplog.set_level("INFO")
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, dict(_PHASE2_SURPLUS))
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", AsyncMock(
        return_value=f"{actions._SOLAR_CEILING_SOC_UNAVAILABLE} 80%"))
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))

    stop.assert_not_awaited()
    assert "ev_soc" in state["_missing_data_since"]
    assert "continuing for up to 15 min while it returns" in caplog.text
    assert set_amps_calls and set_amps_calls[-1] > 0

    _age_grace_clock(state, "ev_soc")
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    stop.assert_awaited_once()


def test_running_solar_surplus_rides_out_a_missing_export_price_then_pauses(monkeypatch, caplog):
    caplog.set_level("INFO")
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=7)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, dict(_PHASE2_SURPLUS))
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: None)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))

    assert state.get("paused") is not True
    assert 0 not in set_amps_calls
    assert "export_price" in state["_missing_data_since"]
    assert "Export price unavailable; continuing for up to 15 min" in caplog.text

    _age_grace_clock(state, "export_price")
    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))
    assert state["paused"] is True
    assert state["paused_reason"] == "Export price unavailable; automatic solar charging paused"
    assert set_amps_calls[-1] == 0


def test_waiting_solar_surplus_still_waits_for_a_missing_export_price(monkeypatch):
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=0)
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    _install_solar_surplus_runtime_stubs(monkeypatch, dict(_PHASE2_SURPLUS))
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *args: None)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))

    assert state["paused"] is True
    assert "_missing_data_since" not in state or "export_price" not in state["_missing_data_since"]


# Phase 2: an unknown plug or location reading is not "unplugged"/"away"
# while the car is seen actively charging.


def _plug_probe_modules(monkeypatch, *, plugged, charging, location="home"):
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.is_ev_plugged_in = AsyncMock(return_value=plugged)
    planner.is_ev_actively_charging = AsyncMock(return_value=charging)
    planner.get_ev_location = AsyncMock(return_value=location)
    planner.CONTRADICTING_CHARGE_MAX_AGE_SECONDS = 300
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", planner)
    return planner


@pytest.mark.parametrize("charging, released", [(True, False), (False, True)])
def test_unplugged_reading_keeps_a_session_the_car_is_still_charging(monkeypatch, charging, released):
    actions._dynamic_ev_state.clear()
    state = {"active": True, "params": {"vehicle_vin": "ble_car", "charger_type": "tesla"}}
    actions._dynamic_ev_state["entry-1"] = {"ble_car": state}
    _plug_probe_modules(monkeypatch, plugged=False, charging=charging)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)

    result = asyncio.run(actions._clear_ble_dynamic_session_if_unplugged(
        _Hass([]), _Entry(), "ble_car", state["params"], expected_state=state))

    assert result is released
    assert stop.await_count == int(released)
    if released:
        assert stop.await_args.args[2]["stop_charging"] is False
    else:
        assert state["plug_reading_contradicted"] is True
    # Only recent charging evidence may overrule the reading.
    planner = sys.modules["power_sync.automations.ev_charging_planner"]
    assert planner.is_ev_actively_charging.await_args.kwargs["max_age_s"] == 300


def test_fresh_wall_connector_unplug_is_never_overruled(monkeypatch):
    actions._dynamic_ev_state.clear()
    vin = "5YJ3E1EA7NF0000A1"
    state = {"active": True, "params": {"vehicle_vin": vin, "charger_type": "tesla"}}
    actions._dynamic_ev_state["entry-1"] = {vin: state}
    planner = _plug_probe_modules(monkeypatch, plugged=False, charging=True)
    monkeypatch.setattr(actions, "_fresh_wall_connector_unplugged_at",
                        lambda *a: datetime.now(timezone.utc))
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    state["consecutive_unplugged"] = actions._DYNAMIC_UNPLUG_DEBOUNCE_CYCLES

    assert asyncio.run(actions._clear_ble_dynamic_session_if_unplugged(
        _Hass([]), _Entry(), vin, state["params"], expected_state=state)) is True
    planner.is_ev_actively_charging.assert_not_awaited()
    stop.assert_awaited_once()


@pytest.mark.parametrize("location, charging, released", [
    ("unavailable", True, False),   # offline tracker, car charging: keep
    ("unavailable", False, True),   # offline tracker, idle car: release as before
    ("not_home", True, True),       # a real away is never overruled
])
def test_away_release_only_trusts_a_real_away_reading(monkeypatch, location, charging, released):
    vin = "5YJ3E1EA7NF0000A1"
    actions._dynamic_ev_state.clear()
    state = {"active": True, "params": {"vehicle_vin": vin, "charger_type": "tesla"}}
    actions._dynamic_ev_state["entry-1"] = {vin: state}
    _plug_probe_modules(monkeypatch, plugged=True, charging=charging, location=location)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)

    result = asyncio.run(actions._release_dynamic_tesla_if_away(
        _Hass([]), _Entry(), "entry-1", vin, state))

    assert result is released
    assert stop.await_count == int(released)


def test_unknown_home_battery_level_keeps_retrying_an_unconfirmed_floor_stop(monkeypatch):
    """A floor pause whose stop failed may still be charging: keep stopping."""
    hass = _Hass([])
    vehicle_id = "VIN123"
    actions._dynamic_ev_state.clear()
    state = _solar_surplus_state(current_amps=5)
    state["paused"] = True
    state["paused_reason"] = "Battery dropped to 46% (pause threshold: 70%)"
    state["params"].update({"min_battery_soc": 80, "pause_below_soc": 70})
    actions._dynamic_ev_state["entry-1"] = {vehicle_id: state}
    status = dict(_PHASE2_SURPLUS)
    status.pop("battery_soc")
    set_amps_calls = _install_solar_surplus_runtime_stubs(monkeypatch, status)

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vehicle_id))

    assert set_amps_calls and set_amps_calls[-1] == 0
    assert state["paused"] is True


# --- Scheduled: a car that stops mid-window and goes quiet is not held --------

@pytest.mark.parametrize(("charging", "amps", "started_minutes_ago", "release"), [
    ("Stopped", 0, 20, True),    # quiet stop after the 15-minute period
    ("Stopped", 0, 10, False),   # still inside the quiet period
    ("Charging", 0, 20, False),  # last known state is charging
    ("Stopped", 8, 20, False),   # a reading shows draw
])
def test_scheduled_tesla_releases_after_a_quiet_stop(monkeypatch, charging, amps, started_minutes_ago, release):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership

    vehicle = "5YJTEST00000000R4"
    now = datetime.now(timezone.utc)
    status_entity = "sensor.test_vehicle_charging"
    current_entity = "sensor.test_vehicle_charger_current"
    stale = now - timedelta(minutes=30)  # the car went to sleep
    hass = _Hass([
        _State(status_entity, charging, last_reported=stale),
        _State(current_entity, str(amps), {"unit_of_measurement": "A"}, last_reported=stale),
    ])
    _install_native_ha_writer(hass, vehicle, status_entity, current_entity)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    physical_stop = AsyncMock()
    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    entry = _Entry()
    lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="scheduled")
    actions._dynamic_ev_state[entry.entry_id] = {vehicle: {
        "active": True,
        "current_amps": 32,
        "last_start_command_at": datetime.now() - timedelta(minutes=started_minutes_ago),
        "cancel_timer": Mock(),
        "params": {"owner_mode": "scheduled", "charger_type": "tesla"},
    }}

    assert asyncio.run(actions._release_stopped_scheduled_tesla(hass, entry, vehicle)) is release
    assert get_ev_ownership(hass, entry, vehicle)[1] is (None if release else lease)
    physical_stop.assert_not_awaited()  # releasing control never sends Stop


@pytest.mark.parametrize(("state", "power", "release"), [
    ("Stopped", "0", True), ("Charging", "0", False), ("Stopped", "6.5", False),
])
def test_scheduled_ble_only_releases_after_a_quiet_stop(monkeypatch, state, power, release):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership

    now = datetime.now(timezone.utc)
    stale = now - timedelta(minutes=30)
    hass = _Hass([
        _State("sensor.car_charging_state", state, last_reported=stale),
        _State("sensor.car_charge_power", power, {"unit_of_measurement": "kW"}, last_reported=stale),
    ])
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", AsyncMock())
    entry = _Entry()
    entry.options = {"ev_provider": actions.EV_PROVIDER_TESLA_BLE, "tesla_ble_entity_prefix": "car"}
    vehicle = "ble_car"
    lease = claim_ev_ownership(hass, entry, vehicle, owner_mode="scheduled")
    actions._dynamic_ev_state[entry.entry_id] = {vehicle: {
        "active": True,
        "current_amps": 32,
        "last_start_command_at": datetime.now() - timedelta(minutes=20),
        "params": {"owner_mode": "scheduled", "charger_type": "tesla"},
    }}

    assert asyncio.run(actions._release_stopped_scheduled_tesla(hass, entry, vehicle)) is release
    assert get_ev_ownership(hass, entry, vehicle)[1] is (None if release else lease)


def test_ble_range_fallback_to_the_current_limit_is_not_rewritten(monkeypatch):
    """Live 2026-11-28: 32 A was range-rejected, then 15 A was written to a car at 15 A.

    The bridge entity's max was 15 A. The configured 32 A override was
    rejected by Home Assistant before the provider saw it, and the fallback
    then re-wrote the unchanged 15 A, which ESPHome never reports back. The
    unknown rate blocked every Smart Schedule start.
    """
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "15", {"min": 1, "max": 15}),
        _State("sensor.car_current_limit", "15", last_updated=now - timedelta(minutes=10)),
        _State("sensor.car_charging_state", "Charging", last_updated=now - timedelta(minutes=10)),
        _State("sensor.car_last_update", "Sat Nov 28 12:46:21 2026",
               last_updated=now - timedelta(seconds=20)),
    ])

    class _RejectRange(_Services):
        async def async_call(self, domain, service, data, blocking=True):
            self.calls.append((domain, service, data))
            if data.get("value") == 32:
                raise _native_number_range_error(monkeypatch, "number.car_charging_amps", 32)
            raise AssertionError("the unchanged range limit must not be written")

    async def prepared(*args, **kwargs):
        if (holder := kwargs.get("charge_binding_holder")) is not None:
            holder.append(object())
        return True

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepared)
    monkeypatch.setattr(actions, "_tesla_ble_charge_data_binding", lambda *_a, **_k: object())
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    hass.services = _RejectRange()

    result = asyncio.run(actions._set_ev_charging_amps_ble(
        hass, "car", 32, allow_stale_entity_max_override=True, configured_max_amps=32))

    assert result is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 32}),
    ]


def test_ble_amps_max_below_configured_current_warns_once(monkeypatch, caplog):
    """The bridge firmware's 15 A max silently capped every BLE mode (2026-11-28)."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "15", {"min": 1, "max": 15}),
        _State("sensor.car_current_limit", "15", last_updated=now - timedelta(minutes=10)),
        _State("sensor.car_last_update", "x", last_updated=now - timedelta(seconds=20)),
    ])
    hass.data = {}

    async def must_not_send(*args, **kwargs):
        raise AssertionError("nothing should be written")

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", must_not_send)
    hass.services.async_call = must_not_send
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            asyncio.run(actions._set_ev_charging_amps_ble(
                hass, "car", 32, configured_max_amps=32))
    warnings = [r for r in caplog.records if "charging_amps_max" in r.getMessage()]
    assert len(warnings) == 1
    assert "at most 15A" in warnings[0].getMessage()


def _stub_smart_schedule_switch_environment(monkeypatch):
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.is_ev_plugged_in = AsyncMock(return_value=True)
    planner.get_ev_battery_level = AsyncMock(return_value=60.0)
    planner.discover_all_tesla_vehicles = AsyncMock(return_value=[])
    planner._resolve_unspecified_tesla_start_vin = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_charging_planner", planner)
    monkeypatch.setattr(actions, "_initial_smart_schedule_battery_target_amps",
                        lambda *_a, **_k: 16)


def _smart_schedule_switch_params(vehicle_id, owner_mode):
    solar = owner_mode == "smart_schedule_solar_surplus"
    return {
        "vehicle_vin": vehicle_id, "charger_type": "tesla",
        "dynamic_mode": "solar_surplus" if solar else "battery_target",
        "owner_mode": owner_mode, "max_charge_amps": 32,
        "allow_ownership_takeover": True,
    }


@pytest.mark.parametrize("old_mode,new_mode", [
    ("smart_schedule", "smart_schedule_solar_surplus"),
])
def test_smart_schedule_switch_keeps_the_running_charge(monkeypatch, old_mode, new_mode):
    """Live 2026-11-28 14:00: the free-grid window ended and Smart Schedule switched to solar.

    The switch tore the grid session down with a physical Stop. The BLE Stop
    could not be confirmed, the bridge was held, and the car sat stopped with
    5.6 kW of spare solar. Switching between Smart Schedule's own controllers
    while the car charges must only change the controller.
    """
    from power_sync.automations import ev_ownership

    hass, entry, vin, old_state, stop, start, _set_amps = (
        _charging_smart_schedule_session_for_boost(monkeypatch, owner_mode=old_mode))
    _stub_smart_schedule_switch_environment(monkeypatch)

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _smart_schedule_switch_params(vin, new_mode))) is True

    stop.assert_not_awaited()
    start.assert_not_awaited()
    state = actions._dynamic_ev_state[entry.entry_id][vin]
    assert state["params"]["owner_mode"] == new_mode
    assert state["charging_started"] is True
    if new_mode == "smart_schedule_solar_surplus":
        # The solar controller continues from the running current.
        assert state["current_amps"] == 16
        assert state["external_start_detection_armed"] is False
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
    assert lease["owner_mode"] == new_mode


@pytest.mark.parametrize("case", ["solar_to_grid", "pinned_native_route"])
def test_smart_schedule_switch_keeps_stop_then_start_when_adoption_is_unsafe(monkeypatch, case):
    """Codex #229: solar->grid validates headroom after release; a native route is lease-scoped."""
    from power_sync import tesla_ev_recovery

    old_mode = "smart_schedule_solar_surplus" if case == "solar_to_grid" else "smart_schedule"
    new_mode = "smart_schedule" if case == "solar_to_grid" else "smart_schedule_solar_surplus"
    hass, entry, vin, _old_state, stop, _start, _set_amps = (
        _charging_smart_schedule_session_for_boost(monkeypatch, owner_mode=old_mode))
    _stub_smart_schedule_switch_environment(monkeypatch)
    if case == "pinned_native_route":
        monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(return_value={
            "kind": "ha", "entity_id": "switch.car_charge",
            "session_scope": {"owner": "powersync", "owner_mode": "smart_schedule"},
        }))

    asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _smart_schedule_switch_params(vin, new_mode)))

    stop.assert_awaited()


def test_smart_schedule_switch_without_live_charging_keeps_stop_then_start(monkeypatch):
    """No adoption without live charging evidence: the existing takeover stays."""
    hass, entry, vin, _old_state, stop, _start, _set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch, owner_mode="smart_schedule", physically_charging=False))
    _stub_smart_schedule_switch_environment(monkeypatch)

    asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _smart_schedule_switch_params(vin, "smart_schedule_solar_surplus")))

    stop.assert_awaited_once()


def _price_level_switch_params(vehicle_id, new_mode, **extra):
    if new_mode == "solar_surplus":
        return {"vehicle_vin": vehicle_id, "charger_type": "tesla", "dynamic_mode": "solar_surplus",
                "owner_mode": new_mode, "max_charge_amps": 32, "_price_level_handover": True, **extra}
    return {"vehicle_vin": vehicle_id, "charger_type": "tesla", "dynamic_mode": "battery_target",
            "owner_mode": new_mode, "max_charge_amps": 32, "no_grid_import": True,
            "allow_ownership_takeover": True, "require_physical_start_confirmation": True, **extra}


_PINNED_TESSIE_ROUTE = {
    "kind": "ha", "entity_id": "switch.car_charge", "session_scope": {"owner": "powersync"},
}


@pytest.mark.parametrize("route", [None, _PINNED_TESSIE_ROUTE])
@pytest.mark.parametrize("old_mode,new_mode", [
    ("price_level_opportunity", "solar_surplus"),
    ("solar_surplus", "price_level_opportunity"),
])
def test_price_level_and_solar_surplus_pass_on_the_running_charge(
    monkeypatch, old_mode, new_mode, route,
):
    """Ticket 410: each price crossing stopped and restarted a car charging on solar."""
    from power_sync import tesla_ev_recovery
    from power_sync.automations import ev_ownership

    hass, entry, vin, old_state, stop, start, set_amps = (
        _charging_smart_schedule_session_for_boost(monkeypatch, owner_mode=old_mode))
    _stub_smart_schedule_switch_environment(monkeypatch)
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(return_value=route))
    push = AsyncMock()
    monkeypatch.setattr(actions, "_send_expo_push", push)

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _price_level_switch_params(vin, new_mode))) is True

    stop.assert_not_awaited()
    start.assert_not_awaited()
    push.assert_not_awaited()
    assert set_amps == []
    old_state["cancel_timer"].assert_called_once_with()
    state = actions._dynamic_ev_state[entry.entry_id][vin]
    assert state is not old_state
    assert state["params"]["owner_mode"] == new_mode
    assert state["charging_started"] is True
    assert state["current_amps"] == 16
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
    assert lease["owner_mode"] == new_mode


def _scheduled_takeover_params(vehicle_id):
    return {"vehicle_vin": vehicle_id, "charger_type": "tesla", "dynamic_mode": "battery_target",
            "owner_mode": "scheduled", "max_charge_amps": 32, "allow_ownership_takeover": True}


@pytest.mark.parametrize("session,physically_charging,starts", [
    ("waiting", True, False),   # the car's own schedule started it at 00:00
    ("waiting", False, True),   # idle or asleep: only the Start is needed
    ("running", True, False),   # charging on solar when the window opens
    ("stopped", True, False),   # solar charged it earlier; now its own schedule has
    ("stopped", False, True),   # solar charged it earlier; now asleep
])
def test_scheduled_takes_over_solar_surplus_without_a_stop(
    monkeypatch, session, physically_charging, starts,
):
    """Ticket 480: an unconfirmed Stop holds the bridge, so the Start is refused."""
    from power_sync.automations import ev_ownership

    hass, entry, vin, old_state, stop, start, set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch, owner_mode="solar_surplus",
            physically_charging=physically_charging,
            charging_started=session == "running"))
    _stub_smart_schedule_switch_environment(monkeypatch)
    if session == "stopped":
        # Start is recorded without a timezone, a confirmed Stop with one.
        old_state["last_start_command_at"] = datetime.now() - timedelta(hours=9)
        old_state["last_stop_command_at"] = datetime.now().astimezone() - timedelta(hours=6)
    for state in hass.states._states.values():
        # A steady charge keeps reporting the same value.
        state.last_updated = datetime.now(timezone.utc) - timedelta(minutes=20)
        state.last_reported = datetime.now(timezone.utc)

    async def unconfirmed_stop(*_args, **_kwargs):
        start.return_value = False
        return None

    stop.side_effect = unconfirmed_stop

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _scheduled_takeover_params(vin))) is True

    stop.assert_not_awaited()
    assert start.await_count == int(starts)
    assert set_amps == [(vin, 32)]
    old_state["cancel_timer"].assert_called_once_with()
    state = actions._dynamic_ev_state[entry.entry_id][vin]
    assert state is not old_state
    assert state["params"]["owner_mode"] == "scheduled"
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
    assert lease["owner_mode"] == "scheduled"


def test_scheduled_sends_start_when_a_waiting_car_only_has_an_old_charging_reading(monkeypatch):
    hass, entry, vin, _old_state, stop, start, _set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch, owner_mode="solar_surplus", charging_started=False))
    _stub_smart_schedule_switch_environment(monkeypatch)
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    for state in hass.states._states.values():
        state.last_updated = old

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _scheduled_takeover_params(vin))) is True

    stop.assert_not_awaited()
    start.assert_awaited_once()


@pytest.mark.parametrize("case", [
    "stop_unconfirmed", "start_pending", "start_after_stop", "cleanup_route",
    "running_not_charging", "running_old_reading"])
def test_scheduled_keeps_stop_then_start_for_an_unsettled_solar_session(monkeypatch, case):
    from power_sync import tesla_ev_recovery

    hass, entry, vin, old_state, stop, _start, _set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch, owner_mode="solar_surplus",
            physically_charging=case == "running_old_reading",
            charging_started=case.startswith("running")))
    _stub_smart_schedule_switch_environment(monkeypatch)
    if case == "stop_unconfirmed":
        old_state["stop_outcome"] = {"status": "unconfirmed"}
    if case == "running_old_reading":
        for state in hass.states._states.values():
            state.last_updated = datetime.now(timezone.utc) - timedelta(hours=2)
    if case == "start_after_stop":
        old_state["last_stop_command_at"] = datetime.now().astimezone() - timedelta(hours=1)
    if case in ("start_pending", "start_after_stop"):
        old_state["last_start_command_at"] = datetime.now().astimezone()
    if case == "cleanup_route":
        monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(
            return_value={"kind": "ble", "prefix": "car", "cleanup_only": True}))

    asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _scheduled_takeover_params(vin)))

    stop.assert_awaited_once()


def test_price_level_takeover_sends_a_lower_plan_limit(monkeypatch):
    hass, entry, vin, _old_state, stop, _start, set_amps = (
        _charging_smart_schedule_session_for_boost(monkeypatch, owner_mode="solar_surplus"))
    _stub_smart_schedule_switch_environment(monkeypatch)

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _price_level_switch_params(
            vin, "price_level_opportunity", start_amps=12))) is True

    stop.assert_not_awaited()
    assert set_amps == [(vin, 12)]


@pytest.mark.parametrize("case", ["not_charging", "blocked_route", "cleanup_route", "no_offer"])
def test_unsafe_price_level_handover_leaves_the_session_with_price_level(monkeypatch, case):
    """Solar Surplus never sends a Stop of its own; Price Level keeps its session to stop."""
    from power_sync import tesla_ev_recovery
    from power_sync.automations import ev_ownership

    hass, entry, vin, old_state, stop, start, _set_amps = (
        _charging_smart_schedule_session_for_boost(
            monkeypatch, owner_mode="price_level_opportunity",
            physically_charging=case != "not_charging"))
    _stub_smart_schedule_switch_environment(monkeypatch)
    route = {"blocked_route": {"kind": "blocked", "reason": "native_recovery"},
             "cleanup_route": {**_PINNED_TESSIE_ROUTE, "cleanup_only": True}}.get(case)
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", Mock(return_value=route))

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _price_level_switch_params(
            vin, "solar_surplus", _price_level_handover=case != "no_offer"))) is False

    stop.assert_not_awaited()
    start.assert_not_awaited()
    assert actions._dynamic_ev_state[entry.entry_id][vin] is old_state
    _, lease = ev_ownership.get_ev_ownership(hass, entry, vin)
    assert lease["owner_mode"] == "price_level_opportunity"


@pytest.mark.parametrize("owner_mode", ["smart_schedule", "boost", "manual"])
def test_price_level_handover_cannot_take_another_owners_charge(monkeypatch, owner_mode):
    hass, entry, vin, old_state, stop, _start, _set_amps = (
        _charging_smart_schedule_session_for_boost(monkeypatch, owner_mode=owner_mode))
    _stub_smart_schedule_switch_environment(monkeypatch)

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, _price_level_switch_params(vin, "solar_surplus"))) is False

    stop.assert_not_awaited()
    assert actions._dynamic_ev_state[entry.entry_id][vin] is old_state


@pytest.mark.parametrize("readback,expected", [(5, True), (9, None), (12, None), (1, True)])
def test_ble_rate_write_clamped_by_car_counts_as_received(monkeypatch, caplog, readback, expected):
    """Live 2026-12-01: a 1 A write read back 5 A first; the car got the write."""
    caplog.set_level(logging.INFO)
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    hass = _Hass([_State("number.car_charging_amps", "9", {"min": 1, "max": 32}, last_updated=old),
                  _State("button.car_force_data_update", "unknown")])
    _add_ble_session_snapshot(hass, charging_state="Charging", current="9")
    native, packet = "sensor.car_current_limit", "sensor.car_current_limit_sample"
    for entity in (native, packet):
        hass.entity_registry.entities[entity] = SimpleNamespace(
            entity_id=entity, platform="esphome", config_entry_id="ble-test-entry",
            device_id="ble-test-device", unique_id=entity, disabled_by=None)
    hass.states._states[native] = _State(native, "9", last_updated=old)
    hass.states._states[packet] = _State(packet, json.dumps({"v": 1, "x": 9, "t": old.isoformat()}))
    clock = [0.0]
    original = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            now = datetime.now(timezone.utc)
            hass.states._states[native] = _State(native, str(readback), last_updated=now)
            hass.states._states[packet] = _State(packet, json.dumps(
                {"v": 1, "x": readback, "t": now.isoformat()}))

    async def sleep(seconds):
        clock[0] += seconds

    hass.services.async_call = call
    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]), sleep=sleep, timeout=asyncio.timeout))
    params = {}
    result = asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 1, params=params))
    assert result is expected
    assert ("rate write received: the car reports 5" in caplog.text) is (readback == 5)
    assert params.get("_tesla_ble_applied_amps") == (5 if readback == 5 else None)


def _idle_bridge_hass(state="Stopped", power="0", age_seconds=5):
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    hass = _Hass([
        _State("switch.car_charger", "off"),
        _State("binary_sensor.car_ble_status", "on", last_updated=stamp),
        _State("sensor.car_charging_state", state, last_updated=stamp),
        _State("sensor.car_charging_state_sample", json.dumps(
            {"v": 1, "t": stamp.isoformat(), "x": state}), last_updated=stamp),
        _State("sensor.car_charger_power", power, {"unit_of_measurement": "kW"}, last_updated=stamp),
        _State("sensor.car_charger_power_sample", json.dumps(
            {"v": 1, "t": stamp.isoformat(), "x": float(power)}), last_updated=stamp),
    ])
    _add_ble_charge_registry(hass)
    for entity in ("sensor.car_charging_state_sample", "sensor.car_charger_power_sample",
                   "binary_sensor.car_ble_status"):
        hass.entity_registry.entities[entity] = SimpleNamespace(
            entity_id=entity, platform="esphome", config_entry_id="ble-test-entry",
            device_id="ble-test-device", unique_id=entity, disabled_by=None)
    return hass


@pytest.mark.parametrize("scenario,expected", [
    ("stopped", "stopped"), ("no_power", None), ("charging", None), ("drawing", None),
    ("stale", None), ("after_command", None), ("before_command", "stopped"),
])
def test_ble_stop_skipped_only_for_fresh_idle_bridge_reading(scenario, expected):
    """Live 2026-12-01: Stops sent to an already stopped car came back unconfirmed."""
    from power_sync.automations import ev_ownership

    hass = _idle_bridge_hass(
        state={"no_power": "No Power", "charging": "Charging"}.get(scenario, "Stopped"),
        power="7.2" if scenario == "drawing" else "0",
        age_seconds=120 if scenario == "stale" else 5,
    )
    entry = _Entry()
    if scenario in {"after_command", "before_command"}:
        at = datetime.now(timezone.utc) - timedelta(seconds=7 if scenario == "after_command" else 60)
        ev_ownership.get_ev_last_commands(hass, entry)[
            ev_ownership._ownership_loadpoint_id(hass, entry, "VIN")] = {
                "command": "start", "at": at.isoformat(), "success": True}
    assert actions._ble_reads_not_charging(hass, entry, "car", "VIN") == expected


@pytest.mark.parametrize("asleep,state,command_age,expected", [
    ("on", "Stopped", None, "stopped"),
    ("on", "Stopped", 600, "stopped"),
    ("on", "Stopped", 30, None),     # commanded after it fell asleep
    ("off", "Stopped", None, None),
    ("unavailable", "Stopped", None, None),
    ("on", "Charging", None, None),
])
def test_ble_stop_is_not_sent_to_a_sleeping_stopped_car(asleep, state, command_age, expected):
    """Live 2026-12-26: a 0 A Solar stop woke a car that was already asleep."""
    from power_sync.automations import ev_ownership

    hass, entry = _idle_bridge_hass(state=state, age_seconds=300), _Entry()
    entity = "binary_sensor.car_asleep"
    hass.states._states[entity] = _State(
        entity, asleep, last_changed=datetime.now(timezone.utc) - timedelta(seconds=200))
    hass.entity_registry.entities[entity] = SimpleNamespace(
        entity_id=entity, platform="esphome", config_entry_id="ble-test-entry",
        device_id="ble-test-device", unique_id=entity, disabled_by=None)
    if command_age is not None:
        at = datetime.now(timezone.utc) - timedelta(seconds=command_age)
        ev_ownership.get_ev_last_commands(hass, entry)[
            ev_ownership._ownership_loadpoint_id(hass, entry, "VIN")] = {
                "command": "start", "at": at.isoformat(), "success": True}
    assert actions._ble_reads_not_charging(hass, entry, "car", "VIN") == expected

    # A bridge that lost the car only remembers that it was asleep.
    hass.states._states["binary_sensor.car_ble_status"] = _State(
        "binary_sensor.car_ble_status", "off")
    assert actions._ble_reads_not_charging(hass, entry, "car", "VIN") is None


@pytest.mark.parametrize("sent,expected", [(True, None), (None, None), (False, "stopped")])
def test_ble_stop_is_not_skipped_on_a_reading_from_before_a_controller_restart(
    monkeypatch, sent, expected,
):
    """Ticket 478: a restart leaves no command record, so its Stop was skipped."""
    async def start(*args, **kwargs):
        return sent

    monkeypatch.setattr(actions, "_action_start_ev_charging", start)
    monkeypatch.setattr(actions, "_tesla_physical_charging_snapshot", lambda *a, **k: None)
    hass, entry = _idle_bridge_hass(), _Entry()
    state = {"active": True, "ownership": None, "params": {}}
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {"VIN": state}
    assert actions._ble_reads_not_charging(hass, entry, "car", "VIN") == "stopped"

    asyncio.run(actions._restart_owned_tesla(hass, entry, "VIN", state, 6))

    assert actions._ble_reads_not_charging(hass, entry, "car", "VIN") == expected


def _split_state(**cars):
    return {vid: {"active": True, "paused": False, "priority": prio, "current_amps": amps,
                  "can_take_power": can, "params": {"voltage": 230, "phases": 1,
                                                     "min_charge_amps": 1, "max_charge_amps": 32}}
            for vid, (prio, amps, can) in cars.items()}


def test_solar_split_ignores_car_that_cannot_take_power(monkeypatch):
    """Live 2026-12-01: blocked, unpowered TESSY halved W3RT1E's surplus."""
    monkeypatch.setitem(actions._dynamic_ev_state, "e", _split_state(
        tessy=(1, 0, False), w3=(2, 1, True)))
    assert actions._distribute_surplus("e", "w3", 6.0, "even") == 6.0
    assert actions._distribute_surplus("e", "tessy", 6.0, "even") == 0.0


def test_solar_split_gives_short_surplus_to_priority_car_not_trickles(monkeypatch):
    actions._surplus_split_active.pop("e", None)
    monkeypatch.setitem(actions._dynamic_ev_state, "e", _split_state(
        tessy=(1, 0, True), w3=(2, 0, True)))
    # 2.5 kW cannot give both cars 6 A (2 x 1.38 kW): all to priority 1.
    assert actions._distribute_surplus("e", "tessy", 2.5, "even") == 2.5
    assert actions._distribute_surplus("e", "w3", 2.5, "even") == 0.0
    # Enough for both (with the 10% resume margin): an even split.
    assert actions._distribute_surplus("e", "tessy", 6.0, "even") == 3.0
    assert actions._distribute_surplus("e", "w3", 6.0, "even") == 3.0
    # Once splitting, a dip to just above both minimums keeps the split ...
    assert actions._distribute_surplus("e", "w3", 2.8, "even") == pytest.approx(1.4)
    # ... and below them goes back to one car; resuming needs the margin.
    assert actions._distribute_surplus("e", "w3", 2.7, "even") == 0.0
    assert actions._distribute_surplus("e", "w3", 2.9, "even") == 0.0
    assert actions._distribute_surplus("e", "w3", 3.1, "even") == pytest.approx(1.55)


def test_solar_split_caps_car_at_max_and_passes_remainder(monkeypatch):
    actions._surplus_split_active.pop("e", None)
    state = _split_state(tessy=(1, 0, True), w3=(2, 0, True))
    state["tessy"]["params"]["max_charge_amps"] = 16  # 3.68 kW
    monkeypatch.setitem(actions._dynamic_ev_state, "e", state)
    assert actions._distribute_surplus("e", "tessy", 12.0, "even") == pytest.approx(3.68)
    assert actions._distribute_surplus("e", "w3", 12.0, "even") == pytest.approx(7.36)  # its own max
    # priority_first: the remainder only goes to car 2 when it meets 6 A.
    assert actions._distribute_surplus("e", "w3", 4.5, "priority_first") == 0.0
    assert actions._distribute_surplus("e", "w3", 6.0, "priority_first") == pytest.approx(2.32)


@pytest.mark.parametrize("scenario,expected", [
    ("charging", True), ("ha_no_power", False), ("bridge_no_power", False),
    ("stale_bridge_no_power", True), ("blocked", False), ("fresh_bridge_over_ha", True),
])
def test_ev_can_take_power_needs_power_and_a_usable_route(monkeypatch, scenario, expected):
    from power_sync import tesla_ev_recovery

    hass = _idle_bridge_hass(
        state="No Power" if "bridge_no_power" in scenario else "Charging",
        age_seconds=3600 if scenario.startswith("stale") else 5)
    entry = _Entry()
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle", lambda *a: "car")
    monkeypatch.setattr(tesla_ev_recovery, "get_vehicle_route", lambda *a, **k: (
        {"kind": "blocked", "reason": "ble_recovery"} if scenario == "blocked" else None))
    ha_state = "no_power" if scenario in {"ha_no_power", "fresh_bridge_over_ha"} else "charging"
    if scenario == "ha_no_power":
        monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle", lambda *a: "")
    assert actions._ev_can_take_power(hass, entry, "5YJTEST0000000201", {}, ha_state) is expected


def test_solar_split_reserves_draw_of_excluded_car(monkeypatch):
    """Codex P1: a blocked car still drawing keeps its draw out of the split."""
    state = _split_state(tessy=(1, 13, False), w3=(2, 13, True))
    state["tessy"]["split_draw_kw"] = 3.0
    monkeypatch.setitem(actions._dynamic_ev_state, "e", state)
    assert actions._distribute_surplus("e", "w3", 6.0, "even") == pytest.approx(3.0)


def test_ble_clamped_rate_is_kept_as_applied_rate(monkeypatch):
    """Codex P2: the controller keeps the rate the car applied (5 A), not 1 A."""
    params = {"_tesla_ble_applied_amps": 5}
    assert actions._phase_applied_amps(params, 1) == 5
    assert actions._phase_applied_amps({}, 1) == 1


def test_solar_split_keeps_dropped_cars_draw_during_stop_delay(monkeypatch):
    """Codex P2: a car dropped from the split still draws until it stops."""
    actions._surplus_split_active["e"] = False
    state = _split_state(tessy=(1, 6, True), w3=(2, 6, True))
    state["w3"]["split_draw_kw"] = 1.15  # still at 5 A while its stop delay runs
    monkeypatch.setitem(actions._dynamic_ev_state, "e", state)
    assert actions._distribute_surplus("e", "tessy", 2.5, "even") == pytest.approx(1.35)
    assert actions._distribute_surplus("e", "w3", 2.5, "even") == 0.0


@pytest.mark.parametrize("samples,expected", [((5, 9), None), ((9, 5), True)])
def test_ble_clamp_follows_latest_native_sample(monkeypatch, samples, expected):
    """Codex P2: a later reading back at the old value cancels the clamp."""
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    hass = _Hass([_State("number.car_charging_amps", "9", {"min": 1, "max": 32}, last_updated=old),
                  _State("button.car_force_data_update", "unknown")])
    _add_ble_session_snapshot(hass, charging_state="Charging", current="9")
    native, packet = "sensor.car_current_limit", "sensor.car_current_limit_sample"
    for entity in (native, packet):
        hass.entity_registry.entities[entity] = SimpleNamespace(
            entity_id=entity, platform="esphome", config_entry_id="ble-test-entry",
            device_id="ble-test-device", unique_id=entity, disabled_by=None)
    hass.states._states[native] = _State(native, "9", last_updated=old)
    hass.states._states[packet] = _State(packet, json.dumps({"v": 1, "x": 9, "t": old.isoformat()}))
    clock = [0.0]

    def publish(value):
        now = datetime.now(timezone.utc)
        hass.states._states[native] = _State(native, str(value), last_updated=now)
        hass.states._states[packet] = _State(packet, json.dumps({"v": 1, "x": value, "t": now.isoformat()}))

    async def sleep(seconds):
        clock[0] += seconds
        if clock[0] == 2:
            publish(samples[0])
        elif clock[0] == 20:
            publish(samples[1])

    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]), sleep=sleep, timeout=asyncio.timeout))
    params = {}
    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 1, params=params)) is expected
    assert params.get("_tesla_ble_applied_amps") == (5 if expected else None)


def _equal_limit_hass(*, sample_age=None):
    """Bridge already at 80%: HA keeps the unchanged limit states old."""
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    hass = _Hass([_State("number.car_charging_limit", "80", {"min": 50, "max": 100}, last_updated=old),
                  _State("button.car_force_data_update", "unknown")])
    _add_ble_session_snapshot(hass, charging_state="Stopped", current="0")
    hass.states._states["switch.car_charger"] = _State("switch.car_charger", "off")
    hass.states._states["binary_sensor.car_ble_status"] = _State("binary_sensor.car_ble_status", "on")
    for entity in ("sensor.car_charge_limit", "sensor.car_charging_state_sample",
                   "sensor.car_charging_state", "switch.car_charger", "binary_sensor.car_ble_status"):
        hass.entity_registry.entities[entity] = SimpleNamespace(
            entity_id=entity, platform="esphome", config_entry_id="ble-test-entry",
            device_id="ble-test-device", unique_id=entity, disabled_by=None)
    hass.states._states["sensor.car_charge_limit"] = _State("sensor.car_charge_limit", "80", last_updated=old)
    stamp = old if sample_age is None else datetime.now(timezone.utc) - timedelta(seconds=sample_age)
    hass.states._states["sensor.car_charging_state_sample"] = _State(
        "sensor.car_charging_state_sample",
        json.dumps({"v": 1, "x": "Stopped", "t": stamp.isoformat()}), last_updated=stamp)
    return hass, old


@pytest.mark.parametrize("published", ["fresh", "none", "other_value"])
def test_ble_equal_limit_write_confirms_from_a_receipted_reply(monkeypatch, published):
    """Live 2026-12-01: Boost wrote TESSY's 80% limit while the car was at 80%.

    HA never republishes the unchanged limit, so the write held all BLE
    charging. A receipted charging-state reply after the write while the
    bridge reads the requested limit confirms it."""
    hass, old = _equal_limit_hass()
    if published == "other_value":
        hass.states._states["sensor.car_charge_limit"] = _State("sensor.car_charge_limit", "70", last_updated=old)
    clock = [0.0]
    original = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain in ("button", "number") and published != "none":
            now = datetime.now(timezone.utc)
            hass.states._states["sensor.car_charging_state_sample"] = _State(
                "sensor.car_charging_state_sample",
                json.dumps({"v": 1, "x": "Stopped", "t": now.isoformat()}), last_updated=now)

    async def sleep(seconds):
        clock[0] += seconds

    hass.services.async_call = call
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]), sleep=sleep, timeout=asyncio.timeout))
    result = asyncio.run(actions._set_ev_charge_limit_ble(hass, "car", 80))
    writes = [c for c in hass.services.calls if c[0] == "number"]
    if published == "fresh":
        # Equal value: HA never republishes it, a receipted reply confirms it.
        assert result is True and len(writes) == 1
    elif published == "none":
        # No fresh reply at all still refuses before any write.
        assert result is False and writes == []
    else:
        # A different limit is written and needs its own new reading.
        assert result is None and len(writes) == 1


def test_ble_equal_limit_with_a_recent_reply_is_still_written_and_confirmed(monkeypatch):
    """Codex review on #262: the bridge has no limit-specific receipt, so a
    cached limit is never trusted to skip the write; the reply after the
    write confirms it."""
    hass, _ = _equal_limit_hass(sample_age=5)
    clock = [0.0]
    original = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain in ("button", "number"):
            now = datetime.now(timezone.utc)
            hass.states._states["sensor.car_charging_state_sample"] = _State(
                "sensor.car_charging_state_sample",
                json.dumps({"v": 1, "x": "Stopped", "t": now.isoformat()}), last_updated=now)

    async def sleep(seconds):
        clock[0] += seconds

    hass.services.async_call = call
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]), sleep=sleep, timeout=asyncio.timeout))
    assert asyncio.run(actions._set_ev_charge_limit_ble(hass, "car", 80)) is True
    assert len([c for c in hass.services.calls if c[0] == "number"]) == 1



@pytest.mark.parametrize(("vehicles", "vehicle", "independent"), [
    (("5YJTEST0000000101",), "5YJTEST0000000201", True),
    (("5YJTEST0000000101",), "5YJTEST0000000101", False),
    (("ble_teslable",), "5YJTEST0000000201", False),
])
def test_other_car_stop_neither_waits_for_nor_interrupts_a_bridge_recovery(vehicles, vehicle, independent):
    """Live 2026-12-01: W3RT1E's commands aborted every TESSY bridge recovery.
    Only a real VIN outside a VIN-only recovery is independent of it."""
    from power_sync.tesla_ble_stop_recovery import ACTIVE_KEY

    active = {"token": "t", "vehicles": vehicles}
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    hass = SimpleNamespace(data={"power_sync": {"entry": {ACTIVE_KEY: active}}})
    route = asyncio.run(actions._tesla_transport_route(hass, entry, {"vehicle_vin": vehicle}, "stop"))
    if independent:
        assert not active.get("interrupted")
        assert route != {"kind": "ha"} or route is None
    else:
        assert active.get("interrupted") is True and route == {"kind": "ha"}


def test_every_stop_logs_its_reason_on_the_visible_decision_logger(caplog):
    """Live 2026-12-02 a PowerSync stop left no log line on a default install."""
    hass = _Hass([_State("switch.charger_charge_control", "on")])
    caplog.set_level("INFO", logger="custom_components.power_sync.automations.ev_decisions")

    asyncio.run(actions._action_stop_ev_charging(hass, _Entry(), {
        "charger_type": "generic",
        "vehicle_id": "generic_ev",
        "charger_switch_entity": "switch.charger_charge_control",
        "stop_reason": "Solar Surplus: optimizer planned 0 kW for this slot",
    }))

    assert any(
        "stop requested: Solar Surplus: optimizer planned 0 kW" in record.getMessage()
        and record.name.endswith("ev_decisions")
        for record in caplog.records
    )


def test_tesla_zero_rate_stop_carries_the_caller_reason(monkeypatch):
    seen = {}

    async def fake_stop(hass, entry, params):
        seen.update(params)
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging", fake_stop)
    result = asyncio.run(actions._set_vehicle_amps_unchecked(
        _Hass([]), _Entry(), "5YJTEST0000000101", 0,
        {"charger_type": "tesla", "_amps_zero_reason": "Solar Surplus: test reason"},
    ))

    assert result is True
    assert seen["stop_reason"] == "Solar Surplus: test reason"


@pytest.mark.parametrize("source, expect_stop", [("unavailable_now", False), ("price_blocked", True)])
def test_stale_unavailable_now_zero_never_stops_a_car_that_is_charging(monkeypatch, source, expect_stop):
    """Live 2026-12-02: the solve ran while TESSY was unplugged, so the current
    slot carried an ``unavailable_now`` zero. TESSY was plugged in and
    charging before the next solve, and its solar session stopped it 30 s
    after starting. Other described gates still pause."""
    vehicle_id = "ble_snowflake"
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("sensor.snowflake_charging_state", "Charging", last_updated=now),
        _State("sensor.snowflake_charge_current", "16", {"unit_of_measurement": "A"}, last_updated=now),
        _State("binary_sensor.snowflake_charger", "on"),
    ])
    entry = _Entry()
    current_slot = SimpleNamespace()
    segments = [{
        "start": (now - timedelta(minutes=3)).isoformat(),
        "end": (now + timedelta(minutes=2)).isoformat(),
        "window_source": source, "max_power_kw": 0.0,
    }]
    hass.data["power_sync"][entry.entry_id].update(
        auto_schedule_executor=SimpleNamespace(
            _settings={vehicle_id: SimpleNamespace(enabled=True)},
            enabled_target_soc=lambda _vid: None,
        ),
        optimization_coordinator=SimpleNamespace(
            _get_current_action=lambda: current_slot,
            _current_schedule=SimpleNamespace(actions=[current_slot], last_updated=now),
            _last_ev_charge_schedule_updated=now,
            _last_ev_charge_by_vehicle_w={vehicle_id: [0]},
            _last_ev_optimizer_policy={vehicle_id: {"segments": segments}},
        ),
    )
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    state = _solar_surplus_state(current_amps=16)
    state["params"].update(
        vehicle_vin=vehicle_id, owner_mode="smart_schedule_solar_surplus",
        household_buffer_kw=0,
    )
    monkeypatch.setattr(actions, "_dynamic_ev_state", {entry.entry_id: {vehicle_id: state}})
    set_calls = _install_solar_surplus_runtime_stubs(monkeypatch, {
        "battery_soc": 100, "grid_power": -3840, "battery_power": 0,
        "solar_power": 3840 + 660 + 3840, "load_power": 660 + 3840,
    })

    asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, vehicle_id))

    assert (0 in set_calls) is expect_stop


def test_repeated_stop_request_is_logged_once_per_reason(caplog, monkeypatch):
    """Live 2026-12-03 the Solar controller logged the same 0 A stop every 30 s,
    with only the live figures changing."""
    hass = _Hass([_State("switch.charger_charge_control", "on")])
    caplog.set_level("INFO", logger="custom_components.power_sync.automations.ev_decisions")
    clock = [1000.0]
    monkeypatch.setattr(actions.time, "monotonic", lambda: clock[0])

    def stop(reason):
        asyncio.run(actions._action_stop_ev_charging(hass, _Entry(), {
            "charger_type": "generic", "vehicle_id": "generic_ev",
            "charger_switch_entity": "switch.charger_charge_control",
            "stop_reason": reason,
        }))

    stop("Solar Surplus: Surplus: 0.0kW, Allocated: 0.0kW, Battery: 95%, Target: 0A")
    clock[0] += 30
    stop("Solar Surplus: Surplus: 0.1kW, Allocated: 0.0kW, Battery: 96%, Target: 0A")
    clock[0] += 30
    stop("Waiting for 10:00")
    clock[0] += actions._STOP_LOG_REPEAT_SECONDS + 1
    stop("Waiting for 10:00")

    messages = [r.getMessage() for r in caplog.records if "stop requested" in r.getMessage()]
    assert len(messages) == 3
    assert "Battery: 95%" in messages[0] and messages[1].endswith("Waiting for 10:00")


def test_start_authority_lost_reason_names_the_claiming_owner():
    from power_sync.automations import ev_ownership

    hass = SimpleNamespace(data={"power_sync": {"entry": {}}})
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    assert actions._start_authority_lost_reason(hass, entry, "VIN", "boost") == (
        "Tesla command authority for this car changed during the start")
    ev_ownership.claim_ev_ownership(
        hass, entry, "VIN", owner="external", owner_mode="external",
        reason="Awaiting telemetry confirmation of PowerSync stop")
    assert actions._start_authority_lost_reason(hass, entry, "VIN", "boost") == (
        "external claimed the car during the start: Awaiting telemetry confirmation of PowerSync stop")


def test_dynamic_start_marks_the_car_while_it_runs_and_clears_after(monkeypatch):
    from power_sync.automations import ev_ownership

    hass = SimpleNamespace(data={"power_sync": {"entry": {}}})
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    seen = []

    async def locked(_hass, _entry, params, _context):
        seen.append(ev_ownership.powersync_start_in_progress(hass, entry, "VIN"))
        return True

    monkeypatch.setattr(actions, "_action_start_ev_charging_dynamic_locked", locked)
    import importlib
    shared = importlib.import_module("power_sync.automations.shared_generic_charger")
    monkeypatch.setattr(shared, "start_allowed", lambda *_a, **_k: True)
    start = getattr(actions._action_start_ev_charging_dynamic, "__wrapped__",
                    actions._action_start_ev_charging_dynamic)
    assert asyncio.run(start(hass, entry, {"vehicle_vin": "VIN", "owner_mode": "boost"})) is True
    assert seen == [True]
    assert ev_ownership.powersync_start_in_progress(hass, entry, "VIN") is False


def test_dynamic_ev_does_not_reapply_headroom_from_cached_site_sample(monkeypatch):
    """Ticket 220: a cached site total must not raise the car twice.

    Tesla's cloud aggregate is measured up to a minute before receipt. The
    first tick spends the measured headroom; a second tick on the same sample
    used to add that headroom again (3.4 kW -> 6.8 kW) and stacked the car on
    a battery grid charge until the 40 A main breaker tripped.
    """
    loadpoint = "generic_ev"
    measured_at = datetime.now(timezone.utc) - timedelta(seconds=40)
    sample = {"grid_power": 5700, "measured_at": measured_at}
    set_calls: list[int] = []

    async def keep_session(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    async def live_status(*args, **kwargs):
        return {
            "battery_power": -5000,
            "grid_power": sample["grid_power"],
            "solar_power": 0,
            "load_power": 700,
            "ev_power": 0,
            "battery_soc": 60,
            "site_observed_at": datetime.now(timezone.utc),
            "site_measured_at": sample["measured_at"],
        }

    async def import_limit(*args, **kwargs):
        return 8.74  # 38 A Home Power mains limit at 230 V

    async def set_amps(_hass, _entry, _vehicle, amps, params):
        set_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", keep_session)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", keep_capability)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", import_limit)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_optimizer_planned_battery_charge_kw", lambda *a: None)
    monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *a, **k: None)

    state = {
        "active": True,
        "charging_started": True,
        "current_amps": 0,
        "target_amps": 0,
        "ownership": {"lease": loadpoint},
        "params": {
            "vehicle_vin": loadpoint,
            "vehicle_id": loadpoint,
            "dynamic_mode": "battery_target",
            "owner_mode": "price_level",
            "charger_type": "generic",
            "charger_amps_entity": "number.charger_maximum_current",
            "min_charge_amps": 6,
            "max_charge_amps": 32,
            "voltage": 230,
            "phases": 1,
            "target_battery_charge_kw": 0,
            "reserve_battery_charge": False,
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {loadpoint: state}
    hass = _Hass([])

    # 8.74 - 5.7 kW = 3.04 kW of headroom -> 13 A.
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls == [13]

    # Same pre-command aggregate on the next tick: hold, never 26 A.
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls == [13]
    assert state["current_amps"] == 13

    # A stale sample that shows an overload still sheds current at once.
    sample["grid_power"] = 12_800
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls[-1] == 0

    # A reading measured after the change may raise again.
    state["_ev_rate_changed_at"] = datetime.now(timezone.utc) - timedelta(seconds=60)
    sample["grid_power"] = 5700
    sample["measured_at"] = datetime.now(timezone.utc)
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls[-1] == 13


@pytest.mark.parametrize(
    ("current_amps", "ev_power", "grid_power", "expected"),
    [
        # Charging at plan; the site EV total counts the car twice.
        (32, 14_400, 4770, []),
        # Two real cars: the other car's draw is not this car's.
        (32, 11_000, 4770, []),
        # Stopped, but the vehicle still reports its old 7 kW.
        (0, 7000, -970, [32]),
        # The plan still caps a car running above it.
        (40, 9200, 4770, [32]),
    ],
)
def test_dynamic_ev_plan_ceiling_uses_the_cars_own_rate(
    monkeypatch, current_amps, ev_power, grid_power, expected
):
    """Site EV power must not stop a car that is within its plan (ticket 478).

    A Tesla on a Sigenergy AC charger reported 7 kW from each, so the 7.36 kW
    plan looked 7 kW exceeded and the car was cut from 32 A to 0 A.
    """
    loadpoint = "generic_ev"
    set_calls: list[int] = []

    async def keep_session(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    async def live_status(*args, **kwargs):
        return {
            "battery_power": -6000,
            "grid_power": grid_power,
            "solar_power": 9800,
            "load_power": 0,
            "ev_power": ev_power,
            "battery_soc": 93,
        }

    async def import_limit(*args, **kwargs):
        return 12.1

    async def set_amps(_hass, _entry, _vehicle, amps, params):
        set_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", keep_session)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", keep_capability)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", import_limit)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_optimizer_planned_battery_charge_kw", lambda *a: 3.3)
    monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *a, **k: 7.36)

    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        loadpoint: {
            "active": True,
            "charging_started": True,
            "current_amps": current_amps,
            "target_amps": current_amps,
            "ownership": {"lease": loadpoint},
            "params": {
                "vehicle_vin": loadpoint,
                "vehicle_id": loadpoint,
                "dynamic_mode": "battery_target",
                "owner_mode": "smart_schedule",
                "charger_type": "generic",
                "charger_amps_entity": "number.charger_maximum_current",
                "min_charge_amps": 6,
                "max_charge_amps": 40,
                "voltage": 230,
                "phases": 1,
            },
        }
    }
    asyncio.run(
        actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", loadpoint)
    )
    assert set_calls == expected


@pytest.mark.parametrize("car_uses_limit", [True, False])
def test_dynamic_ev_does_not_repeat_a_cut_for_a_cached_site_sample(monkeypatch, car_uses_limit):
    """One overshoot must cause one cut (owner site, 2026-12-08).

    A cached site reading measured before the cut still shows the car at its
    old rate. Re-reading that same overshoot every tick cut 18 A to 5 A.
    A car drawing less than its limit sheds nothing when the limit drops, so
    then the cached overshoot must still be acted on.
    """
    loadpoint = "generic_ev"
    measured_at = datetime.now(timezone.utc) - timedelta(seconds=40)
    sample = {"grid_power": 9600, "measured_at": measured_at, "ev_power": 4140 if car_uses_limit else 2300}
    set_calls: list[int] = []

    async def keep_session(*args, **kwargs):
        return False

    async def keep_capability(*args, **kwargs):
        return True

    async def live_status(*args, **kwargs):
        return {
            "battery_power": -5000,
            "grid_power": sample["grid_power"],
            "solar_power": 0,
            "load_power": 700,
            "ev_power": sample["ev_power"],
            "battery_soc": 60,
            "site_observed_at": datetime.now(timezone.utc),
            "site_measured_at": sample["measured_at"],
        }

    async def import_limit(*args, **kwargs):
        return 8.74  # 38 A Home Power mains limit at 230 V

    async def set_amps(_hass, _entry, _vehicle, amps, params):
        set_calls.append(amps)
        return True

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", keep_session)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability", keep_capability)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", import_limit)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_optimizer_planned_battery_charge_kw", lambda *a: None)
    monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *a, **k: None)

    state = {
        "active": True,
        "charging_started": True,
        "current_amps": 18,
        "target_amps": 18,
        "ownership": {"lease": loadpoint},
        "params": {
            "vehicle_vin": loadpoint,
            "vehicle_id": loadpoint,
            "dynamic_mode": "battery_target",
            "owner_mode": "price_level",
            "charger_type": "generic",
            "charger_amps_entity": "number.charger_maximum_current",
            "min_charge_amps": 6,
            "max_charge_amps": 32,
            "voltage": 230,
            "phases": 1,
            "target_battery_charge_kw": 0,
            "reserve_battery_charge": False,
        },
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {loadpoint: state}
    hass = _Hass([])

    # 9.6 kW against 8.74 kW: shed 0.86 kW, about 4 A.
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls == [14]
    assert state["_ev_rate_previous_amps"] == 18

    if not car_uses_limit:
        # Still 10 A at the car: the lower limit shed nothing, so cut again.
        asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
        assert set_calls[-1] < 14
        return

    # The car follows to 14 A; the same reading, measured before the cut,
    # on the next ticks must not cut again.
    sample["ev_power"] = 14 * 230
    for _ in range(3):
        asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls == [14]

    # A cached reading with an overload beyond what was already shed still cuts.
    sample["grid_power"] = 11_000
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls[-1] < 14

    # A reading measured after the cut is taken as it stands.
    cut_to = set_calls[-1]
    sample["ev_power"] = cut_to * 230
    state["_ev_rate_changed_at"] = datetime.now(timezone.utc) - timedelta(seconds=60)
    sample["measured_at"] = datetime.now(timezone.utc)
    sample["grid_power"] = 9600
    asyncio.run(actions._dynamic_ev_update(hass, _Entry(), "entry-1", loadpoint))
    assert set_calls[-1] < cut_to


def test_ev_rate_cut_discount_is_bounded_by_the_measured_fall():
    changed = datetime.now(timezone.utc)
    before = {"site_measured_at": changed - timedelta(seconds=30)}
    after = {"site_measured_at": changed + timedelta(seconds=1)}
    cut = {"_ev_rate_changed_at": changed, "_ev_rate_previous_amps": 18,
           "_ev_rate_previous_draw_kw": 4.14, "current_amps": 14}
    rise = {**cut, "_ev_rate_previous_amps": 6, "_ev_rate_previous_draw_kw": 1.38}
    discount = actions._ev_rate_cut_missing_from_site_sample_kw

    assert discount(before, cut, 230, 1, 3.22) == pytest.approx(0.92)
    # The car has only partly followed the cut yet.
    assert discount(before, cut, 230, 1, 3.8) == pytest.approx(0.34)
    # Bounded by the commanded cut, even if the car dropped further itself.
    assert discount(before, cut, 230, 1, 1.0) == pytest.approx(0.92)
    # A limit above the car's draw sheds nothing.
    assert discount(before, {**cut, "_ev_rate_previous_draw_kw": 2.3}, 230, 1, 2.3) == 0
    # No measured draw at either time: no discount.
    assert discount(before, cut, 230, 1, None) == 0
    assert discount(before, {**cut, "_ev_rate_previous_draw_kw": None}, 230, 1, 3.22) == 0
    assert discount(after, cut, 230, 1, 3.22) == 0
    assert discount(before, rise, 230, 1, 3.22) == 0
    assert discount({}, cut, 230, 1, 3.22) == 0


# --- Tesla BLE solar following: cadence and measured draw (2026-12-08) ---

_TWO_BRIDGE_OPTIONS = {
    "ev_provider": "both",
    "tesla_ble_entity_prefix": "teslable,tesla_ble_second_car",
    "tesla_ble_vehicle_mapping": (
        "LRW3F7FS1NC484342=teslable,LRW3F7FS1NC484343=tesla_ble_second_car"
    ),
}


def test_dynamic_ev_cadence_is_10s_local_and_30s_cloud():
    assert actions._dynamic_ev_interval_seconds(True) == 10
    assert actions._dynamic_ev_interval_seconds(False) == 30
    assert actions._dynamic_ev_tick_due(None, 100.0, 30)
    # A cloud car skips the 10 s ticks in between and runs at the 30 s slot,
    # allowing a second of timer jitter.
    assert not actions._dynamic_ev_tick_due(100.0, 110.0, 30)
    assert not actions._dynamic_ev_tick_due(100.0, 120.0, 30)
    assert actions._dynamic_ev_tick_due(100.0, 129.5, 30)
    assert actions._dynamic_ev_tick_due(100.0, 109.5, 10)


def test_two_bridge_setting_resolves_each_cars_own_bridge(monkeypatch):
    entry = SimpleNamespace(entry_id="entry-1", data={}, options=dict(_TWO_BRIDGE_OPTIONS))
    hass = _Hass([])
    resolved = []

    def resolve(_hass, _entry, vin):
        resolved.append(vin)
        return {"LRW3F7FS1NC484343": "tesla_ble_second_car"}.get(vin, "")

    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle", resolve)
    state = {}
    params = {"charger_type": "tesla", "vehicle_vin": "LRW3F7FS1NC484343"}
    assert actions._dynamic_ev_ble_prefix(
        hass, entry, "LRW3F7FS1NC484343", params, state) == "tesla_ble_second_car"
    # Cached on the session: the mapping only changes on reload.
    assert actions._dynamic_ev_ble_prefix(
        hass, entry, "LRW3F7FS1NC484343", params, state) == "tesla_ble_second_car"
    assert resolved == ["LRW3F7FS1NC484343"]
    assert actions._dynamic_ev_ble_prefix(
        hass, entry, "ble_teslable", {"charger_type": "tesla"}) == "teslable"
    assert actions._dynamic_ev_ble_prefix(
        hass, entry, "charger-1", {"charger_type": "ocpp"}) == ""
    # Fleet-only: a leftover bridge is never lent to a Fleet VIN.
    fleet_entry = SimpleNamespace(entry_id="entry-1", data={},
                                  options={**_TWO_BRIDGE_OPTIONS, "ev_provider": "fleet_api"})
    resolved.clear()
    assert actions._dynamic_ev_ble_prefix(
        hass, fleet_entry, "LRW3F7FS1NC484343", params) == ""
    assert resolved == []


@pytest.mark.parametrize("provider,ble_up,expected", [
    ("both", True, True),
    ("tesla_ble", True, True),
    ("both", False, False),
    ("fleet_api", True, False),
])
def test_tesla_local_transport_follows_the_cars_bridge(monkeypatch, provider, ble_up, expected):
    entry = SimpleNamespace(entry_id="entry-1", data={},
                            options={**_TWO_BRIDGE_OPTIONS, "ev_provider": provider})
    checked = []

    def available(_hass, prefix):
        checked.append(prefix)
        return ble_up

    monkeypatch.setattr(actions, "_is_ble_available", available)
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix_for_vehicle", lambda *_a: None)
    params = {"charger_type": "tesla", "vehicle_vin": "LRW3F7FS1NC484343"}
    assert actions._dynamic_ev_uses_local_transport(
        _Hass([]), entry, "LRW3F7FS1NC484343", params, "tesla_ble_second_car") is expected
    # Never the raw comma-separated setting.
    assert all("," not in prefix for prefix in checked)


@pytest.mark.parametrize("route,expected", [
    (None, True),
    ({"kind": "ble"}, True),
    ({"kind": "ha"}, False),
    ({"kind": "blocked"}, False),
])
def test_pinned_native_route_keeps_cloud_cadence(monkeypatch, route, expected):
    import power_sync.tesla_ev_recovery as recovery

    entry = SimpleNamespace(entry_id="entry-1", data={}, options=dict(_TWO_BRIDGE_OPTIONS))
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_a: True)
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix_for_vehicle", lambda *_a: None)
    monkeypatch.setattr(recovery, "get_vehicle_route", lambda *_a, **_k: route)
    params = {"charger_type": "tesla", "vehicle_vin": "LRW3F7FS1NC484343"}
    # A session whose Start was pinned to Fleet keeps sending rates there
    # even once the bridge is back, so it must stay at 30 s.
    assert actions._dynamic_ev_uses_local_transport(
        _Hass([]), entry, "LRW3F7FS1NC484343", params, "tesla_ble_second_car") is expected


def _ble_charging_states(prefix, amps, *, at, charger_power="0", voltage=None, state="Charging"):
    states = [
        _State(f"sensor.{prefix}_charging_state", state, last_updated=at),
        _State(f"sensor.{prefix}_charger_current", str(amps),
               {"unit_of_measurement": "A"}, last_updated=at),
        _State(f"sensor.{prefix}_charger_power", charger_power,
               {"unit_of_measurement": "kW"}, last_updated=at),
    ]
    if voltage is not None:
        states.append(_State(f"sensor.{prefix}_charger_voltage", str(voltage), last_updated=at))
    return states


def test_ble_measured_current_beats_whole_kw_power_reading():
    now = datetime.now(timezone.utc)
    # 4 A reads 0 kW from the car's whole-kW charger_power.
    hass = _Hass(_ble_charging_states("tesla_ble_second_car", 4, at=now))
    power, available = asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "LRW3F7FS1NC484343", {"charger_type": "tesla", "voltage": 240, "phases": 1},
        ble_prefix="tesla_ble_second_car",
    ))
    assert available is True
    assert power == pytest.approx(0.96)
    # The car's reported mains voltage is preferred over the configured one.
    hass = _Hass(_ble_charging_states("teslable", 8, at=now, charger_power="1", voltage=230))
    power, _ = asyncio.run(actions._get_observed_ev_power_reading_kw(
        hass, "ble_teslable", {"charger_type": "tesla", "voltage": 240, "phases": 1},
    ))
    assert power == pytest.approx(1.84)


def test_ble_measured_current_needs_fresh_positive_uncontradicted_sample():
    from power_sync.tesla_ble import get_tesla_ble_measured_charge_power

    now = datetime.now(timezone.utc)
    params = {"charger_type": "tesla", "voltage": 240, "phases": 1}
    stale = _Hass(_ble_charging_states("teslable", 8, at=now - timedelta(minutes=5)))
    assert actions._tesla_ble_measured_power_reading(stale, "teslable", params) is None
    stopped = _Hass(_ble_charging_states("teslable", 8, at=now, state="Stopped"))
    assert actions._tesla_ble_measured_power_reading(stopped, "teslable", params) is None
    zero = _Hass(_ble_charging_states("teslable", 0, at=now))
    assert actions._tesla_ble_measured_power_reading(zero, "teslable", params) is None
    # A stop held for ten minutes disproves a re-reported current, even when
    # the current's receipt is newer than the stop's (Discord #409).
    held_stop = _Hass([
        _State("sensor.teslable_charging_state", "Stopped",
               last_changed=now - timedelta(minutes=10), last_updated=now - timedelta(seconds=20),
               last_reported=now - timedelta(seconds=20)),
        _State("sensor.teslable_charger_current", "30", {"unit_of_measurement": "A"},
               last_changed=now - timedelta(minutes=12), last_updated=now - timedelta(minutes=12),
               last_reported=now),
    ])
    assert actions._tesla_ble_measured_power_reading(held_stop, "teslable", params) is None
    wrong_unit = _Hass([_State("sensor.teslable_charger_current", "8",
                               {"unit_of_measurement": "W"}, last_updated=now)])
    assert get_tesla_ble_measured_charge_power(
        wrong_unit, "teslable", default_voltage=240, phases=1) is None


def test_surplus_holds_a_raise_until_the_car_reports_the_last_change():
    now = datetime.now(timezone.utc)
    params = {"voltage": 240, "phases": 1}
    changed = now - timedelta(seconds=8)
    before = _Hass(_ble_charging_states("teslable", 15, at=changed - timedelta(seconds=1)))
    after = _Hass(_ble_charging_states("teslable", 24, at=changed + timedelta(seconds=6)))
    state = {"_ev_rate_changed_at": changed}
    assert actions._ble_reading_predates_ev_rate_change(before, state, "teslable", params)
    assert not actions._ble_reading_predates_ev_rate_change(after, state, "teslable", params)
    # No car meter, or the hold limit passed: behave as before.
    assert not actions._ble_reading_predates_ev_rate_change(before, state, "", params)
    old = {"_ev_rate_changed_at": now - timedelta(seconds=50)}
    assert not actions._ble_reading_predates_ev_rate_change(before, old, "teslable", params)


@pytest.mark.parametrize(
    ("current_amps", "ev_kw", "sampled_ev_kw", "grid_w", "battery_w", "measured_after", "expected"),
    [
        # Ticket 231, 2026-12-22 15:31:31 and 15:32:36: the car's own meter had
        # the new rate, the site reading was measured before it. 9.2 kW of
        # solar read as 13.8 kW and 12.4 kW of surplus, and both went to 16 A.
        (12, 8.82, 0.87, -6614, -1050, -0.7, []),
        (11, 8.09, 3.60, -3661, -1170, -2.5, []),
        # A site reading taken once the car settled may raise it again.
        (5, 3.60, 3.60, -3661, -1170, 16, [11]),
        # No measurement time: unchanged behaviour.
        (5, 3.60, 3.60, -3661, -1170, None, [11]),
        # A cut is never held.
        (16, 11.60, 11.60, 0, 3080, -2, [11]),
    ],
)
def test_surplus_holds_a_raise_until_the_site_reading_includes_the_last_change(
    monkeypatch, current_amps, ev_kw, sampled_ev_kw, grid_w, battery_w,
    measured_after, expected,
):
    vin = "5YJ3E1EA1JF000001"
    charging_entity = "sensor.test_vehicle_charging"
    hass = _Hass([_State(charging_entity, "charging")])
    changed = datetime.now(timezone.utc) - timedelta(seconds=20)
    state = _solar_surplus_state(current_amps=current_amps)
    state["_ev_rate_changed_at"] = changed
    state["params"].update(
        owner_mode="smart_schedule_solar_surplus", vehicle_vin=vin,
        voltage=240, phases=3, min_charge_amps=5, max_charge_amps=16,
        household_buffer_kw=0.5, tesla_charging_state_entity=charging_entity,
    )
    monkeypatch.setitem(actions._dynamic_ev_state, "entry-1", {vin: state})
    live = {
        "battery_soc": 96, "battery_power": battery_w, "grid_power": grid_w,
        "solar_power": 9200, "ev_power": sampled_ev_kw * 1000,
        "ev_power_at_site_sample": sampled_ev_kw * 1000,
    }
    if measured_after is not None:
        live["site_measured_at"] = changed + timedelta(seconds=measured_after)
    calls = _install_solar_surplus_runtime_stubs(monkeypatch, live)
    monkeypatch.setattr(actions, "_get_observed_ev_power_reading_kw",
                        AsyncMock(return_value=(ev_kw, True)))
    monkeypatch.setattr(actions, "_ev_can_take_power", lambda *a, **k: True)
    monkeypatch.setattr(actions, "_refresh_dynamic_tesla_charger_capability",
                        AsyncMock(return_value=True))
    _set_external_policy(hass, vin, "override")

    asyncio.run(actions._dynamic_ev_update_surplus(hass, _Entry(), "entry-1", vin))

    assert calls == expected


def test_ble_measured_power_uses_the_cars_phases_not_the_homes():
    from power_sync.tesla_ble import get_tesla_ble_measured_charge_power

    now = datetime.now(timezone.utc)
    states = _ble_charging_states("teslable", 16, at=now, voltage=230)
    # A three-phase home without the car's own phase count: keep the existing
    # reading instead of tripling a single-phase car.
    assert get_tesla_ble_measured_charge_power(
        _Hass(states), "teslable", default_voltage=230, phases=3) is None
    single = _Hass(states + [_State("sensor.teslable_charger_phases", "1", last_updated=now)])
    kw, _ = get_tesla_ble_measured_charge_power(single, "teslable", default_voltage=230, phases=3)
    assert kw == pytest.approx(3.68)
    three = _Hass(states + [_State("sensor.teslable_charger_phases", "3", last_updated=now)])
    kw, _ = get_tesla_ble_measured_charge_power(three, "teslable", default_voltage=230, phases=3)
    assert kw == pytest.approx(11.04)


def test_direct_surplus_never_turns_a_cars_stand_in_draw_into_solar():
    # Owner site 2026-12-08 9:23 PM: no solar, 1.1 kW home load, and a 1.9 kW
    # commanded stand-in for a car that was not drawing. The household load
    # went negative and read as 0.5 kW of "solar" after the 0.3 kW buffer.
    live = {"solar_power": 0, "grid_power": 0, "battery_power": 1100, "load_power": 1100}
    config = {"surplus_calculation": "direct", "household_buffer_kw": 0.3}
    assert actions._calculate_solar_surplus(live, 1.92, config) == 0
    # A car really drawing inside the load still has its share added back.
    sunny = {"solar_power": 5000, "grid_power": 0, "battery_power": 0, "load_power": 4000}
    assert actions._calculate_solar_surplus(sunny, 1.92, config) == pytest.approx(2.62)


@pytest.mark.parametrize("amps,skew,expected", [
    (2, 0, None),     # a few amps against a whole-kW reading
    (16, 120, None),  # readings from different moments
    (16, 0, 1),
])
def test_phase_guess_needs_comparable_current_and_power(amps, skew, expected):
    now = datetime.now(timezone.utc)
    kw = amps * 240 / 1000 if expected == 1 else 1.1
    hass = _Hass([
        _State("sensor.tessy_charger_current", str(amps), {"unit_of_measurement": "A"},
               last_updated=now - timedelta(seconds=skew)),
        _State("sensor.tessy_charger_power", str(kw), {"unit_of_measurement": "kW"}, last_updated=now),
        _State("sensor.tessy_charger_voltage", "240", {"unit_of_measurement": "V"}, last_updated=now),
    ])
    result = actions._tesla_source_capability(hass, [
        "sensor.tessy_charger_current", "sensor.tessy_charger_power", "sensor.tessy_charger_voltage",
    ])
    assert result["phases"] == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("EV reached target 80%", "Betty reached target 80%"),
        ("EV SOC unavailable", "Betty SOC unavailable"),
        ("Outside schedule (00:00-01:00)", "Betty Outside schedule (00:00-01:00)"),
        ("EVSE fault", "Betty EVSE fault"),
        (None, "Betty stopped"),
    ],
)
def test_stop_push_names_the_car_without_repeating_ev(reason, expected):
    """Ticket 231: the stop push said "Betty EV reached target 80%"."""
    assert actions._vehicle_stop_push_message("Betty", reason) == expected


def test_dynamic_stop_push_drops_redundant_ev_prefix(monkeypatch):
    """The Smart Schedule target stop push reads "Betty reached target 80%"."""
    vehicle_id = "5YJTEST00000000A2"
    pushes: list[str] = []
    hass = _Hass([])
    hass.bus = SimpleNamespace(async_fire=lambda name, data: None)

    async def physical_stop(*_args, **_kwargs):
        return True

    async def push(_hass, _title, message, *, notification_type):
        assert notification_type == "ev_charge_stopped"
        pushes.append(message)

    monkeypatch.setattr(actions, "_action_stop_ev_charging", physical_stop)
    monkeypatch.setattr(actions, "_send_expo_push", push)
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state["entry-1"] = {
        vehicle_id: {
            "active": True,
            "cancel_timer": lambda: None,
            "params": {
                "owner_mode": "scheduled",
                "dynamic_mode": "battery_target",
                "charger_type": "tesla",
                "vehicle_vin": vehicle_id,
                "vehicle_name": "Betty",
                "notify_on_complete": True,
            },
        }
    }

    assert asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            _Entry(),
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "stop_reason": "EV reached target 80%",
            },
        )
    ) is True
    assert pushes == ["Betty reached target 80%"]


# Discord #245: Smart Schedule planned 4 kW of solar for the car and none for
# the home battery (84%), but in self-consumption the battery took the 6.4 kW
# of spare solar, so live control counted that charge against the car and
# reported "Surplus: 0.0kW" while the plan showed the car charging.
_TICKET_245_LIVE = {
    "battery_soc": 84,
    "grid_power": 18,
    "battery_power": -6353,
    "solar_power": 7787,
    "load_power": 963,
}


@pytest.mark.parametrize(
    "config",
    [
        {"surplus_calculation": "direct"},
        {
            "surplus_calculation": "grid_based",
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 10.0,
        },
        {
            "surplus_calculation": "direct",
            "allow_parallel_charging": True,
            "max_battery_charge_rate_kw": 10.0,
        },
    ],
)
def test_smart_schedule_plan_without_battery_charge_releases_battery_solar(config):
    config = {"household_buffer_kw": 0.5, "min_battery_soc": 0, **config}

    # Without an optimizer allocation the battery keeps its share as before.
    assert actions._calculate_solar_surplus(dict(_TICKET_245_LIVE), 0.0, config) == 0

    # A plan that also charges the battery withholds only its 3 kW share.
    assert actions._calculate_solar_surplus(
        dict(_TICKET_245_LIVE), 0.0, config, planned_battery_charge_kw=3.0,
    ) == pytest.approx(
        7.787 - 0.963 - 0.018 - 3.0 - 0.5
        if config["surplus_calculation"] == "direct"
        else -0.018 + 6.353 - 3.0 - 0.5
    )
    released = actions._calculate_solar_surplus(
        dict(_TICKET_245_LIVE), 0.0, config, planned_battery_charge_kw=0.0,
    )
    if config["surplus_calculation"] == "direct":
        # Only the 0.018 kW the grid supplies stays withheld.
        assert released == pytest.approx(7.787 - 0.963 - 0.018 - 0.5)
    else:
        assert released == pytest.approx(-0.018 + 6.353 - 0.5)


# Discord #245 retest on 2.12.2118 (10:07 AEDT): the plan gave the slot
# 0.69 kW of battery charge and 2.53 kW for the car, but with the battery
# taking 4.0 kW of self-consumption solar live control still withheld all of
# it and reported "Surplus: 0.0kW", because only a zero battery plan released
# anything.
_TICKET_245_RETEST = {
    "battery_soc": 36,
    "grid_power": 0,
    "battery_power": -4000,
    "solar_power": 4500,
    "load_power": 300,
}


@pytest.mark.parametrize(
    ("config", "expected_kw"),
    [
        ({"surplus_calculation": "direct"}, 4.5 - 0.3 - 0.6934 - 0.5),
        (
            {
                "surplus_calculation": "direct",
                "allow_parallel_charging": True,
                "max_battery_charge_rate_kw": 10.0,
            },
            4.5 - 0.3 - 0.6934 - 0.5,
        ),
        (
            {
                "surplus_calculation": "grid_based",
                "allow_parallel_charging": True,
                "max_battery_charge_rate_kw": 10.0,
            },
            4.0 - 0.6934 - 0.5,
        ),
    ],
)
def test_smart_schedule_plan_withholds_only_planned_battery_share(config, expected_kw):
    config = {"household_buffer_kw": 0.5, "min_battery_soc": 0, **config}

    assert actions._calculate_solar_surplus(dict(_TICKET_245_RETEST), 0.0, config) == 0
    assert actions._calculate_solar_surplus(
        dict(_TICKET_245_RETEST), 0.0, config, planned_battery_charge_kw=0.6934,
    ) == pytest.approx(expected_kw)


def test_plan_battery_share_never_withholds_more_than_settings():
    """A plan larger than the setting's reserve does not lower the surplus."""
    live = dict(_TICKET_245_RETEST)
    config = {"surplus_calculation": "grid_based", "household_buffer_kw": 0.5,
              "min_battery_soc": 0}
    without_plan = actions._calculate_solar_surplus(dict(live), 0.0, config)
    assert without_plan == pytest.approx(4.0 - 0.5)
    assert actions._calculate_solar_surplus(
        dict(live), 0.0, config, planned_battery_charge_kw=3.0,
    ) == pytest.approx(without_plan)
    # Direct: a battery plan above the measured charge withholds it all, as before.
    config["surplus_calculation"] = "direct"
    assert actions._calculate_solar_surplus(
        dict(live), 0.0, config, planned_battery_charge_kw=6.0,
    ) == actions._calculate_solar_surplus(dict(live), 0.0, config) == 0


@pytest.mark.parametrize("method", ["direct", "grid_based"])
def test_plan_battery_share_kept_below_min_soc_before_battery_draws(method):
    """Below the minimum the plan's share stays reserved even if idle."""
    live = {"battery_soc": 10, "battery_power": 0, "grid_power": -3000,
            "solar_power": 3300, "load_power": 300}
    config = {"surplus_calculation": method, "household_buffer_kw": 0.5,
              "min_battery_soc": 20, "allow_parallel_charging": True,
              "max_battery_charge_rate_kw": 5.0}
    assert actions._calculate_solar_surplus(dict(live), 0.0, config) == 0
    assert actions._calculate_solar_surplus(
        dict(live), 0.0, config, planned_battery_charge_kw=2.0,
    ) == pytest.approx(3.0 - 2.0 - 0.5)


def test_plan_battery_share_keeps_grid_fed_charge_withheld():
    # 5 kW solar + 1 kW import = 1 kW home + 5 kW battery charge.
    live = {"battery_soc": 50, "battery_power": -5000, "grid_power": 1000,
            "solar_power": 5000, "load_power": 1000}
    config = {"surplus_calculation": "direct", "household_buffer_kw": 0.0,
              "min_battery_soc": 0}
    # Withheld: 1 kW grid-fed + 1 kW planned share of the 4 kW solar-fed charge.
    assert actions._calculate_solar_surplus(
        dict(live), 0.0, config, planned_battery_charge_kw=1.0,
    ) == pytest.approx(5.0 - 1.0 - 2.0)


def test_plan_released_battery_solar_still_excludes_battery_discharge():
    """Releasing the battery's charge never turns battery output into solar."""
    live = {"battery_soc": 84, "battery_power": 2000, "grid_power": -6000,
            "solar_power": 5000, "load_power": 1000}
    for method in ("grid_based", "direct"):
        config = {"surplus_calculation": method, "household_buffer_kw": 0.5,
                  "min_battery_soc": 0}
        assert actions._calculate_solar_surplus(
            dict(live), 0.0, config, planned_battery_charge_kw=0.0,
        ) == pytest.approx(5.0 - 1.0 - 0.5)


def test_plan_released_battery_solar_never_releases_grid_charging():
    """A battery charging from the grid despite the plan is not solar."""
    live = {"battery_soc": 84, "battery_power": -5000, "grid_power": 3000,
            "solar_power": 3000, "load_power": 1000}
    config = {"surplus_calculation": "direct", "household_buffer_kw": 0.5,
              "min_battery_soc": 0}
    assert actions._calculate_solar_surplus(
        dict(live), 0.0, config, planned_battery_charge_kw=0.0,
    ) == 0


@pytest.mark.parametrize(
    ("owner_mode", "planned_ev_kw", "expected_battery_kw"),
    [
        ("smart_schedule_solar_surplus", 3.9664, 0.0),
        ("smart_schedule_solar_surplus", None, None),
        ("smart_schedule_solar_surplus", 0.0, None),
        ("solar_surplus", 3.9664, None),
    ],
)
def test_smart_schedule_solar_update_passes_planned_battery_charge(
    monkeypatch, owner_mode, planned_ev_kw, expected_battery_kw,
):
    loadpoint = "generic_ev"
    seen: list = []

    def record_surplus(*args, **kwargs):
        seen.append(kwargs.get("planned_battery_charge_kw", "missing"))
        return 0.0

    async def keep_session(*args, **kwargs):
        return False

    async def live_status(*args, **kwargs):
        return {**_TICKET_245_LIVE, "ev_power": 0}

    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", keep_session)
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", keep_session)
    monkeypatch.setattr(actions, "_get_tesla_live_status", live_status)
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *a: 11.8)
    monkeypatch.setattr(actions, "_set_vehicle_amps", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_calculate_solar_surplus", record_surplus)
    monkeypatch.setattr(actions, "_optimizer_planned_battery_charge_kw", lambda *a: 0.0)
    monkeypatch.setattr(
        actions, "_optimizer_planned_ev_charge_kw", lambda *a, **k: planned_ev_kw
    )
    state = {
        "active": True,
        "current_amps": 0,
        "target_amps": 0,
        "params": {
            "vehicle_vin": loadpoint,
            "vehicle_id": loadpoint,
            "dynamic_mode": "solar_surplus",
            "owner_mode": owner_mode,
            "charger_type": "generic",
            "charger_amps_entity": "number.charger_maximum_current",
            "min_charge_amps": 6,
            "max_charge_amps": 32,
            "voltage": 230,
            "phases": 1,
            "min_battery_soc": 0,
            "pause_below_soc": 0,
            "surplus_calculation": "direct",
        },
    }
    monkeypatch.setattr(actions, "_dynamic_ev_state", {"entry-1": {loadpoint: state}})

    asyncio.run(actions._dynamic_ev_update(_Hass([]), _Entry(), "entry-1", loadpoint))

    assert seen and seen[0] == expected_battery_kw


def test_ble_rate_waits_for_a_woken_car_reading_then_retries_admission(monkeypatch):
    """Live 2026-12-22: TESSY's 04:20 safe-rate pre-set after a BLE wake was
    refused with "no fresh charge-current reading", fell to Teslemetry (out of
    credits) and the 05:00 charge never started. Rate now waits for the woken
    car's first BLE reading and asks admission once more, as Start does."""
    now = datetime.now(timezone.utc)
    hass = _Hass([
        _State("number.car_charging_amps", "1", {"min": 0, "max": 32}),
        _State("sensor.car_charging_state", "Stopped", last_updated=now),
        _State("sensor.car_charge_current", "0", {"unit_of_measurement": "A"}, last_updated=now),
    ])

    async def no_wake(*_args, **_kwargs):
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", no_wake)

    async def prepared(*_args, charge_binding_holder=None, **_kwargs):
        if charge_binding_holder is not None:
            charge_binding_holder[:] = [(("sensor.car_charging_state", ()),)]
        return True

    monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepared)

    async def not_satisfied(*_args, **_kwargs):
        return False

    monkeypatch.setattr(actions, "_tesla_ble_native_current_satisfied", not_satisfied)
    monkeypatch.setattr(actions, "_tesla_ble_bridge_current_satisfied", lambda *_a, **_k: False)

    async def scope_ok(*_args, **_kwargs):
        return True

    monkeypatch.setattr(actions, "_tesla_ble_scope_current", scope_ok)
    calls = []
    reasons = ["no fresh charge-current reading from number.car_charging_amps", "another refusal"]

    async def prepare(*_args, **_kwargs):
        calls.append("prepare")
        return False

    monkeypatch.setattr(actions, "prepare_ev_submission", prepare)
    monkeypatch.setattr(actions, "last_ev_submission_refusal", lambda: reasons[len(calls) - 1])

    async def fresh_reading(*_args, **_kwargs):
        calls.append("wait")
        return True

    monkeypatch.setattr(actions, "_await_fresh_ble_charge_setting", fresh_reading)
    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 16)) is False
    assert calls == ["prepare", "wait", "prepare"]
    assert not any(domain == "number" for domain, _service, _data in hass.services.calls)

    # Any other refusal is final: no wait and no second admission.
    calls.clear()
    reasons[:] = ["Waiting for shared site charging headroom"]
    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 16)) is False
    assert calls == ["prepare"]


def test_untracked_stop_that_names_no_car_reports_failure(monkeypatch, caplog):
    """Ticket #480: "Stopped" was logged although no car received a Stop."""
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_stop_ev_charging", stop)
    entry = _Entry()
    params = {"charger_type": "tesla", "vehicle_vin": None, "vehicle_id": None}
    outcome: dict = {}

    assert asyncio.run(actions._action_stop_ev_charging_dynamic(
        _Hass([]), entry, {**params, "stop_untracked": True, "_stop_outcome": outcome},
    )) is False
    assert "No Stop was sent" in caplog.text
    assert outcome == {"no_target": True}
    # Ending tracked sessions when there are none stays a harmless no-op.
    assert asyncio.run(actions._action_stop_ev_charging_dynamic(
        _Hass([]), entry, dict(params),
    )) is True
    stop.assert_not_awaited()


def _change_only_bridge_hass(*, charging="Charging", current="32", setting="32", voltage_age=20):
    """A bridge with no receipt sensors that publishes only changed values (#480)."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=30)

    def state(entity_id, value, attributes=None, changed=old):
        return _State(entity_id, value, attributes, last_changed=changed)

    hass = _Hass([
        state("switch.car_charger", "on"),
        state("number.car_charging_amps", setting, {"min": 0, "max": 32}),
        state("sensor.car_charging", charging),
        state("sensor.car_charger_current", current, {"unit_of_measurement": "A"}),
        state("sensor.car_charger_power", "7", {"unit_of_measurement": "kW"}),
        state("binary_sensor.car_asleep", "off"),
        state("sensor.car_charger_voltage", "241", {"unit_of_measurement": "V"},
              now - timedelta(seconds=voltage_age)),
    ])
    _add_ble_charge_registry(hass)
    anchor = hass.entity_registry.entities["switch.car_charger"]
    hass.entity_registry.entities["sensor.car_charger_voltage"] = SimpleNamespace(
        entity_id="sensor.car_charger_voltage", platform=anchor.platform,
        config_entry_id=anchor.config_entry_id, device_id=anchor.device_id,
        unique_id="sensor.car_charger_voltage", disabled_by=None,
    )
    return hass


def _change_only_bridge_fresh(hass):
    return actions._tesla_ble_has_fresh_charge_snapshot(
        hass, "car", target_entity="switch.car_charger")


def test_change_only_bridge_steady_charge_is_a_live_session():
    assert _change_only_bridge_fresh(_change_only_bridge_hass()) is True


@pytest.mark.parametrize("case", [
    "quiet", "stopped", "asleep", "other_device", "repeated", "receipts", "no_target",
])
def test_change_only_bridge_without_a_new_reply_stays_unproven(case):
    hass = _change_only_bridge_hass(
        charging="Stopped" if case == "stopped" else "Charging",
        voltage_age=600 if case in ("quiet", "repeated") else 20,
    )
    if case == "asleep":
        hass.states.get("binary_sensor.car_asleep").state = "on"
    elif case == "other_device":
        hass.entity_registry.entities["sensor.car_charger_voltage"].device_id = "other"
    elif case == "repeated":
        # Home Assistant saw the same value again; nothing changed.
        hass.states.get("sensor.car_charger_voltage").last_reported = datetime.now(timezone.utc)
    elif case == "receipts":
        hass.states._states["sensor.car_charging_received"] = _State(
            "sensor.car_charging_received",
            (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat())
    if case == "no_target":
        assert actions._tesla_ble_has_fresh_charge_snapshot(hass, "car") is False
    else:
        assert _change_only_bridge_fresh(hass) is False


def _no_ble_waits(monkeypatch):
    monkeypatch.setattr(actions, "_TESLA_BLE_SESSION_PROBE_SECONDS", 0)
    monkeypatch.setattr(actions, "_wake_tesla_ble", AsyncMock(return_value=True))


def test_change_only_bridge_does_not_resend_the_rate_the_car_uses(monkeypatch):
    _no_ble_waits(monkeypatch)
    hass = _change_only_bridge_hass()

    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 32)) is True
    assert hass.services.calls == []


@pytest.mark.parametrize("case", [
    "new_request", "drawing_less", "quiet", "replayed", "reply_before_setting",
])
def test_change_only_bridge_setting_needs_the_cars_own_reply(case):
    hass = _change_only_bridge_hass(
        current="16" if case == "drawing_less" else "32",
        voltage_age=600 if case == "quiet" else 20,
    )
    if case == "new_request":
        # The number shows a request before the car accepts it.
        hass.states.get("number.car_charging_amps").last_changed = datetime.now(timezone.utc)
    elif case in ("replayed", "reply_before_setting"):
        at = datetime.now(timezone.utc) - timedelta(seconds=50)
        hass.states.get("number.car_charging_amps").last_changed = at
        hass.states.get("sensor.car_charger_voltage").last_changed = (
            at if case == "replayed" else at - timedelta(seconds=10))
    assert actions._tesla_ble_bridge_current_satisfied(
        hass, "car", "number.car_charging_amps", 32) is False


def test_change_only_bridge_sends_a_new_rate_during_a_steady_charge(monkeypatch):
    _no_ble_waits(monkeypatch)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    hass = _change_only_bridge_hass()

    async def write(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        state = hass.states.get(data["entity_id"])
        state.state = str(data["value"])
        state.last_changed = state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = write
    assert asyncio.run(actions._set_ev_charging_amps_ble(hass, "car", 29)) is True
    assert hass.services.calls == [
        ("number", "set_value", {"entity_id": "number.car_charging_amps", "value": 29})]


def test_change_only_bridge_sends_stop_during_a_steady_charge(monkeypatch):
    _no_ble_waits(monkeypatch)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    hass = _change_only_bridge_hass()

    async def stop(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        state = hass.states.get("sensor.car_charging")
        state.state = "Stopped"
        state.last_changed = state.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = stop
    assert asyncio.run(actions._stop_ev_charging_ble(hass, "car")) is True
    assert ("switch", "turn_off", {"entity_id": "switch.car_charger"}) in hass.services.calls


@pytest.mark.parametrize("current,reply,confirmed", [
    ("32", True, True), ("32", False, False), ("0", True, False),
])
def test_change_only_bridge_confirms_start_of_a_car_already_charging(
    monkeypatch, current, reply, confirmed
):
    _no_ble_waits(monkeypatch)
    monkeypatch.setattr(actions, "_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS", 0)
    hass = _change_only_bridge_hass(current=current)

    async def start(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        if reply:
            voltage = hass.states.get("sensor.car_charger_voltage")
            voltage.state = "242"
            voltage.last_changed = voltage.last_updated = datetime.now(timezone.utc)

    hass.services.async_call = start
    result = asyncio.run(actions._start_ev_charging_ble(hass, "car"))
    assert result is (True if confirmed else None)


@pytest.mark.parametrize("reply,provider,expected", [
    (True, actions.EV_PROVIDER_TESLA_BLE, True),
    (False, actions.EV_PROVIDER_TESLA_BLE, False),
    (True, "fleet_api", False),
])
def test_change_only_bridge_recovered_start_sees_the_steady_charge(
    monkeypatch, reply, provider, expected
):
    hass = _change_only_bridge_hass(voltage_age=5 if reply else 600)
    monkeypatch.setattr(actions, "_tesla_start_confirmation_entity_ids", lambda *_a: [
        "sensor.car_charging", "sensor.car_charger_current"])
    entry = SimpleNamespace(
        entry_id="entry-1", data={}, options={actions.CONF_EV_PROVIDER: provider})
    params = {}
    baseline = actions._tesla_physical_charging_snapshot(hass, entry, "ble_car", params)

    confirmed, _evidence = asyncio.run(actions._wait_for_tesla_physical_start(
        hass, entry, "ble_car", params, baseline,
        datetime.now(timezone.utc) - timedelta(seconds=30), timeout_seconds=0))

    assert confirmed is expected


def _change_only_idle_bridge(*, asleep="off", present="on", charging="Stopped", amps="16", extra=()):
    """The multi-car firmware from Discord #480: values are sent only on change."""
    old = datetime.now(timezone.utc) - timedelta(hours=5)
    return _Hass([
        _State("switch.car_charger", "off", last_changed=old),
        _State("number.car_charging_amps", amps, {"min": 1, "max": 32}, last_changed=old),
        _State("button.car_wake_up", "unknown", last_changed=old),
        _State("button.car_force_data_update", "unknown", last_changed=old),
        _State("binary_sensor.car_asleep", asleep, last_changed=old),
        _State("binary_sensor.car_present", present, last_changed=old),
        _State("sensor.car_charging", charging, last_changed=old),
        _State("sensor.car_charger_current", "0", {"unit_of_measurement": "A"}, last_changed=old),
        _State("sensor.car_charger_power", "0", {"unit_of_measurement": "kW"}, last_changed=old),
        *(_State(item, "on", last_changed=old) for item in extra),
    ])


def _fake_ble_clock(monkeypatch, on_advance=None):
    elapsed = [0.0]

    async def advance(seconds):
        elapsed[0] += seconds
        if on_advance is not None:
            on_advance(elapsed[0])

    monkeypatch.setattr(actions.asyncio, "get_running_loop",
                        lambda: SimpleNamespace(time=lambda: elapsed[0]))
    monkeypatch.setattr(actions.asyncio, "sleep", advance)
    return elapsed


def test_ble_wake_accepts_an_awake_car_whose_bridge_reports_only_changes(monkeypatch):
    """Snoopy was awake for five hours, yet Wake timed out after 120 s (#480)."""
    hass = _change_only_idle_bridge()
    elapsed = _fake_ble_clock(monkeypatch)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is True
    # Longer than one 60 s turn on the shared link, shorter than the timeout.
    assert 60 < elapsed[0] < 100
    assert hass.services.calls == [("button", "press", {"entity_id": "button.car_wake_up"})]


@pytest.mark.parametrize("case", ["asleep", "away", "connection_sensor", "falls_asleep", "other_device"])
def test_ble_wake_still_times_out_without_that_evidence(monkeypatch, case):
    hass = _change_only_idle_bridge(
        asleep="on" if case == "asleep" else "off",
        present="off" if case == "away" else "on",
        extra=("binary_sensor.car_ble_status",) if case == "connection_sensor" else (),
    )
    if case == "other_device":
        hass.entity_registry.entities["binary_sensor.car_present"].device_id = "other-car"

    def on_advance(now):
        if case == "falls_asleep" and now >= 62:
            hass.states.get("binary_sensor.car_asleep").state = "on"

    elapsed = _fake_ble_clock(monkeypatch, on_advance)

    assert asyncio.run(actions._wake_tesla_ble(hass, "car")) is False
    assert elapsed[0] == 120


def _run_change_only(monkeypatch, hass, command):
    original = hass.services.async_call

    async def call(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        now = datetime.now(timezone.utc)
        if domain == "switch" and service == "turn_on":
            for entity_id, value in (("sensor.car_charging", "Charging"),
                                     ("sensor.car_charger_current", "16")):
                state = hass.states.get(entity_id)
                state.state, state.last_changed, state.last_updated = value, now, now

    hass.services.async_call = call
    monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=True))
    _fake_ble_clock(monkeypatch)
    return asyncio.run(command())


def test_ble_start_reaches_an_awake_idle_car_whose_bridge_reports_only_changes(monkeypatch):
    hass = _change_only_idle_bridge()

    assert _run_change_only(monkeypatch, hass, lambda: actions._start_ev_charging_ble(hass, "car")) is True
    assert ("switch", "turn_on", {"entity_id": "switch.car_charger"}) in hass.services.calls


@pytest.mark.parametrize("bridge", [{"charging": "Complete"}, {"charging": "Disconnected"}, {"present": "off"}])
def test_ble_start_is_not_sent_without_an_idle_plugged_in_car(monkeypatch, bridge):
    hass = _change_only_idle_bridge(**bridge)

    assert _run_change_only(monkeypatch, hass, lambda: actions._start_ev_charging_ble(hass, "car")) is False
    assert not any(domain == "switch" for domain, _service, _data in hass.services.calls)


def test_ble_stop_is_not_sent_on_an_unchanged_idle_reading(monkeypatch):
    """That Stop could not be confirmed and would hold the car again."""
    hass = _change_only_idle_bridge()

    assert _run_change_only(monkeypatch, hass, lambda: actions._stop_ev_charging_ble(hass, "car")) is False
    assert not any(domain == "switch" for domain, _service, _data in hass.services.calls)


def test_ble_rate_an_idle_car_already_has_is_not_resent(monkeypatch):
    hass = _change_only_idle_bridge(amps="16")

    assert _run_change_only(
        monkeypatch, hass, lambda: actions._set_ev_charging_amps_ble(hass, "car", 16)) is True
    assert hass.services.calls == []


class _FakeEvac:
    """An EVAC with a car on it that draws whenever the charger is enabled."""

    def __init__(self, *, charging=True, connected=True, obeys=True):
        self.charging, self.connected, self.obeys = charging, connected, obeys
        self.commands: list[str] = []
        self.reads = 0

    async def read_state(self):
        self.reads += 1
        return SimpleNamespace(
            is_connected=self.connected,
            is_charging=self.charging,
            power_kw=6.9 if self.charging else 0.0,
            raw_state=0x05 if self.charging else 0x02 if self.connected else 0x01,
        )

    async def stop_charging(self):
        self.commands.append("stop")
        if self.obeys:
            self.charging = False
        return True

    async def start_charging(self, amps=None):
        self.commands.append("start")
        self.charging = True
        return True

    async def disconnect(self):
        return None


def _backup_stop_setup(monkeypatch, *, evac=None, link="off", prefixes="car",
                       enabled=True, charger_type="evac"):
    # Load only the planner, not the whole optimizer package.
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(ROOT / "optimization")]
    monkeypatch.setitem(sys.modules, "power_sync.optimization", optimization)
    importlib.import_module("power_sync.automations.ev_charging_planner")
    backup = importlib.import_module("power_sync.sigenergy_backup_stop")
    evac = evac or _FakeEvac()
    saved: dict[str, object] = {}

    class _Store:
        def __init__(self, _hass, _version, key, **_kwargs):
            self.key = key

        async def async_load(self):
            return saved.get(self.key)

        async def async_save(self, data):
            saved[self.key] = data

    monkeypatch.setattr(sys.modules["homeassistant.helpers.storage"], "Store", _Store)
    monkeypatch.setattr(backup, "_controller", lambda _connection: evac)
    monkeypatch.setattr(backup, "_CONFIRM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(backup, "_EXCHANGE_SECONDS", 0.2)
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "ev_provider": actions.EV_PROVIDER_TESLA_BLE,
        "tesla_ble_entity_prefix": prefixes,
        "sigenergy_backup_stop_enabled": enabled,
        "sigenergy_charger_host": "192.0.2.10",
        "sigenergy_charger_slave_id": 2,
        "sigenergy_charger_type": charger_type,
    })
    hass = _Hass([
        state for prefix in prefixes.split(",") for state in (
            _State(f"switch.{prefix}_charger", "unavailable" if link == "off" else "off"),
            _State(f"binary_sensor.{prefix}_ble_status", link),
        )
    ])
    return backup, evac, entry, hass, saved


def _backup_params():
    return {"vehicle_vin": "ble_car", "vehicle_id": "ble_car", "stop_untracked": True}


def test_unreachable_tesla_charging_on_evac_is_detected_and_stopped(monkeypatch):
    """Live 2026-12-26: the car started on plug-in while its Bluetooth was down."""
    backup, evac, entry, hass, saved = _backup_stop_setup(monkeypatch)
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")

    async def scenario():
        assert await planner.get_ev_location(hass, entry, "ble_car") == "home"
        assert await planner.is_ev_plugged_in(hass, entry, "ble_car") is True
        assert await planner.is_ev_actively_charging(hass, entry, "ble_car") is True
        # The three questions share one Modbus read.
        assert evac.reads == 1
        assert await actions._action_stop_ev_charging(hass, entry, _backup_params()) is True
        assert await planner.is_ev_actively_charging(hass, entry, "ble_car") is False
        # A repeated Stop sees the held charger and sends nothing more.
        assert await actions._action_stop_ev_charging(hass, entry, _backup_params()) is True

    asyncio.run(scenario())
    assert evac.commands == ["stop"]
    assert saved[backup.store_key("entry-1")]["slave_id"] == 2


@pytest.mark.parametrize("kwargs", [
    {"enabled": False},
    {"link": "on"},
    {"prefixes": "car,other"},
    {"charger_type": "evdc"},
    {"evac": _FakeEvac(charging=False)},
], ids=["off", "reachable", "two-cars", "evdc", "not-charging"])
def test_backup_stop_leaves_the_charger_alone(monkeypatch, kwargs):
    _backup, evac, entry, hass, saved = _backup_stop_setup(monkeypatch, **kwargs)
    monkeypatch.setattr(actions, "_stop_ev_charging_ble", AsyncMock(return_value=False))

    result = asyncio.run(actions._action_stop_ev_charging(hass, entry, _backup_params()))

    assert not result
    assert evac.commands == []
    assert not any(saved.values())


def test_backup_stop_without_readback_is_not_reported_as_stopped(monkeypatch):
    backup, evac, entry, hass, saved = _backup_stop_setup(
        monkeypatch, evac=_FakeEvac(obeys=False))

    assert not asyncio.run(actions._action_stop_ev_charging(hass, entry, _backup_params()))
    assert evac.commands == ["stop"]
    # The command may still take effect, so it stays recorded for release.
    assert saved[backup.store_key("entry-1")]["host"] == "192.0.2.10"


def test_backup_stop_is_not_used_when_the_tesla_was_last_seen_away(monkeypatch):
    """The car on the charger is then somebody else's."""
    _backup, evac, entry, hass, _saved = _backup_stop_setup(monkeypatch)
    hass.data["power_sync"]["_ev_location_cache"] = {"ble_car": "not_home"}
    planner = sys.modules["power_sync.automations.ev_charging_planner"]

    assert asyncio.run(planner.is_ev_actively_charging(hass, entry, "ble_car")) is False
    assert asyncio.run(planner.get_ev_location(hass, entry, "ble_car")) == "not_home"
    assert (evac.reads, evac.commands) == (0, [])


@pytest.mark.parametrize("connected,admitted,expected", [
    (True, True, ["stop", "start", "car"]),
    (False, True, ["stop", "car"]),
    (True, False, ["stop"]),
], ids=["same-plug-in", "unplugged-since", "start-refused"])
def test_backup_stop_is_undone_only_as_the_car_start_is_sent(
    monkeypatch, connected, admitted, expected
):
    """The hold survives a restart and a turned-off setting, and is used once."""
    backup, evac, entry, hass, saved = _backup_stop_setup(monkeypatch)

    async def prepared(*_args, charge_binding_holder, **_kwargs):
        charge_binding_holder.append(())
        return True

    async def sent(*_args, **_kwargs):
        evac.commands.append("car")

    yes = AsyncMock(return_value=True)
    start = {"vehicle_vin": "ble_car", "vehicle_id": "ble_car", "_user_initiated": True}

    async def scenario():
        assert await actions._action_stop_ev_charging(hass, entry, _backup_params()) is True
        # Still unreachable: PowerSync must not start the car at the charger.
        assert not await actions._action_start_ev_charging(hass, entry, dict(start))
        assert evac.commands == ["stop"]

        hass.data.pop(backup._RUNTIME_KEY)
        entry.options["sigenergy_backup_stop_enabled"] = False
        hass.states._states["switch.car_charger"].state = "off"
        hass.states._states["binary_sensor.car_ble_status"].state = "on"
        evac.connected = connected
        monkeypatch.setattr(actions, "_tesla_ble_prepare_mutation", prepared)
        monkeypatch.setattr(actions, "_tesla_ble_scope_current", yes)
        monkeypatch.setattr(actions, "_tesla_ble_charge_data_binding", lambda *_a, **_k: ())
        monkeypatch.setattr(actions, "prepare_ev_submission", AsyncMock(return_value=admitted))
        monkeypatch.setattr(actions, "_tesla_call_service", sent)
        monkeypatch.setattr(actions, "_wait_for_ble_command_readback", yes)
        result = await actions._action_start_ev_charging(hass, entry, dict(start))
        assert bool(result) is admitted

    asyncio.run(scenario())
    assert evac.commands == expected
    assert bool(saved[backup.store_key("entry-1")]) is not admitted
