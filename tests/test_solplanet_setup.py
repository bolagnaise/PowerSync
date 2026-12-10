"""Regression coverage for Solplanet config-entry startup routing."""

from __future__ import annotations

import ast
import asyncio
import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

INIT_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "__init__.py"
)
SENSOR_PATH = INIT_PATH.parent / "sensor.py"


def test_solplanet_setup_and_options_have_translated_setting_descriptions():
    keys = {
        "solplanet_inverter_ac_limit_kw",
        "solplanet_inverter_efficiency_percent",
        "solplanet_dynamic_export_adjustment",
    }
    for path in (INIT_PATH.parent / "strings.json", INIT_PATH.parent / "translations/en.json"):
        translations = json.loads(path.read_text())
        for section, step in (("config", "solplanet_battery"), ("options", "solplanet_connection")):
            form = translations[section]["step"][step]
            assert form["description"]
            assert keys <= form["data"].keys()
            assert keys <= form["data_description"].keys()


def _contains_call(node: ast.AST, function_name: str) -> bool:
    return any(
        isinstance(child, ast.Call)
        and isinstance(child.func, ast.Name)
        and child.func.id == function_name
        for child in ast.walk(node)
    )


def test_solplanet_setup_does_not_require_a_tesla_energy_site():
    source = INIT_PATH.read_text()
    setup = next(
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    solplanet_branch = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_solplanet"
        and _contains_call(node, "SolplanetEnergyCoordinator")
    )
    assert _contains_call(solplanet_branch, "SolplanetEnergyCoordinator")

    tesla_site_guard = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.Raise)
        and any(
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "No Tesla energy site configured" in child.value
            for child in ast.walk(node)
        )
    )
    assert any(
        node is tesla_site_guard
        for branch in solplanet_branch.orelse
        for node in ast.walk(branch)
    )


def test_solplanet_setup_reads_persisted_battery_values():
    source = INIT_PATH.read_text()
    setup = next(
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    solplanet_branch = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_solplanet"
        and _contains_call(node, "SolplanetEnergyCoordinator")
    )
    branch_source = ast.unparse(solplanet_branch)

    assert "_entry_value(CONF_SOLPLANET_BATTERY_CAPACITY_KWH)" in branch_source
    assert "_entry_value(CONF_SOLPLANET_INVERTER_AC_LIMIT_KW)" in branch_source
    assert "_entry_value(CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT, DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT)" in branch_source
    assert "dynamic_export_adjustment=dynamic_export_adjustment" in branch_source
    assert "DEFAULT_SOLPLANET_BATTERY_CAPACITY_KWH" not in branch_source
    assert "DEFAULT_SOLPLANET_INVERTER_AC_LIMIT_KW" not in branch_source


def test_solplanet_runtime_selects_solplanet_coordinator_for_energy_sensors():
    setup = next(
        node for node in ast.parse(INIT_PATH.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    runtime = next(
        node.value for node in ast.walk(setup)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Dict)
        and any(
            isinstance(key, ast.Constant) and key.value == "solplanet_coordinator"
            for key in node.value.keys
        )
    )
    runtime_fields = {
        key.value: value for key, value in zip(runtime.keys, runtime.values)
        if isinstance(key, ast.Constant)
    }
    assert isinstance(runtime_fields["is_solplanet"], ast.Name)
    assert runtime_fields["is_solplanet"].id == "is_solplanet"
    assert isinstance(runtime_fields["solplanet_coordinator"], ast.Name)
    assert runtime_fields["solplanet_coordinator"].id == "solplanet_coordinator"

    sensor_setup = next(
        node for node in ast.parse(SENSOR_PATH.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    selection = next(
        node for node in sensor_setup.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "native_amber"
        and any(
            isinstance(child, ast.Name) and child.id == "solplanet_coordinator"
            for child in ast.walk(node)
        )
    )
    solplanet = object()
    namespace = {
        "domain_data": {"is_solplanet": True, "solplanet_coordinator": solplanet},
        "solplanet_coordinator": solplanet,
        "tesla_coordinator": None,
        "native_amber": None,
    }
    for node in ast.walk(selection):
        if isinstance(node, ast.Name) and node.id.startswith("is_"):
            namespace[node.id] = node.id == "is_solplanet"
    exec(compile(ast.Module(body=[selection], type_ignores=[]), str(SENSOR_PATH), "exec"), namespace)
    assert namespace["energy_coordinator"] is solplanet

    monitoring = object()
    namespace["solplanet_coordinator"] = None
    namespace["custom_energy_coordinator"] = monitoring
    exec(compile(ast.Module(body=[selection], type_ignores=[]), str(SENSOR_PATH), "exec"), namespace)
    assert namespace["energy_coordinator"] is monitoring


def test_legacy_solplanet_entry_is_detected_without_battery_system():
    source = INIT_PATH.read_text()
    resolver = next(
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef)
        and node.name == "_active_battery_system"
    )
    resolver_source = ast.unparse(resolver)

    assert "CONF_SOLPLANET_CONFIG_ENTRY_ID" in resolver_source
    assert "BATTERY_SYSTEM_SOLPLANET" in resolver_source


def test_solplanet_force_commands_bypass_tesla_credentials():
    source = INIT_PATH.read_text()
    setup = next(
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )

    handlers = {
        node.name: ast.unparse(node)
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in {
            "handle_force_charge",
            "handle_force_discharge",
            "handle_restore_normal",
        }
    }

    assert "solplanet_coord.force_discharge" in handlers["handle_force_discharge"]
    assert "solplanet_coord.force_charge" in handlers["handle_force_charge"]
    assert "solplanet_coord.restore_normal" in source


def test_solplanet_hold_and_backup_reserve_routing():
    source = INIT_PATH.read_text()

    assert '("solplanet_coordinator", "solplanet")' in source
    assert "solplanet_coord.set_backup_reserve(percent)" in source


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    "success", "failure", "exception", "newer_command", "newer_during_save", "save_failure",
])
async def test_solplanet_restore_preserves_newer_or_unconfirmed_control(outcome):
    tree = ast.parse(INIT_PATH.read_text())
    handler = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_restore_normal"
    )
    helpers = [
        copy.deepcopy(next(
            node for node in handler.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        ))
        for name in ("_restore_current", "_restore_superseded")
    ]
    branch = copy.deepcopy(next(
        node for node in handler.body
        if isinstance(node, ast.If)
        and any(
            isinstance(child, ast.Attribute)
            and child.attr == "restore_normal"
            and isinstance(child.value, ast.Name)
            and child.value.id == "solplanet_restore_coord"
            for child in ast.walk(node)
        )
    ))
    wrapper = ast.parse("async def run():\n    _restore_generation = _command_generation[0]\n")
    wrapper.body[0].body.extend([*helpers, branch])
    ast.fix_missing_locations(wrapper)

    generation = [7]
    charge = {"active": True, "expires_at": "old", "duration": 30}
    discharge = {"active": False, "expires_at": None, "duration": None}
    hold = {"active": False}
    self_consumption = {"active": False}
    cancel = Mock()
    dispatch = Mock()
    save = AsyncMock()

    async def restore():
        if outcome == "exception":
            raise RuntimeError("offline")
        if outcome == "newer_command":
            generation[0] += 1
            charge.update(active=True, expires_at="new", duration=60)
        return outcome != "failure"

    async def persist():
        if outcome == "newer_during_save":
            generation[0] += 1
            charge.update(active=True, expires_at="new", duration=60)
        return outcome != "save_failure"

    save.side_effect = persist
    namespace = {
        "active_battery_system": "solplanet",
        "BATTERY_SYSTEM_SOLPLANET": "solplanet",
        "_command_generation": generation,
        "_local_powerwall_generation_current": lambda: True,
        "entry_data": {"solplanet_coordinator": SimpleNamespace(restore_normal=restore)},
        "_restore_not_completed": lambda reason: {"success": False, "error": reason},
        "_cancel_all_force_timers": cancel,
        "force_charge_state": charge,
        "force_discharge_state": discharge,
        "hold_soc_state": hold,
        "self_consumption_state": self_consumption,
        "persist_force_mode_state": save,
        "suppress_notification": True,
        "async_dispatcher_send": dispatch,
        "hass": object(),
        "DOMAIN": "power_sync",
        "confirm_restore": True,
        "response_requested": True,
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(wrapper, str(INIT_PATH), "exec"), namespace)
    result = await namespace["run"]()

    if outcome == "success":
        assert result == {"success": True, "error": None}
        assert charge["active"] is False
        cancel.assert_called_once()
        save.assert_awaited_once()
        assert dispatch.call_count == 2
    else:
        assert result["success"] is False
        assert charge["active"] is (outcome != "save_failure")
        if outcome in ("newer_command", "newer_during_save"):
            assert charge["expires_at"] == "new"
        elif outcome != "save_failure":
            assert charge["expires_at"] == "old"
        dispatch.assert_not_called()
        if outcome not in ("newer_during_save", "save_failure"):
            cancel.assert_not_called()
            save.assert_not_awaited()


@pytest.mark.parametrize("succeeds", [True, False])
def test_optimizer_solplanet_discharge_uses_guarded_hardware_only_path(succeeds):
    tree = ast.parse(INIT_PATH.read_text())
    handler = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_force_discharge"
    )
    branch = next(
        node for node in ast.walk(handler)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "solplanet_coord"
        and "Solplanet force discharge hardware refresh" in ast.unparse(node)
    )
    wrapper = ast.parse(
        "async def run(solplanet_coord, duration, power_w):\n"
        "    pass\n"
        "    return 'fell through'\n"
    )
    wrapper.body[0].body[0] = copy.deepcopy(branch)
    ast.fix_missing_locations(wrapper)

    class HomeAssistantError(Exception):
        pass

    async def guarded_write(writer):
        return await writer(7500)

    namespace = {
        "_guarded_force_discharge_write": guarded_write,
        "HomeAssistantError": HomeAssistantError,
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(wrapper, str(INIT_PATH), "exec"), namespace)
    coordinator = SimpleNamespace(force_discharge=AsyncMock(return_value=succeeds))

    if succeeds:
        assert asyncio.run(namespace["run"](coordinator, 30, 10000)) is None
    else:
        with pytest.raises(HomeAssistantError, match="not confirmed"):
            asyncio.run(namespace["run"](coordinator, 30, 10000))
    coordinator.force_discharge.assert_awaited_once_with(30, power_w=7500, bounded=True)


def _options_method(name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse((INIT_PATH.parent / "config_flow.py").read_text())
    flow = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PowerSyncOptionsFlow")
    return next(n for n in flow.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def test_solplanet_connection_options_keep_option_overrides_in_step():
    source = ast.unparse(_options_method("async_step_solplanet_connection"))
    assert "if key in new_options:" in source
    assert "new_options[key] = new_data[key]" in source
    assert "CONF_SOLPLANET_INVERTER_AC_LIMIT_KW" in source


def test_curtailment_options_do_not_permanently_stop_the_meter_before_commit():
    method = _options_method("async_step_curtailment_options")
    calls = [ast.unparse(n) for n in ast.walk(method) if isinstance(n, ast.Call) and ast.unparse(n.func) == "restore"]
    assert calls and all("stop" not in call for call in calls)


def test_optimizer_charge_refresh_has_a_confirmed_solplanet_hardware_path():
    tree = ast.parse(INIT_PATH.read_text())
    handler = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_force_charge")
    source = ast.unparse(handler)
    refresh = source.index("solplanet_coord.force_charge(duration, power_w=power_w, bounded=True)")
    assert source.index("Solplanet force charge hardware refresh was not confirmed") > refresh
    assert refresh < source.index("_extend_hardware: no direct coordinator found")


@pytest.mark.parametrize("handler,kind", [
    ("handle_force_charge", "charge"),
    ("handle_force_discharge", "discharge"),
])
def test_refused_solplanet_force_returns_the_inverter_to_normal(handler, kind):
    tree = ast.parse(INIT_PATH.read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == handler)
    source = ast.unparse(node)
    failed = source.index(f"Solplanet force {kind} failed")
    assert source.index(f"_release_failed_solplanet_force(solplanet_coord, '{kind}')", failed) - failed < 200
    errored = source.index(f"Error in Solplanet force {kind}")
    assert "_release_failed_solplanet_force(" in source[errored:errored + 400]
