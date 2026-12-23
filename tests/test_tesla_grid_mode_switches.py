"""Tests for Tesla Powerwall on-grid/off-grid switch behavior."""

from __future__ import annotations

import asyncio
import ast
import importlib
import logging
import sys
import time
import types
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_components = sys.modules.setdefault(
    "homeassistant.components",
    types.ModuleType("homeassistant.components"),
)
_ha_switch = types.ModuleType("homeassistant.components.switch")


class _SwitchEntity:
    def __init__(self) -> None:
        self._remove_callbacks = []
        self.write_count = 0

    def async_on_remove(self, callback):
        if not hasattr(self, "_remove_callbacks"):
            self._remove_callbacks = []
        self._remove_callbacks.append(callback)

    def async_write_ha_state(self):
        if not hasattr(self, "write_count"):
            self.write_count = 0
        self.write_count += 1


class _SwitchEntityDescription:
    def __init__(self, **kwargs) -> None:
        self.__dict__.update(kwargs)


_ha_switch.SwitchEntity = _SwitchEntity
_ha_switch.SwitchEntityDescription = _SwitchEntityDescription
_ha_components.switch = _ha_switch
_ha_root.components = _ha_components
sys.modules["homeassistant.components.switch"] = _ha_switch

_ha_binary_sensor = types.ModuleType("homeassistant.components.binary_sensor")
_ha_binary_sensor.BinarySensorEntity = type("BinarySensorEntity", (), {})
_ha_binary_sensor.BinarySensorDeviceClass = types.SimpleNamespace(
    PROBLEM="problem",
    RUNNING="running",
    SAFETY="safety",
)
_ha_components.binary_sensor = _ha_binary_sensor
sys.modules["homeassistant.components.binary_sensor"] = _ha_binary_sensor

_ha_config_entries = types.ModuleType("homeassistant.config_entries")
_ha_config_entries.ConfigEntry = object
sys.modules["homeassistant.config_entries"] = _ha_config_entries

_ha_const = types.ModuleType("homeassistant.const")


class _EntityCategory:
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


_ha_const.EntityCategory = _EntityCategory
sys.modules["homeassistant.const"] = _ha_const

_ha_core = types.ModuleType("homeassistant.core")
_ha_core.HomeAssistant = object
_ha_core.callback = lambda func: func
sys.modules["homeassistant.core"] = _ha_core

_ha_exceptions = types.ModuleType("homeassistant.exceptions")
_ha_exceptions.HomeAssistantError = type("HomeAssistantError", (Exception,), {})
sys.modules["homeassistant.exceptions"] = _ha_exceptions

_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_registry = types.ModuleType("homeassistant.helpers.entity_registry")
_ha_registry.async_get = lambda hass: types.SimpleNamespace(async_get_entity_id=lambda *args: None)
_ha_helpers.entity_registry = _ha_registry
sys.modules["homeassistant.helpers.entity_registry"] = _ha_registry

_ha_dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
_ha_dispatcher.async_dispatcher_connect = lambda *args, **kwargs: lambda: None
_ha_dispatcher.async_dispatcher_send = lambda *args, **kwargs: None
sys.modules["homeassistant.helpers.dispatcher"] = _ha_dispatcher

_ha_entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
_ha_entity_platform.AddEntitiesCallback = object
sys.modules["homeassistant.helpers.entity_platform"] = _ha_entity_platform

_ha_event = types.ModuleType("homeassistant.helpers.event")
_ha_event.async_track_time_interval = lambda *args, **kwargs: lambda: None
sys.modules["homeassistant.helpers.event"] = _ha_event

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_ps_const = types.ModuleType("power_sync.const")
_ps_const.DOMAIN = "power_sync"
_ps_const.CONF_AUTO_SYNC_ENABLED = "auto_sync_enabled"
_ps_const.CONF_AUTO_UPDATE_ENABLED = "auto_update_enabled"
_ps_const.CONF_AUTO_UPDATE_TIME = "auto_update_time"
_ps_const.CONF_BATTERY_SYSTEM = "battery_system"
_ps_const.CONF_FORCE_CHARGE_DURATION = "force_charge_duration"
_ps_const.CONF_FORCE_DISCHARGE_DURATION = "force_discharge_duration"
_ps_const.DEFAULT_AUTO_UPDATE_TIME = "03:00"
_ps_const.CONF_ELECTRICITY_PROVIDER = "electricity_provider"
_ps_const.CONF_MONITORING_MODE = "monitoring_mode"
_ps_const.CONF_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"
_ps_const.CONF_OPTIMIZATION_BACKUP_RESERVE = "optimization_backup_reserve"
_ps_const.CONF_OPTIMIZATION_ENABLED = "optimization_enabled"
_ps_const.CONF_OPTIMIZATION_MANUAL_RESERVE = "optimization_manual_reserve"
_ps_const.CONF_OPTIMIZATION_PROVIDER = "optimization_provider"
_ps_const.CONF_OPTIMIZATION_DISABLE_IDLE = "optimization_disable_idle"
_ps_const.CONF_OPTIMIZATION_CONTROLLED_CALIBRATION = "optimization_controlled_calibration"
_ps_const.CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED = "optimization_spread_export_enabled"
_ps_const.CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED = "optimization_spread_import_enabled"
_ps_const.CONF_POWERWALL_LOCAL_PAIRED = "powerwall_local_paired"
_ps_const.CONF_SIGENERGY_STATION_ID = "sigenergy_station_id"
_ps_const.CONF_SUNGROW_CONNECTION_TYPE = "sungrow_connection_type"
_ps_const.CONF_TESLA_ENERGY_SITE_ID = "tesla_energy_site_id"
_ps_const.BATTERY_SYSTEM_TESLA = "tesla"
_ps_const.SUNGROW_CONNECTION_DIRECT = "direct"
_ps_const.SUNGROW_CONNECTION_IHOMEMANAGER = "ihomemanager"
_ps_const.OPT_PROVIDER_POWERSYNC = "powersync"
_ps_const.TARGET_EXPORT_POWER_BATTERY_SYSTEMS = {
    "goodwe", "sigenergy", "sungrow", "foxess",
    "alphaess", "solax", "fronius_reserva", "neovolt",
}
_ps_const.TARGET_CHARGE_POWER_BATTERY_SYSTEMS = {
    "sigenergy", "foxess", "alphaess", "solax", "fronius_reserva", "neovolt",
}
_ps_const.SWITCH_TYPE_AUTO_SYNC = "auto_sync"
_ps_const.SWITCH_TYPE_AUTO_UPDATE = "auto_update"
_ps_const.SWITCH_TYPE_FORCE_DISCHARGE = "force_discharge"
_ps_const.SWITCH_TYPE_FORCE_CHARGE = "force_charge"
_ps_const.SWITCH_TYPE_MONITORING_MODE = "monitoring_mode"
_ps_const.SWITCH_TYPE_AWAY_MODE = "away_mode"
_ps_const.SWITCH_TYPE_AMBER_FORECAST_CONFIDENCE = "amber_forecast_confidence"
_ps_const.SWITCH_TYPE_PROFIT_MAX_MODE = "profit_max_mode"
_ps_const.SWITCH_TYPE_COST_NEUTRAL = "cost_neutral"
_ps_const.SWITCH_TYPE_CHARGE_BY_TIME = "charge_by_time"
_ps_const.SWITCH_TYPE_OPTIMIZATION_DISABLE_IDLE = "optimization_disable_idle"
_ps_const.SWITCH_TYPE_CONTROLLED_CALIBRATION = "controlled_calibration"
_ps_const.SWITCH_TYPE_OPTIMIZATION_SPREAD_EXPORT = "optimization_spread_export"
_ps_const.SWITCH_TYPE_OPTIMIZATION_SPREAD_IMPORT = "optimization_spread_import"
_ps_const.SWITCH_TYPE_OPTIMIZATION_ENABLED = "optimization_enabled"
_ps_const.SWITCH_TYPE_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"
_ps_const.SERVICE_RESTORE_NORMAL = "restore_normal"
_ps_const.DEFAULT_DISCHARGE_DURATION = 60
_ps_const.ATTR_LAST_SYNC = "last_sync"
_ps_const.ATTR_SYNC_STATUS = "sync_status"
_ps_const.SENSOR_FAMILY_LP_OPTIMIZER = "lp_optimizer"
_ps_const.SENSOR_FAMILY_BATTERY = "battery"
_ps_const.SENSOR_FAMILY_CONTROLS = "controls"
_ps_const.SENSOR_FAMILY_EV_CHARGING = "ev_charging"
_ps_const.SENSOR_FAMILY_GRID_HOME = "grid_home"
_ps_const.TESLA_SITE_INFO_CONTROL_MAX_AGE_SECONDS = 30
_ps_const.TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS = 30
_ps_const.TESLA_CAPABILITY_WAIT_SECONDS = 30.0
_ps_const.POWERWALL_LOCAL_POLL_INTERVAL = 2
_ps_const.family_device_info = lambda entry_id, family: {
    "identifiers": {("power_sync", entry_id, family)}
}
_ps_const.powerwall_device_info = lambda entry_id: {
    "identifiers": {("power_sync", entry_id, "powerwall")}
}
_ps_const.supports_no_idle_mode_provider = lambda provider: False
sys.modules["power_sync.const"] = _ps_const

sys.modules.pop("power_sync.switch", None)
switch = importlib.import_module("power_sync.switch")
sys.modules.pop("power_sync.binary_sensor", None)
binary_sensor = importlib.import_module("power_sync.binary_sensor")


class _State:
    def __init__(self, state: str) -> None:
        self.state = state


class _States:
    def __init__(self) -> None:
        self._states = {}

    def get(self, entity_id: str):
        return self._states.get(entity_id)


class _Services:
    def __init__(self) -> None:
        self.calls = []

    async def async_call(self, domain, service, data, *, blocking=False):
        self.calls.append((domain, service, data, blocking))


class _ConfigEntries:
    def async_update_entry(self, entry, *, options=None, data=None):
        if options is not None:
            entry.options = options
        if data is not None:
            entry.data = data


class _Hass:
    def __init__(self, grid_status: str | None) -> None:
        self.states = _States()
        self.services = _Services()
        self.config_entries = _ConfigEntries()
        snap = types.SimpleNamespace(grid_status=grid_status)
        coord = types.SimpleNamespace(data=snap)
        self.data = {
            "power_sync": {
                "entry-1": {
                    "powerwall_local": {
                        "coordinator": coord,
                    }
                }
            }
        }


def _entry():
    return types.SimpleNamespace(entry_id="entry-1", data={}, options={})


def _switches(grid_status: str | None = "SystemGridConnected"):
    hass = _Hass(grid_status)
    entry = _entry()
    return (
        switch.OffGridSwitch(hass, entry),
        switch.OnGridSwitch(hass, entry),
        hass,
    )


def test_grid_mode_switches_are_mutually_exclusive_from_actual_state():
    for grid_status in ("Active", "SystemGridConnected"):
        off_grid, on_grid, _hass = _switches(grid_status)
        assert off_grid.is_on is False
        assert on_grid.is_on is True

    for grid_status in (
        "Inactive",
        "Islanded",
        "Off-Grid",
        "SystemIslandedActive",
    ):
        off_grid, on_grid, _hass = _switches(grid_status)
        assert off_grid.is_on is True
        assert on_grid.is_on is False


def test_grid_mode_switches_keep_non_terminal_states_unknown():
    for grid_status in (
        "SystemIslandedReady",
        "SystemTransitionToGrid",
        "SystemTransitionToIsland",
        "SystemMicroGridFaulted",
        "SystemWaitForUser",
        None,
        "",
        "unexpected-status",
    ):
        off_grid, on_grid, _hass = _switches(grid_status)

        assert off_grid.is_on is None
        assert on_grid.is_on is None


def test_powerwall_islanded_binary_sensor_keeps_non_terminal_states_unknown():
    for grid_status in ("Active", "SystemGridConnected"):
        hass = _Hass(grid_status)
        entity = binary_sensor.PowerwallLocalIslandedBinarySensor(hass, _entry())
        assert entity.is_on is False
    for grid_status in (
        "Inactive",
        "Islanded",
        "Off-Grid",
        "SystemIslandedActive",
    ):
        hass = _Hass(grid_status)
        entity = binary_sensor.PowerwallLocalIslandedBinarySensor(hass, _entry())
        assert entity.is_on is True
    for grid_status in (
        "SystemIslandedReady",
        "SystemTransitionToGrid",
        "SystemTransitionToIsland",
        "SystemMicroGridFaulted",
        "SystemWaitForUser",
        None,
        "",
        "unexpected-status",
    ):
        hass = _Hass(grid_status)
        hass.states._states["sensor.power_sync_grid_status"] = _State("Active")
        entity = binary_sensor.PowerwallLocalIslandedBinarySensor(hass, _entry())
        assert entity.is_on is None

    hass = _Hass(None)
    hass.data["power_sync"]["entry-1"]["powerwall_local"]["coordinator"].data = None
    entity = binary_sensor.PowerwallLocalIslandedBinarySensor(hass, _entry())
    hass.states._states["sensor.power_sync_grid_status"] = _State("SystemGridConnected")
    assert entity.is_on is False
    hass.states._states["sensor.power_sync_grid_status"] = _State("Off-Grid")
    assert entity.is_on is True
    hass.states._states["sensor.power_sync_grid_status"] = _State("unexpected-status")
    assert entity.is_on is None


def test_powerwall_islanded_binary_sensor_ignores_failed_local_snapshot():
    hass = _Hass("SystemIslandedActive")
    coordinator = hass.data["power_sync"]["entry-1"]["powerwall_local"][
        "coordinator"
    ]
    coordinator.last_update_success = False
    hass.states._states["sensor.power_sync_grid_status"] = _State(
        "SystemGridConnected"
    )

    entity = binary_sensor.PowerwallLocalIslandedBinarySensor(hass, _entry())

    assert entity.is_on is False


def test_calibration_binary_sensor_exposes_evidence_source():
    hass = _Hass("SystemGridConnected")
    entry_data = hass.data["power_sync"]["entry-1"]
    entry_data.update(
        {
            "calibration_suspected": True,
            "calibration_detected_at": "2026-08-14T19:54:21+10:00",
            "calibration_source": "local_alert",
            "calibration_sources": ["local_alert"],
        }
    )

    entity = binary_sensor.CalibrationActiveBinarySensor(hass, _entry())

    assert entity.is_on is True
    assert entity.extra_state_attributes == {
        "detected_at": "2026-08-14T19:54:21+10:00",
        "source": "local_alert",
        "sources": ["local_alert"],
    }


def test_off_grid_command_shares_pending_state_across_both_switches():
    off_grid, on_grid, hass = _switches("SystemGridConnected")

    asyncio.run(off_grid.async_turn_on())

    assert hass.services.calls == [
        ("power_sync", "powerwall_go_off_grid", {}, True),
    ]
    assert off_grid.is_on is True
    assert on_grid.is_on is False


def test_grid_mode_pending_state_does_not_mask_transition_telemetry():
    off_grid, on_grid, hass = _switches("SystemGridConnected")

    asyncio.run(off_grid.async_turn_on())
    coord = hass.data["power_sync"]["entry-1"]["powerwall_local"]["coordinator"]
    coord.data.grid_status = "SystemTransitionToIsland"

    assert off_grid.is_on is None
    assert on_grid.is_on is None


def test_on_grid_command_reconnects_and_shares_pending_state():
    off_grid, on_grid, hass = _switches("SystemIslandedActive")

    asyncio.run(on_grid.async_turn_on())

    assert hass.services.calls == [
        ("power_sync", "powerwall_reconnect_grid", {}, True),
    ]
    assert on_grid.is_on is True
    assert off_grid.is_on is False


@pytest.mark.parametrize("cloud_failed", [False, True])
def test_grid_charging_switch_prefers_fresh_local_readback(cloud_failed):
    hass = _Hass("SystemGridConnected")
    coord = hass.data["power_sync"]["entry-1"]["powerwall_local"]["coordinator"]
    coord.data.grid_charging_enabled = False
    coord.last_success_monotonic = time.monotonic()
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = types.SimpleNamespace(
        _site_info_fetch_failed=cloud_failed,
        _site_info_cache={
            "components": {
                "disallow_charge_from_grid_with_solar_installed": False
            }
        }
    )
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={"powerwall_local_paired": True},
        options={},
    )

    entity = switch.GridChargingSwitch(hass, entry)

    assert entity.is_on is False
    if not cloud_failed:
        coord.last_success_monotonic -= 31
        assert entity.is_on is True


def test_grid_charging_switch_uses_remembered_preference_when_field_is_absent():
    hass = _Hass("SystemGridConnected")
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = types.SimpleNamespace(
        _site_info_cache={
            "components": {"battery": True},
            "default_real_mode": "self_consumption",
        }
    )
    hass.data["power_sync"]["entry-1"]["tesla_grid_charging_preferences"] = {
        "site-1": False,
    }
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={
            "powerwall_local_paired": False,
            "tesla_energy_site_id": "site-1",
        },
        options={},
    )

    entity = switch.GridChargingSwitch(hass, entry)

    assert entity.is_on is False


def test_grid_charging_switch_keeps_unknown_when_field_and_preference_are_absent():
    hass = _Hass("SystemGridConnected")
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = types.SimpleNamespace(
        _site_info_cache={
            "components": {"battery": True},
            "default_real_mode": "self_consumption",
        }
    )
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={
            "powerwall_local_paired": False,
            "tesla_energy_site_id": "site-1",
        },
        options={},
    )

    entity = switch.GridChargingSwitch(hass, entry)

    assert entity.is_on is None


SITE_INFO_READER_METHODS = (
    "async_get_site_info", "_fresh_site_info_cache", "_site_info_retry_pending",
    "_async_fetch_site_info", "_latch_site_info_failure", "invalidate_site_info_cache",
)


def _cloud_permission_probe(*, cached, error, site_info=None):
    """Exercise the real Site Info reader through the switch without HA/network."""
    source = (ROOT / "coordinator.py").read_text()
    tree = ast.parse(source)
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef)
               and node.name == "TeslaEnergyCoordinator")
    methods = [node for node in cls.body
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name in SITE_INFO_READER_METHODS]
    methods += [node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name == "summarize_tesla_tariff_fields"]
    clock = [1000.0]
    calls = []

    class ReadFailed(Exception):
        pass

    async def fetch(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1 and error is not None:
            raise ReadFailed("temporary provider failure") if error == "update" else OSError("offline")
        if site_info is not None:
            return {"response": site_info}
        return {"response": {"components": {
            "disallow_charge_from_grid_with_solar_installed": False,
        }}}

    namespace = {
        "Any": object,
        "asyncio": asyncio,
        "time": types.SimpleNamespace(monotonic=lambda: clock[0]),
        "_LOGGER": logging.getLogger(__name__),
        "TESLA_SITE_INFO_CACHE_TTL_SECONDS": 21600,
        "TESLA_SITE_INFO_RETRY_SECONDS": 300,
        "TESLA_PROVIDER_FLEET_API": "fleet_api",
        "_fetch_with_retry": fetch,
        "UpdateFailed": ReadFailed,
    }
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(ROOT / "coordinator.py"), "exec"), namespace)
    coord = types.SimpleNamespace(
        _site_info_cache=cached,
        _site_info_last_fetch=0.0,
        _site_info_fetch_failed=False,
        _site_info_retry_at=0.0,
        _capabilities_probed=True,
        _get_current_token=lambda: "fake-token",
        _tesla_headers=lambda token: {},
        session=object(),
        api_base_url="https://example.invalid",
        api_provider="teslemetry",
        site_id="site-1",
    )
    for name in SITE_INFO_READER_METHODS:
        setattr(coord, name, types.MethodType(namespace[name], coord))
    hass = _Hass("SystemGridConnected")
    hass.data["power_sync"]["entry-1"]["tesla_coordinator"] = coord
    entity = switch.GridChargingSwitch(hass, _entry())
    return entity, coord, clock, calls


@pytest.mark.parametrize("cached", [None, {
    "components": {"disallow_charge_from_grid_with_solar_installed": True},
}])
@pytest.mark.parametrize("error", ["update", "unexpected"])
def test_grid_charging_cloud_read_recovers_after_bounded_failure_cooldown(cached, error):
    entity, coord, clock, calls = _cloud_permission_probe(cached=cached, error=error)
    asyncio.run(entity.async_update())
    assert len(calls) == 1
    assert entity.is_on is None
    clock[0] += 299
    asyncio.run(entity.async_update())
    assert len(calls) == 1
    clock[0] += 1
    asyncio.run(entity.async_update())
    assert len(calls) == 2
    assert coord._site_info_fetch_failed is False
    assert entity.is_on is True


def test_grid_charging_failed_cloud_read_does_not_publish_old_permission():
    entity, coord, clock, calls = _cloud_permission_probe(cached={
        "components": {"disallow_charge_from_grid_with_solar_installed": True},
    }, error="update")
    assert entity.is_on is False
    asyncio.run(entity.async_update())
    assert len(calls) == 1
    assert entity.is_on is None


def test_grid_charging_cloud_invalidation_allows_immediate_recovery():
    entity, coord, clock, calls = _cloud_permission_probe(cached=None, error="update")
    asyncio.run(entity.async_update())
    coord.invalidate_site_info_cache()
    asyncio.run(entity.async_update())
    assert len(calls) == 2
    assert coord._site_info_fetch_failed is False
    assert coord._site_info_retry_at == 0.0
    assert entity.is_on is True


@pytest.mark.parametrize('invalidations', [1, 2])
def test_reserve_invalidation_preserves_only_reported_capacity_with_original_ttl(monkeypatch, invalidations):
    spec = importlib.util.spec_from_file_location('reserve_capacity_probe', ROOT / 'powerwall_local/hybrid_policy.py')
    hybrid = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hybrid)
    reported = {'nameplate_power': 20000, 'backup_reserve_percent': 5,
                'components': {'disallow_charge_from_grid_with_solar_installed': False}}
    _, coord, clock, calls = _cloud_permission_probe(cached=None, error=None, site_info=reported)
    monkeypatch.setattr(hybrid, 'time', types.SimpleNamespace(monotonic=lambda: clock[0]))
    asyncio.run(coord.async_get_site_info())
    assert hybrid.native_capacity_w(hybrid.routing_site_info(coord)) == 20000
    for _ in range(invalidations):
        clock[0] += 1
        coord.invalidate_site_info_cache()
    assert coord._site_info_cache is None
    assert coord._site_info_last_fetch == 0
    assert hybrid.routing_site_info(coord) == {'nameplate_power': 20000}
    assert len(calls) == 1  # Routing performs no network or control writes.
    clock[0] = 1000 + 21601
    assert hybrid.routing_site_info(coord) is None


@pytest.mark.parametrize('replacement', [None, 0, True, '20000', 10000])
def test_successful_site_refresh_replaces_retained_capacity_even_when_invalid(monkeypatch, replacement):
    spec = importlib.util.spec_from_file_location('capacity_refresh_probe', ROOT / 'powerwall_local/hybrid_policy.py')
    hybrid = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hybrid)
    reported = {'nameplate_power': 20000}
    _, coord, clock, _ = _cloud_permission_probe(cached=None, error=None, site_info=reported)
    monkeypatch.setattr(hybrid, 'time', types.SimpleNamespace(monotonic=lambda: clock[0]))
    asyncio.run(coord.async_get_site_info())
    coord.invalidate_site_info_cache()
    reported['nameplate_power'] = replacement
    asyncio.run(coord.async_get_site_info())
    coord.invalidate_site_info_cache()
    expected = hybrid.native_capacity_w(reported)
    assert hybrid.native_capacity_w(hybrid.routing_site_info(coord)) == expected
    assert not hybrid.prefers_native_tariff(hybrid.routing_site_info(coord))


def test_force_switches_are_added_for_non_tesla_batteries():
    hass = _Hass("SystemGridConnected")
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={"battery_system": "sigenergy"},
        options={},
    )
    added = []

    asyncio.run(switch.async_setup_entry(hass, entry, added.extend))

    assert any(isinstance(entity, switch.ForceDischargeSwitch) for entity in added)
    assert any(isinstance(entity, switch.ForceChargeSwitch) for entity in added)
    assert not any(isinstance(entity, switch.GridChargingSwitch) for entity in added)


def test_auto_update_switch_refreshes_scheduler_diagnostic_attributes():
    hass = _Hass("SystemGridConnected")
    entry = _entry()
    entity = switch.AutoUpdateSwitch(
        hass,
        entry,
        _SwitchEntityDescription(
            key="auto_update",
            name="Auto-Update PowerSync",
            icon="mdi:update",
        ),
    )
    captured = {}
    original_connect = switch.async_dispatcher_connect
    switch.async_dispatcher_connect = lambda hass, signal, callback: (
        captured.update(signal=signal, callback=callback) or (lambda: None)
    )
    try:
        asyncio.run(entity.async_added_to_hass())
    finally:
        switch.async_dispatcher_connect = original_connect

    assert captured["signal"] == "power_sync_entry-1_auto_update_state"
    captured["callback"]()
    assert entity.write_count == 1


def test_monitoring_switch_reads_updated_config_entry_options():
    hass = _Hass("SystemGridConnected")
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={"monitoring_mode": True},
        options={"monitoring_mode": True},
    )
    monitoring_switch = switch.MonitoringModeSwitch(
        hass,
        entry,
        _SwitchEntityDescription(
            key="monitoring_mode",
            name="Monitoring Mode",
            icon="mdi:eye-outline",
        ),
    )

    assert monitoring_switch.is_on is True

    entry.options = {"monitoring_mode": False}
    monitoring_switch._handle_monitoring_mode_update(False)

    assert monitoring_switch.is_on is False
    assert monitoring_switch.write_count == 1


def test_monitoring_switch_restores_sigenergy_without_native_handoff_when_enabled():
    hass = _Hass("SystemGridConnected")
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={"sigenergy_station_id": "123"},
        options={},
    )
    monitoring_switch = switch.MonitoringModeSwitch(
        hass,
        entry,
        types.SimpleNamespace(
            key="monitoring_mode",
            name="Monitoring mode",
        ),
    )

    asyncio.run(monitoring_switch.async_turn_on())

    assert entry.options["monitoring_mode"] is True
    assert hass.services.calls == [
        (
            "power_sync",
            "restore_normal",
            {
                "source": "manual",
                "_force_restore": True,
                "_allow_monitoring_restore": True,
            },
            True,
        ),
    ]


def test_monitoring_switch_already_enabled_is_write_free():
    """Re-submitting monitoring=true must not issue cleanup hardware writes."""
    hass = _Hass("SystemGridConnected")
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={"monitoring_mode": True},
        options={"monitoring_mode": True},
    )
    monitoring_switch = switch.MonitoringModeSwitch(
        hass,
        entry,
        types.SimpleNamespace(
            key="monitoring_mode",
            name="Monitoring mode",
        ),
    )

    asyncio.run(monitoring_switch.async_turn_on())

    assert entry.options["monitoring_mode"] is True
    assert hass.services.calls == []


def test_force_discharge_switch_uses_selected_duration_and_force_power():
    hass = _Hass("SystemGridConnected")
    hass.states._states["number.power_sync_force_power_kw"] = _State("5.5")
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"force_discharge_duration": "90"},
    )
    force_switch = switch.ForceDischargeSwitch(
        hass,
        entry,
        _SwitchEntityDescription(
            key="force_discharge",
            name="Force Discharge",
            icon="mdi:battery-arrow-up",
        ),
    )

    asyncio.run(force_switch.async_turn_on())

    assert hass.services.calls == [
        (
            "power_sync",
            "force_discharge",
            {"duration": 90, "power_w": 5500, "source": "user"},
            True,
        ),
    ]


def test_force_charge_switch_uses_selected_duration_and_force_power():
    hass = _Hass("SystemGridConnected")
    hass.states._states["number.power_sync_force_power_kw"] = _State("4")
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"force_charge_duration": "120"},
    )
    force_switch = switch.ForceChargeSwitch(
        hass,
        entry,
        _SwitchEntityDescription(
            key="force_charge",
            name="Force Charge",
            icon="mdi:battery-arrow-down",
        ),
    )

    asyncio.run(force_switch.async_turn_on())

    assert hass.services.calls == [
        (
            "power_sync",
            "force_charge",
            {"duration": 120, "power_w": 4000, "source": "user"},
            True,
        ),
    ]


def test_force_switch_stop_is_user_sourced_for_monitoring_mode():
    hass = _Hass("SystemGridConnected")
    entry = _entry()
    force_switch = switch.ForceDischargeSwitch(
        hass,
        entry,
        _SwitchEntityDescription(
            key="force_discharge",
            name="Force Discharge",
            icon="mdi:battery-arrow-up",
        ),
    )

    asyncio.run(force_switch.async_turn_off())

    assert hass.services.calls == [
        ("power_sync", "restore_normal", {"source": "user"}, True),
    ]


def test_force_switch_state_tracks_service_dispatch_payload():
    hass = _Hass("SystemGridConnected")
    entry = _entry()
    force_switch = switch.ForceDischargeSwitch(
        hass,
        entry,
        _SwitchEntityDescription(
            key="force_discharge",
            name="Force Discharge",
            icon="mdi:battery-arrow-up",
        ),
    )

    force_switch._handle_force_discharge_update({
        "active": True,
        "duration": 45,
        "expires_at": "2026-05-08T12:45:00+00:00",
    })

    assert force_switch.is_on is True
    assert force_switch.extra_state_attributes["duration_minutes"] == 45
    assert force_switch.extra_state_attributes["expires_at"] == "2026-05-08T12:45:00+00:00"

    force_switch._handle_force_discharge_update({"active": False})

    assert force_switch.is_on is False
    assert "expires_at" not in force_switch.extra_state_attributes


def test_monitoring_switch_tells_dashboards_when_it_cannot_be_turned_off():
    """A telemetry-only connection reports the lock the switch enforces."""
    def make(options):
        entry = types.SimpleNamespace(entry_id="entry-1", data={}, options=options)
        return entry, switch.MonitoringModeSwitch(
            _Hass("SystemGridConnected"),
            entry,
            types.SimpleNamespace(key="monitoring_mode", name="Monitoring mode"),
        )

    entry, locked = make({"sungrow_connection_type": "ihomemanager", "monitoring_mode": True})
    assert locked.is_on is True
    assert locked.extra_state_attributes == {
        "locked_on": True,
        "locked_reason": "telemetry_only_connection",
    }
    asyncio.run(locked.async_turn_off())
    assert locked.is_on is True
    assert entry.options["monitoring_mode"] is True

    # Tesla Electric's plan terms allow monitoring only, whatever the option says.
    entry, plan = make({"electricity_provider": "tesla_electric", "monitoring_mode": False})
    assert plan.is_on is True
    assert plan.extra_state_attributes == {"locked_on": True, "locked_reason": "electricity_plan"}
    entry.options["monitoring_mode"] = True
    asyncio.run(plan.async_turn_off())
    assert entry.options["monitoring_mode"] is True

    _, direct = make({"sungrow_connection_type": "direct", "monitoring_mode": True})
    assert direct.extra_state_attributes == {}
