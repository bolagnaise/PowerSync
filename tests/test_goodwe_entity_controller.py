from __future__ import annotations

import asyncio
import ast
import importlib
import logging
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


@pytest.fixture(autouse=True)
def _empty_entity_registry(monkeypatch):
    """Keep discovery independent of registry stubs left by other test files."""
    helpers_module = types.ModuleType("homeassistant.helpers")
    helpers_module.entity_registry = types.SimpleNamespace(
        async_get=lambda _hass: types.SimpleNamespace(async_get=lambda _id: None)
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", helpers_module)


def _load_goodwe_entity_module():
    saved = {
        name: sys.modules.get(name)
        for name in (
            "power_sync",
            "power_sync.inverters",
            "power_sync.inverters.goodwe_entity",
        )
    }

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = power_sync

    inverters = types.ModuleType("power_sync.inverters")
    inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
    sys.modules["power_sync.inverters"] = inverters
    sys.modules.pop("power_sync.inverters.goodwe_entity", None)

    module = importlib.import_module("power_sync.inverters.goodwe_entity")

    def restore() -> None:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    return module, restore


class _State:
    def __init__(self, state, unit: str | None = None) -> None:
        self.state = state
        self.attributes = {}
        if unit:
            self.attributes["unit_of_measurement"] = unit


class _States:
    def __init__(self, states: dict[str, _State]) -> None:
        self._states = states

    def get(self, entity_id: str | None):
        return self._states.get(entity_id or "")

    def async_entity_ids(self, domain: str | None = None) -> list[str]:
        return sorted(
            entity_id
            for entity_id in self._states
            if domain is None or entity_id.startswith(f"{domain}.")
        )


class _Hass:
    def __init__(self, states: dict[str, _State]) -> None:
        self.states = _States(states)
        self.services = _Services(self.states)
        self.data = {}


class _Services:
    def __init__(self, states: _States) -> None:
        self.states = states
        self.calls: list[tuple[str, str, dict]] = []
        self.fail_service: tuple[str, str] | None = None

    async def async_call(
        self, domain: str, service: str, data: dict, *, blocking: bool
    ) -> None:
        self.calls.append((domain, service, data))
        if self.fail_service == (domain, service):
            self.fail_service = None
            raise RuntimeError("simulated entity write failure")
        entity_id = data["entity_id"]
        if domain == "number":
            self.states._states[entity_id].state = data["value"]
        elif domain == "switch":
            self.states._states[entity_id].state = (
                "on" if service == "turn_on" else "off"
            )


class _Store:
    def __init__(self) -> None:
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data) -> None:
        self.data = data


def _state_map(prefix: str = "goodwe") -> dict[str, _State]:
    return {
        f"sensor.{prefix}_battery_soc": _State(64),
        f"sensor.{prefix}_battery_power": _State(1200, "W"),
        f"sensor.{prefix}_active_power": _State(2000, "W"),
        f"sensor.{prefix}_ppv": _State(5000, "W"),
        f"sensor.{prefix}_house_consumption": _State(4200, "W"),
        f"sensor.{prefix}_battery_temperature": _State(23.4),
        f"sensor.{prefix}_battery_soh": _State(98),
        f"sensor.{prefix}_rated_power": _State(10000, "W"),
        f"sensor.{prefix}_work_mode": _State("General"),
        f"sensor.{prefix}_total_pv_generation_today": _State(12.345, "kWh"),
    }


def _ac_state_map(prefix: str = "goodwe") -> dict[str, _State]:
    return {
        f"sensor.{prefix}_pv_power": _State(5200, "W"),
        f"sensor.{prefix}_pv1_power": _State(1700, "W"),
        f"sensor.{prefix}_pv2_power": _State(1800, "W"),
        f"sensor.{prefix}_pv3_power": _State(1700, "W"),
        f"sensor.{prefix}_today_s_pv_generation": _State(18.75, "kWh"),
        f"number.{prefix}_grid_export_limit": _State(5000, "W"),
        f"switch.{prefix}_grid_export_limit_switch": _State("off"),
    }


@pytest.mark.parametrize("initial", ["missing", "unavailable", "partial"])
@pytest.mark.parametrize("prefix", ["goodwe", "garage"])
def test_goodwe_ha_setup_recovers_late_telemetry_without_reload(initial, prefix, monkeypatch):
    """Exercise actual setup, refresh and readiness code with late HA entities."""
    _module, restore_module = _load_goodwe_entity_module()
    try:
        init_path = COMPONENT_ROOT / "__init__.py"
        init_tree = ast.parse(init_path.read_text())
        setup = next(node for node in init_tree.body if getattr(node, "name", None) == "async_setup_entry")
        goodwe_branch = next(
            node for node in ast.walk(setup)
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name)
            and node.test.id == "is_goodwe"
            and any(
                isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                and child.func.id == "GoodWeEnergyCoordinator"
                for statement in node.body for child in ast.walk(statement)
            )
        )
        refresh = next(
            node for node in setup.body
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name)
            and node.test.id == "goodwe_coordinator"
        )
        setup_body = goodwe_branch.body + [refresh, ast.parse("return goodwe_coordinator").body[0]]
        setup_function = ast.AsyncFunctionDef(
            name="setup_goodwe", args=ast.arguments(
                posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[],
            ), body=[ast.parse("goodwe_coordinator = None").body[0]] + setup_body,
            decorator_list=[],
        )
        helpers = [
            node for node in init_tree.body
            if getattr(node, "name", None) in {
                "_goodwe_ems_prefix_candidates", "_resolve_goodwe_ems_entity_prefix",
                "_resolve_goodwe_entity_telemetry_prefix",
                "_is_goodwe_entity_telemetry_startup_failure", "_uses_native_battery_integration",
            }
        ]
        coordinator_tree = ast.parse((COMPONENT_ROOT / "coordinator.py").read_text())
        classes = [
            node for node in coordinator_tree.body
            if isinstance(node, ast.ClassDef) and node.name in {
                "NativeBatteryIntegrationReadinessMixin", "GoodWeEnergyCoordinator",
            }
        ]

        class UpdateFailed(Exception):
            pass

        class CoordinatorBase:
            def __init__(self, hass, logger, *, name, update_interval):
                self.hass, self.data = hass, None
                self.update_interval = update_interval

            async def async_config_entry_first_refresh(self):
                self.data = await self._async_update_data()

        class Accumulator:
            _last_update = True

            def __init__(self, *args):
                pass

            def as_dict(self):
                return {}

        states = {}
        if initial == "unavailable":
            states = {key: _State("unavailable") for key in _state_map(prefix)}
        elif initial == "partial":
            states[f"sensor.{prefix}_battery_soc"] = _State(64)
        hass = _Hass(states)
        registry_entries = {}
        helpers_module = types.ModuleType("homeassistant.helpers")
        helpers_module.entity_registry = types.SimpleNamespace(
            async_get=lambda _hass: types.SimpleNamespace(async_get=registry_entries.get))
        helpers_module.device_registry = types.SimpleNamespace(
            async_get=lambda _hass: types.SimpleNamespace(async_get=lambda _id:
                types.SimpleNamespace(identifiers={("goodwe", "TEST-SERIAL")})))
        monkeypatch.setitem(sys.modules, "homeassistant.helpers", helpers_module)
        upstream = types.SimpleNamespace(domain="goodwe", state=types.SimpleNamespace(value="loaded"),
            runtime_data=types.SimpleNamespace(inverter=types.SimpleNamespace(serial_number="TEST-SERIAL", rated_power=10000)))
        hass.config_entries = types.SimpleNamespace(async_get_entry=lambda _id: upstream)
        # Include discovery without a configured prefix for the standard namespace.
        configured = prefix if prefix != "goodwe" else ""
        namespace = {
            "__name__": "power_sync.coordinator", "__package__": "power_sync",
            "_LOGGER": logging.getLogger(__name__), "asyncio": asyncio,
            "timedelta": timedelta, "DataUpdateCoordinator": CoordinatorBase,
            "EnergyAccumulator": Accumulator, "UpdateFailed": UpdateFailed,
            "dt_util": types.SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
            "_get_current_prices": lambda *args: (0, 0),
            "_update_energy_accumulator_with_ev_load": lambda *args: None,
            "hass": hass,
            "entry": types.SimpleNamespace(entry_id="ticket-213", options={}, data={
                "goodwe_host": "test.invalid", "goodwe_port": 502,
                "goodwe_protocol": "tcp", "goodwe_ems_entity_prefix": configured,
            }),
            "battery_connection_profile": types.SimpleNamespace(profile_id="goodwe_ha"),
            "canonical_source_entities": [], "infer_entity_prefix": lambda _: "",
            "GOODWE_EMS_CONTROL_ENTITY": "entity",
            "DEFAULT_GOODWE_PORT_TCP": 502, "DEFAULT_GOODWE_PORT_UDP": 8899,
        }
        for node in ast.walk(goodwe_branch):
            if isinstance(node, ast.Name) and node.id.startswith("CONF_"):
                namespace[node.id] = node.id.removeprefix("CONF_").lower()
        extracted = ast.fix_missing_locations(ast.Module(
            body=classes + helpers + [setup_function], type_ignores=[],
        ))
        exec(compile(extracted, str(init_path), "exec"), namespace)

        async def scenario():
            coordinator = await namespace["setup_goodwe"]()
            assert coordinator is not None, "late GoodWe entities must not permanently remove the coordinator"
            assert coordinator._controller.entity_ems_control is True
            assert coordinator._controller._inverter is None  # No direct polling or fallback.
            assert coordinator.update_interval == timedelta(seconds=30)
            assert coordinator.startup_control_ready() is False
            assert await coordinator.force_charge(power_w=1000) is False
            assert await coordinator.restore_normal() is False
            assert hass.services.calls == []

            # The existing periodic refresh sees the upstream integration become ready.
            hass.states._states.update(_state_map(prefix))
            await coordinator.async_config_entry_first_refresh()
            assert coordinator.data["telemetry_ready"] is True
            assert coordinator.data["battery_level"] == 64
            assert coordinator.data["solar_power"] == 5.0
            # EMS controls arrive separately; telemetry alone must not allow a write.
            assert coordinator.startup_control_ready() is False
            hass.states._states.update({
                f"select.{prefix}_ems_mode": _State("auto"),
                f"number.{prefix}_ems_power_limit": _State(32768, "W"),
            })
            assert coordinator.startup_control_ready() is False  # Names/states alone cannot bind a device.
            registry_entries.update({entity_id: types.SimpleNamespace(
                config_entry_id="upstream", device_id="device", platform="goodwe")
                for entity_id in hass.states._states})
            assert coordinator.startup_control_ready() is True
            assert coordinator._controller._inverter is None
            assert hass.services.calls == []

        asyncio.run(scenario())
    finally:
        restore_module()


def test_goodwe_entity_controller_reads_prefixed_runtime_data():
    module, restore_module = _load_goodwe_entity_module()
    try:
        controller = module.GoodWeEntityTelemetryController(
            _Hass(_state_map()),
            entity_prefix="goodwe",
        )

        assert asyncio.run(controller.connect())
        data = controller.get_runtime_data()

        assert data["battery_level"] == 64
        assert data["battery_power"] == 1.2
        assert data["grid_power"] == -2.0
        assert data["solar_power"] == 5.0
        assert data["load_power"] == 4.2
        assert data["battery_temperature"] == 23.4
        assert data["battery_soh"] == 98
        assert data["rated_power_w"] == 10000
        assert data["work_mode"] == "General"
        assert data["daily_solar_energy_kwh"] == 12.345
        assert data["entity_telemetry"] is True
        assert data["telemetry_ready"] is True
    finally:
        restore_module()


def test_goodwe_entity_readiness_accepts_genuine_zero_telemetry():
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = _state_map()
        for entity_id, state in states.items():
            if entity_id.endswith(
                ("_battery_soc", "_battery_power", "_active_power", "_ppv")
            ):
                state.state = 0
        controller = module.GoodWeEntityTelemetryController(
            _Hass(states),
            entity_prefix="goodwe",
        )

        assert asyncio.run(controller.connect())
        assert controller.get_runtime_data()["telemetry_ready"] is True
    finally:
        restore_module()


def test_goodwe_entity_controller_autodetects_single_complete_prefix():
    module, restore_module = _load_goodwe_entity_module()
    try:
        controller = module.GoodWeEntityTelemetryController(_Hass(_state_map("gw")))

        assert asyncio.run(controller.connect())

        assert controller.entity_prefix == "gw"
    finally:
        restore_module()


def _install_registry(monkeypatch, entries: dict[str, tuple[str, str]]) -> None:
    registered = {
        entity_id: types.SimpleNamespace(platform=platform, config_entry_id=source)
        for entity_id, (platform, source) in entries.items()
    }
    helpers_module = types.ModuleType("homeassistant.helpers")
    helpers_module.entity_registry = types.SimpleNamespace(
        async_get=lambda _hass: types.SimpleNamespace(async_get=registered.get)
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", helpers_module)


_UNPREFIXED_GOODWE = {
    "sensor.battery_state_of_charge": (64, "%"),
    "sensor.battery_power": (1200, "W"),
    "sensor.active_power": (2000, "W"),
}


@pytest.mark.parametrize("car_soc", ["sensor.xc40_battery_soc", "sensor.ev_battery_level"])
def test_goodwe_entity_controller_never_uses_car_soc(monkeypatch, car_soc):
    """Ticket 477: a car's SOC was shown as the home battery's."""
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = {key: _State(*value) for key, value in _UNPREFIXED_GOODWE.items()}
        states[car_soc] = _State(31, "%")
        _install_registry(monkeypatch, {
            **{key: ("goodwe", "gw") for key in _UNPREFIXED_GOODWE},
            car_soc: ("volvo", "car"),
        })
        controller = module.GoodWeEntityTelemetryController(_Hass(states), "my_goodwe")

        assert asyncio.run(controller.connect())
        assert controller.get_runtime_data()["battery_level"] == 64
        assert car_soc not in controller.control_binding_entities()
    finally:
        restore_module()


@pytest.mark.parametrize("registered", [True, False])
def test_goodwe_entity_controller_refuses_mixed_devices(monkeypatch, registered):
    """A GoodWe with no SOC yet must wait, then recover, not borrow the car's SOC."""
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = {
            "sensor.battery_power": _State(1200, "W"),
            "sensor.active_power": _State(2000, "W"),
            "sensor.xc40_battery_soc": _State(31, "%"),
        }
        _install_registry(monkeypatch, (
            {key: ("goodwe", "gw") for key in _UNPREFIXED_GOODWE} if registered else {}
        ))
        hass = _Hass(states)
        controller = module.GoodWeEntityTelemetryController(hass, "goodwe")
        with pytest.raises(ValueError, match="goodwe_entity_missing_entities"):
            asyncio.run(controller.connect())

        if registered:
            states["sensor.battery_state_of_charge"] = _State(64, "%")
        else:
            states.update(_state_map())
        assert asyncio.run(controller.connect())
        assert controller.get_runtime_data()["battery_level"] == 64
    finally:
        restore_module()


def test_goodwe_entity_controller_refuses_two_unprefixed_sources(monkeypatch):
    module, restore_module = _load_goodwe_entity_module()
    try:
        second = {"sensor.a_battery_soc": (20, "%"), "sensor.b_battery_power": (1, "W"),
                  "sensor.c_active_power": (1, "W")}
        both = {**_UNPREFIXED_GOODWE, **second}
        _install_registry(monkeypatch, {
            key: ("goodwe", "two" if key in second else "one") for key in both
        })
        controller = module.GoodWeEntityTelemetryController(
            _Hass({key: _State(*value) for key, value in both.items()}), "goodwe")
        with pytest.raises(ValueError, match="goodwe_entity_missing_entities"):
            asyncio.run(controller.connect())
    finally:
        restore_module()


def test_goodwe_entity_controller_ignores_powersync_own_sensors(monkeypatch):
    module, restore_module = _load_goodwe_entity_module()
    try:
        own = {
            "sensor.power_sync_battery_level": _State(31, "%"),
            "sensor.power_sync_battery_power": _State(1, "kW"),
            "sensor.power_sync_grid_power": _State(1, "kW"),
        }
        _install_registry(monkeypatch, {key: ("power_sync", "ps") for key in own})
        controller = module.GoodWeEntityTelemetryController(_Hass(own), "goodwe")
        with pytest.raises(ValueError, match="goodwe_entity_missing_entities"):
            asyncio.run(controller.connect())
    finally:
        restore_module()


def test_goodwe_entity_controller_computes_load_when_missing():
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = _state_map()
        states.pop("sensor.goodwe_house_consumption")
        controller = module.GoodWeEntityTelemetryController(_Hass(states), "goodwe")

        assert asyncio.run(controller.connect())
        data = controller.get_runtime_data()

        assert data["load_power"] == 4.2
    finally:
        restore_module()


def test_goodwe_entity_controller_rejects_unavailable_required_sensor():
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = _state_map()
        states["sensor.goodwe_battery_soc"] = _State("unavailable")
        controller = module.GoodWeEntityTelemetryController(_Hass(states), "goodwe")

        try:
            asyncio.run(controller.connect())
        except ValueError as err:
            assert "goodwe_entity_missing_entities:" in str(err)
            assert "sensor.goodwe_battery_soc" in str(err)
        else:
            raise AssertionError("expected unavailable SOC to fail validation")
    finally:
        restore_module()


def test_goodwe_entity_controller_reports_missing_required_power():
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = _state_map()
        states.pop("sensor.goodwe_battery_power")
        controller = module.GoodWeEntityTelemetryController(_Hass(states), "goodwe")

        try:
            asyncio.run(controller.connect())
        except ValueError as err:
            assert "goodwe_entity_missing_entities:" in str(err)
            assert "sensor.goodwe_battery_power" in str(err)
        else:
            raise AssertionError("expected missing battery power to fail validation")
    finally:
        restore_module()


def test_goodwe_ac_entity_controller_reports_pv_and_export_state():
    module, restore_module = _load_goodwe_entity_module()
    try:
        controller = module.GoodWeEntityInverterController(
            _Hass(_ac_state_map()), "goodwe"
        )

        state = asyncio.run(controller.get_status())

        assert state.status is module.InverterStatus.ONLINE
        assert state.power_output_w == 5200
        assert state.attributes["pv1_power"] == 1700
        assert state.attributes["pv2_power"] == 1800
        assert state.attributes["pv3_power"] == 1700
        assert state.attributes["daily_pv_generation"] == 18.75
        assert state.attributes["export_limit_w"] == 5000
        assert state.attributes["export_limit_enabled"] is False
    finally:
        restore_module()


def test_goodwe_ac_entity_controller_curtails_and_restores_exact_state():
    module, restore_module = _load_goodwe_entity_module()
    try:
        hass = _Hass(_ac_state_map())
        controller = module.GoodWeEntityInverterController(hass, "goodwe")

        assert asyncio.run(controller.curtail()) is True
        assert hass.states.get("number.goodwe_grid_export_limit").state == 0
        assert hass.states.get("switch.goodwe_grid_export_limit_switch").state == "on"

        state = asyncio.run(controller.get_status())
        assert state.is_curtailed is True

        assert asyncio.run(controller.restore()) is True
        assert hass.states.get("number.goodwe_grid_export_limit").state == 5000
        assert hass.states.get("switch.goodwe_grid_export_limit_switch").state == "off"
    finally:
        restore_module()


def test_goodwe_ac_entity_controller_rolls_back_partial_curtailment():
    module, restore_module = _load_goodwe_entity_module()
    try:
        hass = _Hass(_ac_state_map())
        hass.services.fail_service = ("switch", "turn_on")
        controller = module.GoodWeEntityInverterController(hass, "goodwe")

        assert asyncio.run(controller.curtail()) is False
        assert hass.states.get("number.goodwe_grid_export_limit").state == 5000
        assert hass.states.get("switch.goodwe_grid_export_limit_switch").state == "off"
        assert controller._snapshot is None
    finally:
        restore_module()


def test_goodwe_ac_entity_controller_fails_closed_when_required_entity_missing():
    module, restore_module = _load_goodwe_entity_module()
    try:
        states = _ac_state_map()
        states.pop("number.goodwe_grid_export_limit")
        hass = _Hass(states)
        controller = module.GoodWeEntityInverterController(hass, "goodwe")

        assert asyncio.run(controller.curtail()) is False
        assert hass.services.calls == []
    finally:
        restore_module()


def test_goodwe_ac_entity_controller_recovers_saved_state_after_restart():
    module, restore_module = _load_goodwe_entity_module()
    try:
        hass = _Hass(_ac_state_map())
        store = _Store()
        first = module.GoodWeEntityInverterController(hass, "goodwe")
        first._store = store

        assert asyncio.run(first.curtail()) is True
        assert store.data == {"export_limit": 5000.0, "switch_enabled": False}

        restarted = module.GoodWeEntityInverterController(hass, "goodwe")
        restarted._store = store
        assert asyncio.run(restarted.connect()) is True

        assert hass.states.get("number.goodwe_grid_export_limit").state == 5000
        assert hass.states.get("switch.goodwe_grid_export_limit_switch").state == "off"
        assert store.data == {}
    finally:
        restore_module()
