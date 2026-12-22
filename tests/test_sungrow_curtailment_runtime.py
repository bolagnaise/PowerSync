"""Regression coverage for Sungrow export-limit curtailment routing."""

from __future__ import annotations

import asyncio
import ast
import importlib.util
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
import textwrap
from types import SimpleNamespace
from collections.abc import Mapping

import pytest


ROOT = Path(__file__).resolve().parent.parent
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
ACTIONS_PATH = ROOT / "custom_components" / "power_sync" / "automations" / "actions.py"
SUNGROW_INVERTER_PATH = ROOT / "custom_components" / "power_sync" / "inverters" / "sungrow.py"
TARIFF_UTILS_PATH = ROOT / "custom_components" / "power_sync" / "tariff_utils.py"


LIVE_STATUS_PATH = ROOT / "custom_components" / "power_sync" / "automations" / "live_status.py"


def _live_status_module():
    """Load the shared site live-status builder without Home Assistant."""
    spec = importlib.util.spec_from_file_location("power_sync_live_status_for_test", LIVE_STATUS_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_with_hysteresis():
    """Load the real HD-15/HD-24 hysteresis helper from tariff_utils.py."""
    spec = importlib.util.spec_from_file_location(
        "power_sync_tariff_utils_for_curtailment_test", TARIFF_UTILS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module.with_hysteresis


def _function_source(name: str) -> str:
    from conftest import load_source_nodes

    source = INIT_PATH.read_text()
    for child in load_source_nodes(INIT_PATH, (name,), parent="async_setup_entry"):
        if isinstance(child, (ast.AsyncFunctionDef, ast.FunctionDef)):
            segment = ast.get_source_segment(source, child)
            assert segment is not None
            return segment
    raise AssertionError(f"{name} not found")


def _top_level_function_source(name: str) -> str:
    from conftest import load_source_nodes

    source = INIT_PATH.read_text()
    for node in load_source_nodes(INIT_PATH, (name,)):
        if isinstance(node, ast.FunctionDef) and node.col_offset == 0:
            segment = ast.get_source_segment(source, node)
            assert segment is not None
            return segment
    raise AssertionError(f"{name} not found")


def _actions_function_source(name: str) -> str:
    source = ACTIONS_PATH.read_text()
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            segment = ast.get_source_segment(source, node)
            assert segment is not None
            return segment
    raise AssertionError(f"{name} not found")


def _class_method_source(path: Path, class_name: str, method_name: str) -> str:
    source = path.read_text()
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for child in node.body:
                if isinstance(child, ast.AsyncFunctionDef) and child.name == method_name:
                    segment = ast.get_source_segment(source, child)
                    assert segment is not None
                    return segment
    raise AssertionError(f"{class_name}.{method_name} not found")


def test_sungrow_has_native_export_limit_curtailment_handler():
    handler = _function_source("handle_sungrow_curtailment")

    assert "sungrow_curtailment_state" in handler
    assert "sungrow_power_limit_w" in handler
    assert "get_current_prices_for_curtailment" in handler
    assert "export_limit_w = 0" in handler
    assert "await sungrow_coord.set_curtailment_export_limit(export_limit_w)" in handler
    assert "await sungrow_coord.restore_curtailment_export_limit()" in handler
    assert "ac_inverter_is_same_hybrid" in handler
    assert "await apply_inverter_curtailment(" in handler


def test_sungrow_native_curtailment_uses_zero_site_export_not_home_load_limit():
    handler = _function_source("handle_sungrow_curtailment")

    load_index = handler.index("home_load_w = int(live_status.get(\"load_power\", 0))")
    target_index = handler.index("export_limit_w = 0")
    command_index = handler.index(
        "await sungrow_coord.set_curtailment_export_limit(export_limit_w)"
    )

    assert load_index < target_index < command_index
    assert "await sungrow_coord.set_curtailment_export_limit(home_load_w)" not in handler
    assert "zero-export limit" in handler


def test_sungrow_curtailment_releases_limit_for_active_solar_surplus_ev():
    helper = _function_source("_active_solar_surplus_ev_needs_inverter_headroom")
    handler = _function_source("handle_sungrow_curtailment")

    assert 'solar_config.get("enabled", False)' in helper
    assert "is_ev_plugged_in" in helper
    assert "get_ev_battery_level" in helper
    assert 'state.get("paused")' in helper
    assert "_active_solar_surplus_ev_needs_inverter_headroom" in handler
    assert "should_curtail_for_price = export_uneconomic and not ev_needs_headroom" in handler
    assert "solar surplus EV needs PV headroom" in handler
    assert "curtail=should_curtail_for_price" in handler


@pytest.mark.parametrize("change_at", ["plug", "soc"])
@pytest.mark.parametrize("change", ["stopped", "paused", "replaced", "disabled", "entry_replaced", "owner_changed"])
def test_ev_headroom_does_not_survive_session_change_during_read(change_at, change):
    """An awaited plug/SOC read cannot authorize a stale export-limit release."""
    solar_config = {"enabled": True}
    state = {"active": True, "params": {"dynamic_mode": "solar_surplus"}}
    vehicles = {"VIN-A": state}
    entry_data = {}
    hass = SimpleNamespace(data={"power_sync": {"entry-id": entry_data}})

    def mutate(stage):
        if stage != change_at:
            return
        if change == "stopped":
            state["active"] = False
        elif change == "paused":
            state["paused"] = True
        elif change == "replaced":
            vehicles["VIN-A"] = dict(state)
        elif change == "disabled":
            solar_config["enabled"] = False
        elif change == "owner_changed":
            state["params"] = {"dynamic_mode": "battery_target", "owner_mode": "manual"}
        else:
            hass.data["power_sync"]["entry-id"] = {}

    async def plugged(*_args, **_kwargs):
        mutate("plug")
        return True

    async def soc(*_args, **_kwargs):
        mutate("soc")
        return None

    tree = ast.parse(textwrap.dedent(_function_source(
        "_active_solar_surplus_ev_needs_inverter_headroom"
    )))

    class StripImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return ast.copy_location(ast.Pass(), node)

    namespace = {
        "hass": hass,
        "entry": SimpleNamespace(entry_id="entry-id"),
        "DOMAIN": "power_sync",
        "DEFAULT_VEHICLE_ID": "_default",
        "_dynamic_ev_state": {"entry-id": vehicles},
        "get_stored_solar_surplus_config": lambda _data: solar_config,
        "is_solar_surplus_owner_mode": lambda mode: mode == "solar_surplus",
        "is_ev_plugged_in": plugged,
        "get_ev_battery_level": soc,
        "_LOGGER": SimpleNamespace(debug=lambda *a: None, info=lambda *a: None),
    }
    exec(compile(ast.fix_missing_locations(StripImports().visit(tree)), "<headroom>", "exec"), namespace)

    assert asyncio.run(namespace["_active_solar_surplus_ev_needs_inverter_headroom"](("VIN-A", state))) is False


def test_curtailment_cached_status_preserves_native_zero_export_with_normal_ac():
    coordinator = SimpleNamespace(
        last_update_success=True,
        data={"is_curtailed": True, "grid_power": 0, "solar_power": 1.2, "battery_power": 0},
    )
    live_status, _ = _live_status_module().site_live_status(
        {"sigenergy_coordinator": coordinator, "inverter_last_state": "normal"},
        datetime.now(timezone.utc),
    )
    assert live_status["is_curtailed"] is True
    assert live_status["ac_production_curtailed"] is False


def test_ev_live_status_does_not_force_cached_sungrow_curtailment_state():
    assert "site_live_status(entry_data" in _actions_function_source("_get_tesla_live_status")
    module = _live_status_module()
    assert "sungrow_curtailment_state" not in LIVE_STATUS_PATH.read_text()
    coordinator = SimpleNamespace(
        last_update_success=True,
        data={"grid_power": -1.0, "solar_power": 3.0, "battery_power": 0},
    )
    now = datetime.now(timezone.utc)
    for ac_state, curtailed in (("curtailed", True), ("normal", False)):
        live_status, _ = module.site_live_status(
            {"sungrow_coordinator": coordinator, "inverter_last_state": ac_state,
             "sungrow_curtailment_state": "curtailed"},
            now,
        )
        assert live_status["is_curtailed"] is curtailed
        assert live_status["ac_production_curtailed"] is curtailed


def test_inverter_status_api_uses_ac_inverter_state_not_native_sungrow_state():
    source = INIT_PATH.read_text()
    status_section = source[
        source.index("class InverterStatusView"):
        source.index("class SigenergyTariffView")
    ]

    assert "sungrow_curtailment_state" not in status_section
    assert 'inverter_last_state == "curtailed"' in status_section
    assert 'inverter_last_state in ("normal", "running")' in status_section


def test_ac_inverter_restore_keeps_heartbeat_but_skips_sungrow_verify_readback():
    source = _function_source("apply_inverter_curtailment")

    controller_index = source.index("controller = get_inverter_controller(")
    restore_index = source.index("_LOGGER.info(f\"🟢 Restoring inverter")
    signature_index = source.index("restore_sig = inspect.signature(controller.restore)")
    verify_false_index = source.index("await controller.restore(verify=False)")

    assert signature_index < verify_false_index
    assert controller_index < restore_index < verify_false_index


def _stale_ac_curtailment_case(
    kind: str,
    replace_during: str | None = None,
    *,
    live_status_override: dict | None = None,
    should_curtail_result: bool | None = None,
    capture_limit: bool = False,
    brand: str = "sungrow",
):
    """Execute AC curtailment with a setup generation that is no longer live."""
    entry_id = "entry-id"
    old_generation = object()
    replacement_generation = object()
    if kind == "replacement":
        live_entry_data = {
            "aemo_dispatch_generation": replacement_generation,
        }
    elif kind == "absent":
        live_entry_data = None
    elif kind == "stopping":
        live_entry_data = {
            "aemo_dispatch_generation": old_generation,
            "aemo_dispatch_stopping": True,
        }
    elif kind == "live":
        live_entry_data = {
            "aemo_dispatch_generation": old_generation,
        }
    else:  # pragma: no cover - parameterized values are fixed below
        raise AssertionError(kind)

    if replace_during is not None:
        live_entry_data = {"aemo_dispatch_generation": old_generation}

    domain_data = {} if live_entry_data is None else {entry_id: live_entry_data}
    replacement_entry_data = {
        "aemo_dispatch_generation": replacement_generation,
        "replacement_state": "untouched",
    }
    initial_domain_data = dict(domain_data)
    hass = SimpleNamespace(data={"power_sync": domain_data})
    entry = SimpleNamespace(
        entry_id=entry_id,
        options={},
        data={
            "ac_inverter_curtailment_enabled": True,
            "inverter_brand": brand,
            "inverter_host": "192.0.2.10",
        },
    )
    calls = {"construct": 0, "fallback": [], "commands": [], "state": []}

    class _Logger:
        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    def _get_inverter_controller(**_kwargs):
        calls["construct"] += 1

        async def _curtail(*, home_load_w=None, **_kwargs):
            calls["commands"].append("curtail")
            if capture_limit:
                calls["limit_w"] = home_load_w
            if replace_during == "command_exception":
                hass.data["power_sync"][entry_id] = replacement_entry_data
                raise RuntimeError("stale controller failed after reload")
            return True

        async def _restore(**_kwargs):
            calls["commands"].append("restore")
            return True

        return SimpleNamespace(curtail=_curtail, restore=_restore)

    async def _should_curtail(*_args):
        await asyncio.sleep(0)
        if replace_during == "decision":
            hass.data["power_sync"][entry_id] = replacement_entry_data
        if should_curtail_result is not None:
            return should_curtail_result
        return replace_during in ("live_status", "command_exception")

    async def _get_live_status():
        await asyncio.sleep(0)
        if replace_during == "live_status":
            hass.data["power_sync"][entry_id] = replacement_entry_data
        if live_status_override is not None:
            return live_status_override
        return {"load_power": 100, "battery_power": 0}

    async def _fallback(curtail, reason):
        calls["fallback"].append((curtail, reason))
        return False

    namespace = {
        "Any": object,
        "DOMAIN": "power_sync",
        "hass": hass,
        "entry": entry,
        "aemo_dispatch_generation": old_generation,
        "_is_monitoring_mode": lambda: False,
        "tesla_electric": SimpleNamespace(is_active=lambda *_: False),
        "_entry_value": lambda key, default=None: entry.options.get(
            key, entry.data.get(key, default)
        ),
        "CONF_BATTERY_CURTAILMENT_ENABLED": "battery_curtailment_enabled",
        "CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE": (
            "curtailment_control_in_monitoring_mode"
        ),
        "DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE": False,
        "_LOGGER": _Logger(),
        "get_inverter_controller": _get_inverter_controller,
        "should_curtail_ac_coupled": _should_curtail,
        "_powerwall_curtailment_fallback": _fallback,
        "_set_inverter_control_state": lambda *args, **kwargs: calls["state"].append(args),
        "get_live_status": _get_live_status,
        "INVERTER_CONTROL_MODE_NORMAL": "normal",
        "INVERTER_CONTROL_MODE_LOAD_FOLLOWING": "load_following",
        "INVERTER_CONTROL_MODE_CURTAILED": "curtailed",
        "INVERTER_CONTROL_MODES": {"normal", "load_following", "curtailed"},
        "DEFAULT_INVERTER_PORT": 502,
        "DEFAULT_INVERTER_SLAVE_ID": 1,
    }
    for constant in (
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED",
        "CONF_POWERWALL_OFFGRID_AS_CURTAILMENT",
        "CONF_INVERTER_BRAND",
        "CONF_INVERTER_HOST",
        "CONF_INVERTER_PORT",
        "CONF_INVERTER_SLAVE_ID",
        "CONF_INVERTER_MODEL",
        "CONF_INVERTER_TOKEN",
        "CONF_FRONIUS_LOAD_FOLLOWING",
        "CONF_INVERTER_RATED_POWER_W",
        "CONF_ENPHASE_USERNAME",
        "CONF_ENPHASE_PASSWORD",
        "CONF_ENPHASE_SERIAL",
        "CONF_ENPHASE_NORMAL_PROFILE",
        "CONF_ENPHASE_ZERO_EXPORT_PROFILE",
        "CONF_ENPHASE_IS_INSTALLER",
        "CONF_SIGENERGY_EXPORT_LIMIT_KW",
        "CONF_INVERTER_ENTITY_PREFIX",
        "CONF_INVERTER_FOLLOWER_UNIT_IDS",
    ):
        namespace[constant] = constant.removeprefix("CONF_").lower()

    namespace["Mapping"] = Mapping
    namespace["math"] = math
    exec(_top_level_function_source("_load_following_site_load_w"), namespace)
    exec(_function_source("_aemo_dispatch_entry_data"), namespace)
    exec(
        textwrap.dedent(
            _function_source("_monitoring_mode_allows_curtailment")
        ),
        namespace,
    )
    namespace["ac_inverter_is_same_hybrid"] = lambda: False
    exec(_function_source("apply_inverter_curtailment"), namespace)
    result = asyncio.run(namespace["apply_inverter_curtailment"](True, -1.0, 0.0))
    return result, calls, domain_data, initial_domain_data, replacement_entry_data


@pytest.mark.parametrize("kind", ("replacement", "absent", "stopping"))
def test_stale_ac_curtailment_generation_fails_closed(kind):
    result, calls, domain_data, initial_domain_data, _replacement_entry_data = _stale_ac_curtailment_case(kind)

    assert result is False
    assert calls == {"construct": 0, "fallback": [], "commands": [], "state": []}
    assert domain_data == initial_domain_data


@pytest.mark.parametrize("replace_during", ("decision", "live_status"))
def test_inflight_ac_curtailment_generation_replacement_fails_closed(replace_during):
    result, calls, _domain_data, _initial_domain_data, replacement_entry_data = (
        _stale_ac_curtailment_case("replacement", replace_during=replace_during)
    )

    assert result is False
    assert calls["construct"] == 1
    assert calls["commands"] == []
    assert calls["fallback"] == []
    assert calls["state"] == []
    assert replacement_entry_data["replacement_state"] == "untouched"


def test_stale_controller_exception_does_not_fallback_through_replacement():
    result, calls, _domain_data, _initial_domain_data, replacement_entry_data = (
        _stale_ac_curtailment_case(
            "replacement",
            replace_during="command_exception",
        )
    )

    assert result is False
    assert calls["construct"] == 1
    assert calls["commands"] == ["curtail"]
    assert calls["fallback"] == []
    assert calls["state"] == []
    assert replacement_entry_data["replacement_state"] == "untouched"


@pytest.mark.parametrize("replacement", (False, True))
def test_should_curtail_live_status_await_does_not_recreate_runtime(replacement):
    """The smart decision itself must not write after its generation is gone."""
    entry_id = "entry-id"
    old_generation = object()
    replacement_generation = object()
    old_entry_data = {"aemo_dispatch_generation": old_generation}
    replacement_entry_data = {
        "aemo_dispatch_generation": replacement_generation,
        "replacement_state": "untouched",
    }
    domain_data = {entry_id: old_entry_data}
    hass = SimpleNamespace(data={"power_sync": domain_data})
    entry = SimpleNamespace(entry_id=entry_id, options={}, data={})

    async def _get_live_status():
        await asyncio.sleep(0)
        if replacement:
            domain_data[entry_id] = replacement_entry_data
        else:
            domain_data.pop(entry_id)
        return {
            "solar_power": 3958,
            "battery_power": 5,
            "grid_power": -2851.2,
            "load_power": 1112,
            "battery_soc": 98.9,
        }

    namespace = {
        "Any": object,
        "CONF_INVERTER_RESTORE_SOC": "inverter_restore_soc",
        "DEFAULT_INVERTER_RESTORE_SOC": 90,
        "DOMAIN": "power_sync",
        "aemo_dispatch_generation": old_generation,
        "_LOGGER": SimpleNamespace(
            debug=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
        ),
        "entry": entry,
        "hass": hass,
        "get_live_status": _get_live_status,
            "with_hysteresis": _load_with_hysteresis(),
            "export_earnings_are_uneconomic": lambda value, active, _entry: (
                _load_with_hysteresis()(
                    value,
                    active,
                    enter_threshold=1.0,
                    exit_threshold=1.2,
                )
            ),
    }
    exec(_function_source("_aemo_dispatch_entry_data"), namespace)
    exec(textwrap.dedent(_function_source("should_curtail_ac_coupled")), namespace)

    assert asyncio.run(namespace["should_curtail_ac_coupled"](20.09, 0.0)) is False
    assert domain_data.get(entry_id) is (
        replacement_entry_data if replacement else None
    )
    assert replacement_entry_data["replacement_state"] == "untouched"


def _run_fast_load_following_case(
    kind: str,
    *,
    brand: str = "sungrow",
    model: str = "production",
    host: str = "192.0.2.10",
    current_limit: int | None = None,
    load_power: int | None = 100,
    site_load_power: int | None = None,
    battery_power: int = 0,
    grid_power: float | None = None,
    applied_device_limit_w: int | None = None,
    monitoring_mode: bool = False,
    allow_monitoring_curtailment: bool = False,
    control_mode: str | None = "load_following",
    last_state: str = "curtailed",
    restore_pending: bool = False,
):
    """Run the extracted timer callback against one generation lifecycle."""
    entry_id = "entry-id"
    old_generation = object()
    replacement_generation = object()
    controller_calls = []
    status_calls = []
    state_calls = []

    async def _curtail(*, home_load_w):
        controller_calls.append(home_load_w)
        return True

    # Fronius only writes a power-limit register in load-following mode; the
    # adapter records what it actually applied so the caller cannot report a
    # device limit that was never sent.
    controller = SimpleNamespace(
        curtail=_curtail,
        last_curtail_limit_w=applied_device_limit_w,
        model=model,
    )
    live_entry_data = {
        "aemo_dispatch_generation": old_generation,
        "inverter_control_mode": control_mode,
        "inverter_last_state": last_state,
        "inverter_controller": controller,
        "inverter_power_limit_w": current_limit,
    }
    if kind == "stopping":
        live_entry_data["aemo_dispatch_stopping"] = True
    if restore_pending:
        live_entry_data["inverter_restore_pending"] = True
    replacement_entry_data = {
        "aemo_dispatch_generation": replacement_generation,
        "replacement_state": "untouched",
    }
    domain_data = {entry_id: live_entry_data}
    hass = SimpleNamespace(data={"power_sync": domain_data})
    entry = SimpleNamespace(
        entry_id=entry_id,
        options={
            "curtailment_control_in_monitoring_mode": (
                allow_monitoring_curtailment
            ),
        },
        data={
            "ac_inverter_curtailment_enabled": True,
            "inverter_brand": brand,
            "inverter_host": host,
        },
    )

    async def _get_live_status():
        status_calls.append(True)
        await asyncio.sleep(0)
        if kind == "replacement":
            domain_data[entry_id] = replacement_entry_data
        status = {
            "load_power": load_power,
            "battery_power": battery_power,
            "grid_power": grid_power,
        }
        if site_load_power is not None:
            status["site_load_power"] = site_load_power
        return status

    def _record_state(*args, **kwargs):
        state_calls.append(args)
        replacement_entry_data["last_state_kwargs"] = kwargs

    namespace = {
        "Any": object,
        "asyncio": asyncio,
        "DOMAIN": "power_sync",
        "hass": hass,
        "entry": entry,
        "_is_monitoring_mode": lambda: monitoring_mode,
        "tesla_electric": SimpleNamespace(is_active=lambda *_: False),
        "_entry_value": lambda key, default=None: entry.options.get(
            key, entry.data.get(key, default)
        ),
        "CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE": (
            "curtailment_control_in_monitoring_mode"
        ),
        "DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE": False,
        "aemo_dispatch_generation": old_generation,
        "_LOGGER": SimpleNamespace(
            debug=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
        "get_live_status": _get_live_status,
        "_set_inverter_control_state": _record_state,
        "datetime": __import__("datetime").datetime,
        "timedelta": __import__("datetime").timedelta,
        "INVERTER_CONTROL_MODE_NORMAL": "normal",
        "INVERTER_CONTROL_MODE_LOAD_FOLLOWING": "load_following",
        "INVERTER_CONTROL_MODE_SHUTDOWN": "shutdown",
        "INVERTER_CONTROL_MODE_CURTAILED": "curtailed",
        "INVERTER_CONTROL_MODES": {"normal", "load_following", "shutdown", "curtailed"},
    }
    for constant in (
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED",
        "CONF_INVERTER_BRAND",
        "CONF_INVERTER_HOST",
    ):
        namespace[constant] = constant.removeprefix("CONF_").lower()

    namespace["Mapping"] = Mapping
    namespace["math"] = math
    exec(_top_level_function_source("_load_following_site_load_w"), namespace)
    exec(_function_source("_aemo_dispatch_entry_data"), namespace)
    exec(
        textwrap.dedent(
            _function_source("_monitoring_mode_allows_curtailment")
        ),
        namespace,
    )
    namespace["ac_inverter_is_same_hybrid"] = lambda: False
    exec(_function_source("fast_load_following_update"), namespace)
    result = asyncio.run(namespace["fast_load_following_update"](SimpleNamespace(second=0)))
    return result, status_calls, controller_calls, state_calls, replacement_entry_data


def test_load_following_uses_gross_site_load_for_initial_and_refresh():
    """Ticket #90: an EV-excluded home load must not cap the AC inverter."""
    result, calls, _domain_data, _initial_domain_data, _replacement = (
        _stale_ac_curtailment_case(
            "live",
            live_status_override={
                "load_power": 557,
                "site_load_power": 2_857,
                "battery_power": 2_320,
            },
            should_curtail_result=True,
            capture_limit=True,
        )
    )

    assert result is True
    assert calls["commands"] == ["curtail"]
    assert calls["limit_w"] == 2_857

    _result, _status_calls, controller_calls, _state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            brand="fronius",
            load_power=557,
            site_load_power=2_857,
            battery_power=2_320,
        )
    )

    assert controller_calls == [2_857]


@pytest.mark.parametrize("brand", ["solaredge", "sungrow", "goodwe"])
@pytest.mark.parametrize("control_mode", ["curtailed", None])
def test_device_reported_curtailment_is_not_refreshed_as_powersync_limit(
    brand, control_mode
):
    """Ticket #479: inverter throttling seen by the status poll is not ours.

    The poll records "curtailed" (or leaves no mode) when the inverter limits
    itself, e.g. clipping or another controller's export limit.  The fast
    timer must not turn that into a PowerSync load-following write.
    """
    _result, status_calls, controller_calls, state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            brand=brand,
            load_power=2_361,
            control_mode=control_mode,
        )
    )

    assert controller_calls == []
    assert status_calls == []
    assert state_calls == []


@pytest.mark.parametrize("control_mode", ["load_following", "shutdown"])
def test_powersync_owned_modes_still_reach_fast_refresh_gate(control_mode):
    _result, _status_calls, controller_calls, _state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            brand="solaredge",
            load_power=2_361,
            control_mode=control_mode,
        )
    )

    # Load following refreshes; non-Enphase shutdown keeps its existing no-op.
    assert controller_calls == ([2_361] if control_mode == "load_following" else [])


def test_fronius_simple_mode_curtailed_command_is_still_refreshed():
    _result, _status_calls, controller_calls, _state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            brand="fronius",
            load_power=2_361,
            control_mode="curtailed",
        )
    )

    assert controller_calls == [2_361]


def test_restore_pending_blocks_fast_relimit_until_next_decision():
    """An unconfirmed restore must not be followed by a fresh 30s limit.

    SolarEdge restore() fails closed when its readback is not 100%, e.g. while
    another controller also writes the active power limit.  The retained
    load-following mode is a retry obligation, not permission to re-curtail.
    """
    _result, status_calls, controller_calls, state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            brand="solaredge",
            load_power=2_361,
            restore_pending=True,
        )
    )

    assert controller_calls == []
    assert status_calls == []
    assert state_calls == []


def test_load_following_preserves_legacy_load_and_battery_charge_addition():
    _result, _status_calls, controller_calls, _state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            load_power=557,
            battery_power=-1_000,
        )
    )

    assert controller_calls == [1_557]


def test_load_following_fails_closed_for_incomplete_home_load():
    _result, status_calls, controller_calls, _state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            load_power=None,
            site_load_power=2_857,
        )
    )

    assert status_calls == [True]
    assert controller_calls == []


@pytest.mark.parametrize("kind", ("stopping", "replacement", "live"))
def test_fast_load_following_update_generation_fence(kind):
    result, status_calls, controller_calls, state_calls, replacement_entry_data = (
        _run_fast_load_following_case(kind)
    )

    assert result is None
    assert status_calls == ([] if kind == "stopping" else [True])
    assert controller_calls == ([100] if kind == "live" else [])
    assert state_calls == ([('load_following', 100)] if kind == "live" else [])
    assert replacement_entry_data["replacement_state"] == "untouched"


@pytest.mark.parametrize("allow_monitoring_curtailment", (False, True))
def test_fast_load_following_monitoring_mode_permission(
    allow_monitoring_curtailment,
):
    _result, status_calls, controller_calls, state_calls, _replacement = (
        _run_fast_load_following_case(
            "live",
            monitoring_mode=True,
            allow_monitoring_curtailment=allow_monitoring_curtailment,
        )
    )

    assert status_calls == ([True] if allow_monitoring_curtailment else [])
    assert controller_calls == ([100] if allow_monitoring_curtailment else [])
    assert state_calls == (
        [('load_following', 100)] if allow_monitoring_curtailment else []
    )


def test_fronius_ac_inverter_uses_load_following_and_fast_refresh():
    curtail_source = _function_source("apply_inverter_curtailment")
    init_source = INIT_PATH.read_text()
    refresh_source = init_source[
        init_source.index("async def fast_load_following_update"):
        init_source.index("# Set up automatic AEMO spike check")
    ]

    assert '"fronius"' in curtail_source[
        curtail_source.index("if inverter_brand in ("):
        curtail_source.index("_LOGGER.info(f\"🔴 Curtailing inverter")
    ]
    assert '"fronius"' in refresh_source[
        refresh_source.index("if inverter_brand not in ("):
        refresh_source.index("# Get inverter controller")
    ]


def test_fronius_matching_cached_target_reapplies_while_export_persists():
    _result, status_calls, controller_calls, state_calls, replacement = (
        _run_fast_load_following_case(
            "live",
            brand="fronius",
            current_limit=1_440,
            load_power=1_440,
            grid_power=-600.0,
            applied_device_limit_w=1_440,
        )
    )

    assert status_calls == [True]
    assert controller_calls == [1_440]
    assert state_calls == [("load_following", 1_440)]
    assert replacement["last_state_kwargs"] == {
        "update_dpel_time": False,
        "device_limit_confirmed": True,
        "physical_converged": False,
        "residual_export_w": 600.0,
    }


def _cached_fronius_live_status(
    *,
    last_update_success: bool = True,
    telemetry_ready: bool = True,
    updated_at: datetime | None = None,
):
    """Run the cached-status guard without loading Home Assistant."""
    entry_id = "entry-id"
    coordinator = SimpleNamespace(
        data={
            "telemetry_ready": telemetry_ready,
            "load_power": 1.2,
            "solar_power": 0.0,
            "grid_power": -0.4,
            "battery_power": 0.0,
        },
        last_update_success=last_update_success,
        last_update_success_time=updated_at,
        update_interval=timedelta(seconds=30),
    )
    hass = SimpleNamespace(
        data={
            "power_sync": {
                entry_id: {
                    "fronius_reserva_coordinator": coordinator,
                    "inverter_last_state": "curtailed",
                }
            }
        }
    )
    live_status, _configured = _live_status_module().site_live_status(
        hass.data["power_sync"][entry_id], datetime.now(timezone.utc),
    )
    return live_status


def test_fronius_load_following_rejects_failed_not_ready_or_stale_snapshot():
    now = datetime.now(timezone.utc)

    assert _cached_fronius_live_status(updated_at=now)["load_power"] == 1200
    assert _cached_fronius_live_status(
        last_update_success=False, updated_at=now
    ) is None
    assert _cached_fronius_live_status(
        telemetry_ready=False, updated_at=now
    ) is None
    assert _cached_fronius_live_status(
        updated_at=now - timedelta(seconds=121)
    ) is None


def test_fronius_initial_load_following_requires_a_fresh_load_target():
    source = _function_source("apply_inverter_curtailment")

    assert "_load_following_site_load_w(live_status)" in source
    assert 'and fronius_load_following' in source
    assert 'and home_load_w is None' in source
    assert "Skipping Fronius load-following limit because fresh" in source


def test_fronius_missing_live_sample_marks_physical_effect_unknown():
    source = _function_source("fast_load_following_update")

    assert "_load_following_site_load_w(live_status)" in source
    assert 'entry_data.pop("inverter_curtailment_physical_converged", None)' in source
    assert 'entry_data.pop("inverter_curtailment_residual_export_w", None)' in source


def test_fronius_simple_mode_reapply_reports_no_device_limit():
    """Ticket #226: simple mode writes no limit, so none may be reported."""
    _result, status_calls, controller_calls, state_calls, replacement = (
        _run_fast_load_following_case(
            "live",
            brand="fronius",
            current_limit=None,
            load_power=1_066,
            grid_power=-8_477.0,
            applied_device_limit_w=None,
        )
    )

    assert status_calls == [True]
    assert controller_calls == [1_066]
    assert state_calls == [("curtailed", None)]
    assert replacement["last_state_kwargs"] == {
        "device_limit_confirmed": False,
        "physical_converged": False,
        "residual_export_w": 8_477.0,
    }


def test_fronius_initial_ack_does_not_claim_an_unwritten_limit():
    source = _function_source("apply_inverter_curtailment")

    # The apply path must distinguish the two Fronius modes...
    assert "last_curtail_limit_w" in source
    assert "Fronius simple-mode curtailment applied at %s" in source
    assert "no device power limit is set" in source
    assert "Fronius load-following limit of %dW applied at" in source
    # ...and must never re-assert the old unconditional confirmation.
    assert "Fronius limit confirmed at %dW" not in source
    assert "within the 100W convergence threshold" not in source

    # Physical convergence is owned by the 30s cycle, which re-reads live
    # status; the apply path only has telemetry captured before the command.
    success_branch = source[source.index("if success:"):]
    assert "physical_converged=" not in success_branch.split("else:")[0]


def test_sungrow_restore_can_skip_verification_readback():
    source = _class_method_source(SUNGROW_INVERTER_PATH, "SungrowController", "restore")

    assert "verify: bool = True" in source
    verify_index = source.index("if verify:")
    get_status_index = source.index("state = await self.get_status()")

    assert verify_index < get_status_index


def test_hybrid_curtailment_handlers_use_tariff_schedule_fallback():
    for handler_name, state_key in (
        ("handle_foxess_curtailment", "foxess_curtailment_state"),
        ("handle_sigenergy_curtailment", "sigenergy_curtailment_state"),
        ("handle_alphaess_curtailment", "alphaess_curtailment_state"),
        ("_handle_goodwe_curtailment_locked", "goodwe_curtailment_state"),
        ("handle_solaredge_curtailment", "solaredge_curtailment_state"),
    ):
        handler = _function_source(handler_name)

        assert state_key in handler
        assert "get_current_prices_for_curtailment" in handler
        assert "using feed-in price from tariff schedule" in handler


def test_sigenergy_releases_zero_export_for_active_solar_surplus_ev():
    """Ticket #38: zero export must not trap an internally-owned EV at its probe current."""
    handler = _function_source("handle_sigenergy_curtailment")

    headroom_index = handler.index("ev_needs_headroom = (")
    restore_index = handler.index("Sigenergy curtailment RESTORED: solar surplus EV needs PV")
    zero_export_index = handler.index("Sigenergy curtailment TRIGGERED")

    assert "await _active_solar_surplus_ev_needs_inverter_headroom()" in handler
    assert "if export_uneconomic and ev_needs_headroom:" in handler
    assert "success = await controller.restore()" in handler[restore_index:zero_export_index]
    assert 'entry_data["sigenergy_curtailment_state"] = "normal"' in handler[
        restore_index:zero_export_index
    ]
    assert headroom_index < restore_index < zero_export_index

    class _Controller:
        def __init__(self):
            self.curtail_calls = 0
            self.restore_calls = 0

        async def curtail(self):
            self.curtail_calls += 1
            return True

        async def restore(self):
            self.restore_calls += 1
            return True

    controller = _Controller()

    async def _async_true():
        return True

    entry_data = {
        "sigenergy_curtailment_state": "curtailed",
        "sigenergy_coordinator": SimpleNamespace(_controller=controller),
    }
    entry = SimpleNamespace(
        entry_id="entry-id",
        options={"sigenergy_dc_curtailment_enabled": True},
        data={},
    )
    namespace = {
        "DOMAIN": "power_sync",
        "CONF_SIGENERGY_DC_CURTAILMENT_ENABLED": "sigenergy_dc_curtailment_enabled",
        "entry": entry,
        "hass": SimpleNamespace(data={"power_sync": {entry.entry_id: entry_data}}),
        "_LOGGER": SimpleNamespace(
            debug=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
            warning=lambda *_args, **_kwargs: None,
            error=lambda *_args, **_kwargs: None,
        ),
        "export_earnings_are_uneconomic": lambda *_args: True,
        "_active_solar_surplus_ev_needs_inverter_headroom": lambda: _async_true(),
        "_direct_dc_curtailment_write_allowed": lambda: True,
    }
    exec(textwrap.dedent(handler), namespace)

    asyncio.run(namespace["handle_sigenergy_curtailment"](feedin_price=0.0))

    assert controller.restore_calls == 1
    assert controller.curtail_calls == 0
    assert entry_data["sigenergy_curtailment_state"] == "normal"


def test_goodwe_curtailment_state_is_initialized():
    source = INIT_PATH.read_text()

    assert '"goodwe_curtailment_state": "normal"' in source
    assert source.index('"goodwe_coordinator": goodwe_coordinator') < source.index(
        '"goodwe_curtailment_state": "normal"'
    )


def test_goodwe_curtailment_periodically_reapplies_export_limit():
    handler = _function_source("_handle_goodwe_curtailment_locked")

    assert "_last_goodwe_curtailment_reapply" in handler
    assert "GoodWe curtailment RE-APPLY" in handler
    assert '_needs_reapply = current_state == "curtailed"' in handler
    assert 'current_state not in {"curtailed", "pending"}' in handler
    assert "or _needs_reapply" in handler
    assert "or _pending_retry_due" in handler
    assert 'entry_data["_last_goodwe_curtailment_reapply"] = _now' in handler
    assert 'entry_data.pop("_last_goodwe_curtailment_reapply", None)' in handler


def test_goodwe_curtailment_releases_limit_before_force_discharge():
    handler = _function_source("handle_force_discharge")
    helper = _function_source("_restore_goodwe_curtailment_for_export")

    assert handler.count("lambda _guarded_w: _restore_goodwe_curtailment_for_export(") >= 2
    release_index = handler.index(
        'lambda _guarded_w: _restore_goodwe_curtailment_for_export(\n                        entry_data,\n                        "optimizer force discharge",'
    )
    optimizer_force_index = handler.index(
        "lambda guarded_w: goodwe_coord.force_discharge("
    )
    manual_release_index = handler.index(
        'lambda _guarded_w: _restore_goodwe_curtailment_for_export(\n                        entry_data,\n                        "force discharge",'
    )
    manual_force_index = handler.rindex(
        "lambda guarded_w: goodwe_coord.force_discharge("
    )

    assert release_index < optimizer_force_index
    assert manual_release_index < manual_force_index
    assert "controller.restore(\n                allow_zero_export_limit=False," in helper
    assert "preserve_unowned_limit=not owns_export_limit," in helper


class _GoodWeExportLimiter:
    """Direct goodwe-library inverter fake holding the export-limit pair."""

    def __init__(self, enabled: int, limit: int) -> None:
        self.settings = {"grid_export": enabled, "grid_export_limit": limit}
        self.writes: list[tuple[str, int]] = []

    async def set_grid_export_limit(self, value: int) -> None:
        self.writes.append(("grid_export_limit", value))
        self.settings["grid_export_limit"] = value

    async def write_setting(self, setting_id: str, value: int) -> None:
        self.writes.append((setting_id, value))
        self.settings[setting_id] = value

    async def read_setting(self, setting_id: str) -> int:
        return self.settings[setting_id]


def _run_goodwe_export_release(
    inverter: _GoodWeExportLimiter,
    *,
    curtailment_state: str = "normal",
    curtail_first: bool = False,
):
    """Run the real pre-export helper against the real direct controller."""
    spec = importlib.util.spec_from_file_location(
        "power_sync_goodwe_battery_for_release_test",
        ROOT / "custom_components" / "power_sync" / "inverters" / "goodwe_battery.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    controller = module.GoodWeBatteryController("192.0.2.10", port=502)
    controller._inverter = inverter

    async def connect() -> bool:
        return True

    controller.connect = connect
    if curtail_first:
        assert asyncio.run(controller.curtail())
        inverter.writes.clear()

    logs: list[tuple[str, str]] = []

    class _Logger:
        def __getattr__(self, level):
            return lambda message, *args, **_kwargs: logs.append(
                (level, message % args if args else message)
            )

    namespace = {
        "_LOGGER": _Logger(),
        "hass": SimpleNamespace(),
        "entry": SimpleNamespace(entry_id="entry"),
        "async_dispatcher_send": lambda *_args, **_kwargs: None,
        "_update_powerwall_store": None,
    }
    exec(textwrap.dedent(_function_source("_restore_goodwe_curtailment_for_export")), namespace)
    entry_data = {
        "goodwe_coordinator": SimpleNamespace(_controller=controller),
        "goodwe_curtailment_state": curtailment_state,
    }
    result = asyncio.run(
        namespace["_restore_goodwe_curtailment_for_export"](
            entry_data, "optimizer force discharge", force=True
        )
    )
    return result, entry_data, logs


def test_goodwe_force_discharge_keeps_export_limit_powersync_never_set():
    """Discord #213: curtailment off, inverter limiter enabled at 6000 W.

    The forced pre-export release must not replace the installer's limit with
    unlimited export, must not log a curtailment release, and must not depend
    on an immediate readback of a write it never needed to make.
    """
    inverter = _GoodWeExportLimiter(1, 6000)

    result, entry_data, logs = _run_goodwe_export_release(inverter)

    assert result is True
    assert inverter.writes == []
    assert inverter.settings == {"grid_export": 1, "grid_export_limit": 6000}
    assert entry_data["goodwe_curtailment_state"] == "normal"
    assert not any("RELEASED" in message for _level, message in logs)
    assert not any(level in {"error", "warning"} for level, _message in logs)


def test_goodwe_force_discharge_still_releases_unowned_zero_export_hold():
    inverter = _GoodWeExportLimiter(1, 0)

    result, _entry_data, _logs = _run_goodwe_export_release(inverter)

    assert result is True
    assert inverter.writes == [("grid_export_limit", 65535), ("grid_export", 0)]


@pytest.mark.parametrize("curtailment_state", ["curtailed", "normal"])
def test_goodwe_force_discharge_restores_powersync_curtailment_baseline(
    curtailment_state,
):
    """A saved snapshot means PowerSync owns the hold, whatever the state says."""
    inverter = _GoodWeExportLimiter(1, 6000)

    result, entry_data, logs = _run_goodwe_export_release(
        inverter, curtailment_state=curtailment_state, curtail_first=True
    )

    assert result is True
    assert inverter.writes == [("grid_export_limit", 6000), ("grid_export", 1)]
    assert inverter.settings == {"grid_export": 1, "grid_export_limit": 6000}
    assert entry_data["goodwe_curtailment_state"] == "normal"
    assert any("RELEASED" in message for level, message in logs if level == "info")


def test_goodwe_force_discharge_fails_closed_when_curtailment_restore_fails():
    """A failed direct-GoodWe release must never be followed by force export."""
    handler = _function_source("handle_force_discharge")

    optimizer_branch = handler[
        handler.index('"optimizer force discharge"') : handler.index(
            "goodwe_discharge_result =", handler.index('"optimizer force discharge"')
        )
    ]
    manual_start = handler.index(
        'lambda _guarded_w: _restore_goodwe_curtailment_for_export(\n'
        '                        entry_data,\n'
        '                        "force discharge",'
    )
    manual_branch = handler[
        manual_start : handler.index("discharge_result =", manual_start)
    ]

    assert "goodwe_curtailment_restore_result" in optimizer_branch
    assert "if not goodwe_curtailment_restore_result:" in optimizer_branch
    assert '"GoodWe curtailment restore before optimizer force discharge "' in optimizer_branch
    assert '"was not confirmed"' in optimizer_branch
    assert "goodwe_curtailment_restore_result" in manual_branch
    assert "if not goodwe_curtailment_restore_result:" in manual_branch
    assert 'force_discharge_state["active"] = False' in manual_branch
    assert '"GoodWe force discharge blocked: curtailment restore "' in manual_branch
    assert '"was not confirmed"' in manual_branch


def test_goodwe_curtailment_does_not_reapply_during_force_export():
    handler = _function_source("_handle_goodwe_curtailment_locked")
    helper = _function_source("_goodwe_force_export_active")

    assert "get_active_force_state" in helper
    assert 'active_force.get("type") == "discharge"' in helper
    assert "if _goodwe_force_export_active(entry_data):" in handler
    assert '"active force discharge"' in handler
    assert "GoodWe curtailment skipped while force discharge/export is active" in handler


def test_solaredge_curtailment_releases_limit_during_force_dispatch():
    handler = _function_source("handle_solaredge_curtailment")
    active_helper = _function_source("_solaredge_force_dispatch_active")
    restore_helper = _function_source("_restore_solaredge_curtailment_for_dispatch")

    assert "force_charge_state.get(\"active\")" in active_helper
    assert "get_active_force_state" in active_helper
    assert "_optimizer_current_force_action_matches(\"charge\")" in active_helper
    assert "_solaredge_curtailment_write(coordinator, controller, controller.restore)" in restore_helper
    assert "solaredge_curtailment_state" in restore_helper
    assert "if _solaredge_force_dispatch_active(entry_data):" in handler
    assert '"active force dispatch"' in handler
    assert "SolarEdge curtailment skipped while force dispatch is active" in handler


def test_solaredge_force_dispatch_releases_active_power_curtailment_first():
    charge_handler = _function_source("handle_force_charge")
    discharge_handler = _function_source("handle_force_discharge")

    assert charge_handler.count("await _restore_solaredge_curtailment_for_dispatch(") >= 2
    optimizer_charge_release = charge_handler.index(
        'await _restore_solaredge_curtailment_for_dispatch(\n                    entry_data,\n                    "optimizer force charge",'
    )
    optimizer_charge_call = charge_handler.index(
        "await solaredge_coord.force_charge(duration, power_w=power_w, automatic=True)"
    )
    manual_charge_release = charge_handler.rindex(
        'await _restore_solaredge_curtailment_for_dispatch(\n                entry_data,\n                "force charge",'
    )
    # Commit 72621ea9 ("fix(solaredge): preserve force lifecycle until
    # confirmation") moved the manual call into a lambda handed to
    # _commit_solaredge_force_transition, so anchor on the call itself.
    manual_charge_call = charge_handler.rindex(
        "lambda: solaredge_coord.force_charge("
    )

    assert discharge_handler.count("lambda _guarded_w: _restore_solaredge_curtailment_for_dispatch(") >= 2
    optimizer_discharge_release = discharge_handler.index(
        'lambda _guarded_w: _restore_solaredge_curtailment_for_dispatch(\n                        entry_data,\n                        "optimizer force discharge",'
    )
    optimizer_discharge_call = discharge_handler.index(
        "lambda guarded_w: solaredge_coord.force_discharge("
    )
    manual_discharge_release = discharge_handler.rindex(
        'lambda _guarded_w: _restore_solaredge_curtailment_for_dispatch(\n                    entry_data,\n                    "force discharge",'
    )
    manual_discharge_call = discharge_handler.rindex(
        "lambda guarded_w: solaredge_coord.force_discharge("
    )

    assert optimizer_charge_release < optimizer_charge_call
    assert manual_charge_release < manual_charge_call
    assert optimizer_discharge_release < optimizer_discharge_call
    assert manual_discharge_release < manual_discharge_call


def test_periodic_solar_curtailment_routes_to_sungrow_before_tesla_path():
    handler = _function_source("handle_solar_curtailment_check")
    pre_tesla_path = handler[: handler.index("if token_getter is None:")]

    assert "if is_sungrow:" in pre_tesla_path
    assert "await handle_sungrow_curtailment()" in pre_tesla_path


def test_goodwe_runs_a_separate_ac_inverter_controller_after_its_own_handler():
    """#20: GoodWe's native path must not consume a separate Enphase path."""
    calls: list[tuple[str, dict]] = []

    async def handle_goodwe_curtailment(**kwargs):
        calls.append(("goodwe", kwargs))

    async def handle_ac_inverter_curtailment_only(**kwargs):
        calls.append(("ac", kwargs))

    namespace = {
        "entry": SimpleNamespace(
            options={"ac_inverter_curtailment_enabled": True},
            data={},
        ),
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED": "ac_inverter_curtailment_enabled",
        "handle_goodwe_curtailment": handle_goodwe_curtailment,
        "handle_ac_inverter_curtailment_only": handle_ac_inverter_curtailment_only,
        "ac_inverter_is_same_hybrid": lambda: False,
    }
    exec(
        textwrap.dedent(_function_source("handle_goodwe_and_ac_inverter_curtailment")),
        namespace,
    )

    asyncio.run(
        namespace["handle_goodwe_and_ac_inverter_curtailment"](
            feedin_price=6.0,
            import_price=17.0,
            price_source="websocket",
        )
    )

    assert [name for name, _kwargs in calls] == ["goodwe", "ac"]
    assert calls[1][1] == {
        "feedin_price": 6.0,
        "import_price": 17.0,
        "price_source": "websocket",
        "refresh_prices": False,
    }


def test_solar_curtailment_runs_startup_check_before_first_periodic_tick():
    source = INIT_PATH.read_text()
    setup_section = source[
        source.index("# Set up automatic curtailment check every 5 minutes"):
        source.index("# Set up Flow Power v2 tariff rate refresh")
    ]

    assert "async def _startup_curtailment_check" in setup_section
    assert "await asyncio.sleep(5)" in setup_section
    assert "await handle_solar_curtailment_check(None)" in setup_section
    assert "hass.async_create_task(_startup_curtailment_check())" in setup_section
    assert "EVENT_HOMEASSISTANT_STARTED" in setup_section
    assert "_monitoring_mode_allows_curtailment" in setup_section


def test_periodic_solar_curtailment_routes_ac_inverter_without_tesla_token():
    handler = _function_source("handle_solar_curtailment_check")
    token_guard = handler[handler.index("if token_getter is None:"):]

    assert "CONF_AC_INVERTER_CURTAILMENT_ENABLED" in token_guard
    assert "await handle_ac_inverter_curtailment_only(refresh_prices=True)" in token_guard
    assert token_guard.index("await handle_ac_inverter_curtailment_only") < token_guard.index(
        "Solar curtailment skipped - no Tesla API token getter available"
    )


def test_ac_curtailment_live_status_uses_non_tesla_coordinator_before_api():
    helper = _function_source("_get_cached_live_status")
    live_status = _function_source("get_live_status")
    keys = _live_status_module().SITE_LIVE_STATUS_COORDINATOR_KEYS

    assert "site_live_status(entry_data" in helper
    for key in ("fronius_reserva_coordinator", "goodwe_coordinator", "solaredge_coordinator"):
        assert key in keys
    assert "cached_status = _get_cached_live_status()" in live_status
    assert "if not callable(token_getter):" in live_status
    assert live_status.index("cached_status = _get_cached_live_status()") < live_status.index(
        "if not callable(token_getter):"
    )


def test_ac_coupled_curtails_zero_export_when_exporting_and_battery_not_absorbing():
    async def get_live_status():
        return {
            "solar_power": 3958,
            "battery_power": 5,
            "grid_power": -2851.2,
            "load_power": 1112,
            "battery_soc": 98.9,
        }

    entry_data = {}

    namespace = {
        "CONF_INVERTER_RESTORE_SOC": "inverter_restore_soc",
        "DEFAULT_INVERTER_RESTORE_SOC": 90,
        "_LOGGER": SimpleNamespace(
            debug=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
        ),
        "entry": SimpleNamespace(options={}, data={}, entry_id="test_entry"),
        "get_live_status": get_live_status,
        "hass": SimpleNamespace(data={}),
        "DOMAIN": "power_sync",
        "with_hysteresis": _load_with_hysteresis(),
        "export_earnings_are_uneconomic": lambda value, active, _entry: (
            _load_with_hysteresis()(
                value,
                active,
                enter_threshold=1.0,
                exit_threshold=1.2,
            )
        ),
        "_aemo_dispatch_entry_data": lambda: entry_data,
    }
    exec(textwrap.dedent(_function_source("should_curtail_ac_coupled")), namespace)

    assert asyncio.run(namespace["should_curtail_ac_coupled"](20.09, 0.0)) is True


@pytest.mark.parametrize(
    "handler_name,arguments",
    (
        ("handle_solar_curtailment_check", (None,)),
        ("handle_solar_curtailment_with_websocket_data", ({},)),
    ),
)
def test_solar_curtailment_monitoring_mode_blocks_automatic_command_routes(
    handler_name, arguments,
):
    periodic_handler = _function_source("handle_solar_curtailment_check")
    websocket_handler = _function_source("handle_solar_curtailment_with_websocket_data")

    assert "_monitoring_mode_allows_curtailment" in periodic_handler
    assert "_monitoring_mode_allows_curtailment" in websocket_handler
    assert "Would check solar curtailment" in periodic_handler
    assert "Would check solar curtailment" in websocket_handler

    messages = []
    entry = SimpleNamespace(
        entry_id="entry-id",
        options={"battery_curtailment_enabled": True},
        data={},
    )
    namespace = {
        "ServiceCall": object,
        "_is_monitoring_mode": lambda: True,
        "tesla_electric": SimpleNamespace(is_active=lambda *_: False),
        "_entry_value": lambda key, default=None: entry.options.get(
            key, entry.data.get(key, default)
        ),
        "entry": entry,
        "hass": SimpleNamespace(data={"power_sync": {"entry-id": {}}}),
        "DOMAIN": "power_sync",
        "CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE": (
            "curtailment_control_in_monitoring_mode"
        ),
        "DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE": False,
        "CONF_BATTERY_CURTAILMENT_ENABLED": "battery_curtailment_enabled",
        "_effective_solar_curtailment_enabled": lambda: True,
        "_ac_only_solar_curtailment_enabled": lambda: False,
        "_LOGGER": SimpleNamespace(info=lambda message: messages.append(message)),
    }
    exec(
        textwrap.dedent(
            _function_source("_monitoring_mode_allows_curtailment")
        ),
        namespace,
    )
    exec(textwrap.dedent(_function_source(handler_name)), namespace)

    assert asyncio.run(namespace[handler_name](*arguments)) is None
    assert messages and "[MONITORING]" in messages[0]


@pytest.mark.parametrize(
    "handler_name,arguments",
    (
        ("handle_solar_curtailment_check", (None,)),
        ("handle_solar_curtailment_with_websocket_data", ({},)),
    ),
)
def test_solar_curtailment_monitoring_mode_explicit_permission_routes_control(
    handler_name, arguments,
):
    """An explicit curtailment permission is a narrow automatic-route carveout."""
    calls = []
    entry = SimpleNamespace(
        entry_id="entry-id",
        options={
            "battery_curtailment_enabled": True,
            "curtailment_control_in_monitoring_mode": True,
        },
        data={},
    )

    async def _handle_sungrow_curtailment(**_kwargs):
        calls.append("sungrow")

    namespace = {
        "ServiceCall": object,
        "_is_monitoring_mode": lambda: True,
        "tesla_electric": SimpleNamespace(is_active=lambda *_: False),
        "_entry_value": lambda key, default=None: entry.options.get(
            key, entry.data.get(key, default)
        ),
        "entry": entry,
        "hass": SimpleNamespace(data={"power_sync": {"entry-id": {}}}),
        "DOMAIN": "power_sync",
        "CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE": (
            "curtailment_control_in_monitoring_mode"
        ),
        "DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE": False,
        "CONF_BATTERY_CURTAILMENT_ENABLED": "battery_curtailment_enabled",
        "_effective_solar_curtailment_enabled": lambda: True,
        "_ac_only_solar_curtailment_enabled": lambda: False,
        "_LOGGER": SimpleNamespace(
            info=lambda *args, **kwargs: None,
            debug=lambda *args, **kwargs: None,
        ),
        "is_foxess": False,
        "is_solplanet": False,
        "is_sigenergy": False,
        "is_alphaess": False,
        "is_goodwe": False,
        "is_sungrow": True,
        "is_solaredge": False,
        "token_getter": None,
        "handle_sungrow_curtailment": _handle_sungrow_curtailment,
        "async_dispatcher_send": lambda *args, **kwargs: None,
    }
    exec(
        textwrap.dedent(
            _function_source("_monitoring_mode_allows_curtailment")
        ),
        namespace,
    )
    exec(textwrap.dedent(_function_source(handler_name)), namespace)

    assert asyncio.run(namespace[handler_name](*arguments)) is None
    assert calls == ["sungrow"]


def test_monitoring_permission_does_not_weaken_unrelated_control_gates():
    helper = _function_source("_monitoring_mode_should_block_control")
    assert "_is_monitoring_mode()" in helper
    assert "_monitoring_mode_allows_curtailment" not in helper

    for handler_name in (
        "handle_force_charge",
        "handle_force_discharge",
        "handle_set_operation_mode",
        "handle_set_backup_reserve",
    ):
        handler = _function_source(handler_name)
        assert "_monitoring_mode_should_block_control(call)" in handler
        assert "_monitoring_mode_allows_curtailment" not in handler


def test_periodic_tesla_curtailment_uses_any_provider_price_source():
    handler = _function_source("handle_solar_curtailment_check")

    assert "get_current_prices_for_curtailment(" in handler
    assert "price_coordinators = (" in handler
    assert "tariff_schedule" in handler
    assert "No feed-in price available for curtailment check" in handler
    assert "no price coordinator available" not in handler


def test_websocket_solar_curtailment_routes_to_sungrow_with_prices():
    handler = _function_source("handle_solar_curtailment_with_websocket_data")
    pre_tesla_path = handler[: handler.index("if token_getter is None:")]

    assert "if is_sungrow:" in pre_tesla_path
    assert (
        "await handle_sungrow_curtailment("
        "feedin_price=feedin_price, import_price=import_price)"
    ) in pre_tesla_path


def test_websocket_solar_curtailment_routes_goodwe_and_ac_inverter_with_prices():
    handler = _function_source("handle_solar_curtailment_with_websocket_data")
    pre_tesla_path = handler[: handler.index("if token_getter is None:")]

    assert "if is_goodwe:" in pre_tesla_path
    assert "await handle_goodwe_and_ac_inverter_curtailment(" in pre_tesla_path
    assert 'price_source="websocket"' in pre_tesla_path


def test_websocket_solar_curtailment_routes_ac_inverter_without_tesla_token():
    handler = _function_source("handle_solar_curtailment_with_websocket_data")
    token_guard = handler[handler.index("if token_getter is None:"):]

    assert "CONF_AC_INVERTER_CURTAILMENT_ENABLED" in token_guard
    assert "await handle_ac_inverter_curtailment_only(" in token_guard
    assert 'price_source="websocket"' in token_guard
    assert token_guard.index("await handle_ac_inverter_curtailment_only") < token_guard.index(
        "Solar curtailment skipped - no Tesla API token getter available"
    )


def test_websocket_tesla_curtailment_falls_back_to_any_provider_price_source():
    handler = _function_source("handle_solar_curtailment_with_websocket_data")

    assert "get_current_prices_for_curtailment(" in handler
    assert "price_source = \"websocket\"" in handler
    assert "No feed-in price available for websocket curtailment check" in handler


def test_curtailment_price_fallback_uses_tariff_schedule():
    namespace = {
        "Any": object,
        "get_current_price_from_tariff_schedule": lambda tariff: (31.0, 5.0, "PEAK"),
    }
    exec(_top_level_function_source("get_current_prices_for_curtailment"), namespace)

    feedin_price, import_price, source = namespace[
        "get_current_prices_for_curtailment"
    ]({"tariff_schedule": {"tou_periods": {"PEAK": []}}}, ())

    assert feedin_price == -5.0
    assert import_price == 31.0
    assert source == "tariff_schedule"


def test_curtailment_price_fallback_preserves_negative_export_earnings():
    namespace = {
        "Any": object,
        "get_current_price_from_tariff_schedule": lambda tariff: (31.0, -2.5, "PEAK"),
    }
    exec(_top_level_function_source("get_current_prices_for_curtailment"), namespace)

    feedin_price, import_price, source = namespace[
        "get_current_prices_for_curtailment"
    ]({"tariff_schedule": {"tou_periods": {"PEAK": []}}}, ())

    assert feedin_price == 2.5
    assert import_price == 31.0
    assert source == "tariff_schedule"


def test_unknown_octopus_export_cannot_trigger_curtailment_from_tariff_fallback():
    namespace = {
        "Any": object,
        "get_current_price_from_tariff_schedule": lambda tariff: (31.0, -2.5, "PEAK"),
    }
    exec(_top_level_function_source("get_current_prices_for_curtailment"), namespace)
    coordinator = SimpleNamespace(data={
        "current": [{"channelType": "general", "perKwh": 7.0}],
        "octopus": {"export_status": "unknown"},
    })
    assert namespace["get_current_prices_for_curtailment"](
        {"tariff_schedule": {"tou_periods": {"PEAK": []}}}, (coordinator,)
    ) == (None, 7.0, None)


def test_flow_power_curtailment_prefers_tariff_export_over_raw_aemo():
    namespace = {
        "Any": object,
        "get_current_price_from_tariff_schedule": lambda tariff: (24.5, 0.0, "PERIOD_10_00"),
    }
    exec(_top_level_function_source("get_current_prices_for_curtailment"), namespace)

    aemo_coordinator = SimpleNamespace(
        data={
            "current": [
                {"channelType": "general", "perKwh": 0.61},
                {"channelType": "feedIn", "perKwh": -0.61},
            ],
        }
    )
    entry = SimpleNamespace(options={"electricity_provider": "flow_power"}, data={})

    feedin_price, import_price, source = namespace[
        "get_current_prices_for_curtailment"
    ](
        {"entry": entry, "tariff_schedule": {"buy_prices": {"PERIOD_10_00": 0.245}}},
        (aemo_coordinator,),
    )

    assert feedin_price == -0.0
    assert import_price == 24.5
    assert source == "tariff_schedule"


def test_non_flow_power_curtailment_keeps_live_coordinator_priority():
    namespace = {
        "Any": object,
        "get_current_price_from_tariff_schedule": lambda tariff: (24.5, 0.0, "PERIOD_10_00"),
    }
    exec(_top_level_function_source("get_current_prices_for_curtailment"), namespace)

    aemo_coordinator = SimpleNamespace(
        data={
            "current": [
                {"channelType": "general", "perKwh": 0.61},
                {"channelType": "feedIn", "perKwh": -0.61},
            ],
        }
    )
    entry = SimpleNamespace(options={"electricity_provider": "aemo_vpp"}, data={})

    feedin_price, import_price, source = namespace[
        "get_current_prices_for_curtailment"
    ](
        {"entry": entry, "tariff_schedule": {"buy_prices": {"PERIOD_10_00": 0.245}}},
        (aemo_coordinator,),
    )

    assert feedin_price == -0.61
    assert import_price == 0.61
    assert source == "price_coordinator"


def test_startup_tesla_tariff_fetch_requires_tesla_site():
    namespace = {"Any": object}
    exec(_top_level_function_source("should_fetch_tesla_tariff_on_startup"), namespace)
    should_fetch = namespace["should_fetch_tesla_tariff_on_startup"]

    assert should_fetch("globird", True, object())
    assert not should_fetch("globird", False, object())
    assert not should_fetch("other", True, object())
    assert not should_fetch("nz", True, object())


# ---------------------------------------------------------------------------
# Discord #364: an optimizer restore consumed the curtailment-owned export
# limit, then the handler latched on its in-memory idempotence check.
#
# Sequence reproduced in production: negative feed-in ⇒
# set_curtailment_export_limit(0) captures the user's baseline and enables the
# limit; the optimizer then emits self-consumption, whose restore_normal()
# unconditionally called _restore_captured_export_limit() and *disabled* the
# limit while sungrow_curtailment_state still read "curtailed"; the next
# negative-price tick short-circuited on the cached pair, and price recovery
# could not restore because the ownership record was already consumed — so the
# state latched at "curtailed" (card: "Active") with nothing in force.
#
# Sigenergy already had this contract via restore_normal(preserve_export_limit=…)
# (__init__.py force-restore/self-consumption paths); Sungrow had no equivalent.
# ---------------------------------------------------------------------------

COORDINATOR_PATH = ROOT / "custom_components" / "power_sync" / "coordinator.py"

SUNGROW_COORD_MEMBERS = (
    "set_curtailment_export_limit",
    "restore_curtailment_export_limit",
    "restore_normal",
    "_restore_captured_export_limit",
    "_capture_export_limit_for_restore",
    "_persist_export_control_state",
    "_clear_persisted_export_control_state",
)


def _coordinator_member_source(name: str) -> str:
    source = COORDINATOR_PATH.read_text()
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == "SungrowEnergyCoordinator":
            for child in node.body:
                if (
                    isinstance(child, (ast.AsyncFunctionDef, ast.FunctionDef))
                    and child.name == name
                ):
                    segment = ast.get_source_segment(source, child)
                    assert segment is not None
                    return textwrap.dedent(segment)
    raise AssertionError(f"SungrowEnergyCoordinator.{name} not found")


class _FakeLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _FakeSungrowController:
    """Records export-limit requests without touching Modbus."""

    def __init__(self) -> None:
        self.export_limit_requests: list[int | None] = []
        self.restore_normal_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def set_export_limit(self, watts):
        self.export_limit_requests.append(watts)
        return True

    async def restore_normal(self):
        self.restore_normal_calls += 1
        return True

    async def get_battery_data(self):
        return {"export_limit_enabled": False, "export_limit_w": None}


class _FakeStore:
    def __init__(self) -> None:
        self.saved: list[dict] = []

    async def async_save(self, state):
        self.saved.append(dict(state))


def _sungrow_coordinator_under_test():
    """Build an object whose export-ownership methods are the real source."""
    namespace: dict = {
        "_LOGGER": SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ),
    }
    for member in SUNGROW_COORD_MEMBERS:
        exec(_coordinator_member_source(member), namespace)
    owned_source = _coordinator_member_source("curtailment_export_limit_owned")

    class _Coordinator:
        def __init__(self) -> None:
            self._controller = _FakeSungrowController()
            self._modbus_lock = _FakeLock()
            self._export_control_store = _FakeStore()
            self._pre_control_export_limit_w = None
            self._pre_control_export_limit_captured = False
            self._export_limit_capture_source = None
            self._optimizer_restore_retry_pending = False
            self.data = {"export_limit_enabled": False, "export_limit_w": None}

        def _native_control_allowed(self, _label):
            return True

        async def _restore_captured_charge_limit(self):
            return True

        async def _restore_captured_discharge_limit(self):
            return True

    for member in SUNGROW_COORD_MEMBERS:
        setattr(_Coordinator, member, namespace[member])
    exec(owned_source, namespace)
    _Coordinator.curtailment_export_limit_owned = property(
        namespace["curtailment_export_limit_owned"]
    )
    return _Coordinator()


def test_sungrow_restore_normal_preserves_a_curtailment_owned_export_limit():
    """The reported clobber: self-consumption must not disable the limit."""
    coordinator = _sungrow_coordinator_under_test()

    async def scenario():
        assert await coordinator.set_curtailment_export_limit(0) is True
        assert coordinator.curtailment_export_limit_owned is True
        return await coordinator.restore_normal()

    assert asyncio.run(scenario()) is True

    controller = coordinator._controller
    assert controller.export_limit_requests == [0]
    assert None not in controller.export_limit_requests
    assert controller.restore_normal_calls == 1
    # Ownership must survive so price recovery can still restore it.
    assert coordinator._pre_control_export_limit_captured is True
    assert coordinator.curtailment_export_limit_owned is True
    assert coordinator._export_control_store.saved[-1]["active"] is True


def test_sungrow_restore_normal_still_restores_an_optimizer_owned_limit():
    """The pre-existing optimizer restore contract is unchanged."""
    coordinator = _sungrow_coordinator_under_test()

    async def scenario():
        await coordinator._capture_export_limit_for_restore()
        await coordinator._persist_export_control_state(1500, source="optimizer")
        return await coordinator.restore_normal()

    assert asyncio.run(scenario()) is True

    assert coordinator._controller.export_limit_requests == [None]
    assert coordinator._pre_control_export_limit_captured is False
    assert coordinator.curtailment_export_limit_owned is False


def test_sungrow_curtailment_restore_releases_its_own_ownership():
    """Price recovery still ends curtailment ownership cleanly."""
    coordinator = _sungrow_coordinator_under_test()

    async def scenario():
        await coordinator.set_curtailment_export_limit(0)
        return await coordinator.restore_curtailment_export_limit()

    assert asyncio.run(scenario()) is True
    assert coordinator._controller.export_limit_requests == [0, None]
    assert coordinator.curtailment_export_limit_owned is False
    assert coordinator._export_limit_capture_source is None


def test_sungrow_curtailment_does_not_relabel_an_existing_capture():
    """An optimizer-owned baseline must not be renamed curtailment-owned."""
    coordinator = _sungrow_coordinator_under_test()

    async def scenario():
        await coordinator._capture_export_limit_for_restore()
        await coordinator.set_curtailment_export_limit(0)

    asyncio.run(scenario())
    assert coordinator.curtailment_export_limit_owned is False


def _load_sungrow_handler(entry_data: dict, *, live_status=None):
    """Exec the real handle_sungrow_curtailment with closure fakes."""
    entry = SimpleNamespace(options={}, data={}, entry_id="entry-1")
    hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})

    async def _no_ev_headroom():
        return False

    async def _get_live_status(*_a, **_k):
        return live_status

    async def _apply_inverter_curtailment(**_kwargs):
        return None

    namespace = {
        "DOMAIN": "power_sync",
        "hass": hass,
        "entry": entry,
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED": "ac_inverter_curtailment_enabled",
        "_LOGGER": SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ),
        "get_current_prices_for_curtailment": lambda *a, **k: (None, None, None),
        "amber_coordinator": None,
        "localvolts_coordinator": None,
        "aemo_sensor_coordinator": None,
        "flow_power_kwatch_coordinator": None,
        "octopus_coordinator": None,
        "export_earnings_are_uneconomic": lambda value, _active, _entry: value < 0.0,
        "_active_solar_surplus_ev_needs_inverter_headroom": _no_ev_headroom,
        "get_live_status": _get_live_status,
        "apply_inverter_curtailment": _apply_inverter_curtailment,
        "ac_inverter_is_same_hybrid": lambda: True,
    }
    exec(_function_source("handle_sungrow_curtailment"), namespace)
    return namespace["handle_sungrow_curtailment"], hass


class _OwnershipAwareSungrowCoordinator:
    """Minimal coordinator exposing the ownership probe and apply/restore."""

    def __init__(self, *, owned: bool, restore_ok: bool = True) -> None:
        self.curtailment_export_limit_owned = owned
        self.apply_calls: list[int] = []
        self.restore_calls = 0
        self._restore_ok = restore_ok

    async def set_export_limit(self, watts):  # marks native_available
        return True

    async def set_curtailment_export_limit(self, watts):
        self.apply_calls.append(watts)
        self.curtailment_export_limit_owned = True
        return True

    async def restore_curtailment_export_limit(self):
        self.restore_calls += 1
        return self._restore_ok


# feedin_price=5.0 ⇒ export_earnings=-5.0 c/kWh (paying to export)
SUNGROW_NEGATIVE_FEEDIN_PRICE = 5.0
SUNGROW_POSITIVE_FEEDIN_PRICE = -5.0


def test_sungrow_curtailment_reapplies_after_ownership_was_consumed():
    """The cached 'curtailed at 0W' pair is not evidence the limit is live."""
    coordinator = _OwnershipAwareSungrowCoordinator(owned=False)
    entry_data = {
        "sungrow_curtailment_state": "curtailed",
        "sungrow_power_limit_w": 0,
        "sungrow_coordinator": coordinator,
    }
    handler, hass = _load_sungrow_handler(entry_data)

    asyncio.run(handler(feedin_price=SUNGROW_NEGATIVE_FEEDIN_PRICE, import_price=10.0))

    assert coordinator.apply_calls == [0]
    assert hass.data["power_sync"]["entry-1"]["sungrow_curtailment_state"] == "curtailed"


def test_sungrow_curtailment_stays_idempotent_while_it_still_owns_the_limit():
    """No extra Modbus write when the curtailment limit is genuinely in force."""
    coordinator = _OwnershipAwareSungrowCoordinator(owned=True)
    entry_data = {
        "sungrow_curtailment_state": "curtailed",
        "sungrow_power_limit_w": 0,
        "sungrow_coordinator": coordinator,
    }
    handler, _hass = _load_sungrow_handler(entry_data)

    asyncio.run(handler(feedin_price=SUNGROW_NEGATIVE_FEEDIN_PRICE, import_price=10.0))

    assert coordinator.apply_calls == []


def _with_force_grid_export(coordinator):
    async def _noop():
        return None

    async def _limit():
        return 10.0

    async def _true(*_a, **_k):
        return True

    coordinator._capture_discharge_limit_for_restore = _noop
    coordinator._resolve_normal_discharge_limit_kw = _limit
    coordinator._configured_optimization_discharge_limit_kw = lambda: 10.0
    coordinator._controller.set_discharge_rate_limit = _true
    coordinator._controller.force_discharge = _true
    namespace = {"_LOGGER": SimpleNamespace(info=lambda *a, **k: None)}
    exec(_coordinator_member_source("force_grid_export"), namespace)
    return lambda watts: namespace["force_grid_export"](coordinator, 30, watts)


def test_sungrow_optimizer_export_does_not_leave_its_limit_as_curtailment():
    """Discord 191: an export target stayed enabled while curtailment read Active."""
    coordinator = _sungrow_coordinator_under_test()
    force_grid_export = _with_force_grid_export(coordinator)
    entry_data = {"sungrow_coordinator": coordinator}
    coordinator.set_export_limit = coordinator._controller.set_export_limit
    handler, _hass = _load_sungrow_handler(entry_data)

    async def scenario():
        await handler(feedin_price=SUNGROW_NEGATIVE_FEEDIN_PRICE, import_price=10.0)
        assert await force_grid_export(3750)
        assert await coordinator.restore_normal()
        await handler(feedin_price=SUNGROW_NEGATIVE_FEEDIN_PRICE, import_price=10.0)

    asyncio.run(scenario())
    assert coordinator._controller.export_limit_requests == [0, 3750, None, 0]
    assert coordinator.curtailment_export_limit_owned is True
    # The user's original baseline, not the export target, is still restored.
    asyncio.run(coordinator.restore_curtailment_export_limit())
    assert coordinator._controller.export_limit_requests[-1] is None


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"export_limit_enabled": True, "export_limit_w": 3750}, [0]),
        ({"export_limit_enabled": False, "export_limit_w": 50}, [0]),
        ({"export_limit_enabled": True, "export_limit_w": 50}, []),
        ({"export_limit_enabled": True, "export_limit_w": 0}, []),
        ({"export_limit_enabled": True, "export_limit_w": None}, []),
        ({"export_limit_enabled": None, "export_limit_w": None}, []),
    ],
)
@pytest.mark.parametrize("dual", [False, True])
def test_sungrow_curtailment_reapplies_when_readback_contradicts_it(data, expected, dual):
    namespace: dict = {}
    exec(_coordinator_member_source("curtailment_export_limit_contradicted"), namespace)
    primary = _OwnershipAwareSungrowCoordinator(owned=True)
    primary.data = data
    check = namespace["curtailment_export_limit_contradicted"]
    primary.curtailment_export_limit_contradicted = lambda w: check(primary, w)
    coordinator = primary
    if dual:
        source = COORDINATOR_PATH.read_text()
        cls = next(
            n for n in ast.parse(source).body
            if isinstance(n, ast.ClassDef) and n.name == "DualSungrowCoordinator"
        )
        cls.bases = []
        cls.body = [
            n for n in cls.body
            if getattr(n, "name", "").startswith("curtailment_export_limit")
            or getattr(n, "name", "") in (
                "set_export_limit",
                "set_curtailment_export_limit",
                "restore_curtailment_export_limit",
            )
        ]
        dual_ns: dict = {}
        exec(compile(ast.Module([cls], []), "dual", "exec"), dual_ns)
        coordinator = dual_ns["DualSungrowCoordinator"]()
        coordinator._coord1 = primary
    handler, _hass = _load_sungrow_handler(
        {
            "sungrow_curtailment_state": "curtailed",
            "sungrow_power_limit_w": 0,
            "sungrow_coordinator": coordinator,
        }
    )
    asyncio.run(handler(feedin_price=SUNGROW_NEGATIVE_FEEDIN_PRICE, import_price=10.0))
    assert primary.apply_calls == expected


def test_sungrow_failed_curtailment_restore_does_not_latch_curtailed():
    """A restore with no ownership record must leave an honest 'pending'."""
    coordinator = _OwnershipAwareSungrowCoordinator(owned=False, restore_ok=False)
    entry_data = {
        "sungrow_curtailment_state": "curtailed",
        "sungrow_power_limit_w": 0,
        "sungrow_coordinator": coordinator,
    }
    handler, hass = _load_sungrow_handler(entry_data)

    asyncio.run(handler(feedin_price=SUNGROW_POSITIVE_FEEDIN_PRICE, import_price=10.0))

    assert coordinator.restore_calls == 1
    state = hass.data["power_sync"]["entry-1"]
    assert state["sungrow_curtailment_state"] == "pending"
    assert state["sungrow_power_limit_w"] is None


def test_envoy_production_mode_refreshes_without_a_network_host():
    _, status_calls, commands, _, _ = _run_fast_load_following_case(
        "live", brand="enphase_envoy", model="production", host="", load_power=1800
    )
    assert status_calls == [True]
    assert commands == [1800]


def test_envoy_native_export_mode_needs_no_software_refresh():
    _, status_calls, commands, _, _ = _run_fast_load_following_case(
        "live", brand="enphase_envoy", model="export", host="", load_power=1800
    )
    assert status_calls == []
    assert commands == []


def test_envoy_production_refresh_respects_monitoring_mode():
    _, status_calls, commands, _, _ = _run_fast_load_following_case(
        "live", brand="enphase_envoy", model="production", host="", monitoring_mode=True
    )
    assert status_calls == []
    assert commands == []
