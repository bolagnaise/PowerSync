"""Price and lifecycle tests for Solplanet meter curtailment."""

import asyncio
import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock

import pytest

_PATH = Path(__file__).resolve().parents[1] / "custom_components/power_sync/inverters/solplanet_curtailment_runtime.py"
_SPEC = importlib.util.spec_from_file_location("_solplanet_curtailment_runtime", _PATH)
runtime_module = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runtime_module)


class Owner:
    def __init__(self):
        self.active = False
        self.calls = []
        self.wait = None

    async def curtail(self, authorize):
        if self.wait:
            await self.wait.wait()
        await authorize()
        self.calls.append("curtail")
        self.active = True

    async def restore(self, authorize=None):
        if authorize:
            await authorize()
        self.calls.append("restore")
        self.active = False
        return True


def build():
    owner = Owner()
    allowed = [True]
    states = []
    controller = runtime_module.SolplanetCurtailmentRuntime(
        owner,
        allowed=lambda: allowed[0],
        uneconomic=lambda earnings, active: earnings < 0,
        changed=lambda state, price: states.append((state, price)),
    )
    return controller, owner, allowed, states


@pytest.mark.asyncio
async def test_negative_export_price_curtails_and_zero_restores():
    controller, owner, _, states = build()
    await controller.restore()
    owner.calls.clear()
    await controller.check(5.0)
    assert owner.active and states[-1] == ("curtailed", True)
    await controller.check(0.0)
    assert not owner.active and states[-1] == ("normal", False)
    assert owner.calls == ["curtail", "restore"]


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [None, float("nan"), float("inf"), True])
async def test_missing_or_invalid_price_never_writes(price):
    controller, owner, _, _ = build()
    with pytest.raises(ValueError, match="valid feed-in price"):
        await controller.check(price)
    assert owner.calls == []


@pytest.mark.asyncio
async def test_lost_permission_fences_inflight_write():
    controller, owner, allowed, _ = build()
    await controller.restore()
    owner.calls.clear()
    owner.wait = asyncio.Event()
    task = asyncio.create_task(controller.check(5))
    await asyncio.sleep(0)
    allowed[0] = False
    owner.wait.set()
    with pytest.raises(ValueError, match="authorization changed"):
        await task
    assert owner.calls == []


@pytest.mark.asyncio
async def test_new_price_retrieval_fences_inflight_write():
    controller, owner, _, _ = build()
    await controller.restore()
    owner.calls.clear()
    owner.wait = asyncio.Event()
    task = asyncio.create_task(controller.check(5))
    await asyncio.sleep(0)
    controller.invalidate()
    owner.wait.set()
    with pytest.raises(ValueError, match="authorization changed"):
        await task
    assert owner.calls == []


@pytest.mark.asyncio
async def test_new_price_fences_queued_curtailment():
    controller, owner, _, _ = build()
    await controller.restore()
    owner.calls.clear()
    owner.wait = asyncio.Event()
    first = asyncio.create_task(controller.check(5))
    await asyncio.sleep(0)
    second = asyncio.create_task(controller.check(-5))
    await asyncio.sleep(0)
    owner.wait.set()
    with pytest.raises(ValueError, match="authorization changed"):
        await first
    await second
    assert owner.calls == ["restore"]


@pytest.mark.asyncio
async def test_shutdown_restores_and_fences_future_checks():
    controller, owner, _, _ = build()
    await controller.restore()
    owner.calls.clear()
    await controller.check(5)
    await controller.restore(stop=True)
    await controller.check(5)
    assert owner.calls == ["curtail", "restore"]


@pytest.mark.asyncio
async def test_failed_shutdown_can_retry_recovery():
    controller, owner, _, _ = build()
    await controller.restore()
    await controller.check(5)
    original_restore = owner.restore

    async def fail_restore(authorize=None):
        raise OSError("offline")

    owner.restore = fail_restore
    with pytest.raises(OSError, match="offline"):
        await controller.restore(stop=True)
    owner.restore = original_restore
    await controller.check(-1)
    assert not owner.active


@pytest.mark.asyncio
async def test_price_decision_writes_and_restores_real_meter_owner():
    from test_solplanet_meter_control import BASELINE, build as build_meter

    owner, store, client = build_meter()
    states = []
    controller = runtime_module.SolplanetCurtailmentRuntime(
        runtime_module.LazyMeterOwner(store, lambda: owner),
        allowed=lambda: True,
        uneconomic=lambda earnings, active: earnings < 0,
        changed=lambda state, price: states.append((state, price)),
    )
    await controller.restore()
    await controller.check(4.0)
    assert store.data["phase"] == "active"
    assert client.current["target"] == 0
    assert client.current["lostPowerMax"] == 0
    assert states[-1] == ("curtailed", True)
    await controller.check(0.0)
    assert client.current == BASELINE
    assert store.data == {}
    assert states[-1] == ("normal", False)


@pytest.mark.asyncio
async def test_restart_recovers_interrupted_write_before_new_curtailment():
    from test_solplanet_meter_control import BASELINE, build as build_meter

    owner, store, client = build_meter()
    client.failure_after_write = True
    controller = runtime_module.SolplanetCurtailmentRuntime(
        runtime_module.LazyMeterOwner(store, lambda: owner),
        allowed=lambda: True,
        uneconomic=lambda earnings, active: earnings < 0,
        changed=lambda state, price: None,
    )
    with pytest.raises(OSError):
        await controller.check(2.0)
    assert store.data["phase"] == "applying"
    await controller.check(-1.0)
    assert client.current == BASELINE
    assert store.data == {}


@pytest.mark.asyncio
async def test_scheduled_and_websocket_paths_route_to_solplanet():
    source = _PATH.parents[1] / "__init__.py"
    tree = ast.parse(source.read_text())
    setup = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry")
    names = {"handle_solar_curtailment_check", "handle_solar_curtailment_with_websocket_data"}
    handlers = [node for node in ast.walk(setup) if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
    namespace = {
        "ServiceCall": object,
        "hass": SimpleNamespace(data={"power_sync": {"entry": {}}}),
        "DOMAIN": "power_sync",
        "entry": SimpleNamespace(entry_id="entry"),
        "_effective_solar_curtailment_enabled": lambda: True,
        "_monitoring_mode_allows_curtailment": lambda enabled: True,
        "_ac_only_solar_curtailment_enabled": lambda: False,
        "is_solplanet": True,
        "handle_solplanet_curtailment": AsyncMock(),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=handlers, type_ignores=[])), str(source), "exec"), namespace)
    await namespace["handle_solar_curtailment_check"]()
    namespace["handle_solplanet_curtailment"].assert_awaited_once_with(refresh_prices=True)
    namespace["handle_solplanet_curtailment"].reset_mock()
    await namespace["handle_solar_curtailment_with_websocket_data"](
        {"feedIn": {"perKwh": 2}, "general": {"perKwh": 20}}
    )
    namespace["handle_solplanet_curtailment"].assert_awaited_once_with(
        feedin_price=2, import_price=20, price_source="websocket"
    )


@pytest.mark.asyncio
async def test_price_handlers_control_and_restore_meter_with_optimizer_present():
    from test_solplanet_meter_control import BASELINE, build as build_meter

    owner, store, client = build_meter()
    runtime = runtime_module.SolplanetCurtailmentRuntime(
        runtime_module.LazyMeterOwner(store, lambda: owner),
        allowed=lambda: True,
        uneconomic=lambda earnings, active: earnings < 0,
        changed=lambda state, price: None,
    )
    await runtime.restore()
    source = _PATH.parents[1] / "__init__.py"
    setup = next(
        node for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    names = {
        "handle_solplanet_curtailment", "handle_solar_curtailment_check",
        "handle_solar_curtailment_with_websocket_data",
    }
    handlers = [node for node in ast.walk(setup) if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
    price_coord = SimpleNamespace(async_request_refresh=AsyncMock())
    entry = SimpleNamespace(entry_id="entry", options={}, data={})
    namespace = {
        "ServiceCall": object,
        "hass": SimpleNamespace(data={"power_sync": {"entry": {"optimization_coordinator": object()}}}),
        "DOMAIN": "power_sync",
        "entry": entry,
        "_effective_solar_curtailment_enabled": lambda: True,
        "_monitoring_mode_allows_curtailment": lambda enabled: True,
        "_ac_only_solar_curtailment_enabled": lambda: False,
        "is_solplanet": True,
        "solplanet_meter_runtime": runtime,
        "amber_coordinator": price_coord,
        "localvolts_coordinator": None,
        "aemo_sensor_coordinator": None,
        "flow_power_kwatch_coordinator": None,
        "octopus_coordinator": None,
        "get_current_prices_for_curtailment": lambda data, coords: (3.0, 20.0, "test"),
        "get_effective_solar_curtailment_configuration": lambda entry: (True, False),
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED": "ac_enabled",
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=handlers, type_ignores=[])), str(source), "exec"), namespace)
    await namespace["handle_solar_curtailment_check"]()
    assert client.current["target"] == 0
    assert client.current["lostPowerMax"] == 0
    assert store.data["phase"] == "active"
    await namespace["handle_solar_curtailment_with_websocket_data"](
        {"feedIn": {"perKwh": -2}, "general": {"perKwh": 20}}
    )
    assert client.current == BASELINE
    assert store.data == {}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, True),
        ({"profile": "solplanet_ha"}, False),
        ({"enabled": False}, False),
        ({"permission": False}, False),
        ({"handoff": True}, False),
        ({"stopping": True}, False),
        ({"ev_override": True}, False),
        ({"source": "other"}, False),
        ({"meter": "other"}, False),
        ({"system": "other"}, False),
    ],
)
def test_live_solplanet_permission_fences(change, expected):
    source = _PATH.parents[1] / "__init__.py"
    setup = next(
        node for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    guard = next(node for node in ast.walk(setup) if isinstance(node, ast.FunctionDef) and node.name == "_solplanet_meter_allowed")
    values = {
        "profile": "solplanet_control", "enabled": True, "permission": True,
        "source": "gateway", "meter": "meter", "system": "solplanet",
        **change,
    }
    entry_data = {
        "_monitoring_handoff_active": values.get("handoff", False),
        "aemo_dispatch_stopping": values.get("stopping", False),
        "ev_curtailment_override": values.get("ev_override", False),
    }
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    namespace = {
        "hass": SimpleNamespace(data={"power_sync": {"entry": entry_data}}),
        "entry": entry,
        "DOMAIN": "power_sync",
        "BATTERY_SYSTEM_SOLPLANET": "solplanet",
        "CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID": "source",
        "CONF_SOLPLANET_CONFIG_ENTRY_ID": "legacy_source",
        "CONF_SOLPLANET_METER_DEVICE_ID": "meter",
        "source_config_entry_id": "gateway",
        "meter_device_id": "meter",
        "solplanet_entry_data": entry_data,
        "_entry_value": lambda key, default="": values.get(key, default),
        "_active_battery_system": lambda entry, hass: values["system"],
        "resolve_connection_profile": lambda *args: SimpleNamespace(profile_id=values["profile"]),
        "get_effective_solar_curtailment_configuration": lambda entry: (values["enabled"], False),
        "_monitoring_mode_allows_curtailment": lambda enabled: values["permission"],
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[guard], type_ignores=[])), str(source), "exec"), namespace)
    assert namespace["_solplanet_meter_allowed"]() is expected


@pytest.mark.asyncio
async def test_failed_unload_cannot_start_replacement_setup():
    source = _PATH.parents[1] / "__init__.py"
    node = next(
        node for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_reload_entry"
    )
    setup = AsyncMock()
    namespace = {
        "HomeAssistant": object, "ConfigEntry": object,
        "async_unload_entry": AsyncMock(return_value=False),
        "async_setup_entry": setup,
        "_LOGGER": Mock(),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(source), "exec"), namespace)
    await namespace["async_reload_entry"](object(), object())
    setup.assert_not_awaited()
