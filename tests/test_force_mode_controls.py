"""Regression tests for force-mode control persistence."""

from __future__ import annotations

import ast
import asyncio
import copy
import inspect
import textwrap
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import load_power_sync_function
from test_service_calls import CurrentServiceCall


ROOT = Path(__file__).resolve().parent.parent
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
COORDINATOR_PATH = ROOT / "custom_components" / "power_sync" / "coordinator.py"
OPTIMIZATION_COORDINATOR_PATH = (
    ROOT / "custom_components" / "power_sync" / "optimization" / "coordinator.py"
)
OPTIMIZATION_EXECUTOR_PATH = (
    ROOT / "custom_components" / "power_sync" / "optimization" / "executor.py"
)
OPTIMIZATION_BATTERY_CONTROLLER_PATH = (
    ROOT / "custom_components" / "power_sync" / "optimization" / "battery_controller.py"
)
SENSOR_PATH = ROOT / "custom_components" / "power_sync" / "sensor.py"
SELECT_PATH = ROOT / "custom_components" / "power_sync" / "select.py"
NUMBER_PATH = ROOT / "custom_components" / "power_sync" / "number.py"
SWITCH_PATH = ROOT / "custom_components" / "power_sync" / "switch.py"
FOXESS_INVERTER_PATH = ROOT / "custom_components" / "power_sync" / "inverters" / "foxess.py"
SERVICES_PATH = ROOT / "custom_components" / "power_sync" / "services.yaml"
AUTOMATION_ACTIONS_PATH = (
    ROOT / "custom_components" / "power_sync" / "automations" / "actions.py"
)


def _find_class_method(
    tree: ast.AST,
    class_name: str,
    method_name: str,
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != class_name:
            continue
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == method_name:
                return child
    raise AssertionError(f"{class_name}.{method_name} not found")


def _find_function(
    tree: ast.AST,
    function_name: str,
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            return node
    raise AssertionError(f"{function_name} not found")


def _assert_optional_routed_service(tree, service, action, handler):
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "async_register"
             and len(node.args) >= 3 and isinstance(node.args[1], ast.Name)
             and node.args[1].id == service]
    assert len(calls) == 1
    registered = calls[0]
    routed = registered.args[2]
    assert isinstance(routed, ast.Call) and isinstance(routed.func, ast.Name)
    assert routed.func.id == "routed_handler"
    assert isinstance(routed.args[1], ast.Attribute) and routed.args[1].attr == "entry_id"
    assert isinstance(routed.args[1].value, ast.Name) and routed.args[1].value.id == "entry"
    assert ast.literal_eval(routed.args[2]) == action
    assert isinstance(routed.args[3], ast.Name) and routed.args[3].id == handler
    assert any(kw.arg == "supports_response" and isinstance(kw.value, ast.Attribute)
               and isinstance(kw.value.value, ast.Name) and kw.value.value.id == "SupportsResponse"
               and kw.value.attr == "OPTIONAL" for kw in registered.keywords)


def _is_async_update_entry_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "async_update_entry"
    )


def _writes_skip_reload(node: ast.AST) -> bool:
    if not isinstance(node, ast.Assign):
        return False
    for target in node.targets:
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.slice, ast.Constant)
            and target.slice.value == "_skip_reload"
        ):
            return True
    return False


def test_force_duration_select_updates_options_without_reload():
    tree = ast.parse(SELECT_PATH.read_text())
    method = _find_class_method(tree, "PowerSyncDurationSelect", "async_select_option")

    skip_reload_lines = [
        node.lineno
        for node in ast.walk(method)
        if _writes_skip_reload(node)
    ]
    update_entry_lines = [
        node.lineno
        for node in ast.walk(method)
        if _is_async_update_entry_call(node)
    ]

    assert skip_reload_lines
    assert update_entry_lines
    assert min(skip_reload_lines) < min(update_entry_lines)


def test_force_mode_persistence_uses_setup_store_reference():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "persist_force_mode_state")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'hass.data[DOMAIN][entry.entry_id]["store"]' not in function_source
    assert "await _update_powerwall_store(" in function_source


def test_solax_force_current_baseline_is_persisted_before_restart_reissue():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    persist_source = ast.get_source_segment(
        source,
        _find_function(tree, "persist_force_mode_state"),
    )
    restore_source = ast.get_source_segment(
        source,
        _find_function(tree, "restore_force_mode_from_persistence"),
    )

    assert persist_source is not None
    assert restore_source is not None
    assert "get_force_restore_state" in persist_source
    assert 'state_to_save["solax_restore_state"]' in persist_source
    assert "set_force_restore_state" in restore_source
    assert 'persisted_force_state.get("solax_restore_state")' in restore_source
    assert restore_source.index("set_force_restore_state") < restore_source.index(
        "SERVICE_FORCE_DISCHARGE"
    )
    coordinator_source = COORDINATOR_PATH.read_text()
    coordinator_tree = ast.parse(coordinator_source)
    get_bridge = ast.get_source_segment(
        coordinator_source,
        _find_class_method(
            coordinator_tree,
            "SolaxBatteryEnergyCoordinator",
            "get_force_restore_state",
        ),
    )
    set_bridge = ast.get_source_segment(
        coordinator_source,
        _find_class_method(
            coordinator_tree,
            "SolaxBatteryEnergyCoordinator",
            "set_force_restore_state",
        ),
    )
    assert get_bridge is not None
    assert set_bridge is not None
    assert "self._controller.get_force_restore_state()" in get_bridge
    assert "self._controller.set_force_restore_state(state)" in set_bridge


def test_disabled_optimizer_self_heals_stale_idle_reserve_for_supported_batteries():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper = _find_function(
        tree,
        "_restore_disabled_optimizer_reserve_if_stale",
    )
    helper_source = ast.get_source_segment(source, helper)
    setup = _find_function(tree, "async_setup_entry")
    setup_source = ast.get_source_segment(source, setup)

    assert helper_source is not None
    assert setup_source is not None
    assert '"tesla", "sigenergy", "goodwe", BATTERY_SYSTEM_CUSTOM' in helper_source
    assert "hasattr(battery_coordinator, \"set_backup_reserve\")" in helper_source
    assert "live_reserve <= target_reserve + 5" in helper_source
    assert "soc_near_live_reserve" in helper_source
    assert "grid_importing" in helper_source
    assert "battery_idle" in helper_source
    assert "restore_work_mode_from_idle" in helper_source
    assert "restore_normal" in helper_source
    assert "await battery_coordinator.set_backup_reserve(target_reserve)" in helper_source
    assert "not optimization_enabled" in setup_source
    assert "disabled_optimizer_cleanup_targets" in setup_source
    for battery_system in (
        "sungrow",
        "foxess",
        "solax",
        "fronius_reserva",
        "neovolt",
        "solaredge",
        "anker_solix",
    ):
        assert f'"{battery_system}"' in setup_source
    assert "_restore_disabled_optimizer_reserve_if_stale(" in setup_source


def test_sungrow_force_charge_timer_preserves_optimizer_charge_window():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "auto_restore_charge_sungrow")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert '_optimizer_current_force_action_matches("charge")' in function_source
    assert '_clear_force_timer_state_without_restore(' in function_source
    assert '"source": "force_timer"' in function_source


def test_sungrow_force_discharge_timer_preserves_optimizer_export_window():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "auto_restore_discharge_sungrow")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert '_optimizer_current_force_action_matches("discharge")' in function_source
    assert 'still wants discharge/export' in function_source
    assert '"source": "force_timer"' in function_source


def test_sungrow_force_discharge_failure_clears_visible_switch_state():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_discharge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    sungrow_section = function_source.split("is_sungrow = bool(entry.data.get(CONF_SUNGROW_HOST))", 1)[1]
    sungrow_section = sungrow_section.split("# Check if this is a GoodWe system", 1)[0]
    failure_section = sungrow_section.split('else:\n                    force_discharge_state["active"] = False', 1)[1]
    assert 'force_discharge_state["expires_at"] = None' in failure_section
    assert 'force_discharge_state["hardware_expires_at"] = None' in failure_section
    assert 'async_dispatcher_send(hass, f"{DOMAIN}_force_discharge_state"' in failure_section
    assert "await persist_force_mode_state()" in failure_section


def test_optimizer_force_action_matcher_distinguishes_charge_and_export():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_optimizer_current_force_action_matches")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert '"effective_current_action"' in function_source
    assert '"planned_current_action"' in function_source
    assert 'getattr(opt_coordinator, "_get_current_action", None)' in function_source
    assert 'if force_type == "charge":' in function_source
    assert 'return "charge" in current_actions' in function_source
    assert 'if force_type == "discharge":' in function_source
    assert '("discharge", "export")' in function_source


def test_preserve_charge_backup_reserve_write_does_not_replace_user_reserve():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_backup_reserve")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert '"automation_preserve_charge"' in function_source
    assert '"hold_soc_restore"' in function_source


def test_tesla_hold_soc_backup_reserve_write_does_not_replace_user_reserve():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_hold_battery_soc")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    reserve_calls = [node for node in ast.walk(function)
                     if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Name)
                     and node.func.id == "handle_set_backup_reserve"]
    assert len(reserve_calls) == 1
    internal_call = reserve_calls[0].args[0]
    assert isinstance(internal_call, ast.Call)
    assert ast.unparse(internal_call.func) == "make_service_call"
    assert [ast.unparse(arg) for arg in internal_call.args[:3]] == [
        "hass", "DOMAIN", "SERVICE_SET_BACKUP_RESERVE",
    ]
    payload = internal_call.args[3]
    assert isinstance(payload, ast.Dict)
    fields = {ast.literal_eval(key): value for key, value in zip(payload.keys, payload.values)}
    assert set(fields) == {
        "percent", "source", "_hold_soc_transition_token", "_hold_soc_manual_origin",
    }
    assert ast.unparse(fields["percent"]) == "target_reserve"
    assert ast.literal_eval(fields["source"]) == "hold_soc"
    assert ast.unparse(fields["_hold_soc_transition_token"]) == "_hold_soc_transition_token"
    assert ast.unparse(fields["_hold_soc_manual_origin"]) == "source in ('user', 'manual')"
    assert {item.arg: ast.unparse(item.value) for item in internal_call.keywords} == {
        "context": "call.context",
    }
    assert "_disabled_optimizer_backup_reserve_target(entry)" in function_source
    assert 'hold_soc_state["saved_backup_reserve"] = saved_backup_reserve' in function_source


def test_restore_normal_restores_user_reserve_after_tesla_hold_soc():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "restore_was_hold_soc = bool(hold_soc_state.get(\"active\"))" in function_source
    assert "def _saved_hold_soc_backup_reserve()" in function_source
    assert 'hold_soc_state.get("saved_backup_reserve")' in function_source
    assert "Restore normal: restoring Hold SoC backup reserve to user reserve" in function_source


def test_restore_normal_hold_soc_counts_as_restorable_state():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    has_saved_index = function_source.index("has_saved_state = (")
    guard_index = function_source.index(
        "if not force_restore and not has_active_force and not has_saved_state:"
    )
    hold_state_index = function_source.index(
        "(restore_was_hold_soc and _saved_hold_soc_backup_reserve() is not None)",
        has_saved_index,
    )

    assert has_saved_index < hold_state_index < guard_index


def test_restore_normal_hold_soc_uses_verified_reserve_primitive():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    hold_only_index = function_source.index("hold_only_restore = (")
    site_configs_index = function_source.index("site_configs = _get_tesla_site_configs")
    pulse_index = function_source.index(
        "_tesla_force_pulse_backup_reserve(",
        hold_only_index,
    )
    verify_index = function_source.index(
        "_tesla_force_confirm_backup_reserve(",
        pulse_index,
    )
    persist_index = function_source.index(
        "await persist_force_mode_state()",
        verify_index,
    )

    assert hold_only_index < site_configs_index < pulse_index < verify_index
    assert verify_index < persist_index
    assert '"Hold SoC cleanup reserve pulse"' in function_source


def test_monitoring_mode_optimizer_shutdown_skips_hardware_restore():
    coordinator_source = OPTIMIZATION_COORDINATOR_PATH.read_text()
    coordinator_tree = ast.parse(coordinator_source)
    monitoring_helper = _find_class_method(
        coordinator_tree,
        "OptimizationCoordinator",
        "_monitoring_mode_active",
    )
    monitoring_helper_source = ast.get_source_segment(
        coordinator_source,
        monitoring_helper,
    )
    disable = _find_class_method(coordinator_tree, "OptimizationCoordinator", "_finish_optimizer_shutdown")
    disable_source = ast.get_source_segment(coordinator_source, disable)

    executor_source = OPTIMIZATION_EXECUTOR_PATH.read_text()
    executor_tree = ast.parse(executor_source)
    stop = _find_class_method(executor_tree, "ScheduleExecutor", "stop")
    stop_source = ast.get_source_segment(executor_source, stop)

    assert disable_source is not None
    assert stop_source is not None
    assert monitoring_helper_source is not None
    assert "CONF_MONITORING_MODE" in monitoring_helper_source
    battery_source = OPTIMIZATION_BATTERY_CONTROLLER_PATH.read_text()
    battery_tree = ast.parse(battery_source)
    wrapper_restore = _find_class_method(
        battery_tree,
        "BatteryControllerWrapper",
        "restore_normal",
    )
    wrapper_restore_source = ast.get_source_segment(
        battery_source,
        wrapper_restore,
    )

    restore_guard = _find_class_method(
        coordinator_tree, "OptimizationCoordinator", "_battery_restore_blocked"
    )
    restore_guard_source = ast.get_source_segment(coordinator_source, restore_guard)
    assert "self._monitoring_mode_active()" in restore_guard_source
    assert "restore_blocked = self._battery_restore_blocked()" in disable_source
    assert 'if not restore_blocked and self._last_executed_action == "idle":' in disable_source
    assert "skipping IDLE cleanup writes" in disable_source
    assert "skipping scheduled EV no-discharge release" in disable_source
    assert "skipping executor restore writes" in disable_source
    assert "await self._executor.stop(restore_normal=not restore_blocked)" in disable_source
    assert "restore_normal: bool = True" in stop_source
    assert "if restore_normal:" in stop_source
    assert "await self._restore_normal_operation()" in stop_source
    assert wrapper_restore_source is not None
    assert '"source": "optimizer"' in wrapper_restore_source
    assert '"_allow_monitoring_restore": True' in wrapper_restore_source


def test_monitoring_mode_blocks_automation_but_allows_manual_controls():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)

    source_helper = ast.get_source_segment(
        source, _find_function(tree, "_control_call_source")
    )
    assert source_helper is not None
    assert 'call.data.get("source", "")' in source_helper
    assert 'getattr(call.context, "user_id", None)' in source_helper
    assert 'return "unknown"' in source_helper

    helper = ast.get_source_segment(
        source, _find_function(tree, "_monitoring_mode_should_block_control")
    )
    assert helper is not None
    assert "_control_call_source(call)" in helper
    assert "user" in helper
    assert "manual" in helper

    guarded_functions = {
        "handle_force_discharge": "extend_hardware = call.data.get",
        "handle_force_charge": "extend_hardware = call.data.get",
        "handle_hold_battery_soc": "for coord_key, brand in",
        "handle_set_self_consumption": 'self_consumption_state["active"] = True',
        "handle_set_autonomous": "is_foxess = bool",
        "handle_set_backup_reserve": "is_sigenergy = bool",
        "handle_set_operation_mode": "dispatch_powerwall_setting",
        "handle_set_grid_export": 'entry_data.get("alphaess_coordinator")',
        "handle_set_grid_charging": "_get_tesla_site_configs",
        "handle_set_storm_watch": '_get_tesla_coordinator_for_service("set_storm_watch")',
        "handle_set_off_grid_ev_reserve": '_get_tesla_coordinator_for_service("set_off_grid_ev_reserve")',
        "handle_set_vpp_enrollment": '_get_tesla_coordinator_for_service("set_vpp_enrollment")',
    }
    for function_name, later_marker in guarded_functions.items():
        function_source = ast.get_source_segment(
            source, _find_function(tree, function_name)
        )
        assert function_source is not None
        guard = "if _monitoring_mode_should_block_control(call):"
        if function_name == "handle_set_backup_reserve":
            guard = "if _monitoring_mode_should_block_control(call) and not monitoring_reserve_restore:"
        assert guard in function_source
        assert function_source.index(guard) < function_source.index(later_marker)

    restore = ast.get_source_segment(
        source, _find_function(tree, "handle_restore_normal")
    )
    assert restore is not None
    restore_guard = "if _monitoring_mode_should_block_control(call) and not monitoring_restore_allowed:"
    assert restore_guard in restore
    assert restore.index(restore_guard) < restore.index(
        '_cancel_all_force_timers("restore_normal")'
    )
    assert restore.index(restore_guard) < restore.index(
        'entry_data.get("goodwe_coordinator")'
    )

    number_source = NUMBER_PATH.read_text()
    select_source = SELECT_PATH.read_text()
    switch_source = SWITCH_PATH.read_text()
    automation_source = (
        ROOT / "custom_components" / "power_sync" / "automations" / "actions.py"
    ).read_text()

    assert '{"percent": int(value), "source": "user"}' in number_source
    assert '{"mode": option, "source": "user"}' in select_source
    assert '{"rule": option, "source": "user"}' in select_source
    assert '{"enabled": True, "source": "user"}' in switch_source
    assert '{"enabled": False, "source": "user"}' in switch_source

    assert '{"percent": reserve_percent, "source": "automation"}' in automation_source
    assert '{"mode": mode, "source": "automation"}' in automation_source
    assert '{"rule": rule, "source": "automation"}' in automation_source
    assert '{"enabled": enabled, "source": "automation"}' in automation_source
    assert '{"duration": duration, "source": "automation"}' in automation_source


def test_force_expiry_restores_are_allowed_to_clean_up_in_monitoring_mode():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)

    for handler_name in ("handle_force_charge", "handle_force_discharge"):
        handler = _find_function(tree, handler_name)
        timer_callbacks = [
            node
            for node in ast.walk(handler)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name.startswith("auto_restore")
        ]
        assert timer_callbacks

        for callback in timer_callbacks:
            restore_calls = [
                node
                for node in ast.walk(callback)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "async_call"
                and len(node.args) >= 3
                and isinstance(node.args[1], ast.Name)
                and node.args[1].id == "SERVICE_RESTORE_NORMAL"
            ]
            for call in restore_calls:
                payload_source = ast.get_source_segment(source, call.args[2])
                assert payload_source is not None
                assert "_allow_monitoring_restore" in payload_source, callback.name


def test_monitoring_mode_restores_persisted_force_without_replay_after_restart():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = ast.get_source_segment(
        source, _find_function(tree, "restore_force_mode_from_persistence")
    )

    assert restore is not None
    assert "if _is_monitoring_mode():" in restore
    assert restore.index("if _is_monitoring_mode():") < restore.index(
        'if persisted_source == "optimizer":'
    )
    assert restore.index("if _is_monitoring_mode():") < restore.index(
        "SERVICE_FORCE_CHARGE"
    )
    assert restore.index("if _is_monitoring_mode():") < restore.index(
        "SERVICE_FORCE_DISCHARGE"
    )
    assert "Persisted Sigenergy force %s will not be" in restore
    assert "Persisted force %s will not be replayed; restoring normal operation" in restore
    assert 'state["active"] = True' in restore
    assert '"_native_control": True' in restore
    assert '"_force_restore": True' in restore
    assert '"_allow_monitoring_restore": True' in restore
    assert "SERVICE_RESTORE_NORMAL" in restore
    assert "await _update_powerwall_store(store, {'force_mode_state': None})" in restore


def test_force_mode_persistence_keeps_requested_power_setpoint():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    persist = _find_function(tree, "persist_force_mode_state")
    restore = _find_function(tree, "restore_force_mode_from_persistence")
    persist_source = ast.get_source_segment(source, persist)
    restore_source = ast.get_source_segment(source, restore)

    assert persist_source is not None
    assert restore_source is not None
    assert '"duration": force_discharge_state.get("duration")' in persist_source
    assert '"power_w": _coerce_force_power_w(force_discharge_state.get("power_w", 0))' in persist_source
    assert '"duration": force_charge_state.get("duration")' in persist_source
    assert '"power_w": _coerce_force_power_w(force_charge_state.get("power_w", 0))' in persist_source
    assert "persisted_power_w = _coerce_force_power_w" in restore_source
    assert 'service_data["power_w"] = persisted_power_w' in restore_source
    assert "SERVICE_FORCE_DISCHARGE" in restore_source
    assert "SERVICE_FORCE_CHARGE" in restore_source


def test_force_handlers_capture_power_before_persisting_restart_state():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    discharge = _find_function(tree, "handle_force_discharge")
    charge = _find_function(tree, "handle_force_charge")
    discharge_source = ast.get_source_segment(source, discharge)
    charge_source = ast.get_source_segment(source, charge)

    assert discharge_source is not None
    assert charge_source is not None
    assert 'command_power_w = _resolve_force_command_power_w(' in discharge_source
    assert '"discharge",' in discharge_source
    assert 'force_discharge_state["power_w"] = command_power_w' in discharge_source
    assert 'command_power_w = _resolve_force_command_power_w(' in charge_source
    assert '"charge",' in charge_source
    assert 'force_charge_state["power_w"] = command_power_w' in charge_source


def test_force_handlers_use_optimizer_power_when_force_power_is_unset():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    resolve = _find_function(tree, "_resolve_force_command_power_w")
    discharge = _find_function(tree, "handle_force_discharge")
    charge = _find_function(tree, "handle_force_charge")
    resolve_source = ast.get_source_segment(source, resolve)
    discharge_source = ast.get_source_segment(source, discharge)
    charge_source = ast.get_source_segment(source, charge)

    assert resolve_source is not None
    assert discharge_source is not None
    assert charge_source is not None
    assert "CONF_OPTIMIZATION_MAX_CHARGE_W" in source
    assert "CONF_OPTIMIZATION_MAX_DISCHARGE_W" in source
    assert "explicit_power_w > 0" in resolve_source
    assert "configured_power_w = _configured_force_power_w(direction)" in resolve_source
    assert "using optimizer max" in resolve_source
    assert 'power_w = command_power_w' in discharge_source
    assert 'power_w = command_power_w' in charge_source
    assert 'power_w = call.data.get("power_w", 0)' not in discharge_source
    assert 'power_w = call.data.get("power_w", 0)' not in charge_source


def test_force_handlers_clamp_explicit_power_to_optimizer_max():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    resolve = _find_function(tree, "_resolve_force_command_power_w")
    resolve_source = ast.get_source_segment(source, resolve)

    assert resolve_source is not None
    assert "explicit_power_w > configured_power_w" in resolve_source
    assert "clamping explicit power" in resolve_source
    assert "return configured_power_w" in resolve_source
    assert "return explicit_power_w" in resolve_source


def test_force_tariff_filter_matches_names_and_codes():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_is_powersync_force_tariff")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "force charge" in source
    assert "force discharge" in source
    assert "_FORCE_TARIFF_CODE_PREFIXES" in function_source
    assert "_iter_tariff_strings" in function_source


def test_tesla_tariff_extractor_supports_linked_rate_plan_shapes():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_extract_tesla_tariff_content")
    function_source = ast.get_source_segment(source, function)
    namespace = {"Any": object, "copy": copy}

    assert function_source is not None
    exec(function_source, namespace)
    extract = namespace["_extract_tesla_tariff_content"]
    tariff = {"code": "retailer-plan", "name": "Core"}

    assert extract({"tariff_content_v2": tariff}) == tariff
    assert extract({"tou_settings": {"tariff_content_v2": tariff}}) == tariff
    assert extract({"response": {"rate_plan": {"tariff_content": tariff}}}) == tariff

    snapshot = extract({"utility_rate_plan": {"tariff_content_v2": tariff}})
    tariff["name"] = "changed after capture"
    assert snapshot == {"code": "retailer-plan", "name": "Core"}


def test_tesla_force_modes_prefer_site_info_linked_rate_plan_snapshot():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)

    for handler_name in ("handle_force_charge", "handle_force_discharge"):
        handler = _find_function(tree, handler_name)
        handler_source = ast.get_source_segment(source, handler)

        assert handler_source is not None
        assert "site_tariff = _extract_tesla_tariff_content(site_info)" in handler_source
        assert "site_info_saved_tariff = await _cache_restorable_tesla_tariff(" in handler_source
        assert 'site_state["saved_tariff"] = site_info_saved_tariff' in handler_source
        assert "Replacing tariff_rate snapshot with authoritative" in handler_source


def test_restore_normal_filters_force_tariffs_before_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "saved_tariff = _select_restorable_tesla_tariff" in function_source
    assert "site_tariff = _select_restorable_tesla_tariff" in function_source
    assert "send_tariff_to_tesla" in function_source


def test_restore_normal_suppresses_tesla_force_toggle_during_dynamic_sync():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = _find_function(tree, "handle_restore_normal")
    sync = _find_function(tree, "_handle_sync_tou_internal")
    restore_source = ast.get_source_segment(source, restore)
    sync_source = ast.get_source_segment(source, sync)

    assert restore_source is not None
    assert sync_source is not None
    assert '"_suppress_force_mode_toggle_once"' in restore_source
    assert "allow_monitoring_restore" in restore_source
    assert '"_allow_monitoring_restore"' in restore_source
    assert '"_allow_monitoring_tou_sync_once"' in restore_source
    assert "restore_was_force_discharging" in restore_source
    assert 'force_discharge_state["active"] = False' in restore_source
    assert "tariff_restored = await handle_sync_rest_api_check(" in restore_source
    assert '"_suppress_force_mode_toggle_once"' in sync_source
    assert '"_allow_monitoring_tou_sync_once"' in sync_source
    assert "Allowing one Tesla TOU sync during restore cleanup" in sync_source
    assert "Skipping force mode toggle" in sync_source
    assert "monitoring restore cleanup must not re-enter TOU mode" in sync_source


def test_restore_normal_allows_monitoring_tou_sync_for_force_cleanup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = _find_function(tree, "handle_restore_normal")
    restore_source = ast.get_source_segment(source, restore)

    assert restore_source is not None
    assert "force_mode_cleanup_restore = restore_was_force_discharging or restore_was_force_charging" in restore_source
    assert "and (optimizer_owned_restore or force_mode_cleanup_restore)" in restore_source
    assert "restore normal is cleaning up an active force tariff" in restore_source
    assert restore_source.index("force_mode_cleanup_restore =") < restore_source.index(
        "if _monitoring_mode_should_block_control(call) and not monitoring_restore_allowed:"
    )


def test_sigenergy_restore_normal_uses_context_aware_native_control():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    owner_helper = _find_function(tree, "_powersync_optimization_control_active")
    owner_helper_source = ast.get_source_segment(source, owner_helper)
    helper = _find_function(tree, "_sigenergy_restore_native_control")
    helper_source = ast.get_source_segment(source, helper)
    restore = _find_function(tree, "handle_restore_normal")
    restore_source = ast.get_source_segment(source, restore)

    assert owner_helper_source is not None
    assert helper_source is not None
    assert restore_source is not None
    assert 'call.data.get("_native_control")' in helper_source
    assert "CONF_OPTIMIZATION_PROVIDER" in owner_helper_source
    assert "CONF_OPTIMIZATION_ENABLED" in owner_helper_source
    assert "OPT_PROVIDER_POWERSYNC" in owner_helper_source
    assert "return not _powersync_optimization_control_active()" in helper_source
    assert "if _is_monitoring_mode()" not in helper_source
    assert "sigenergy_native_control = _sigenergy_restore_native_control(call)" in restore_source
    assert "force_restore = bool(call.data.get(\"_force_restore\"))" in restore_source
    assert "allow_monitoring_restore or sigenergy_native_control or force_restore" in restore_source
    assert "native_control = sigenergy_native_control" in restore_source
    assert "native_control=native_control" in restore_source


def test_provider_config_monitoring_enable_forces_restore_normal():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "ProviderConfigView", "post")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert 'if "monitoring_mode" in data:' in method_source
    assert "not monitoring_was_enabled" in method_source
    assert "monitoring_will_be_enabled" in method_source
    assert "await async_prepare_monitoring_handoff(self._hass, entry)" in method_source
    assert method_source.index("await async_prepare_monitoring_handoff") < method_source.index(
        "self._hass.config_entries.async_update_entry"
    )
    assert "SERVICE_RESTORE_NORMAL" not in method_source


def test_monitoring_switch_preserves_grid_charge_policy_options():
    source = SWITCH_PATH.read_text()
    tree = ast.parse(source)

    for method_name in ("async_turn_on", "async_turn_off"):
        method = _find_class_method(tree, "MonitoringModeSwitch", method_name)
        method_source = ast.get_source_segment(source, method)

        assert method_source is not None
        assert "new_options = {**self._entry.options}" in method_source
        assert "new_options[CONF_MONITORING_MODE]" in method_source
        assert "options=new_options" in method_source


def test_monitoring_switch_cannot_disable_ihomemanager_telemetry_only_mode():
    source = SWITCH_PATH.read_text()
    tree = ast.parse(source)
    telemetry_only = _find_class_method(tree, "MonitoringModeSwitch", "_telemetry_only")
    current_value = _find_class_method(tree, "MonitoringModeSwitch", "_current_value")
    turn_off = _find_class_method(tree, "MonitoringModeSwitch", "async_turn_off")
    telemetry_source = ast.get_source_segment(source, telemetry_only)
    current_source = ast.get_source_segment(source, current_value)
    turn_off_source = ast.get_source_segment(source, turn_off)

    assert telemetry_source is not None
    assert current_source is not None
    assert turn_off_source is not None
    assert "SUNGROW_CONNECTION_IHOMEMANAGER" in telemetry_source
    locked_reason = ast.get_source_segment(
        source, _find_class_method(tree, "MonitoringModeSwitch", "_locked_reason")
    )
    assert "self._telemetry_only()" in locked_reason
    assert "self._locked_reason()" in current_source
    assert "return True" in current_source
    assert "self._locked_reason()" in turn_off_source
    assert "Monitoring mode cannot be disabled" in turn_off_source
    assert "self._attr_is_on = True" in turn_off_source
    assert turn_off_source.index("return") < turn_off_source.index(
        "normal battery/inverter control resumed"
    )


def test_restore_normal_force_restore_releases_tesla_even_without_saved_state():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = _find_function(tree, "handle_restore_normal")
    restore_source = ast.get_source_segment(source, restore)

    assert restore_source is not None
    assert 'force_restore = bool(call.data.get("_force_restore"))' in restore_source
    assert "if not force_restore and not has_active_force and not has_saved_state:" in restore_source
    assert "if force_restore:" in restore_source
    assert "force restore requested without saved tariff" in restore_source
    assert "Force restore: leaving Tesla in self_consumption" in restore_source


def test_tesla_stale_charge_restore_requires_confirmed_no_state_cleanup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = _find_function(tree, "handle_restore_normal")
    restore_source = ast.get_source_segment(source, restore)
    wrapper_path = ROOT / "custom_components" / "power_sync" / "optimization" / "battery_controller.py"
    wrapper_source = wrapper_path.read_text()

    assert restore_source is not None
    assert 'confirm_restore = bool(call.data.get("_confirm_restore"))' in restore_source
    assert 'return {"success": True, "error": None}' in restore_source
    assert 'return {"success": False, "error": "nothing to restore"}' in restore_source
    _assert_optional_routed_service(tree, "SERVICE_RESTORE_NORMAL", "restore_normal", "handle_restore_normal")
    assert 'service_data["_force_restore"] = True' in wrapper_source
    assert 'service_data["_confirm_restore"] = True' in wrapper_source
    assert "return_response=True" in wrapper_source


def test_restore_normal_treats_octopus_and_localvolts_as_dynamic_sync_providers():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = _find_function(tree, "handle_restore_normal")
    restore_source = ast.get_source_segment(source, restore)

    assert restore_source is not None
    assert 'dynamic_providers = ("amber", "flow_power", "octopus", "localvolts")' in restore_source


def test_tesla_tou_upload_waits_for_site_info_readback():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_send_tariff_to_tesla")
    confirm = _find_function(tree, "_confirm_tesla_tariff_uploaded")
    status = _find_function(tree, "_tesla_tariff_readback_status")
    function_source = ast.get_source_segment(source, function)
    confirm_source = ast.get_source_segment(source, confirm)
    status_source = ast.get_source_segment(source, status)

    assert function_source is not None
    assert confirm_source is not None
    assert status_source is not None
    assert "confirm_readback: bool = True" in function_source
    assert "await _confirm_tesla_tariff_uploaded(" in function_source
    assert "site_info" in confirm_source
    assert "_extract_tesla_tariff_content(site_info)" in confirm_source
    assert "_tesla_tariff_readback_status(" in confirm_source
    assert "mismatch_fields=mismatch_fields" in confirm_source
    assert "_tesla_tariff_rate_maps_match" in status_source
    assert "_tariff_charge_rates(expected, sell=False)" in status_source
    assert "TESLA_TOU_READBACK_ZERO_NORMALIZED" in status_source


def test_tesla_tou_readback_uses_deadline_safe_eventual_consistency_window():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    confirm = _find_function(tree, "_confirm_tesla_tariff_uploaded")
    confirm_source = ast.get_source_segment(source, confirm)

    assert confirm_source is not None
    assert "schedule_seconds: tuple[float, ...]" in confirm_source
    assert "(0.0, 1.0, 3.0, 7.0, 15.0, 25.0)" in confirm_source
    assert "deadline = started_at + timeout_seconds" in confirm_source
    assert "target_time = started_at + offset_seconds" in confirm_source
    assert "request_timeout = min(5.0, remaining_seconds)" in confirm_source
    assert "response.status in (401, 403)" in confirm_source
    assert "elapsed_seconds" in confirm_source


def test_tesla_tou_readback_accepts_delayed_match_without_reupload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    confirm = _find_function(tree, "_confirm_tesla_tariff_uploaded")

    class FakeClock:
        def __init__(self):
            self.now = 0.0

        def time(self):
            return self.now

    class FakeAsyncio:
        def __init__(self, clock):
            self.clock = clock

        def get_running_loop(self):
            return self.clock

        async def sleep(self, seconds):
            self.clock.now += seconds

    class FakeResponse:
        def __init__(self, status, observed=None):
            self.status = status
            self.observed = observed

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def json(self):
            return {
                "response": {"tariff_content_v2": self.observed}
            }

        async def text(self):
            return "transient"

    class FakeSession:
        def __init__(self, responses):
            self.responses = iter(responses)
            self.calls = []

        def get(self, url, *, headers, timeout):
            self.calls.append((url, headers, timeout))
            return next(self.responses)

    class FakeLogger:
        def __init__(self):
            self.debug_calls = []

        def info(self, *_args):
            pass

        def debug(self, *args):
            self.debug_calls.append(args)

        def warning(self, *_args):
            pass

        def error(self, *_args):
            pass

    clock = FakeClock()
    namespace = {
        "aiohttp": SimpleNamespace(
            ClientSession=object,
            ClientTimeout=lambda *, total: total,
        ),
        "asyncio": FakeAsyncio(clock),
        "Any": object,
        "_LOGGER": FakeLogger(),
        "_extract_tesla_tariff_content": lambda site_info: (
            site_info.get("tariff_content_v2")
            or site_info.get("tariff_content")
        ),
        "_tesla_tariff_readback_status": lambda expected, observed, *, mismatch_fields: (
            "exact" if expected == observed else mismatch_fields.append("code")
        ),
        "TESLA_TOU_READBACK_EXACT": "exact",
        "TESLA_TOU_READBACK_ZERO_NORMALIZED": "tesla_zero_normalized",
    }
    extracted = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            confirm,
        ],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(extracted), str(INIT_PATH), "exec"), namespace)

    tariff = {"code": "CHARGE_30"}
    session = FakeSession(
        [
            FakeResponse(503),
            FakeResponse(200, {"code": "old"}),
            FakeResponse(200, {"code": "old"}),
            FakeResponse(200, {"code": "old"}),
            FakeResponse(200, {"code": "old"}),
            FakeResponse(200, tariff),
        ]
    )

    readback_status = {}
    confirmed = asyncio.run(
        namespace["_confirm_tesla_tariff_uploaded"](
            session,
            "https://example.invalid",
            "site",
            {"Authorization": "redacted"},
            tariff,
            readback_status=readback_status,
        )
    )

    assert confirmed is True
    assert len(session.calls) == 6
    assert clock.now == 25.0
    assert [call[2] for call in session.calls] == [5.0] * 6
    assert readback_status == {"status": "exact"}
    assert any(call[-1] == "code" for call in namespace["_LOGGER"].debug_calls)


def test_tesla_force_charge_exposes_optional_optimizer_result():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_force_charge")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    _assert_optional_routed_service(tree, "SERVICE_FORCE_CHARGE", "force_charge", "handle_force_charge")
    assert 'return {"success": True, "error": None}' in handler_source
    assert 'return {"success": False, "error":' in handler_source


def test_tesla_force_discharge_exposes_optional_optimizer_result():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_force_discharge")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    _assert_optional_routed_service(tree, "SERVICE_FORCE_DISCHARGE", "force_discharge", "handle_force_discharge")
    assert 'return {"success": True, "error": None}' in handler_source
    assert 'return {"success": False, "error":' in handler_source
    home_assistant_error_handler = handler_source.split(
        "except HomeAssistantError as e:", 1
    )[1].split("except Exception as e:", 1)[0]
    assert "raise" in home_assistant_error_handler


def test_tesla_backup_reserve_service_exposes_truthful_optional_result():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_set_backup_reserve")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    _assert_optional_routed_service(tree, "SERVICE_SET_BACKUP_RESERVE", "set_backup_reserve", "handle_set_backup_reserve")
    assert "tesla_success = _tesla_force_result_all_confirmed(" in handler_source
    assert "reserve_result = await _tesla_force_apply_backup_reserve(" in handler_source
    assert '{"success": True, "error": None}' in handler_source
    assert '"success": False' in handler_source
    assert '"error": "backup reserve write did not verify"' in handler_source
    assert '{"success": False, "error": str(e)}' in handler_source
    assert '{"success": False, "error": "blocked by monitoring mode"}' in handler_source
    assert '{"success": False, "error": "blocked by hold SoC"}' in handler_source
    assert 'response.get("success") is not True' in handler_source
    assert "Skipping backup reserve persistence after unconfirmed write" in handler_source


def test_tesla_automation_force_actions_require_confirmed_service_response():
    source = AUTOMATION_ACTIONS_PATH.read_text()
    tree = ast.parse(source)

    for function_name in ("_action_force_charge", "_action_force_discharge"):
        function = _find_function(tree, function_name)
        function_source = ast.get_source_segment(source, function)

        assert function_source is not None
        assert "if _is_tesla_battery(config_entry):" in function_source
        assert "return_response=True" in function_source
        assert 'response.get("success") is not True' in function_source
        assert "return False" in function_source


def test_tesla_grid_charging_service_requires_confirmed_response_for_automation():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_set_grid_charging")
    handler_source = ast.get_source_segment(source, handler)
    actions_source = AUTOMATION_ACTIONS_PATH.read_text()

    assert handler_source is not None
    _assert_optional_routed_service(tree, "SERVICE_SET_GRID_CHARGING",
                                   "set_grid_charging", "handle_set_grid_charging")
    assert "await _tesla_force_apply_grid_charging(" in handler_source
    assert "raise HomeAssistantError(" in handler_source
    assert 'return {"success": True, "error": None}' in handler_source
    assert "return_response=True" in actions_source
    assert 'response.get("success") is True' in actions_source


def test_tesla_grid_charging_force_helper_confirms_local_state_then_cloud_falls_back():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper = _find_function(tree, "_tesla_force_apply_grid_charging")
    helper_source = ast.get_source_segment(source, helper)

    assert helper_source is not None
    transaction_source = (INIT_PATH.parent / "powerwall_local/dispatch.py").read_text()
    assert "await transport.write_config(" in transaction_source
    assert "config = await transport.read_config(din)" in transaction_source
    assert "is_current=_grid_request_current" in helper_source
    assert "async_set_tesla_grid_charging_confirmed(" in helper_source
    assert "dispatch_powerwall_setting(" in helper_source
    assert 'result["accepted_sites"].append(site_id)' in helper_source


def test_tesla_energy_coordinator_grid_charging_uses_confirmed_uncached_helper():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    outcome_method = _find_class_method(
        tree,
        "TeslaEnergyCoordinator",
        "set_grid_charging_enabled_outcome",
    )
    outcome_source = ast.get_source_segment(source, outcome_method)
    bool_method = _find_class_method(
        tree,
        "TeslaEnergyCoordinator",
        "set_grid_charging_enabled",
    )
    bool_source = ast.get_source_segment(source, bool_method)

    assert outcome_source is not None
    assert bool_source is not None
    assert "async_set_tesla_grid_charging_confirmed(" in outcome_source
    assert "async_get_site_info(" not in outcome_source
    assert "if outcome.applied:" in outcome_source
    assert "return outcome" in outcome_source
    assert "set_grid_charging_enabled_outcome(" in bool_source
    assert ").applied" in bool_source


def test_tesla_tou_upload_reports_accepted_before_readback_failure():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_send_tariff_to_tesla")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "accepted_status: dict[str, bool] | None = None" in function_source
    assert 'accepted_status["accepted"] = True' in function_source
    assert function_source.index('accepted_status["accepted"] = True') < function_source.index(
        "await _confirm_tesla_tariff_uploaded("
    )
    assert "Tesla accepted TOU schedule; awaiting site_info readback" in function_source
    assert "readback_status: dict[str, str] | None = None" in function_source
    # A superseded upload may return False before any transport call. The
    # unconfirmed-readback path must still stop before generic error handling
    # can retry the accepted upload.
    failed_readback = function_source.index("site_info did not confirm")
    assert "return False" in function_source[
        failed_readback:function_source.index("except aiohttp.ClientError", failed_readback)
    ]


def test_tesla_tou_sync_labels_zero_normalized_readback_without_rewriting_local_rates():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    sync = _find_function(tree, "_handle_sync_tou_internal")
    sync_source = ast.get_source_segment(source, sync)

    assert sync_source is not None
    assert "normalized_sites: list[str] = []" in sync_source
    assert "readback_status=site_readback_status" in sync_source
    assert "TESLA_TOU_READBACK_ZERO_NORMALIZED" in sync_source
    assert "local signed rates remain unchanged" in sync_source


def test_optimizer_restore_keeps_tesla_self_consumption_during_handoff():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "optimizer_owned_restore" in function_source
    assert 'restore_mode = "self_consumption"' in function_source
    assert "instead of restoring saved mode" in function_source


def test_optimizer_restore_restores_saved_grid_charging_after_handoff():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    grid_section = function_source.split(
        "# Restore grid charging to the user's pre-force setting",
        1,
    )[1].split(
        "if skip_backup_reserve_restore and restore_reserve_targets:",
        1,
    )[0]

    assert "if optimizer_owned_restore:" not in grid_section
    assert "the next optimizer charge action will re-enable it if needed" not in grid_section
    assert "target_grid_charging_enabled = _optional_bool(" in grid_section
    assert "target_grid_charging_enabled," in grid_section
    assert "set_grid_charging_enabled(True)" not in grid_section

    assert "if demand_grid_protection_active:" in grid_section
    assert "target_grid_charging_enabled = False" in grid_section

    assert "await _tesla_force_apply_grid_charging(" in grid_section
    assert 'reason="restore normal"' in grid_section
    assert "is_current=lambda:" in grid_section
    assert "_demand_grid_charging_protection_active()" in grid_section
    assert '_restore_superseded("grid charging restore")' in grid_section
    assert "_tesla_force_result_all_confirmed(" in grid_section
    assert "grid charging restore failed for site" in grid_section

    assert (
        'elif optimizer_owned_restore and restore_mode != "self_consumption":'
        in function_source
    )
    assert 'restore_mode = "self_consumption"' in function_source


def test_tesla_force_modes_persist_grid_charging_baseline():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    persist = ast.get_source_segment(
        source,
        _find_function(tree, "persist_force_mode_state"),
    )
    restore = ast.get_source_segment(
        source,
        _find_function(tree, "handle_restore_normal"),
    )

    assert persist is not None
    assert restore is not None
    assert '"saved_grid_charging_enabled": force_charge_state.get("saved_grid_charging_enabled")' in persist
    assert '"saved_grid_charging_enabled": force_discharge_state.get("saved_grid_charging_enabled")' in persist
    assert '"tesla_grid_charging_preferences"' in persist
    assert "_tesla_grid_charging_enabled_from_site_info(site_info)" in source
    assert "_remember_tesla_grid_charging_preference(" in source
    assert 'site_state["saved_grid_charging_enabled"] = saved_grid_charging_enabled' in source
    assert "await _tesla_force_apply_grid_charging(" in restore
    assert "target_grid_charging_enabled," in restore
    assert "_mark_tesla_restore_failed(" in restore
    assert "No observable or remembered grid charging preference" in restore
    assert "leaving the current Tesla setting unchanged" in restore
    assert "restoring disabled as the safe fallback" not in restore
    assert "_tesla_force_result_all_grid_field_absent_safe(" in restore


def test_tesla_force_modes_require_grid_charging_baseline_before_state_changes():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    force_discharge = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )
    force_charge = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )

    assert force_discharge is not None
    assert force_charge is not None
    for force_source in (force_discharge, force_charge):
        baseline_guard = force_source.index(
            "await _require_tesla_force_grid_charging_baselines("
        )
        state_change = force_source.index("_cancel_all_force_timers(")
        assert baseline_guard < state_change
        assert "inherited_grid_charging" in force_source[
            baseline_guard - 400:baseline_guard
        ]
        assert "inheritance_required=" in force_source[
            baseline_guard:baseline_guard + 300
        ]


def test_tesla_force_grid_baseline_prefers_local_then_cloud_then_memory():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper = ast.get_source_segment(
        source,
        _find_function(tree, "_unknown_tesla_grid_charging_baselines"),
    )

    assert helper is not None
    local_read = helper.index('"grid_charging_enabled"')
    cloud_read = helper.index("session.get(")
    remembered = helper.index("_remember_tesla_grid_charging_preference(")
    assert local_read < cloud_read < remembered
    assert "TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS" in helper
    assert "unknown_sites.append(site_id)" in helper
    assert "return unknown_sites" in helper


def test_tesla_unknown_force_baseline_has_actionable_rejection():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper = ast.get_source_segment(
        source,
        _find_function(tree, "_require_tesla_force_grid_charging_baselines"),
    )

    assert helper is not None
    assert "if inheritance_required and inherited_grid_charging is None:" in helper
    assert "if inherited_grid_charging is not None:" in helper
    assert "Cannot start Tesla force mode because the current Grid" in helper
    assert "Set the PowerSync Grid" in helper
    assert "Cannot switch Tesla force modes because the original Grid" in helper


def test_tesla_self_consumption_clears_force_toggle_state():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_self_consumption")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "_tesla_force_apply_operation_mode(" in function_source
    assert 'pop("last_force_toggle_time", None)' in function_source
    assert 'pop("retoggle_attempted", None)' in function_source


def test_tesla_self_consumption_uses_local_first_confirmed_mode_write():
    """An accepted cloud write must not mask a Powerwall that stays exporting."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_self_consumption"),
    )

    assert function_source is not None
    assert "_tesla_force_apply_operation_mode(" in function_source
    assert '"self_consumption"' in function_source
    assert 'reason="self-consumption"' in function_source
    assert "guard_write=_guarded_self_consumption_write" in function_source
    assert "_tesla_force_result_all_confirmed(" in function_source
    assert "session.post(" not in function_source


def test_tesla_hold_soc_preserves_target_through_required_reserve_pulse():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    hold_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_hold_battery_soc"),
    )
    self_consumption_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_self_consumption"),
    )

    assert hold_source is not None
    assert self_consumption_source is not None
    assert "'_reserve_restore_target': target_reserve" in hold_source
    assert "'_hold_soc_transition_token': _hold_soc_transition_token" in hold_source
    assert "is _hold_soc_transition_token" in self_consumption_source
    assert (
        "if source == \"hold_soc\" and not internal_hold_soc_transition:"
        in self_consumption_source
    )
    assert 'call.data.get("_reserve_restore_target")' in self_consumption_source
    assert '"Hold SoC target"' in self_consumption_source
    assert self_consumption_source.index(
        "target_reserve = hold_soc_reserve_target"
    ) < self_consumption_source.index("resolve_restore_target")
    assert "_tesla_force_pulse_backup_reserve(" in self_consumption_source
    assert "_tesla_force_confirm_backup_reserve(" in self_consumption_source
    assert "Tesla Hold SoC reserve did not verify" in self_consumption_source
    assert "is_current=_self_consumption_still_current" in (
        self_consumption_source
    )


def test_tesla_hold_soc_missing_internal_target_fails_closed():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    self_consumption_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_self_consumption"),
    )

    assert self_consumption_source is not None
    validation_index = self_consumption_source.index(
        "Hold SoC reserve target is missing or invalid"
    )
    mode_write_index = self_consumption_source.index(
        "_tesla_force_apply_operation_mode("
    )
    assert validation_index < mode_write_index
    assert "except (TypeError, ValueError):" in self_consumption_source


@pytest.mark.parametrize("starting_soc,target_reserve", [(83.9, 80), (47.4, 47), (0, 0)])
def test_tesla_hold_soc_tracks_failed_transition_and_preserves_supersession(starting_soc, target_reserve):
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_hold_battery_soc")

    class HomeAssistantError(Exception):
        pass

    class FakeLogger:
        def __init__(self):
            self.messages = []

        def _record(self, message, *args, **_kwargs):
            self.messages.append(message % args if args else message)

        debug = _record
        error = _record
        info = _record
        warning = _record

    class FakeServices:
        def __init__(self, reserve_generation, *, supersede):
            self.reserve_generation = reserve_generation
            self.supersede = supersede

        async def async_call(
            self,
            _domain,
            service,
            _data,
            *,
            blocking,
        ):
            assert blocking
            if service == "set_backup_reserve":
                self.reserve_generation[0] += 1
                return
            if service == "set_self_consumption":
                if self.supersede:
                    self.reserve_generation[0] += 1
                raise HomeAssistantError("reserve readback did not verify")
            raise AssertionError(service)

    class FakeDtUtil:
        @staticmethod
        def utcnow():
            return datetime(2026, 7, 24, tzinfo=timezone.utc)

    def run_scenario(*, supersede):
        reserve_generation = [0]
        command_generation = [0]
        hold_state = {
            "active": False,
            "expires_at": None,
            "locked_soc": None,
            "saved_backup_reserve": None,
            "cancel_expiry_timer": None,
            "pending": False,
        }
        self_consumption_state = {"active": False}
        persisted = []
        dispatches = []
        timers = []
        reserve_calls = []
        mode_calls = []
        context = SimpleNamespace(user_id="manual-user", parent_id=None)
        logger = FakeLogger()
        services = FakeServices(
            reserve_generation,
            supersede=supersede,
        )
        coordinator = SimpleNamespace(data={"battery_level": starting_soc})
        entry = SimpleNamespace(entry_id="entry", data={}, options={})
        hass = SimpleNamespace(
            data={
                "power_sync": {
                    "entry": {"tesla_coordinator": coordinator}
                }
            },
            services=services,
        )

        async def persist_force_mode_state():
            persisted.append(dict(hold_state))

        def async_track_point_in_utc_time(_hass, callback, expires_at):
            timers.append((callback, expires_at))
            return lambda: None

        def async_dispatcher_send(_hass, signal, payload):
            dispatches.append((signal, payload))

        async def no_local_dispatch():
            return False

        async def handle_set_backup_reserve(_call):
            reserve_calls.append(_call)
            assert namespace["_monitoring_mode_should_block_control"](_call) is False
            reserve_generation[0] += 1

        async def handle_set_self_consumption(_call):
            mode_calls.append(_call)
            assert namespace["_monitoring_mode_should_block_control"](_call) is False
            if supersede:
                reserve_generation[0] += 1
            raise HomeAssistantError("reserve readback did not verify")

        async def _arm_hold_soc_tracking(_soc, expires_at, *, pending):
            hold_state.update(
                {"active": True, "expires_at": expires_at, "pending": pending}
            )

            async def restore(_now):
                hold_state.update({"active": False, "expires_at": None, "pending": False})
                await persist_force_mode_state()

            timers.append((restore, expires_at))

        namespace = {
            "_stop_local_powerwall_dispatch": no_local_dispatch,
            "handle_set_backup_reserve": handle_set_backup_reserve,
            "handle_set_self_consumption": handle_set_self_consumption,
            "_arm_hold_soc_tracking": _arm_hold_soc_tracking,
            "ServiceCall": CurrentServiceCall,
            "HomeAssistantError": HomeAssistantError,
            "DEFAULT_DISCHARGE_DURATION": 60,
            "DISCHARGE_DURATIONS": (30, 60, 120),
            "HOLD_SOC_DURATIONS": (30, 60, 120),
            "DOMAIN": "power_sync",
            "SERVICE_SET_BACKUP_RESERVE": "set_backup_reserve",
            "SERVICE_RESTORE_NORMAL": "restore_normal",
            "HOLD_SOC_CAPS": {"tesla": {"warning": "warning"}},
            "_LOGGER": logger,
            "battery_connection_profile": SimpleNamespace(monitoring_only=False),
            "_is_monitoring_mode": lambda: True,
            "_disabled_optimizer_backup_reserve_target": (
                lambda _entry: (5, "configured reserve")
            ),
            "_clear_self_consumption_state": lambda: None,
            "_clear_hold_soc_state": lambda: (
                hold_state.update(
                    {
                        "active": False,
                        "expires_at": None,
                        "pending": False,
                    }
                )
            ),
            "_command_generation": command_generation,
        "_restore_generation": command_generation[0],
            "_tesla_reserve_generation": reserve_generation,
            "_hold_soc_transition_token": object(),
            "hold_soc_state": hold_state,
            "self_consumption_state": self_consumption_state,
            "entry": entry,
            "hass": hass,
            "dt_util": FakeDtUtil,
            "timedelta": timedelta,
            "persist_force_mode_state": persist_force_mode_state,
            "async_track_point_in_utc_time": async_track_point_in_utc_time,
            "async_dispatcher_send": async_dispatcher_send,
        }
        namespace["make_service_call"] = load_power_sync_function("make_service_call",
            {"signature": inspect.signature, "ServiceCall": CurrentServiceCall},
            path=INIT_PATH.with_name("service_calls.py"))
        load_power_sync_function("_control_call_source", namespace)
        load_power_sync_function("_monitoring_mode_should_block_control", namespace)
        extracted = ast.Module(
            body=[
                ast.ImportFrom(
                    module="__future__",
                    names=[ast.alias(name="annotations")],
                    level=0,
                ),
                handler,
            ],
            type_ignores=[],
        )
        exec(
            compile(
                ast.fix_missing_locations(extracted),
                str(INIT_PATH),
                "exec",
            ),
            namespace,
        )
        call = SimpleNamespace(
            data={"duration": 60},
            context=context,
        )
        asyncio.run(namespace["handle_hold_battery_soc"](call))
        assert len(reserve_calls) == len(mode_calls) == 1
        reserve_call, mode_call = reserve_calls[0], mode_calls[0]
        assert reserve_call.hass is hass and mode_call.hass is hass
        assert (reserve_call.domain, reserve_call.service) == ("power_sync", "set_backup_reserve")
        assert reserve_call.data == {"percent": target_reserve, "source": "hold_soc",
            "_hold_soc_transition_token": namespace["_hold_soc_transition_token"],
            "_hold_soc_manual_origin": True}
        assert reserve_call.context is mode_call.context is context
        assert (mode_call.domain, mode_call.service) == ("power_sync", "set_self_consumption")
        assert mode_call.data["source"] == "hold_soc"
        assert mode_call.data["_reserve_restore_target"] == target_reserve
        assert mode_call.data["_hold_soc_transition_token"] is namespace["_hold_soc_transition_token"]
        assert mode_call.data["_hold_soc_manual_origin"] is True
        assert reserve_call.return_response is mode_call.return_response is False
        return (
            hold_state,
            persisted,
            dispatches,
            timers,
            logger.messages,
            reserve_generation,
        )

    (
        pending,
        persisted,
        dispatches,
        timers,
        messages,
        reserve_generation,
    ) = run_scenario(supersede=False)
    assert pending["active"] is True
    assert pending["pending"] is True
    assert len(timers) == 2
    assert persisted[-1]["pending"] is True
    assert not any(payload.get("active") for _signal, payload in dispatches)
    assert not any("Hold SoC ACTIVE" in message for message in messages)

    reserve_generation[0] += 1
    asyncio.run(timers[-1][0](None))
    assert pending["active"] is False
    assert persisted[-1]["active"] is False

    (
        superseded,
        persisted,
        dispatches,
        _timers,
        messages,
        _reserve_generation,
    ) = run_scenario(supersede=True)
    assert superseded["active"] is False
    assert superseded["pending"] is False
    assert persisted[-1]["active"] is False
    assert not any(payload.get("active") for _signal, payload in dispatches)
    assert not any("Hold SoC ACTIVE" in message for message in messages)


@pytest.mark.parametrize("source,token_kind,manual_origin,monitoring_only,blocked", [
    pytest.param("hold_soc", "actual", True, False, False, id="trusted-manual-hold"),
    pytest.param("hold_soc", "missing", True, False, True, id="missing-token"),
    pytest.param("hold_soc", "forged", True, False, True, id="forged-token"),
    pytest.param("hold_soc", "actual", None, False, True, id="missing-manual-origin"),
    pytest.param("hold_soc", "actual", False, False, True, id="optimizer-origin"),
    pytest.param("hold_soc", "actual", "true", False, True, id="truthy-string-is-not-manual"),
    pytest.param("hold_soc", "actual", 1, False, True, id="truthy-number-is-not-manual"),
    pytest.param("optimizer", "actual", True, False, True, id="optimizer-source"),
    pytest.param("automation", "actual", True, False, True, id="automation-cannot-delegate"),
    pytest.param("hold_soc", "actual", True, True, True, id="monitoring-only-always-blocks-hold"),
    pytest.param("user", "actual", True, True, True, id="monitoring-only-always-blocks-user"),
])
def test_manual_hold_delegation_requires_exact_private_identity_and_manual_origin(
        source, token_kind, manual_origin, monitoring_only, blocked):
    token = object()
    env = {"_hold_soc_transition_token": token,
           "battery_connection_profile": SimpleNamespace(monitoring_only=monitoring_only),
           "_is_monitoring_mode": lambda: True}
    load_power_sync_function("_control_call_source", env)
    check = load_power_sync_function("_monitoring_mode_should_block_control", env)
    data = {"source": source}
    if token_kind != "missing":
        data["_hold_soc_transition_token"] = token if token_kind == "actual" else object()
    if manual_origin is not None:
        data["_hold_soc_manual_origin"] = manual_origin
    assert check(SimpleNamespace(data=data, context=SimpleNamespace(user_id=None))) is blocked


@pytest.mark.parametrize("source", ["user", "manual", "automation", "unknown", "optimizer"])
def test_self_consumption_preemption_preserves_internal_restore_call_data(source):
    """Execute the actual preemption branch with HA 2026.10 call binding."""
    tree = ast.parse(INIT_PATH.read_text())
    handler = _find_function(tree, "handle_set_self_consumption")
    begin = next(index for index, node in enumerate(handler.body) if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "user_owned_override"
                         for target in node.targets))
    run = ast.parse("async def run(call): pass").body[0]
    run.body = copy.deepcopy(handler.body[begin:begin + 2])
    restored = []

    async def restore(call):
        restored.append(call)

    hass, context = object(), SimpleNamespace(user_id="test-user", parent_id=None)
    env = dict(source=source, force_charge_state={"active": True},
               force_discharge_state={"active": False}, hold_soc_state={"active": False},
               hass=hass, entry=SimpleNamespace(entry_id="entry-one"), DOMAIN="power_sync",
               SERVICE_RESTORE_NORMAL="restore_normal", handle_restore_normal=restore,
               _LOGGER=SimpleNamespace(info=lambda *_args: None))
    env["make_service_call"] = load_power_sync_function("make_service_call",
        {"signature": inspect.signature, "ServiceCall": CurrentServiceCall},
        path=INIT_PATH.with_name("service_calls.py"))
    env["entry_service_data"] = load_power_sync_function("entry_service_data", {},
        path=INIT_PATH.parent / "licensing/entry_routing.py")
    exec(compile(ast.fix_missing_locations(ast.Module([run], type_ignores=[])),
                 "<actual self-consumption preemption>", "exec"), env)
    asyncio.run(env["run"](SimpleNamespace(data={"source": source}, context=context)))
    assert len(restored) == int(source != "optimizer")
    if restored:
        call = restored[0]
        assert call.hass is hass and call.context is context
        assert (call.domain, call.service) == ("power_sync", "restore_normal")
        assert call.data == {"source": "user", "_force_restore": True, "entry_id": "entry-one"}


def test_tesla_hold_soc_reserve_readback_waits_for_exact_target():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    read_helper = _find_function(tree, "_tesla_force_read_backup_reserve")
    confirm_helper = _find_function(tree, "_tesla_force_confirm_backup_reserve")

    class FakeResponse:
        def __init__(self, observed):
            self.status = 200
            self.observed = observed

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def json(self):
            return {"response": {"backup_reserve_percent": self.observed}}

        async def text(self):
            return ""

    class FakeSession:
        def __init__(self, observed):
            self.observed = iter(observed)

        def get(self, *_args, **_kwargs):
            return FakeResponse(next(self.observed))

    class FakeLogger:
        def __init__(self):
            self.warnings = []

        def info(self, *_args):
            pass

        def debug(self, *_args):
            pass

        def warning(self, *args):
            self.warnings.append(args)

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    logger = FakeLogger()
    namespace = {
        "aiohttp": SimpleNamespace(
            ClientTimeout=lambda *, total: total,
        ),
        "asyncio": SimpleNamespace(sleep=fake_sleep),
        "_LOGGER": logger,
    }
    extracted = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            read_helper,
            confirm_helper,
        ],
        type_ignores=[],
    )
    exec(
        compile(ast.fix_missing_locations(extracted), str(INIT_PATH), "exec"),
        namespace,
    )
    confirm = namespace["_tesla_force_confirm_backup_reserve"]

    assert asyncio.run(
        confirm(
            FakeSession([5, 80]),
            "https://example.invalid",
            "site",
            {"Authorization": "redacted"},
            80,
            attempts=2,
            delay_seconds=0,
        )
    )
    assert not asyncio.run(
        confirm(
            FakeSession([None]),
            "https://example.invalid",
            "site",
            {"Authorization": "redacted"},
            80,
            attempts=1,
            delay_seconds=0,
        )
    )

    # Live 2026-12-01: Tesla site_info kept the previous reserve for more
    # than the old 8 s window. The default schedule waits about a minute and
    # only the final miss is a warning.
    sleeps.clear()
    logger.warnings.clear()
    assert asyncio.run(
        confirm(
            FakeSession([1, 1, 1, 1, 1, 1, 0]),
            "https://example.invalid",
            "site",
            {"Authorization": "redacted"},
            0,
        )
    )
    assert sleeps == [2.0, 3.0, 4.5, 6.75, 10.125, 12.0]
    assert logger.warnings == []
    sleeps.clear()
    assert not asyncio.run(
        confirm(
            FakeSession([1] * 9),
            "https://example.invalid",
            "site",
            {"Authorization": "redacted"},
            0,
        )
    )
    assert 55 <= sum(sleeps) <= 65
    assert len(logger.warnings) == 1

    current = [True]

    class SupersedingResponse(FakeResponse):
        async def json(self):
            current[0] = False
            return await super().json()

    class SupersedingSession:
        def get(self, *_args, **_kwargs):
            return SupersedingResponse(80)

    assert not asyncio.run(
        confirm(
            SupersedingSession(),
            "https://example.invalid",
            "site",
            {"Authorization": "redacted"},
            80,
            attempts=1,
            delay_seconds=0,
            is_current=lambda: current[0],
        )
    )


def test_tesla_hold_soc_cleanup_retains_state_until_reserve_verifies():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_restore_normal"),
    )

    assert restore_source is not None
    hold_cleanup = restore_source.split("if hold_only_restore:", 1)[1].split(
        "# Get Tesla gateway config",
        1,
    )[0]
    assert "_tesla_force_pulse_backup_reserve(" in hold_cleanup
    assert "_tesla_force_confirm_backup_reserve(" in hold_cleanup
    assert "_schedule_tesla_hold_restore_retry(" in hold_cleanup
    assert "if not cleanup_verified:" in hold_cleanup
    assert hold_cleanup.index("if not cleanup_verified:") < (
        hold_cleanup.rindex("_clear_hold_soc_state()")
    )
    assert "is_current=_hold_restore_still_current" in hold_cleanup
    assert (
        "and not is_tesla"
        in restore_source.split("# No cooldown:", 1)[0]
    )
    retry_source = ast.get_source_segment(
        source,
        _find_function(tree, "_schedule_tesla_hold_restore_retry"),
    )
    assert retry_source is not None
    assert "_tesla_reserve_generation[0]" in retry_source
    assert 'hold_soc_state["active"] = True' in retry_source
    assert "_clear_hold_soc_state()" in retry_source
    assert "await persist_force_mode_state()" in retry_source
    assert 'hold_soc_state.get("brand") == "tesla"' in restore_source


def test_tesla_full_force_restore_clears_concurrent_hold_state_before_persisting():
    """A mixed optimizer-force + user-hold restore must clear both owners.

    When a Tesla Hold SoC is active while the optimizer owns a force action,
    ``hold_only_restore`` is false and cleanup follows the full force-restore
    branch.  A successful restore must not then persist the stale Hold SoC
    state and re-arm it on the next integration reload.
    """
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_restore_normal"),
    )

    assert restore_source is not None
    full_restore_success = restore_source.split(
        "if tesla_restore_failed:",
        1,
    )[1].split(
        "except Exception as e:",
        1,
    )[0]
    hold_clear = (
        "if restore_was_hold_soc:\n"
        "                _clear_hold_soc_state()"
    )
    assert hold_clear in full_restore_success
    assert full_restore_success.index('store, {"force_mode_state": None, "pending_tesla_restore": None}') < full_restore_success.index(hold_clear)
    assert 'if _restore_superseded("restore notification"):' in full_restore_success


def test_optional_write_guard_rechecks_before_cloud_fallback_attempt():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper_source = ast.get_source_segment(
        source,
        _find_function(tree, "_run_optional_write_guard"),
    )
    apply_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_apply_operation_mode"),
    )
    set_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_set_operation_mode"),
    )

    assert helper_source is not None
    assert apply_source is not None
    assert set_source is not None
    namespace: dict[str, object] = {}
    exec(helper_source, namespace)
    run_guarded = namespace["_run_optional_write_guard"]

    async def scenario():
        writes: list[str] = []
        faulted = False

        async def guard(writer):
            if faulted:
                return False
            return await writer()

        async def cloud_attempt_one():
            nonlocal faulted
            writes.append("cloud-1")
            faulted = True
            return False

        async def cloud_attempt_two():
            writes.append("cloud-2")
            return True

        assert not await run_guarded(cloud_attempt_one, guard)
        assert not await run_guarded(cloud_attempt_two, guard)
        return writes

    assert asyncio.run(scenario()) == ["cloud-1"]
    assert "dispatch_powerwall_setting(" in apply_source
    assert "cloud_call=cloud" in apply_source
    assert "guard_write=guard_write" in apply_source
    guard_index = set_source.index("_run_optional_write_guard(")
    post_index = set_source.index("async with session.post(")
    assert set_source.index("for attempt in range(") < post_index < guard_index
    assert "_run_optional_write_guard(post, guard_write)" in set_source


def test_self_consumption_service_is_timed_and_persisted():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = ast.get_source_segment(
        source, _find_function(tree, "handle_set_self_consumption")
    )
    persist = ast.get_source_segment(
        source, _find_function(tree, "persist_force_mode_state")
    )
    restore = ast.get_source_segment(
        source, _find_function(tree, "restore_force_mode_from_persistence")
    )

    assert handler is not None
    assert persist is not None
    assert restore is not None
    assert 'raw_duration = call.data.get("duration", DEFAULT_DISCHARGE_DURATION)' in handler
    assert '_cancel_all_force_timers("new self_consumption command")' in handler
    assert 'self_consumption_state["expires_at"] = (' in handler
    assert 'async_track_point_in_utc_time(' in handler
    assert 'await persist_force_mode_state()' in handler
    assert '"mode": "self_consumption"' in persist
    assert 'self_consumption_state["expires_at"].isoformat()' in persist
    assert 'if mode == "self_consumption":' in restore
    assert "auto_restore_self_consumption_persisted" in restore


def test_external_force_mutations_schedule_immediate_optimizer_replan():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    persist = ast.get_source_segment(
        source,
        _find_function(tree, "persist_force_mode_state"),
    )
    replan = ast.get_source_segment(
        source,
        _find_function(tree, "_run_manual_control_replan"),
    )

    assert persist is not None
    assert replan is not None
    assert "_manual_projection_signature(state_to_save)" in persist
    assert "_request_manual_control_replan()" in persist
    assert 'get("optimization_coordinator")' in replan
    assert "await coordinator.force_reoptimize()" in replan


def test_automation_self_consumption_is_an_external_projected_control():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_self_consumption"),
    )
    getter = ast.get_source_segment(
        source,
        _find_function(tree, "get_force_state"),
    )

    assert handler is not None
    assert getter is not None
    assert '"automation"' in handler
    assert 'self_consumption_state["source"] = source' in handler
    assert 'self_consumption_state.get("source", "user")' in getter
    assert 'force_charge_state.get("power_w", 0)' in getter
    assert 'force_discharge_state.get("power_w", 0)' in getter


def test_self_consumption_service_schema_exposes_duration():
    source = SERVICES_PATH.read_text()
    section = source.split("set_self_consumption:", 1)[1].split(
        "set_backup_reserve:", 1
    )[0]

    assert "duration:" in section
    assert "default: 30" in section
    assert 'value: "240"' in section


def test_aemo_vpp_restore_uses_saved_tariff_not_dynamic_sync():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    dynamic_assignments = [
        ast.get_source_segment(source, node)
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "dynamic_providers"
            for target in node.targets
        )
    ]
    assert dynamic_assignments == ['dynamic_providers = ("amber", "flow_power", "octopus", "localvolts")']
    assert (
        'if electricity_provider in ("agl", "globird", "aemo_vpp"):'
        in function_source
    )


def test_aemo_vpp_tariff_price_view_uses_tariff_schedule_path():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "TariffPriceView", "get")

    dynamic_assignments = [
        ast.get_source_segment(source, node)
        for node in ast.walk(method)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "dynamic_providers"
            for target in node.targets
        )
    ]

    assert dynamic_assignments == ['dynamic_providers = ("amber",)']


def test_flow_power_tariff_price_view_prefers_canonical_tariff_schedule():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "TariffPriceView", "get")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert 'if electricity_provider == "flow_power":' in method_source
    assert 'tariff_schedule = entry_data.get("tariff_schedule")' in method_source
    assert "get_current_price_from_tariff_schedule(tariff_schedule)" in method_source
    assert '"source": "flow_power_tariff_schedule"' in method_source


def test_powerwall_settings_view_rejects_neovolt_systems():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "PowerwallSettingsView", "get")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "is_neovolt_pw = bool(_get_neovolt_entry_ids(entry.data, self._hass))" in method_source
    assert 'if is_neovolt_pw:' in method_source
    assert '"reason": "neovolt_not_supported"' in method_source
    assert '"battery_system": BATTERY_SYSTEM_NEOVOLT' in method_source


def test_powerwall_settings_view_preserves_unknown_grid_charging_state():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "PowerwallSettingsView", "get")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert (
        "grid_charging_enabled = "
        "tesla_grid_charging_enabled_from_site_info(site_info)"
    ) in method_source
    assert '"tesla_grid_charging_preferences"' in method_source
    assert '"grid_charging_enabled": grid_charging_enabled' in method_source
    assert '"grid_charging_state_known": grid_charging_state_known' in method_source
    assert "grid_charging_enabled = False" in method_source
    assert (
        'components.get("disallow_charge_from_grid_with_solar_installed", False)'
        not in method_source
    )


def test_neovolt_force_discharge_hardware_extension_preserves_restore_modes():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_discharge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'neovolt_coord = entry_data.get("neovolt_coordinator")' in function_source
    assert "lambda guarded_w: neovolt_coord.force_discharge(" in function_source
    assert "await _guarded_force_discharge_write(" in function_source
    assert "preserve_restore_modes=True" in function_source


def test_saved_tariff_prices_calculate_period_before_rate_lookup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "TariffPriceView", "_calculate_prices_from_saved_tariff")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    period_index = method_source.index("current_period = find_matching_tou_period(")
    buy_lookup_index = method_source.index("buy_rate = buy_rates.get(current_period")
    assert period_index < buy_lookup_index


def test_tesla_force_modes_use_local_first_operation_mode_dispatch():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    force_discharge = _find_function(tree, "handle_force_discharge")
    force_charge = _find_function(tree, "handle_force_charge")
    force_apply_mode = _find_function(tree, "_tesla_force_apply_operation_mode")
    force_set_mode = _find_function(tree, "_tesla_force_set_operation_mode")
    force_discharge_source = ast.get_source_segment(source, force_discharge)
    force_charge_source = ast.get_source_segment(source, force_charge)
    force_apply_mode_source = ast.get_source_segment(source, force_apply_mode)
    force_set_mode_source = ast.get_source_segment(source, force_set_mode)

    assert force_discharge_source is not None
    assert force_charge_source is not None
    assert force_apply_mode_source is not None
    assert force_set_mode_source is not None
    assert 'if saved_mode != "autonomous":' not in force_discharge_source
    assert 'if saved_mode != "autonomous":' not in force_charge_source
    assert "_tesla_force_apply_operation_mode(" in force_discharge_source
    assert "_tesla_force_apply_operation_mode(" in force_charge_source
    assert '"autonomous"' in force_discharge_source
    assert '"autonomous"' in force_charge_source
    assert "dispatch_powerwall_setting(" in force_apply_mode_source
    transaction_source = (INIT_PATH.parent / "powerwall_local/dispatch.py").read_text()
    assert "transport.write_config(" in transaction_source
    assert "transport.read_config(din)" in transaction_source
    assert "hass.services.async_call" not in force_apply_mode_source
    assert "_tesla_force_set_operation_mode(" in force_apply_mode_source
    assert 'json={"default_real_mode": mode}' in force_set_mode_source
    assert "from .coordinator import _parse_retry_after" in force_set_mode_source
    assert "_tesla_force_confirm_operation_mode(" in force_set_mode_source
    assert "status not in (429, 500, 502, 503, 504)" in force_set_mode_source


def test_tesla_force_discharge_nudge_uses_cloud_verified_backup_reserve_primitive():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    force_discharge = _find_function(tree, "handle_force_discharge")
    reserve_helper = _find_function(
        tree, "_tesla_force_apply_backup_reserve_unlocked"
    )
    pulse_helper = _find_function(tree, "_tesla_force_pulse_backup_reserve")
    reserve_cloud_helper = _find_function(
        tree, "_tesla_force_set_backup_reserve_cloud"
    )
    force_discharge_source = ast.get_source_segment(source, force_discharge)
    reserve_helper_source = ast.get_source_segment(source, reserve_helper)
    pulse_helper_source = ast.get_source_segment(source, pulse_helper)
    reserve_cloud_helper_source = ast.get_source_segment(source, reserve_cloud_helper)

    assert force_discharge_source is not None
    assert reserve_helper_source is not None
    assert pulse_helper_source is not None
    assert reserve_cloud_helper_source is not None
    assert "_tesla_force_pulse_backup_reserve(" in force_discharge_source
    assert "force discharge final reserve pulse" in force_discharge_source
    assert 'f"{api_base}/api/1/energy_sites/{site_id}/backup"' not in force_discharge_source
    assert "_tesla_force_set_backup_reserve_cloud(" in reserve_helper_source
    assert "dispatch_powerwall_write(" not in reserve_helper_source
    assert "local_backup_reserve_write_percent(" not in reserve_helper_source
    assert "hass.services.async_call" not in reserve_helper_source
    assert "_tesla_reserve_write_lock" in pulse_helper_source
    assert "finally:" in pulse_helper_source
    assert "reserve pulse superseded after exact restore" in pulse_helper_source
    assert 'f"{api_base}/api/1/energy_sites/{site_id}/backup"' in reserve_cloud_helper_source


def test_tesla_mode_actions_finish_with_reserve_pulse():
    """Tesla can acknowledge a mode write yet remain latched until reserve changes."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    pulse_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_pulse_backup_reserve"),
    )
    charge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )
    discharge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )
    self_consumption_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_self_consumption"),
    )

    assert pulse_source is not None
    assert charge_source is not None
    assert discharge_source is not None
    assert self_consumption_source is not None
    assert "_tesla_backup_reserve_pulse_percent(target_percent)" in pulse_source
    assert pulse_source.count("_tesla_force_apply_backup_reserve_unlocked(") == 2
    assert "await asyncio.sleep(3)" in pulse_source
    assert charge_source.index("send_tariff_to_tesla(") < charge_source.index(
        '"force charge final reserve pulse"'
    )
    assert '"force discharge final reserve pulse"' in discharge_source
    assert '"self-consumption final reserve pulse"' in self_consumption_source
    assert charge_source.index('"force charge final reserve pulse"') < charge_source.rindex(
        "FORCE CHARGE ACTIVE"
    )
    assert "initial_delay_seconds=60" in charge_source
    assert "Tesla self-consumption reserve transition did not verify" in (
        self_consumption_source
    )


def test_tesla_reserve_pulse_mapping_uses_a_distinct_valid_value():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    mapper_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_backup_reserve_pulse_percent"),
    )
    assert mapper_source is not None

    namespace: dict[str, object] = {}
    exec(mapper_source, namespace)
    mapper = namespace["_tesla_backup_reserve_pulse_percent"]

    assert {target: mapper(target) for target in (0, 20, 80, 100)} == {
        0: 1,
        20: 21,
        80: 100,
        100: None,
    }


class _NoopLogger:
    def debug(self, *_args, **_kwargs):
        return None

    info = debug
    warning = debug
    error = debug


class _AsyncioProxy:
    CancelledError = asyncio.CancelledError
    TimeoutError = asyncio.TimeoutError
    Task = asyncio.Task
    current_task = staticmethod(asyncio.current_task)
    create_task = staticmethod(asyncio.create_task)
    shield = staticmethod(asyncio.shield)

    @staticmethod
    async def sleep(_seconds):
        return None


def _extracted_tesla_reserve_pulse(apply_reserve):
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    mapper_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_backup_reserve_pulse_percent"),
    )
    pulse_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_pulse_backup_reserve"),
    )
    assert mapper_source is not None
    assert pulse_source is not None

    class RestoreScope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

    site = SimpleNamespace(site_id="site-1", operation=lambda **_kwargs: RestoreScope())
    runtime = {"tesla_reserve_pulse_stopping": False, "powerwall_site_control": site}
    entry = SimpleNamespace(entry_id="entry-one", data={"tesla_energy_site_id": "site-1"}, options={})
    namespace = {
        "Callable": Callable,
        "asyncio": _AsyncioProxy,
        "DOMAIN": "power_sync", "entry": entry,
        "hass": SimpleNamespace(data={"power_sync": {entry.entry_id: runtime}}),
        "_LOGGER": _NoopLogger(),
        "_normalize_tesla_backup_reserve_percent": lambda value: int(value),
        "_tesla_force_apply_backup_reserve_unlocked": apply_reserve,
        "_tesla_force_result_all_confirmed": lambda result, configs: {
            site_id for site_id, _token, _provider in configs
        }.issubset(set(result["confirmed_sites"])),
        "_tesla_reserve_write_lock": asyncio.Lock(),
        "_tesla_reserve_write_tasks": set(),
        "_tesla_reserve_pulse_runtime": runtime,
        "recorded_pulses": [],
    }
    namespace["_record_tesla_reserve_pulse"] = (
        lambda _hass, _entry_id, pulse_percent, target_percent:
        namespace["recorded_pulses"].append((pulse_percent, target_percent))
    )
    load_power_sync_function("canonical_site_id", namespace,
                             path=INIT_PATH.with_name("powerwall_control.py"))

    class InjectCanonicalSite(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            if node.module == "powerwall_control":
                return ast.copy_location(ast.Pass(), node)
            return node

    exec(mapper_source, namespace)
    pulse_tree = InjectCanonicalSite().visit(ast.parse(textwrap.dedent(pulse_source)))
    exec(compile(ast.fix_missing_locations(pulse_tree), str(INIT_PATH), "exec"), namespace)
    return namespace["_tesla_force_pulse_backup_reserve"], namespace


def _reserve_result(site_id: str, confirmed: bool) -> dict[str, list[str]]:
    return {
        "confirmed_sites": [site_id] if confirmed else [],
        "accepted_sites": [],
        "failed_sites": [] if confirmed else [site_id],
    }


def test_tesla_failed_exact_restore_keeps_stronger_temporary_reserve():
    physical_reserve = {"percent": 20}
    writes: list[int] = []

    async def apply_reserve(site_configs, percent, **_kwargs):
        writes.append(percent)
        site_id = site_configs[0][0]
        if percent == 21:
            physical_reserve["percent"] = percent
            return _reserve_result(site_id, True)
        return _reserve_result(site_id, False)

    pulse, namespace = _extracted_tesla_reserve_pulse(apply_reserve)
    result = asyncio.run(
        pulse([("site-1", "token", "fleet")], 20, reason="test")
    )

    assert writes == [21, 20, 20]
    assert physical_reserve["percent"] == 21
    assert result["failed_sites"] == ["site-1"]
    assert namespace["recorded_pulses"] == [(21, 20)]
    assert namespace["_tesla_reserve_write_tasks"] == set()


def test_tesla_cancellation_during_restore_is_drained_before_propagation():
    async def scenario():
        physical_reserve = {"percent": 20}
        restore_started = asyncio.Event()
        allow_restore = asyncio.Event()

        async def apply_reserve(site_configs, percent, **_kwargs):
            site_id = site_configs[0][0]
            if percent == 21:
                physical_reserve["percent"] = percent
                return _reserve_result(site_id, True)
            restore_started.set()
            await allow_restore.wait()
            physical_reserve["percent"] = percent
            return _reserve_result(site_id, True)

        pulse, _namespace = _extracted_tesla_reserve_pulse(apply_reserve)
        pulse_task = asyncio.create_task(
            pulse([("site-1", "token", "fleet")], 20, reason="test")
        )
        await restore_started.wait()
        pulse_task.cancel()
        await asyncio.sleep(0)
        assert not pulse_task.done()
        allow_restore.set()
        try:
            await pulse_task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("pulse cancellation was not propagated")
        return physical_reserve["percent"]

    assert asyncio.run(scenario()) == 20


def test_tesla_supersession_after_temporary_write_still_restores_exact_target():
    physical_reserve = {"percent": 20}
    writes: list[int] = []
    current = {"value": True}

    async def apply_reserve(site_configs, percent, **_kwargs):
        writes.append(percent)
        physical_reserve["percent"] = percent
        if percent == 21:
            current["value"] = False
        return _reserve_result(site_configs[0][0], True)

    pulse, _namespace = _extracted_tesla_reserve_pulse(apply_reserve)
    result = asyncio.run(
        pulse(
            [("site-1", "token", "fleet")],
            20,
            reason="test",
            is_current=lambda: current["value"],
        )
    )

    assert writes == [21, 20]
    assert physical_reserve["percent"] == 20
    assert result["failed_sites"] == ["site-1"]


def test_tesla_full_reserve_skips_any_weaker_temporary_value():
    writes: list[int] = []

    async def apply_reserve(site_configs, percent, **_kwargs):
        writes.append(percent)
        return _reserve_result(site_configs[0][0], True)

    pulse, _namespace = _extracted_tesla_reserve_pulse(apply_reserve)
    result = asyncio.run(
        pulse([("site-1", "token", "fleet")], 100, reason="test")
    )

    assert writes == [100, 100]
    assert result["confirmed_sites"] == ["site-1"]


def test_tesla_reserve_writes_are_drained_before_unload_replacement_setup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    setup_source = ast.get_source_segment(
        source,
        _find_function(tree, "async_setup_entry"),
    )
    unload_source = ast.get_source_segment(
        source,
        _find_function(tree, "async_unload_entry"),
    )

    assert setup_source is not None
    assert unload_source is not None
    assert '"tesla_reserve_write_tasks"' in setup_source
    assert setup_source.count('_tesla_reserve_write_tasks.add(current_task)') == 2
    assert setup_source.count('_tesla_reserve_write_tasks.discard(current_task)') == 2
    assert 'entry_data["tesla_reserve_pulse_stopping"] = True' in unload_source
    assert "await asyncio.gather(*reserve_write_tasks" in unload_source


def test_tesla_queued_ordinary_reserve_write_is_fenced_during_reload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    wrapper_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_apply_backup_reserve"),
    )
    assert wrapper_source is not None

    async def scenario():
        lock = asyncio.Lock()
        await lock.acquire()
        writes: list[int] = []

        async def apply_reserve(site_configs, percent, **_kwargs):
            writes.append(percent)
            return _reserve_result(site_configs[0][0], True)

        runtime = {"tesla_reserve_pulse_stopping": False}
        tracked_tasks: set[asyncio.Task] = set()
        namespace = {
            "asyncio": asyncio,
            "_tesla_reserve_write_lock": lock,
            "_tesla_reserve_write_tasks": tracked_tasks,
            "_tesla_reserve_pulse_runtime": runtime,
            "_tesla_force_apply_backup_reserve_unlocked": apply_reserve,
        }
        exec(textwrap.dedent(wrapper_source), namespace)
        wrapper = namespace["_tesla_force_apply_backup_reserve"]
        task = asyncio.create_task(
            wrapper([("site-1", "token", "fleet")], 19, reason="test")
        )
        await asyncio.sleep(0)
        assert task in tracked_tasks

        runtime["tesla_reserve_pulse_stopping"] = True
        lock.release()
        result = await task
        return writes, result, tracked_tasks

    writes, result, tracked_tasks = asyncio.run(scenario())
    assert writes == []
    assert result["failed_sites"] == ["site-1"]
    assert tracked_tasks == set()


@pytest.mark.parametrize(("confirmed", "expected", "post_count"), [
    (True, True, 1),
    (False, False, 3),
])
def test_tesla_cloud_reserve_requires_readback_confirmation(
    confirmed,
    expected,
    post_count,
):
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_set_backup_reserve_cloud"),
    )
    assert function_source is not None

    class Response:
        status = 200

        async def text(self):
            return ""

    class ResponseContext:
        async def __aenter__(self):
            return Response()

        async def __aexit__(self, *_args):
            return False

    class Session:
        def __init__(self):
            self.posts = 0

        def post(self, *_args, **_kwargs):
            self.posts += 1
            return ResponseContext()

    async def confirm(*_args, **_kwargs):
        return confirmed

    aiohttp_stub = SimpleNamespace(
        ClientTimeout=lambda **_kwargs: object(),
        ClientError=RuntimeError,
    )
    namespace = {
        "aiohttp": aiohttp_stub,
        "asyncio": _AsyncioProxy,
        "_LOGGER": _NoopLogger(),
        "_tesla_force_confirm_backup_reserve": confirm,
        "get_tesla_api_base_url": lambda *_args: "https://tesla.example",
        "entry": SimpleNamespace(entry_id="entry", data={}),
        "CONF_FLEET_API_BASE_URL": "fleet_api_base_url",
    }
    exec(textwrap.dedent(function_source), namespace)
    setter = namespace["_tesla_force_set_backup_reserve_cloud"]
    session = Session()

    result = asyncio.run(
        setter(
            session,
            "site-1",
            "token",
            "fleet",
            20,
            reason="test",
        )
    )

    assert result is expected
    assert session.posts == post_count


def test_tesla_restore_and_discharge_fail_safe_around_reserve_pulse():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_restore_normal"),
    )
    discharge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )

    assert restore_source is not None
    assert discharge_source is not None
    assert restore_source.index(
        "_tesla_force_apply_grid_charging("
    ) < restore_source.index('"restore normal final reserve pulse"')
    assert "_schedule_tesla_restore_retry(" in restore_source
    assert "_tesla_reserve_generation[0]" in restore_source
    assert "_cleanup_failed_tesla_force_discharge(" in discharge_source
    assert "Tesla reserve transition did not verify" in discharge_source


def test_foxess_optimizer_force_charge_propagates_unconfirmed_result():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )

    assert function_source is not None
    foxess_branch = function_source.split(
        'foxess_coord = entry_data.get("foxess_coordinator")',
        1,
    )[1].split(
        'sig_coord = entry_data.get("sigenergy_coordinator")',
        1,
    )[0]
    assert "charge_result = await foxess_coord.force_charge(" in foxess_branch
    assert "if charge_result is False:" in foxess_branch
    assert 'raise HomeAssistantError(' in foxess_branch
    assert "FoxESS force charge hardware refresh was not confirmed" in foxess_branch


def test_foxess_optimizer_force_discharge_propagates_unconfirmed_result():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )

    assert function_source is not None
    foxess_branch = function_source.split(
        'foxess_coord = entry_data.get("foxess_coordinator")',
        1,
    )[1].split(
        'sig_coord = entry_data.get("sigenergy_coordinator")',
        1,
    )[0]
    assert "discharge_result = await _guarded_force_discharge_write(" in foxess_branch
    assert "if discharge_result is False:" in foxess_branch
    assert "raise HomeAssistantError(" in foxess_branch
    assert "FoxESS force discharge hardware refresh was not confirmed" in foxess_branch


def test_tesla_reserve_only_supersession_cleans_force_tariff_without_clobbering_reserve():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    charge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )
    discharge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )
    restore_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_restore_normal"),
    )

    assert charge_source is not None
    assert discharge_source is not None
    assert restore_source is not None
    for handler_source in (charge_source, discharge_source):
        assert "reserve pulse superseded after tariff upload" in handler_source
        assert "preserve_newer_reserve=True" in handler_source
        assert "'_skip_backup_reserve_restore': preserve_newer_reserve" in handler_source
    assert 'call.data.get("_skip_backup_reserve_restore")' in restore_source
    assert "preserving a newer backup reserve command" in restore_source
    assert "restore_reserve_targets = []" in restore_source
    assert (
        '"_skip_backup_reserve_restore": (\n'
        "                            skip_backup_reserve_restore"
    ) in restore_source
    assert 'persisted_force_state.get("_skip_backup_reserve_restore")' in source


def test_tesla_force_restore_reuses_local_first_primitives_and_bounds_retry():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore_source = ast.get_source_segment(
        source, _find_function(tree, "handle_restore_normal")
    )
    discharge_source = ast.get_source_segment(
        source, _find_function(tree, "handle_force_discharge")
    )
    retry_source = ast.get_source_segment(
        source, _find_function(tree, "_tesla_force_retry_expiry")
    )

    assert restore_source is not None
    assert discharge_source is not None
    assert retry_source is not None
    assert "_tesla_force_apply_operation_mode(" in restore_source
    assert "_tesla_force_pulse_backup_reserve(" in restore_source
    assert "_tesla_force_retry_expiry(" in discharge_source
    assert 'state["apply_retry_count"]' in retry_source
    assert "min(120 * (2 ** (retry_count - 1)), 900)" in retry_source


def test_set_operation_mode_verifies_readback_and_raises_for_automation_retries():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_operation_mode")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "dispatch_powerwall_setting(" in function_source
    assert "default_real_mode" in function_source
    assert "_confirm_mode" in function_source
    assert "_bounce_to_autonomous" in function_source
    assert "Tesla accepted the mode change but readback did not verify" in function_source
    assert "raise HomeAssistantError" in function_source


def test_neovolt_energy_coordinator_passes_force_discharge_restore_mode_flag():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "NeovoltEnergyCoordinator", "force_discharge")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert any(arg.arg == "preserve_restore_modes" for arg in method.args.kwonlyargs)
    assert "preserve_restore_modes=preserve_restore_modes" in method_source


def test_solaredge_dispatch_is_routed_through_services_and_coordinator():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    force_discharge = _find_function(tree, "handle_force_discharge")
    force_charge = _find_function(tree, "handle_force_charge")
    restore = _find_function(tree, "handle_restore_normal")
    reserve = _find_function(tree, "handle_set_backup_reserve")
    hold = _find_function(tree, "handle_hold_battery_soc")

    force_discharge_source = ast.get_source_segment(source, force_discharge)
    force_charge_source = ast.get_source_segment(source, force_charge)
    restore_source = ast.get_source_segment(source, restore)
    reserve_source = ast.get_source_segment(source, reserve)
    hold_source = ast.get_source_segment(source, hold)

    assert force_discharge_source is not None
    assert force_charge_source is not None
    assert restore_source is not None
    assert reserve_source is not None
    assert hold_source is not None

    assert 'solaredge_coord = entry_data.get("solaredge_coordinator")' in force_discharge_source
    assert "lambda guarded_w: solaredge_coord.force_discharge(" in force_discharge_source
    assert "await _guarded_force_discharge_write(" in force_discharge_source
    assert "await solaredge_coord.force_charge(duration, power_w=power_w, automatic=True)" in force_charge_source
    assert "await solaredge_coord.restore_normal(" in restore_source
    assert 'expected_generation=call.data.get("_solaredge_generation")' in restore_source
    assert 'await solaredge_coord.set_backup_reserve(percent, automatic=_control_call_source(call) == "optimizer")' in reserve_source
    assert '("solaredge_coordinator", "solaredge")' in hold_source


def test_solaredge_optimizer_wrapper_no_longer_blocks_dispatch():
    source = (ROOT / "custom_components" / "power_sync" / "optimization" / "battery_controller.py").read_text()
    tree = ast.parse(source)

    for method_name in (
        "force_charge",
        "force_discharge",
        "restore_normal",
        "set_self_consumption_mode",
        "set_autonomous_mode",
        "set_backup_reserve",
    ):
        method = _find_class_method(tree, "BatteryControllerWrapper", method_name)
        method_source = ast.get_source_segment(source, method)
        assert method_source is not None
        assert 'self.battery_system == "solaredge"' not in method_source


def test_solaredge_energy_coordinator_exposes_control_surface():
    tree = ast.parse(COORDINATOR_PATH.read_text())
    expected_methods = {
        "force_charge",
        "force_discharge",
        "restore_normal",
        "set_backup_mode",
        "restore_work_mode_from_idle",
        "set_backup_reserve",
        "get_backup_reserve",
        "set_operation_mode",
    }

    for method_name in expected_methods:
        _find_class_method(tree, "SolarEdgeEnergyCoordinator", method_name)


def test_dual_sungrow_discharge_max_uses_each_inverter_limit():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    update_method = _find_class_method(tree, "DualSungrowCoordinator", "_async_update_data")
    discharge_method = _find_class_method(tree, "DualSungrowCoordinator", "force_discharge")
    grid_export_method = _find_class_method(tree, "DualSungrowCoordinator", "force_grid_export")
    update_source = ast.get_source_segment(source, update_method)
    discharge_source = ast.get_source_segment(source, discharge_method)
    grid_export_source = ast.get_source_segment(source, grid_export_method)

    assert update_source is not None
    assert discharge_source is not None
    assert grid_export_source is not None
    assert 'discharge_limit_w = self._combined_power_limit_w("discharge")' in update_source
    assert '"battery_max_discharge_power_w": discharge_limit_w' in update_source
    assert 'max_split = self._max_split_kw("discharge")' in discharge_source
    assert "power_w / 1000.0) >= sum(max_split)" in discharge_source
    assert "p1, p2 = max_split" in discharge_source
    assert 'max_split = self._max_split_kw("discharge")' in grid_export_source
    assert "self._coord1.force_grid_export" in grid_export_source
    assert "export_limit_w=export_limit_w" in grid_export_source
    assert "self._coord2.force_discharge" in grid_export_source
    assert "power_w=p2 * 1000" in grid_export_source
    assert "await self.restore_normal()" in grid_export_source


def test_tesla_tariff_fetch_rejects_force_tariffs():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "fetch_tesla_tariff_schedule")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "_extract_tesla_tariff_content(site_info)" in function_source
    assert "if _is_powersync_force_tariff(tariff):" in function_source
    assert '"last_restorable_tesla_tariff"' in function_source


def test_tesla_tariff_startup_summary_always_converts_rates_to_cents():
    source = INIT_PATH.read_text()
    assert "rate * 100 if rate < 1 else rate" not in source
    assert "rate_cents = rate * 100" in source


def test_optimizer_force_modes_are_not_reissued_after_restart():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "restore_force_mode_from_persistence")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'persisted_source = persisted_force_state.get("source", "user")' in function_source
    assert 'if persisted_source == "optimizer":' in function_source

    optimizer_branch = function_source.split(
        "# Optimizer-owned force modes are schedule decisions",
        1,
    )[1].split("if now >= expires_at:", 1)[0]
    assert "_restore_persisted_normal" in optimizer_branch
    assert '"set_self_consumption"' not in optimizer_branch
    assert "await _update_powerwall_store(store, {'force_mode_state': None})" in optimizer_branch
    assert '"optimizer_force_restart_restore_pending"] = False' in optimizer_branch
    assert "SERVICE_FORCE_DISCHARGE" not in optimizer_branch
    assert "SERVICE_FORCE_CHARGE" not in optimizer_branch


def test_native_optimizer_startup_restore_waits_and_preserves_failed_cleanup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "restore_force_mode_from_persistence")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "async def _restore_persisted_normal" in function_source
    assert '"battery_energy_coordinator"' in function_source
    assert "_uses_native_battery_integration(coordinator)" in function_source
    assert '"startup_control_ready"' in function_source
    assert "while entry.entry_id in hass.data.get(DOMAIN, {})" in function_source
    assert "preserving state for retry" in function_source
    optimizer_branch = function_source.split(
        "# Optimizer-owned force modes are schedule decisions",
        1,
    )[1].split("if now >= expires_at:", 1)[0]
    assert "restore_completed = await _restore_persisted_normal(" in optimizer_branch
    assert "if not restore_completed:" in optimizer_branch
    assert "cleanup remains pending" in optimizer_branch
    assert optimizer_branch.index("if not restore_completed:") < optimizer_branch.index(
        '"optimizer_force_restart_restore_pending"] = False'
    )
    assert optimizer_branch.index("if not restore_completed:") < optimizer_branch.index(
        "await _update_powerwall_store(store, {'force_mode_state': None})"
    )


def test_native_persisted_cleanup_retries_readiness_and_restore_failure():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    coordinator_helper = _find_function(
        tree,
        "_native_battery_control_coordinator",
    )
    wait_helper = _find_function(
        tree,
        "_wait_for_native_battery_control_ready",
    )
    restore_helper = _find_function(tree, "_restore_persisted_normal")
    helper_module = ast.fix_missing_locations(
        ast.Module(
            body=[coordinator_helper, wait_helper, restore_helper],
            type_ignores=[],
        )
    )

    coordinator = SimpleNamespace(data={"telemetry_ready": False})
    coordinator.startup_control_ready = (
        lambda: coordinator.data.get("telemetry_ready") is True
    )
    service_attempts = 0
    sleep_attempts = 0

    class _Services:
        async def async_call(self, *_args, **_kwargs):
            nonlocal service_attempts
            service_attempts += 1
            if service_attempts == 1:
                raise RuntimeError("transient restore failure")

    hass = SimpleNamespace(
        data={
            "power_sync": {
                "entry": {"battery_energy_coordinator": coordinator}
            }
        },
        services=_Services(),
    )

    async def _sleep(_delay):
        nonlocal sleep_attempts
        sleep_attempts += 1
        coordinator.data["telemetry_ready"] = True

    namespace = {
        "Any": object,
        "active_battery_system": "native",
        "DOMAIN": "power_sync",
        "SERVICE_RESTORE_NORMAL": "restore_normal",
        "_LOGGER": SimpleNamespace(
            error=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
            warning=lambda *_args, **_kwargs: None,
        ),
        "asyncio": SimpleNamespace(sleep=_sleep),
        "entry": SimpleNamespace(entry_id="entry"),
        "hass": hass,
        "_uses_native_battery_integration": lambda value: value is coordinator,
    }
    exec(compile(helper_module, str(INIT_PATH), "exec"), namespace)

    assert asyncio.run(namespace["_restore_persisted_normal"]({"source": "optimizer"}))
    assert sleep_attempts == 2
    assert service_attempts == 2


def test_native_force_replay_rechecks_expiry_after_startup_wait():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "restore_force_mode_from_persistence")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    for mode in ("charge", "discharge"):
        replay_marker = f'"Persisted force {mode} replay"'
        replay_branch = function_source.split(replay_marker, 1)[1]
        if mode == "charge":
            replay_branch = replay_branch.split(
                'elif mode == "discharge":',
                1,
            )[0]
        assert "expires_at - dt_util.utcnow()" in replay_branch
        assert "if replay_remaining_seconds <= 0:" in replay_branch
        assert "_restore_persisted_normal(" in replay_branch
        assert "math.ceil(replay_remaining_seconds / 60)" in replay_branch


def test_expired_persisted_force_state_clears_only_after_confirmed_restore():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "restore_force_mode_from_persistence")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    expired_branch = function_source.split(
        "# Force mode has expired during restart",
        1,
    )[1].split(
        "# Force mode is still active",
        1,
    )[0]
    assert "restore_completed = await _restore_persisted_normal(" in expired_branch
    assert "if restore_completed:" in expired_branch
    clear_index = expired_branch.index("await _update_powerwall_store(store, {'force_mode_state': None})")
    confirmed_index = expired_branch.index("if restore_completed:")
    pending_index = expired_branch.index("cleanup remains stored")
    assert confirmed_index < clear_index < pending_index
    assert "if is_foxess:" in expired_branch
    assert "_schedule_persisted_force_cleanup_retry(" in expired_branch


def test_expired_foxess_cleanup_retries_and_releases_optimizer_ownership():
    """A transient startup restore failure must not strand expired ownership."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper = _find_function(tree, "_schedule_persisted_force_cleanup_retry")
    helper_source = ast.get_source_segment(source, helper)
    assert helper_source is not None

    now = datetime(2026, 10, 8, 6, 30, tzinfo=timezone.utc)
    command_generation = [0]
    timers: list[tuple[Callable, datetime, bool]] = []
    calls: list[dict] = []
    state = {"active": True, "cancel_expiry_timer": None}
    entry_data = {"optimizer_force_restart_restore_pending": True}

    def _track(_hass, callback, when):
        cancelled = [False]

        def _cancel():
            cancelled[0] = True

        timers.append((callback, when, cancelled[0]))
        return _cancel

    class _Services:
        async def async_call(self, _domain, _service, data, *, blocking):
            assert blocking is True
            calls.append(dict(data))
            command_generation[0] += 1
            if len(calls) == 1:
                raise RuntimeError("transient FoxESS restore failure")
            state["active"] = False

    namespace = {
        "Any": object,
        "DOMAIN": "power_sync",
        "SERVICE_RESTORE_NORMAL": "restore_normal",
        "_LOGGER": SimpleNamespace(
            error=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
            warning=lambda *_args, **_kwargs: None,
        ),
        "_command_generation": command_generation,
        "dt_util": SimpleNamespace(utcnow=lambda: now),
        "timedelta": timedelta,
        "async_track_point_in_utc_time": _track,
        "entry": SimpleNamespace(entry_id="entry-1"),
        "hass": SimpleNamespace(
            data={"power_sync": {"entry-1": entry_data}},
            services=_Services(),
        ),
    }
    exec(textwrap.dedent(helper_source), namespace)

    schedule = namespace["_schedule_persisted_force_cleanup_retry"]
    assert schedule(
        state,
        {"source": "optimizer"},
        mode="discharge",
        source="optimizer",
    ) is True
    assert timers[0][1] == now + timedelta(seconds=60)

    asyncio.run(timers[0][0](None))
    assert calls == [{"source": "optimizer", "_restore_retry": 1}]
    assert len(timers) == 2
    assert state["active"] is True

    asyncio.run(timers[1][0](None))
    assert calls == [
        {"source": "optimizer", "_restore_retry": 1},
        {"source": "optimizer", "_restore_retry": 2},
    ]
    assert state["active"] is False
    assert entry_data["optimizer_force_restart_restore_pending"] is False


def test_expired_foxess_cleanup_retry_is_superseded_by_new_command():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    helper = _find_function(tree, "_schedule_persisted_force_cleanup_retry")
    helper_source = ast.get_source_segment(source, helper)
    assert helper_source is not None

    command_generation = [0]
    callbacks: list[Callable] = []
    calls = []

    def _track(_hass, callback, _when):
        callbacks.append(callback)
        return lambda: None

    class _Services:
        async def async_call(self, *_args, **_kwargs):
            calls.append(True)

    namespace = {
        "Any": object,
        "DOMAIN": "power_sync",
        "SERVICE_RESTORE_NORMAL": "restore_normal",
        "_LOGGER": SimpleNamespace(
            error=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
            warning=lambda *_args, **_kwargs: None,
        ),
        "_command_generation": command_generation,
        "dt_util": SimpleNamespace(
            utcnow=lambda: datetime(2026, 10, 8, 6, 30, tzinfo=timezone.utc)
        ),
        "timedelta": timedelta,
        "async_track_point_in_utc_time": _track,
        "entry": SimpleNamespace(entry_id="entry-1"),
        "hass": SimpleNamespace(
            data={"power_sync": {"entry-1": {}}},
            services=_Services(),
        ),
    }
    exec(textwrap.dedent(helper_source), namespace)
    state = {"active": True, "cancel_expiry_timer": None}
    namespace["_schedule_persisted_force_cleanup_retry"](
        state,
        {"source": "force_timer"},
        mode="discharge",
        source="user",
    )
    command_generation[0] += 1

    asyncio.run(callbacks[0](None))
    assert calls == []


def test_optimizer_restart_restore_is_hidden_from_force_getter():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "get_force_state")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "hass.data.get(DOMAIN, {}).get(entry.entry_id, {})" in function_source
    assert '"optimizer_force_restart_restore_pending"' in function_source
    assert 'hold_soc_state.get("active")' in function_source
    assert '"type": "hold_soc"' in function_source
    assert 'self_consumption_state.get("active")' in function_source
    assert '"type": "self_consumption"' in function_source
    assert 'return {"active": False}' in function_source


def test_active_hold_soc_blocks_optimizer_and_reserve_write_generation():
    """An active user hold owns dispatch, including the reserve service boundary."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)

    force_getter = _find_function(tree, "get_force_state")
    force_namespace = {
        "hass": SimpleNamespace(
            data={"power_sync": {"entry": {}}},
        ),
        "DOMAIN": "power_sync",
        "entry": SimpleNamespace(entry_id="entry"),
        "force_charge_state": {"active": False},
        "force_discharge_state": {"active": False},
        "hold_soc_state": {
            "active": True,
            "expires_at": "2026-07-26T04:30:00+00:00",
        },
        "self_consumption_state": {"active": False},
    }
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(
                    body=[
                        ast.ImportFrom(
                            module="__future__",
                            names=[ast.alias(name="annotations")],
                            level=0,
                        ),
                        force_getter,
                    ],
                    type_ignores=[],
                )
            ),
            str(INIT_PATH),
            "exec",
        ),
        force_namespace,
    )
    assert force_namespace["get_force_state"]() == {
        "active": True,
        "type": "hold_soc",
        "expires_at": "2026-07-26T04:30:00+00:00",
        "source": "user",
    }

    reserve_handler = _find_function(tree, "handle_set_backup_reserve")
    reserve_generation = [7]
    messages: list[str] = []
    async def no_native_max_charge():
        return None
    reserve_namespace = {
        "hass": SimpleNamespace(data={}),
        "entry": SimpleNamespace(entry_id="entry"),
        "ServiceCall": object,
        "_LOGGER": SimpleNamespace(
            error=lambda *_args, **_kwargs: None,
            info=lambda message, *args, **_kwargs: messages.append(
                message % args if args else message
            ),
        ),
        "_monitoring_mode_should_block_control": lambda _call: False,
        "_tesla_reserve_generation": reserve_generation,
        "_stop_native_max_charge": no_native_max_charge,
        "hold_soc_state": {"active": True},
    }
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(
                    body=[
                        ast.ImportFrom(
                            module="__future__",
                            names=[ast.alias(name="annotations")],
                            level=0,
                        ),
                        reserve_handler,
                    ],
                    type_ignores=[],
                )
            ),
            str(INIT_PATH),
            "exec",
        ),
        reserve_namespace,
    )
    asyncio.run(
        reserve_namespace["handle_set_backup_reserve"](
            SimpleNamespace(
                data={"percent": 72, "source": "optimizer"},
            )
        )
    )
    assert reserve_generation == [7]
    assert messages == [
        "Hold SoC active — skipping optimizer backup reserve write to 72%"
    ]


def test_optimizer_startup_ignores_stale_force_restore_window():
    source = OPTIMIZATION_COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "OptimizationCoordinator", "_deferred_enable_restore")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "_restart_restore_pending" in method_source
    assert '"optimizer_force_restart_restore_pending"' in method_source
    assert "not _restart_restore_pending" in method_source
    assert "stale force restore pending" in method_source


def test_optimizer_waits_for_restart_force_restore_before_solving():
    source = OPTIMIZATION_COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    run_method = _find_class_method(tree, "OptimizationCoordinator", "_run_optimization")
    wait_method = _find_class_method(tree, "OptimizationCoordinator", "_wait_for_restart_force_restore")
    run_source = ast.get_source_segment(source, run_method)
    wait_source = ast.get_source_segment(source, wait_method)

    assert run_source is not None
    assert wait_source is not None
    assert "if await self._wait_for_restart_force_restore():" in run_source
    assert "optimizer_force_restart_restore_pending" in wait_source
    assert "await asyncio.sleep(1)" in wait_source
    assert "return True" in wait_source


def test_tou_sync_does_not_skip_optimizer_owned_force_modes():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_handle_sync_tou_internal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "=== Starting TOU sync ===" in function_source
    assert "Optimizer force %s active" not in function_source
    assert 'opt_force_state.get("source") == "optimizer"' not in function_source


def test_price_update_skips_optimizer_owned_force_reoptimization():
    source = OPTIMIZATION_COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "OptimizationCoordinator", "_on_price_update")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "force_state = self._get_active_force_state()" in method_source
    assert 'force_state.get("source") == "optimizer"' in method_source
    assert "skipping LP re-optimization" in method_source
    assert "self.hass.async_create_background_task" in method_source


def test_optimization_coordinator_exposes_optimizer_force_state():
    source = OPTIMIZATION_COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(
        tree,
        "OptimizationCoordinator",
        "get_active_force_state",
    )
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "return self._get_active_force_state()" in method_source


def test_sigenergy_optimizer_discharge_rejects_unconfirmed_hardware_write():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )

    assert function_source is not None
    hardware_branch = function_source.split(
        "# Hardware-only path: fires for BOTH",
        1,
    )[1].split("sungrow_coord =", 1)[0]
    assert hardware_branch.count(
        "sigenergy_result = await _guarded_force_discharge_write("
    ) == 2
    assert hardware_branch.count("if not sigenergy_result:") == 2
    assert hardware_branch.count(
        '"Sigenergy force discharge hardware refresh was not confirmed"'
    ) == 2
    missing_host_branch = hardware_branch.split(
        "if entry.data.get(CONF_SIGENERGY_STATION_ID):",
        1,
    )[1]
    assert 'if source == "optimizer":' in missing_host_branch
    assert '"Optimizer force discharge requires a configured "' in missing_host_branch
    assert '"Sigenergy Modbus host"' in missing_host_branch


def test_sigenergy_optimizer_charge_rejects_unconfirmed_hardware_write():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )

    assert function_source is not None
    hardware_branch = function_source.split(
        "# Hardware-only path: fires for BOTH",
        1,
    )[1].split("sungrow_coord =", 1)[0]
    assert hardware_branch.count(
        "sigenergy_result = await controller.force_charge(power_kw=power_kw)"
    ) == 2
    assert hardware_branch.count("if not sigenergy_result:") == 2
    assert hardware_branch.count(
        '"Sigenergy force charge hardware refresh was not confirmed"'
    ) == 2


def test_sungrow_optimizer_discharge_rejects_unconfirmed_hardware_write():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )

    assert function_source is not None
    sungrow_branch = function_source.split("sungrow_coord =", 1)[1].split(
        "goodwe_coord =",
        1,
    )[0]
    assert sungrow_branch.count(
        "sungrow_result = await _guarded_force_discharge_write("
    ) == 2
    assert sungrow_branch.count("if not sungrow_result:") == 2
    assert (
        '"Sungrow spread export hardware refresh was not confirmed"'
        in sungrow_branch
    )
    assert '"Sungrow force discharge hardware refresh was not confirmed"' in sungrow_branch


def test_optimizer_discharge_early_blocks_raise_service_error():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )

    assert function_source is not None
    monitoring_block = function_source.split(
        "if _monitoring_mode_should_block_control(call):",
        1,
    )[1].split(
        "# Every service-originated export path",
        1,
    )[0]
    network_block = function_source.split(
        'use_device_max = source != "optimizer" and command_power_w <= 0',
        1,
    )[1].split(
        "async def _guarded_force_discharge_write",
        1,
    )[0]
    assert 'if source == "optimizer":' in monitoring_block
    assert '"Optimizer force discharge blocked by monitoring mode"' in monitoring_block
    assert 'if source == "optimizer":' in network_block
    assert '"Optimizer force discharge blocked by network envelope"' in network_block


def test_manual_zero_force_power_reaches_device_max_only_when_envelope_is_off():
    """Ticket #47: do not mistake the documented manual max sentinel for denial."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source, _find_function(tree, "handle_force_discharge")
    )

    assert function_source is not None
    network_block = function_source.split(
        "network_guard = _fd_entry_data.get(\"network_export_guard\")", 1
    )[1].split("async def _guarded_force_discharge_write", 1)[0]
    assert 'use_device_max = source != "optimizer" and command_power_w <= 0' in network_block
    assert 'if snapshot.mode != "off":' in network_block
    assert "if not use_device_max and command_power_w <= 0:" in network_block


def test_tesla_force_discharge_disables_grid_charging_before_tariff_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_discharge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    grid_disable_index = function_source.index(
        "grid_result = await _tesla_force_apply_grid_charging("
    )
    tariff_upload_index = function_source.index("send_tariff_to_tesla(")
    assert grid_disable_index < tariff_upload_index
    assert "if not _tesla_force_result_all_confirmed(grid_result, site_configs):" in function_source
    assert "raise HomeAssistantError(" in function_source


def test_tesla_force_discharge_always_applies_battery_export_before_tariff_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_discharge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    export_rule_index = function_source.index('site_configs, "battery_ok", reason="force discharge export preparation"')
    grid_disable_index = function_source.index(
        "grid_result = await _tesla_force_apply_grid_charging("
    )
    tariff_upload_index = function_source.index("send_tariff_to_tesla(")

    assert 'site_state.get("saved_export_rule") != "battery_ok"' not in function_source
    assert 'await persist_force_mode_state()' in function_source
    assert function_source.index('await persist_force_mode_state()') < export_rule_index
    assert export_rule_index < grid_disable_index < tariff_upload_index


def test_tesla_restore_updates_cached_export_rule_after_saved_rule_restore():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    restore_log_index = function_source.index(
        'reason="restore export permission"'
    )
    cache_update_index = function_source.index(
        "await update_cached_export_rule(saved_export_rule,"
    )
    restore_failed_index = function_source.index(
        "export rule restore failed for site {site_id}"
    )

    assert restore_log_index < restore_failed_index < cache_update_index
    assert "is_current=_restore_current" in function_source[cache_update_index:cache_update_index + 220]


def test_tesla_force_discharge_tariff_reads_configured_prices():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_create_discharge_tariff")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "configured_force_discharge_prices(" in function_source
    assert "entry.data" in function_source


def test_tesla_force_discharge_applies_backup_reserve_after_tariff_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_discharge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    tariff_upload_index = function_source.index("send_tariff_to_tesla(")
    reserve_payload_index = function_source.index(
        "reserve_result = await _tesla_force_pulse_backup_reserve("
    )

    assert tariff_upload_index < reserve_payload_index
    assert '"force discharge final reserve pulse"' in function_source


def test_tesla_force_discharge_arms_cleanup_for_unconfirmed_accepted_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_discharge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "accepted_sites: list[str] = []" in function_source
    assert "unconfirmed_sites: list[str] = []" in function_source
    assert "accepted_status=upload_status" in function_source
    assert 'upload_status.get("accepted")' in function_source
    assert "FORCE DISCHARGE CLEANUP ARMED" in function_source
    assert "if all_success or accepted_sites:" in function_source
    active_branch = function_source.split("if all_success or accepted_sites:", 1)[1].split(
        'else:\n                _LOGGER.error("Failed to upload discharge tariff',
        1,
    )[0]
    assert 'return {"success": True, "error": None}' in active_branch
    assert '"_allow_monitoring_restore": True' in function_source
    assert function_source.index("FORCE DISCHARGE CLEANUP ARMED") < function_source.rindex(
        "async def auto_restore"
    )


def test_tesla_force_charge_arms_cleanup_for_unconfirmed_accepted_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_charge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "accepted_sites: list[str] = []" in function_source
    assert "unconfirmed_sites: list[str] = []" in function_source
    assert "accepted_status=upload_status" in function_source
    assert 'upload_status.get("accepted")' in function_source
    assert "FORCE CHARGE CLEANUP ARMED" in function_source
    assert "if all_success or accepted_sites:" in function_source
    active_branch = function_source.split("if all_success or accepted_sites:", 1)[1].split(
        'else:\n                _LOGGER.error("Failed to upload charge tariff',
        1,
    )[0]
    assert 'return {"success": True, "error": None}' in active_branch
    assert '"_allow_monitoring_restore": True' in function_source
    assert function_source.index("FORCE CHARGE CLEANUP ARMED") < function_source.rindex(
        "async def auto_restore_charge"
    )


def test_tesla_force_timers_ignore_callbacks_before_current_expiry():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    charge_callbacks = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "auto_restore_charge"
    ]
    discharge_callbacks = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "auto_restore"
    ]
    tesla_charge_source = ast.get_source_segment(
        source,
        max(charge_callbacks, key=lambda node: node.lineno),
    )
    tesla_discharge_source = ast.get_source_segment(
        source,
        max(discharge_callbacks, key=lambda node: node.lineno),
    )

    assert tesla_charge_source is not None
    assert tesla_discharge_source is not None
    assert 'current_expiry = force_charge_state.get("expires_at")' in tesla_charge_source
    assert "if current_expiry and _now < current_expiry:" in tesla_charge_source
    assert 'current_expiry = force_discharge_state.get("expires_at")' in tesla_discharge_source
    assert "if current_expiry and _now < current_expiry:" in tesla_discharge_source


def test_restore_normal_does_not_clear_newer_force_command():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    generation_index = function_source.index("_restore_generation = _command_generation[0]")
    helper_index = function_source.index("def _restore_superseded")
    clear_index = function_source.index('force_discharge_state["active"] = False')
    dispatch_index = function_source.index(
        f'async_dispatcher_send(hass, f"{{DOMAIN}}_force_discharge_state"'
    )

    assert generation_index < helper_index < clear_index < dispatch_index
    assert '_restore_superseded("initial mode handoff")' in function_source
    assert '_restore_superseded("tariff restore")' in function_source
    assert '_restore_superseded("mode/reserve restore")' in function_source
    assert "_tesla_force_apply_operation_mode(" in function_source


def test_tesla_restore_failure_keeps_force_state_for_retry():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    retry_helper_index = function_source.index("def _schedule_tesla_restore_retry")
    failure_guard_index = function_source.index("if tesla_restore_failed:")
    clear_index = function_source.index(
        '# Clear discharge state',
        failure_guard_index,
    )

    assert retry_helper_index < failure_guard_index < clear_index
    assert '_mark_tesla_restore_failed(f"operation mode restore failed for site {site_id}")' in function_source
    assert "backup reserve restore failed for site" in function_source
    assert "grid charging restore failed for site" in function_source
    assert '"_restore_retry": next_retry' in function_source
    assert "await persist_force_mode_state()" in function_source[failure_guard_index:clear_index]

    dynamic_start = function_source.index(
        'if electricity_provider in dynamic_providers:'
    )
    dynamic_end = function_source.index('elif saved_tariff', dynamic_start)
    dynamic_restore = function_source[dynamic_start:dynamic_end]
    assert 'force_discharge_state["active"] = False' not in dynamic_restore
    assert 'force_charge_state["active"] = False' not in dynamic_restore


def _run_tesla_restore_retry_generation_case(
    *,
    initial_generation: int,
    callback_generation: int,
) -> tuple[list[tuple[tuple, dict, int]], list]:
    """Execute the real extracted Tesla retry helper with recording fakes."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source, _find_function(tree, "_schedule_tesla_restore_retry")
    )
    assert function_source is not None

    calls: list[tuple[tuple, dict, int]] = []
    callbacks = []
    command_generation = [initial_generation]
    force_charge_state = {"active": True}
    force_discharge_state = {"active": False}

    class _Services:
        async def async_call(self, *args, **kwargs):
            calls.append((args, kwargs, command_generation[0]))

    def _track(_hass, callback, _when):
        callbacks.append(callback)
        return lambda: None

    namespace = {
        "restore_retry_count": 0,
        "restore_was_force_charging": True,
        "source": "user",
        "force_restore": False,
        "force_charge_state": force_charge_state,
        "force_discharge_state": force_discharge_state,
        "_command_generation": command_generation,
        "_restore_generation": command_generation[0],
        "dt_util": SimpleNamespace(
            utcnow=lambda: datetime(2026, 10, 12, tzinfo=timezone.utc)
        ),
        "timedelta": timedelta,
        "hass": SimpleNamespace(
            services=_Services(),
            data={"power_sync": {"entry": {"pending_tesla_restore": True}}},
        ),
        "entry": SimpleNamespace(entry_id="entry", data={}),
        "call": SimpleNamespace(data={}, context=None),
        "site_configs": [],
        "DOMAIN": "power_sync",
        "SERVICE_RESTORE_NORMAL": "restore_normal",
        "skip_backup_reserve_restore": False,
        "async_track_point_in_utc_time": _track,
        "_LOGGER": SimpleNamespace(
            warning=lambda *args, **kwargs: None,
            error=lambda *args, **kwargs: None,
            debug=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
        ),
    }
    exec(textwrap.dedent(function_source), namespace)

    assert namespace["_schedule_tesla_restore_retry"]("test")

    async def _run_callback():
        callback_task = asyncio.create_task(callbacks[0](None))
        command_generation[0] = callback_generation
        await callback_task

    asyncio.run(_run_callback())
    return calls, callbacks


def test_queued_tesla_restore_retry_is_fenced_by_command_generation():
    calls, callbacks = _run_tesla_restore_retry_generation_case(
        initial_generation=41,
        callback_generation=42,
    )

    assert len(callbacks) == 1
    assert calls == []


def test_tesla_restore_retry_dispatches_for_the_captured_generation():
    calls, _callbacks = _run_tesla_restore_retry_generation_case(
        initial_generation=41,
        callback_generation=41,
    )

    assert len(calls) == 1
    _args, _kwargs, observed_generation = calls[0]
    assert observed_generation == 41
    assert calls[0][0][2]["_tesla_restore_generation"] == 41


def test_tesla_restore_service_checks_generation_before_cancelling_timers():
    source = INIT_PATH.read_text()
    function_source = ast.get_source_segment(
        source, _find_function(ast.parse(source), "handle_restore_normal")
    )
    assert function_source is not None

    guard = function_source.index("expected_tesla_restore_generation = call.data.get")
    timer_cancellation = function_source.index(
        '_cancel_all_force_timers("restore_normal")'
    )

    assert guard < timer_cancellation
    assert '"_tesla_restore_generation"' in function_source
    assert "expected_tesla_restore_generation != _command_generation[0]" in function_source


def test_tesla_force_charge_partial_apply_arms_immediate_cleanup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source, _find_function(tree, "handle_force_charge")
    )

    assert function_source is not None
    helper_start = function_source.index(
        "async def _cleanup_failed_tesla_force_charge"
    )
    helper_end = function_source.index(
        "# Cancel active discharge mode if switching to charge",
        helper_start,
    )
    helper_source = function_source[helper_start:helper_end]
    assert 'force_charge_state["active"] = True' in helper_source
    assert "_tesla_force_retry_expiry(" in helper_source
    assert "SERVICE_RESTORE_NORMAL" in helper_source
    assert "source" in helper_source
    assert "force_cleanup" in helper_source
    assert "await persist_force_mode_state()" in helper_source
    assert function_source.count("await _cleanup_failed_tesla_force_charge(") >= 3


def test_tesla_force_discharge_partial_apply_arms_immediate_cleanup():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source, _find_function(tree, "handle_force_discharge")
    )

    assert function_source is not None
    assert "tesla_force_discharge_mutated = True" in function_source
    assert "async def _cleanup_failed_tesla_force_discharge" in function_source
    assert 'force_discharge_state["active"] = True' in function_source
    assert "source" in function_source
    assert "force_cleanup" in function_source
    assert "SERVICE_RESTORE_NORMAL" in function_source
    assert "tariff upload failed after prerequisite writes" in function_source


def test_tesla_restore_initial_handoff_is_local_first():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function_source = ast.get_source_segment(
        source, _find_function(tree, "handle_restore_normal")
    )

    assert function_source is not None
    handoff_start = function_source.index(
        "handoff_result = await _tesla_force_apply_operation_mode("
    )
    handoff_end = function_source.index(
        '# Check if user is using dynamic pricing',
        handoff_start,
    )
    handoff_source = function_source[handoff_start:handoff_end]
    assert '"self_consumption"' in handoff_source
    assert 'reason="restore initial handoff"' in handoff_source
    assert 'session.post(' not in handoff_source


def test_tesla_dynamic_restore_bypasses_active_force_tariff_defer_once():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore_source = ast.get_source_segment(
        source, _find_function(tree, "handle_restore_normal")
    )
    sync_source = ast.get_source_segment(
        source, _find_function(tree, "_handle_sync_tou_internal")
    )

    assert restore_source is not None
    assert sync_source is not None
    override_key = '"_allow_force_restore_tou_sync_once"'
    dynamic_start = restore_source.index(
        'if electricity_provider in dynamic_providers:'
    )
    dynamic_end = restore_source.index('elif saved_tariff', dynamic_start)
    dynamic_restore = restore_source[dynamic_start:dynamic_end]
    assert override_key in dynamic_restore
    assert dynamic_restore.index(override_key) < dynamic_restore.index(
        "await handle_sync_rest_api_check("
    )
    assert '.pop("_allow_force_restore_tou_sync_once", None)' in sync_source
    assert (
        'force_discharge_state.get("active") and not force_restore_sync_override'
        in sync_source
    )
    assert (
        'force_charge_state.get("active") and not force_restore_sync_override'
        in sync_source
    )


def test_tesla_force_charge_enables_grid_charging_before_tariff_upload():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_charge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    grid_enable_index = function_source.index(
        "grid_result = await _tesla_force_apply_grid_charging("
    )
    tariff_upload_index = function_source.index("send_tariff_to_tesla(")
    assert grid_enable_index < tariff_upload_index
    assert "grid_confirmed = _tesla_force_result_all_confirmed(" in function_source
    assert "_tesla_force_result_all_grid_field_absent_safe(" in function_source
    assert (
        "and source == \"optimizer\"\n"
        "                and _tesla_force_result_all_grid_field_absent_safe("
        not in function_source
    )
    assert (
        "site_info did not report the grid-charging field"
        in function_source
    )
    assert "if not grid_confirmed:" in function_source
    assert '"grid charging enable did not verify"' in function_source


def test_tesla_field_absence_compatibility_is_scoped_to_force_charge():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    charge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )
    discharge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )

    assert charge_source is not None
    assert discharge_source is not None
    assert (
        "and _tesla_force_result_all_grid_field_absent_safe("
        in charge_source
    )
    assert (
        "and source == \"optimizer\"\n"
        "                and _tesla_force_result_all_grid_field_absent_safe("
        not in charge_source
    )
    assert "_tesla_force_result_all_grid_field_absent_safe(" not in discharge_source
    assert (
        "if not _tesla_force_result_all_confirmed(grid_result, site_configs):"
        in discharge_source
    )


def test_tesla_grid_charging_controls_persist_field_absent_preference():
    """An accepted field-absent command records the user's intended setting."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_grid_charging"),
    )

    assert handler_source is not None
    assert "_tesla_force_result_all_grid_field_absent_safe(" in handler_source
    assert "_tesla_force_result_all_confirmed(" in handler_source
    assert (
        "and source == \"automation\"\n"
        "                and _tesla_force_result_all_grid_field_absent_safe("
        not in handler_source
    )
    assert "await _persist_tesla_grid_charging_preference(" in handler_source
    assert "local_snapshot.grid_charging_enabled = enabled" not in handler_source


def test_tesla_charge_compatibility_requires_full_nonfailed_coverage():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(
        tree,
        "_tesla_force_result_all_grid_field_absent_safe",
    )
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'result.get("confirmed_sites", [])' in function_source
    assert 'result.get("field_absent_sites", [])' in function_source
    assert 'result.get("failed_sites", [])' in function_source
    assert "not expected.intersection(failed)" in function_source
    assert "expected.issubset(confirmed.union(field_absent))" in function_source


    namespace: dict[str, object] = {}
    exec(textwrap.dedent(function_source), namespace)
    compatibility_safe = namespace[
        "_tesla_force_result_all_grid_field_absent_safe"
    ]
    sites = [("site-a", "token", "fleet"), ("site-b", "token", "fleet")]

    assert compatibility_safe(
        {
            "confirmed_sites": ["site-a"],
            "field_absent_sites": ["site-b"],
            "failed_sites": [],
        },
        sites,
    )
    assert compatibility_safe(
        {
            "confirmed_sites": [],
            "field_absent_sites": ["site-a", "site-b"],
            "failed_sites": [],
        },
        sites,
    )
    assert not compatibility_safe(
        {
            "confirmed_sites": ["site-a"],
            "field_absent_sites": ["site-b"],
            "failed_sites": ["site-b"],
        },
        sites,
    )
    assert not compatibility_safe(
        {
            "confirmed_sites": ["site-a"],
            "field_absent_sites": [],
            "failed_sites": [],
        },
        sites,
    )

    apply_function = _find_function(tree, "_tesla_force_apply_grid_charging")
    apply_source = ast.get_source_segment(source, apply_function)
    assert apply_source is not None
    assert '"field_absent_sites": []' in apply_source


def test_tesla_grid_field_absence_is_not_logged_as_a_failed_force_charge():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    apply_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_apply_grid_charging"),
    )

    assert apply_source is not None
    field_absent = apply_source.index("TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT")
    generic_failure = apply_source.index("grid charging %s did not verify")
    assert "direct readback omitted the grid-charging field" in apply_source
    assert "return False" in apply_source[field_absent:generic_failure]


def test_tesla_charge_kicks_opt_in_without_relaxing_force_discharge():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    reserve_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_backup_reserve"),
    )
    charge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_charge"),
    )

    assert reserve_source is not None
    assert charge_source is not None
    reserve_100_branch = reserve_source.split("if percent == 100:", 1)[1]
    reserve_100_branch = reserve_100_branch.split("except Exception", 1)[0]
    assert '"backup_reserve_100"' in reserve_100_branch
    assert "allow_grid_field_absent_compatibility=True" in reserve_100_branch
    assert (
        'allow_grid_field_absent_compatibility=True'
        in charge_source
    )
    discharge_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_force_discharge"),
    )
    assert discharge_source is not None
    assert "_tesla_force_result_all_grid_field_absent_safe(" not in discharge_source


def test_tesla_charge_kick_retry_is_generation_guarded_and_direct_controls_supersede_it():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    kick_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_charge_kick"),
    )

    assert kick_source is not None
    assert "def _charge_kick_is_current() -> bool:" in kick_source
    assert kick_source.count("if not _charge_kick_is_current():") >= 4
    assert "def _charge_kick_mode_owner_is_current() -> bool:" in kick_source
    assert kick_source.count(
        "if not _charge_kick_mode_owner_is_current():"
    ) >= 4
    assert "_schedule_tesla_charge_kick(" in source

    for handler_name in (
        "handle_set_backup_reserve",
        "handle_set_operation_mode",
        "handle_set_self_consumption",
        "handle_set_grid_charging",
    ):
        handler_source = ast.get_source_segment(
            source,
            _find_function(tree, handler_name),
        )
        assert handler_source is not None
        if handler_name in {"handle_set_operation_mode", "handle_set_grid_charging"}:
            supersede_index = handler_source.index("await _prepare_tesla_setting_change(")
            helper_source = ast.get_source_segment(source, _find_function(tree, "_prepare_tesla_setting_change"))
            assert helper_source.index("_supersede_tesla_charge_kick(") < helper_source.index("await ")
        else:
            supersede_index = handler_source.index("_supersede_tesla_charge_kick(")
        first_await_index = handler_source.index("await ")
        assert supersede_index <= first_await_index

    operation_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_operation_mode"),
    )
    assert operation_source is not None
    assert "owns_operation_mode=True" in operation_source


def test_optimizer_self_consumption_owns_mode_before_pending_charge_kick_can_resume():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_self_consumption"),
    )

    assert handler_source is not None
    supersede_index = handler_source.index("_supersede_tesla_charge_kick(")
    first_await_index = handler_source.index("await ")
    assert supersede_index < first_await_index
    supersede_call = handler_source[
        supersede_index:handler_source.index(")", supersede_index) + 1
    ]
    assert '"set self consumption"' in supersede_call
    assert "owns_operation_mode=True" in supersede_call


def test_tesla_backup_reserve_kick_cannot_adopt_a_newer_force_generation():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    reserve_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_backup_reserve"),
    )

    assert reserve_source is not None
    capture_index = reserve_source.index(
        "backup_reserve_command_generation = _command_generation[0]"
    )
    first_await_index = reserve_source.index("await ")
    schedule_index = reserve_source.index('_schedule_tesla_charge_kick(')
    assert capture_index < first_await_index < schedule_index
    reserve_100_branch = reserve_source.split("if percent == 100:", 1)[1]
    reserve_100_branch = reserve_100_branch.split("except Exception", 1)[0]
    assert (
        "and _command_generation[0]\n"
        "                            == backup_reserve_command_generation"
        in reserve_100_branch
    )


def test_tesla_charge_kick_reenables_grid_charging_after_force_charge_bounce():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "_tesla_charge_kick")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'ensure_grid_charging = reason in {"force_charge", "backup_reserve_100"}' in function_source
    assert "async def _enable_grid_charging_after_bounce() -> bool" in function_source
    assert "await _tesla_force_apply_grid_charging(" in function_source
    assert "and allow_grid_field_absent_compatibility" in function_source
    assert 'and reason in {"force_charge", "backup_reserve_100"}' in function_source
    assert function_source.count("return await _enable_grid_charging_after_bounce()") >= 2


def test_optimizer_backup_reserve_writes_do_not_persist_as_user_reserve():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_backup_reserve")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'reserve_source = call.data.get("source")' in function_source
    assert '"optimizer"' in function_source
    assert '"automation_preserve_charge"' in function_source
    assert '"hold_soc"' in function_source
    assert '"hold_soc_restore"' in function_source
    assert "if not optimizer_write:" in function_source
    persistence_branch = function_source.split("if not optimizer_write:", 1)[1]
    assert "new_data[CONF_HARDWARE_BACKUP_RESERVE] = hardware_reserve" in persistence_branch
    assert "new_opts[CONF_HARDWARE_BACKUP_RESERVE] = hardware_reserve" in persistence_branch
    assert 'new_opts.pop("_user_backup_reserve", None)' in persistence_branch


def test_tesla_backup_reserve_write_requires_cloud_confirmation():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    setter_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_backup_reserve"),
    )
    helper_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_apply_backup_reserve_unlocked"),
    )

    assert setter_source is not None
    assert helper_source is not None
    assert "_tesla_force_apply_backup_reserve(" in setter_source
    assert "_tesla_force_result_all_confirmed(" in setter_source
    assert "detect_local_backup_reserve_offset" not in helper_source
    assert "local_backup_reserve_write_percent" not in helper_source
    assert "_tesla_force_set_backup_reserve_cloud(" in helper_source
    cloud_source = ast.get_source_segment(
        source,
        _find_function(tree, "_tesla_force_set_backup_reserve_cloud"),
    )
    assert cloud_source is not None
    assert 'json={"backup_reserve_percent": percent}' in cloud_source
    assert "_tesla_force_confirm_backup_reserve(" in cloud_source


def test_tesla_setting_writes_refresh_local_readback_and_invalidate_fleet_cache():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)

    # set_backup_reserve is untouched by PW-9/10/11 and still awaits the
    # refresh directly. set_operation_mode and set_grid_export fire-and-forget
    # it (PW-10/PW-11 fix) so it can never block manual-override / force-toggle
    # flag updates behind up to ~15s of Powerwall local readback I/O.
    function_source = ast.get_source_segment(
        source,
        _find_function(tree, "handle_set_backup_reserve"),
    )
    assert function_source is not None
    assert "_tesla_coord_for_cache.invalidate_site_info_cache()" in function_source
    assert 'await refresh_powerwall_local_after_settings_write("set_backup_reserve")' in function_source

    for function_name, refresh_label in (
        ("handle_set_operation_mode", "set_operation_mode"),
        ("handle_set_grid_export", "set_grid_export"),
    ):
        function_source = ast.get_source_segment(
            source,
            _find_function(tree, function_name),
        )

        assert function_source is not None
        assert "_tesla_coord_for_cache.invalidate_site_info_cache()" in function_source
        assert (
            f'hass.async_create_task(refresh_powerwall_local_after_settings_write("{refresh_label}"))'
            in function_source
        )


def test_tesla_grid_export_write_sets_manual_override_before_cache_persist():
    """PW-9/PW-10: the in-memory manual_export_override flags must be set
    before update_cached_export_rule is awaited, so a store exception or a
    concurrently-scheduled curtailment-cycle read can never see them unset
    after the Tesla write already succeeded."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_grid_export")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert "await update_cached_export_rule(rule, is_current=current)" in function_source
    assert function_source.index("manual_export_override") < (
        function_source.index("await update_cached_export_rule(rule, is_current=current)")
    )


def test_foxess_force_charge_accepts_optimizer_min_timeout():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "FoxESSEnergyCoordinator", "force_charge")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    arg_names = [arg.arg for arg in method.args.args]
    assert "min_timeout_seconds" in arg_names
    assert "min_timeout_seconds: int = 600" in method_source
    assert "min_timeout_seconds=min_timeout_seconds" in method_source


def test_foxess_direct_modbus_curtailment_uses_shared_modbus_session():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    curtail = _find_class_method(tree, "FoxESSEnergyCoordinator", "curtail")
    restore = _find_class_method(tree, "FoxESSEnergyCoordinator", "restore_curtailment")

    curtail_source = ast.get_source_segment(source, curtail)
    restore_source = ast.get_source_segment(source, restore)

    assert curtail_source is not None
    assert restore_source is not None
    assert "async with self._modbus_lock, self._controller:" in curtail_source
    assert "return await self._controller.curtail(home_load_w)" in curtail_source
    assert "async with self._modbus_lock, self._controller:" in restore_source
    assert "return await self._controller.restore()" in restore_source


def test_foxess_cloud_coordinator_exposes_modbus_control_surface():
    tree = ast.parse(COORDINATOR_PATH.read_text())
    expected_methods = {
        "_async_update_data",
        "force_charge",
        "force_discharge",
        "restore_normal",
        "set_backup_mode",
        "restore_work_mode_from_idle",
        "set_backup_reserve",
        "set_work_mode",
        "set_charge_rate_limit",
        "set_discharge_rate_limit",
        "curtail",
        "restore_curtailment",
    }

    for method_name in expected_methods:
        _find_class_method(tree, "FoxESSCloudEnergyCoordinator", method_name)


def test_foxess_entity_coordinator_exposes_modbus_control_surface():
    tree = ast.parse(COORDINATOR_PATH.read_text())
    expected_methods = {
        "_async_update_data",
        "force_charge",
        "force_discharge",
        "restore_normal",
        "set_backup_mode",
        "restore_work_mode_from_idle",
        "set_backup_reserve",
        "set_work_mode",
        "set_operation_mode",
        "set_charge_rate_limit",
        "set_discharge_rate_limit",
        "curtail",
        "restore_curtailment",
    }

    for method_name in expected_methods:
        _find_class_method(tree, "FoxESSEntityEnergyCoordinator", method_name)


def test_foxess_cloud_force_modes_snapshot_and_restore_scheduler():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    force_charge = _find_class_method(tree, "FoxESSCloudEnergyCoordinator", "force_charge")
    force_discharge = _find_class_method(tree, "FoxESSCloudEnergyCoordinator", "force_discharge")
    restore = _find_class_method(tree, "FoxESSCloudEnergyCoordinator", "restore_normal")

    force_charge_source = ast.get_source_segment(source, force_charge)
    force_discharge_source = ast.get_source_segment(source, force_discharge)
    restore_source = ast.get_source_segment(source, restore)

    assert force_charge_source is not None
    assert force_discharge_source is not None
    assert restore_source is not None
    assert "_save_current_scheduler()" in force_charge_source
    assert "_client.force_charge" in force_charge_source
    assert "_save_current_scheduler()" in force_discharge_source
    assert "_client.force_discharge" in force_discharge_source
    assert "_restore_stored_scheduler()" in restore_source
    assert 'set_work_mode("SelfUse")' in restore_source


def test_foxess_cloud_realtime_maps_battery_power_across_model_variables():
    """KH/K-series report invBatPower / batChargePower / batDischargePower rather
    than batPower; the cloud coordinator must read all of them so battery and grid
    power populate instead of staying at zero."""
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    update = _find_class_method(tree, "FoxESSCloudEnergyCoordinator", "_async_update_data")
    update_source = ast.get_source_segment(source, update)

    assert update_source is not None
    # Battery power falls back across the per-model variable names.
    assert '"invBatPower"' in update_source
    assert '"batChargePower"' in update_source
    assert '"batDischargePower"' in update_source
    assert "discharge_kw - charge_kw" in update_source
    # Grid power prefers the meter reading before net import/export.
    assert '"meterPower"' in update_source


def test_foxess_cloud_curtailment_uses_export_active_power_and_scheduler_limits():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    curtail = _find_class_method(tree, "FoxESSCloudEnergyCoordinator", "curtail")
    restore = _find_class_method(tree, "FoxESSCloudEnergyCoordinator", "restore_curtailment")

    curtail_source = ast.get_source_segment(source, curtail)
    restore_source = ast.get_source_segment(source, restore)

    assert curtail_source is not None
    assert restore_source is not None
    assert '"ExportLimit"' in curtail_source
    assert '"ExportLimitPower"' in curtail_source
    assert '"ActivePowerLimit"' in curtail_source
    assert '"exportLimit": limit' in curtail_source
    assert '"pvLimit": limit' in curtail_source
    assert "set_scheduler_v3" in curtail_source
    assert "_restore_stored_scheduler()" in restore_source
    assert '"ActivePowerLimit"' in restore_source
    assert '"ExportLimit"' in restore_source


def test_foxess_direct_curtailment_uses_verified_grid_remote_control():
    source = FOXESS_INVERTER_PATH.read_text()
    tree = ast.parse(source)
    curtail = _find_class_method(tree, "FoxESSController", "curtail")
    curtail_source = ast.get_source_segment(source, curtail)

    assert curtail_source is not None
    assert "_write_remote_control(" in curtail_source
    assert "REMOTE_CONTROL_GRID" in curtail_source
    assert 'label="curtailment"' in curtail_source
    assert "_write_holding_register(reg.remote_enable, 1)" not in curtail_source


def test_foxess_dc_curtailment_reapplies_before_remote_timeout():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_foxess_curtailment")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    assert "_last_foxess_curtailment_reapply" in handler_source
    assert "_foxess_reapply_interval = 240" in handler_source
    assert 'current_state != "curtailed" or _needs_reapply' in handler_source
    assert 'entry_data.pop("_last_foxess_curtailment_reapply", None)' in handler_source


def test_foxess_dc_curtailment_reapplies_when_live_export_continues():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_foxess_curtailment")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    assert "_live_export_reapply = False" in handler_source
    assert 'coord_data = getattr(fc, "data", None) or {}' in handler_source
    assert 'grid_power_kw = float(coord_data.get("grid_power", 0) or 0)' in handler_source
    assert 'current_state == "curtailed" and grid_export_w > 250' in handler_source
    assert ") or _live_export_reapply" in handler_source


def test_foxess_curtailment_restore_defers_during_force_remote_control():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_foxess_curtailment")
    handler_source = ast.get_source_segment(source, handler)
    force_discharge = _find_function(tree, "handle_force_discharge")
    force_discharge_source = ast.get_source_segment(source, force_discharge)
    force_charge = _find_function(tree, "handle_force_charge")
    force_charge_source = ast.get_source_segment(source, force_charge)

    assert handler_source is not None
    assert force_discharge_source is not None
    assert force_charge_source is not None
    # Discord #69 split the charge branch out: a FoxESS force charge only owns
    # remote control while it can still absorb (AC mode does not hold feed-in).
    assert 'if force_discharge_state.get("active"):' in handler_source
    assert 'if force_charge_state.get("active"):' in handler_source
    assert "return _foxess_force_charge_owns_export()" in handler_source
    assert "remote-control override remains owned by force mode" in handler_source
    assert 'entry_data["foxess_curtailment_state"] = "normal"' in force_discharge_source
    assert 'entry_data.pop("_last_foxess_curtailment_reapply", None)' in force_discharge_source
    assert 'entry_data["foxess_curtailment_state"] = "normal"' in force_charge_source
    assert 'entry_data.pop("_last_foxess_curtailment_reapply", None)' in force_charge_source


def test_foxess_curtailment_skips_apply_during_force_remote_control():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_foxess_curtailment")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    assert "def _foxess_force_dispatch_active()" in handler_source
    assert 'active_getter = getattr(entry_data.get("optimization_coordinator"), "get_active_force_state", None)' in handler_source
    assert '_optimizer_current_force_action_matches("charge")' in handler_source
    assert '_optimizer_current_force_action_matches("discharge")' in handler_source
    assert "if _foxess_force_dispatch_active():" in handler_source
    assert 'entry_data["foxess_curtailment_state"] = "normal"' in handler_source
    assert 'entry_data.pop("_last_foxess_curtailment_reapply", None)' in handler_source
    assert "FoxESS curtailment skipped while force dispatch is active" in handler_source
    assert "remote-control override remains owned by force mode" in handler_source


def test_sigenergy_curtailment_reapplies_when_live_export_continues():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_sigenergy_curtailment")
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    assert "_last_sigenergy_curtailment_reapply" in handler_source
    assert "_live_export_reapply = False" in handler_source
    assert 'coord_data = getattr(sig_coord, "data", None) or {}' in handler_source
    assert 'grid_power_kw = float(coord_data.get("grid_power", 0) or 0)' in handler_source
    assert 'current_state == "curtailed" and grid_export_w > 250' in handler_source
    assert ") or _live_export_reapply" in handler_source
    assert 'entry_data.pop("_last_sigenergy_curtailment_reapply", None)' in handler_source


def test_foxess_optimizer_self_consumption_preserves_active_curtailment():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_self_consumption")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'source == "optimizer"' in function_source
    assert 'entry_data.get("foxess_curtailment_state") == "curtailed"' in function_source
    assert "leaving remote-control curtailment in place" in function_source
    assert 'entry_data["foxess_curtailment_state"] = "normal"' in function_source
    assert 'entry_data.pop("_last_foxess_curtailment_reapply", None)' in function_source


def test_foxess_restore_normal_clears_curtailment_cache():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    foxess_branch = function_source.split("# Check if this is a FoxESS system", 1)[1]
    foxess_branch = foxess_branch.split("# Check if this is a GoodWe system", 1)[0]
    assert 'entry_data["foxess_curtailment_state"] = "normal"' in foxess_branch
    assert 'entry_data.pop("_last_foxess_curtailment_reapply", None)' in foxess_branch


def test_goodwe_entity_mode_prefers_solar_first_charge_and_export_discharge_modes():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)

    charge = _find_class_method(tree, "GoodWeEnergyCoordinator", "force_charge")
    discharge = _find_class_method(tree, "GoodWeEnergyCoordinator", "force_discharge")
    hold = _find_class_method(tree, "GoodWeEnergyCoordinator", "set_backup_mode")
    restore = _find_class_method(tree, "GoodWeEnergyCoordinator", "restore_normal")
    ems_set_mode = _find_class_method(tree, "GoodWeEnergyCoordinator", "_ems_set_mode")
    ems_restore_operation = _find_class_method(
        tree, "GoodWeEnergyCoordinator", "_ems_restore_operation_mode"
    )
    mode_attempts = _find_class_method(tree, "GoodWeEnergyCoordinator", "_goodwe_ems_mode_attempts")

    charge_source = ast.get_source_segment(source, charge)
    discharge_source = ast.get_source_segment(source, discharge)
    hold_source = ast.get_source_segment(source, hold)
    restore_source = ast.get_source_segment(source, restore)
    ems_source = ast.get_source_segment(source, ems_set_mode)
    ems_restore_source = ast.get_source_segment(source, ems_restore_operation)
    attempts_source = ast.get_source_segment(source, mode_attempts)

    assert charge_source is not None
    assert discharge_source is not None
    assert hold_source is not None
    assert restore_source is not None
    assert ems_source is not None
    assert ems_restore_source is not None
    assert attempts_source is not None

    assert '"charge_pv", power_w, fallback_option="charge_battery"' in charge_source
    assert '"sell_power", power_w, fallback_option="discharge_battery"' in discharge_source
    assert 'return await self._ems_set_mode("conserve", 0)' in hold_source
    assert "return await self._controller.set_backup_mode()" in hold_source
    assert '"auto",' in restore_source
    assert "reset_power_limit=True" in restore_source
    assert "restore_operation_mode=True" in restore_source
    assert "restore_limit" in ems_source
    assert "GOODWE_EMS_MAX_W" in ems_source
    assert "rated_power_w = (self.data or {}).get(\"rated_power_w\")" in ems_source
    assert "restore_limit = int(float(rated_power_w))" in ems_source
    assert '"value": restore_limit' in ems_source
    assert ems_source.index("rated_power_w") < ems_source.index('state.attributes.get("max")')
    assert "select.{p}_inverter_operation_mode" in ems_restore_source
    assert "general_mode" in ems_restore_source
    assert '"options"' in attempts_source
    assert "fallback_option" in ems_source


def test_goodwe_self_consumption_restore_failure_propagates_to_optimizer():
    """A failed GoodWe restore must remain visible to the optimizer executor."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_self_consumption")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    goodwe_branch = function_source.split("# Check if this is a GoodWe system", 1)[1]
    goodwe_branch = goodwe_branch.split("# Check if this is a Sungrow system", 1)[0]
    assert "success = await _guarded_self_consumption_write(" in goodwe_branch
    assert "goodwe_coord.restore_normal" in goodwe_branch
    assert '"GoodWe self-consumption restore failed"' in goodwe_branch
    assert "_clear_self_consumption_state()" in goodwe_branch
    assert "await persist_force_mode_state()" in goodwe_branch
    assert "except HomeAssistantError:" in goodwe_branch


def test_goodwe_ems_entity_command_requires_mode_and_power_readback():
    """#398: an accepted HA service call is not a confirmed GoodWe EMS mode."""
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "GoodWeEnergyCoordinator", "_ems_set_mode")
    method_source = ast.get_source_segment(source, method)
    assert method_source is not None

    records: list[str] = []
    namespace = {
        "_LOGGER": SimpleNamespace(
            info=lambda message, *args: records.append(message % args if args else message),
            warning=lambda message, *args: records.append(message % args if args else message),
            error=lambda message, *args: records.append(message % args if args else message),
        ),
        "asyncio": asyncio,
    }
    exec(textwrap.dedent(method_source), namespace)
    ems_set_mode = namespace["_ems_set_mode"]

    class _State:
        def __init__(self, state, attributes=None):
            self.state = state
            self.attributes = attributes or {}

    class _States:
        def __init__(self):
            self.values = {
                "select.goodwe_ems_mode": _State("auto", {"options": ["auto", "sell_power"]}),
                "number.goodwe_ems_power_limit": _State("0", {"max": 10000}),
            }

        def get(self, entity_id):
            return self.values.get(entity_id)

    class _Services:
        def __init__(self, update_entities: bool, delay_seconds: float = 0.0):
            self.update_entities = update_entities
            self.delay_seconds = delay_seconds

        async def async_call(self, _domain, _service, data, **_kwargs):
            # Simulate an integration that accepts the request but leaves its
            # entities unchanged, the failure reported in #398.
            if self.update_entities:
                def update_entity() -> None:
                    if data["entity_id"].startswith("select."):
                        states.values[data["entity_id"]].state = data["option"]
                    else:
                        states.values[data["entity_id"]].state = data["value"]

                if self.delay_seconds:
                    asyncio.get_running_loop().call_later(
                        self.delay_seconds, update_entity
                    )
                else:
                    update_entity()
            return None

    states = _States()
    subject = SimpleNamespace(
        _ems_prefix="goodwe",
        hass=SimpleNamespace(states=states, services=_Services(False)),
        data={"rated_power_w": 5000},
        _goodwe_ems_mode_attempts=lambda *_args: ["sell_power"],
        _ems_restore_operation_mode=lambda: None,
    )

    assert asyncio.run(ems_set_mode(subject, "sell_power", 5000)) is False
    assert any("readback" in record.lower() for record in records)

    subject.hass.services = _Services(True)
    assert asyncio.run(ems_set_mode(subject, "sell_power", 5000)) is True

    states.values["select.goodwe_ems_mode"].state = "auto"
    states.values["number.goodwe_ems_power_limit"].state = "0"
    subject.hass.services = _Services(True, delay_seconds=0.25)
    assert asyncio.run(ems_set_mode(subject, "sell_power", 5000)) is True


def test_goodwe_manual_force_failures_are_service_errors_and_restore_retries():
    """#398: dashboard/API calls must not turn a failed GoodWe action into success."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    discharge = ast.get_source_segment(source, _find_function(tree, "handle_force_discharge"))
    charge = ast.get_source_segment(source, _find_function(tree, "handle_force_charge"))
    restore = ast.get_source_segment(source, _find_function(tree, "handle_restore_normal"))
    assert discharge is not None
    assert charge is not None
    assert restore is not None

    discharge_branch = discharge.split("# Check if this is a GoodWe system", 1)[1].split(
        "# Check if this is an AlphaESS system", 1
    )[0]
    charge_branch = charge.split("# Check if this is a GoodWe system", 1)[1].split(
        "# Check if this is an AlphaESS system", 1
    )[0]
    restore_branch = restore.split("# Check if this is a GoodWe system", 1)[1].split(
        "# Check if this is an AlphaESS system", 1
    )[0]

    for branch, action in (
        (discharge_branch, "force discharge"),
        (charge_branch, "force charge"),
    ):
        assert f'"GoodWe {action} was not confirmed"' in branch
        assert "except HomeAssistantError:\n                raise" in branch
    assert "def _schedule_goodwe_restore_retry(reason: str) -> bool:" in restore
    assert "_schedule_goodwe_restore_retry(" in restore_branch
    assert '"_restore_retry": next_retry' in restore


def test_force_switches_follow_dispatcher_state_and_propagate_service_errors():
    """#398: a switch cannot optimistically claim a failed force action worked."""
    source = SWITCH_PATH.read_text()
    tree = ast.parse(source)
    for class_name in ("ForceDischargeSwitch", "ForceChargeSwitch"):
        turn_on = ast.get_source_segment(
            source, _find_class_method(tree, class_name, "async_turn_on")
        )
        turn_off = ast.get_source_segment(
            source, _find_class_method(tree, class_name, "async_turn_off")
        )
        expiry = ast.get_source_segment(
            source, _find_class_method(tree, class_name, "_schedule_expiry_check")
        )
        assert turn_on is not None
        assert turn_off is not None
        assert expiry is not None
        assert "self._attr_is_on = True" not in turn_on
        assert "self._attr_is_on = False" not in turn_off
        assert "Failed to activate" in turn_on and "raise" in turn_on
        assert "Failed to restore" in turn_off and "raise" in turn_off
        assert "self._attr_is_on = False" not in expiry


@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_force_switch_pending_restore_retires_expiry_listener(mode):
    """#442: repeated pending updates must not orphan recurring expiry timers."""
    source = SWITCH_PATH.read_text()
    tree = ast.parse(source)
    class_name = "ForceChargeSwitch" if mode == "charge" else "ForceDischargeSwitch"
    now = datetime(2026, 11, 5, 10, tzinfo=timezone.utc)
    listeners = []
    messages = []

    def track_interval(_hass, action, interval):
        listener = SimpleNamespace(action=action, due=now + interval,
                                   interval=interval, cancelled=False)
        listeners.append(listener)

        def cancel():
            listener.cancelled = True

        return cancel

    def advance(seconds):
        nonlocal now
        target = now + timedelta(seconds=seconds)
        while pending := [item for item in listeners
                          if not item.cancelled and item.due <= target]:
            listener = min(pending, key=lambda item: item.due)
            now = listener.due
            # HA schedules its next interval before calling the action.
            listener.due += listener.interval
            listener.action(now)
        now = target

    namespace = {
        "Any": object, "datetime": datetime, "timedelta": timedelta,
        "callback": lambda fn: fn,
        "async_track_time_interval": track_interval,
        "_datetime_now_for": lambda _expiry: now,
        "_parse_expiry": datetime.fromisoformat,
        "_LOGGER": SimpleNamespace(info=messages.append),
    }
    methods = ["_schedule_expiry_check", f"_handle_force_{mode}_update",
               "async_will_remove_from_hass"]
    for name in methods:
        node = _find_class_method(tree, class_name, name)
        exec(textwrap.dedent(ast.get_source_segment(source, node)), namespace)
    switch = SimpleNamespace(hass=object(), _cancel_expiry_timer=None,
                             async_write_ha_state=lambda: None)
    switch._schedule_expiry_check = lambda: namespace["_schedule_expiry_check"](switch)
    update = lambda state: namespace[f"_handle_force_{mode}_update"](switch, state)
    live = lambda: [item for item in listeners if not item.cancelled]
    state = {"active": True, "expires_at": (now + timedelta(seconds=60)).isoformat(),
             "command_status": "restore_pending"}
    update(state)
    advance(30)
    assert len(live()) == 1
    advance(30)
    assert not live()
    assert switch._cancel_expiry_timer is None
    assert switch._attr_is_on  # Expiry is not proof of successful restoration.

    for _ in range(8):
        update(state)
        advance(30)
    assert not live()
    assert len(messages) == 1
    assert switch._attr_is_on

    # A later force window can still be tracked and a confirmed restore cancels it.
    state["expires_at"] = (now + timedelta(seconds=60)).isoformat()
    update(state)
    assert len(live()) == 1
    update({"active": False})
    assert not live()
    assert not switch._attr_is_on
    update(state)
    assert len(live()) == 1
    asyncio.run(namespace["async_will_remove_from_hass"](switch))
    assert not live()


def test_goodwe_entity_echo_does_not_claim_physical_force_discharge():
    """#398: an entity echo owns the override but does not prove battery flow."""
    source = SENSOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(
        tree, "BatteryModeSensor", "extra_state_attributes"
    )
    method_source = ast.get_source_segment(source, method)
    assert method_source is not None

    namespace = {
        "DOMAIN": "power_sync",
        "BATTERY_MODE_STATE_FORCE_CHARGE": "force_charge",
        "BATTERY_MODE_STATE_FORCE_DISCHARGE": "force_discharge",
        "BATTERY_MODE_STATE_HOLD_SOC": "hold_soc",
        "BATTERY_MODE_STATE_SELF_CONSUMPTION": "self_consumption",
    }
    exec(textwrap.dedent(method_source), namespace)
    extra_state_attributes = namespace["extra_state_attributes"]

    force_state = {
        "active": True,
        "duration": 30,
        "command_status": "entity_echo_unverified",
    }
    subject = SimpleNamespace(
        hass=SimpleNamespace(
            data={"power_sync": {"entry-1": {"force_discharge_state": force_state}}}
        ),
        _entry=SimpleNamespace(entry_id="entry-1"),
        _get_current_mode=lambda: "force_discharge",
    )

    attributes = extra_state_attributes(subject)

    assert attributes["mode"] == "force_discharge"
    assert attributes["command_status"] == "entity_echo"
    assert attributes["physical_effect"] == "unverified"
    assert "acknowledged" in attributes["description"].lower()
    assert "being force discharged" not in attributes["description"].lower()


def test_goodwe_entity_force_discharge_marks_echo_as_unverified_before_ui_update():
    """#398: the entity-control branch must propagate honest status to the UI."""
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    handler = _find_function(tree, "handle_force_discharge")
    handler_source = ast.get_source_segment(source, handler)
    assert handler_source is not None

    goodwe_branch = handler_source.split("# Check if this is a GoodWe system", 1)[1]
    goodwe_branch = goodwe_branch.split("# Check if this is an AlphaESS system", 1)[0]
    status_assignment = 'force_discharge_state["command_status"] = "entity_echo_unverified"'

    assert 'getattr(goodwe_coord, "_ems_prefix", None)' in goodwe_branch
    assert status_assignment in goodwe_branch
    assert goodwe_branch.index(status_assignment) < goodwe_branch.index(
        'async_dispatcher_send(hass, f"{DOMAIN}_force_discharge_state"'
    )


@pytest.mark.parametrize("confirmed", [True, False])
def test_goodwe_hold_soc_routes_to_selected_control_path(confirmed):
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    method = _find_class_method(tree, "GoodWeEnergyCoordinator", "set_backup_mode")
    method_source = ast.get_source_segment(source, method)
    assert method_source is not None

    namespace = {}
    exec(textwrap.dedent(method_source), namespace)
    set_backup_mode = namespace["set_backup_mode"]

    ems_set_mode = AsyncMock(return_value=confirmed)
    direct_controller = SimpleNamespace(
        connect=AsyncMock(),
        set_backup_mode=AsyncMock(return_value=confirmed),
    )
    ems_self = SimpleNamespace(
        _ems_prefix="goodwe",
        _ems_set_mode=ems_set_mode,
        _controller=direct_controller,
        _native_control_allowed=lambda _operation: True,
    )
    assert asyncio.run(set_backup_mode(ems_self)) is confirmed
    ems_set_mode.assert_awaited_once_with("conserve", 0)
    direct_controller.set_backup_mode.assert_not_awaited()

    direct_self = SimpleNamespace(
        _ems_prefix=None,
        _connected=False,
        _controller=direct_controller,
        _native_control_allowed=lambda _operation: True,
    )
    assert asyncio.run(set_backup_mode(direct_self)) is confirmed
    direct_controller.connect.assert_awaited_once()
    direct_controller.set_backup_mode.assert_awaited_once()
    assert direct_self._connected is True
    ems_set_mode.assert_awaited_once()

    direct_self._controller = None
    assert asyncio.run(set_backup_mode(direct_self)) is False


def test_goodwe_hold_cleanup_waits_for_success_and_bypasses_monitoring_gate():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    restore = ast.get_source_segment(source, _find_function(tree, "handle_restore_normal"))
    hold = ast.get_source_segment(source, _find_function(tree, "handle_hold_battery_soc"))
    persisted = ast.get_source_segment(
        source, _find_function(tree, "restore_force_mode_from_persistence")
    )

    assert restore is not None
    assert hold is not None
    assert persisted is not None
    hold_payloads = [
        node
        for node in ast.walk(ast.parse(hold))
        if isinstance(node, ast.Dict)
        and any(
            isinstance(key, ast.Constant)
            and key.value == "source"
            and isinstance(value, ast.Constant)
            and value.value == "hold_soc_cleanup"
            for key, value in zip(node.keys, node.values)
        )
    ]
    assert len(hold_payloads) == 1
    hold_payload = {
        key.value: value
        for key, value in zip(hold_payloads[0].keys, hold_payloads[0].values)
        if isinstance(key, ast.Constant)
    }
    assert ast.literal_eval(hold_payload["_force_restore"]) is True
    assert ast.literal_eval(hold_payload["_allow_monitoring_restore"]) is True
    assert isinstance(hold_payload["_solaredge_generation"], ast.Name)
    assert hold_payload["_solaredge_generation"].id == "solaredge_generation"
    assert 'solaredge_generation = coord.intent_generation if brand == "solaredge" else None' in hold
    persisted_payloads = [
        {key.value: value for key, value in zip(node.keys, node.values)
         if isinstance(key, ast.Constant)}
        for node in ast.walk(ast.parse(persisted))
        if isinstance(node, ast.Dict)
        and any(isinstance(key, ast.Constant) and key.value == "source"
                and isinstance(value, ast.Constant) and value.value == "hold_soc_cleanup"
                for key, value in zip(node.keys, node.values))
    ]
    assert len(persisted_payloads) == 2
    assert all(ast.literal_eval(payload["_force_restore"]) is True
               and ast.literal_eval(payload["_allow_monitoring_restore"]) is True
               for payload in persisted_payloads)
    assert 'source in ("user", "manual", "unknown", "hold_soc_cleanup")' in restore

    goodwe_start = restore.index("if is_goodwe:")
    goodwe_end = restore.index("# Check if this is an AlphaESS system", goodwe_start)
    goodwe_branch = restore[goodwe_start:goodwe_end]
    assert "restore_succeeded = bool(" in goodwe_branch
    assert "if not restore_succeeded:" in goodwe_branch
    assert "preserving active control state for retry" in goodwe_branch
    assert goodwe_branch.index("if not restore_succeeded:") < goodwe_branch.index(
        "_clear_hold_soc_state()"
    )


def test_goodwe_entity_telemetry_uses_direct_polling_only_for_rated_power_probe():
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    init = _find_class_method(tree, "GoodWeEnergyCoordinator", "__init__")
    update = _find_class_method(tree, "GoodWeEnergyCoordinator", "_async_update_data")
    probe = _find_class_method(
        tree,
        "GoodWeEnergyCoordinator",
        "_probe_entity_telemetry_rated_power",
    )

    init_source = ast.get_source_segment(source, init)
    update_source = ast.get_source_segment(source, update)
    probe_source = ast.get_source_segment(source, probe)

    assert init_source is not None
    assert update_source is not None
    assert probe_source is not None
    assert "GoodWeEntityTelemetryController" in init_source
    assert "entity_telemetry_prefix" in init_source
    assert "_entity_telemetry_rated_power_probe_attempted" in init_source
    entity_branch = update_source.split("if self._using_entity_telemetry:", 1)[1]
    entity_branch = entity_branch.split("else:", 1)[0]
    assert "self._telemetry_controller.connect()" in entity_branch
    assert "self._telemetry_controller.get_runtime_data()" in entity_branch
    assert "self._probe_entity_telemetry_rated_power()" in entity_branch
    assert "self._controller.connect()" not in entity_branch
    assert "self._controller.get_runtime_data()" not in entity_branch
    assert "self._controller.connect()" in probe_source
    assert "self._controller.get_runtime_data()" in probe_source
    assert "self._entity_telemetry_rated_power_probe_attempted = True" in probe_source
    assert "timeout=5.0" in probe_source


def test_amber_nem_region_map_accepts_sa_power_short_name():
    source = INIT_PATH.read_text()

    assert '"SA Power Networks": "SA1"' in source
    assert '"SA Power": "SA1"' in source


def _saj_force_charge_branch() -> str:
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_charge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    return function_source.split(
        "is_saj_h2_local = bool(entry.data.get(CONF_SAJ_CONFIG_ENTRY_ID))",
        1,
    )[1].split("is_neovolt_local = bool(entry.data.get(CONF_NEOVOLT_CONFIG_ENTRY_ID))", 1)[0]


def test_saj_force_charge_success_keeps_force_state_contract():
    branch = _saj_force_charge_branch()

    assert "charge_result = await saj_coord.force_charge(duration, power_w=power_w)" in branch
    assert 'force_charge_state["active"] = True' in branch
    assert 'force_charge_state["source"] = source' in branch
    assert 'force_charge_state["duration"] = duration' in branch
    assert 'force_charge_state["expires_at"] = dt_util.utcnow() + timedelta(minutes=duration)' in branch
    assert 'async_dispatcher_send(hass, f"{DOMAIN}_force_charge_state"' in branch
    assert "await persist_force_mode_state()" in branch


def test_saj_force_charge_false_result_clears_state_and_notifies():
    branch = _saj_force_charge_branch()
    failure_branch = branch.split(
        'else:\n                    force_charge_state["active"] = False\n                    _LOGGER.error("SAJ H2 force charge failed")',
        1,
    )[1].split("return", 1)[0]

    assert '_notify_api_error(hass, "Force Charge Failed", "SAJ H2 entity write error")' in failure_branch


def test_sungrow_restore_normal_does_not_clear_state_on_failed_restore():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    branch = function_source.split(
        "# Check if this is a Sungrow system",
        1,
    )[1].split(
        "# Guard: if no force mode is active",
        1,
    )[0]

    restore_index = branch.index(
        "restore_result = await sungrow_coord.restore_normal()"
    )
    failure_index = branch.index("if not restore_result:")
    return_index = branch.index("return", failure_index)
    clear_index = branch.index('force_charge_state["active"] = False')

    assert restore_index < failure_index < return_index < clear_index
    assert '"Restore Normal Failed"' in branch
    assert '"Sungrow Modbus communication error"' in branch


def test_sungrow_restore_normal_propagates_failure_to_optimizer_wrapper():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_restore_normal")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    branch = function_source.split(
        "# Check if this is a Sungrow system",
        1,
    )[1].split(
        "# Guard: if no force mode is active",
        1,
    )[0]

    assert 'raise HomeAssistantError(\n                            "Sungrow restore_normal failed"' in branch
    assert 'raise HomeAssistantError(\n                        "Sungrow restore_normal coordinator unavailable"' in branch
    assert "except HomeAssistantError:\n                raise" in branch


def test_sungrow_self_consumption_propagates_failure_to_optimizer_wrapper():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_set_self_consumption")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    branch = function_source.split(
        "# Check if this is a Sungrow system",
        1,
    )[1].split(
        "# Check if this is a Sigenergy system",
        1,
    )[0]

    assert 'raise HomeAssistantError(\n                        "Sungrow self-consumption coordinator unavailable"' in branch
    assert 'raise HomeAssistantError(\n                        "Sungrow self-consumption restore failed"' in branch
    assert "except HomeAssistantError:\n                raise" in branch


def test_sungrow_optimizer_force_charge_rejects_unconfirmed_result():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = _find_function(tree, "handle_force_charge")
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    branch = function_source.split(
        'sungrow_coord = entry_data.get("sungrow_coordinator")',
        1,
    )[1].split(
        'goodwe_coord = entry_data.get("goodwe_coordinator")',
        1,
    )[0]

    assert "charge_result = await sungrow_coord.force_charge(" in branch
    assert "if charge_result is False:" in branch
    assert 'raise HomeAssistantError(' in branch


def test_optimizer_retries_sungrow_restore_when_self_consumption_drift_detected():
    source = OPTIMIZATION_COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    function = _find_class_method(
        tree,
        "OptimizationCoordinator",
        "_execute_optimizer_action",
    )
    function_source = ast.get_source_segment(source, function)

    assert function_source is not None
    assert 'self.battery_system == "sungrow"' in function_source
    assert 'coord_data.get("ems_mode_name")' in function_source
    assert "charge_cmd_int in (0xAA, 0xBB)" in function_source
    assert "Sungrow still reports forced mode" in function_source
    assert "apply_self_consumption = True" in function_source


# ---------------------------------------------------------------------------
# OB-39 (remaining API-view sites): `AEMOSpikeView.post` (enabled + region
# branches) and `ProviderConfigView.post` (tariff-provider save) each set
# `_skip_reload = True` before `async_update_entry` with no comparison of
# old vs. new persisted state, so a no-op resubmit from the mobile app
# strands the flag and swallows the NEXT genuine structural reload (the
# same failure mode as OB-21/RSV-6, on the API-view axis). The fix nests
# the `_skip_reload` write one level deeper than the paired
# `async_update_entry` call, behind an `if <new> != <current>:` guard —
# assert that nesting relationship structurally so this doesn't regress.
# ---------------------------------------------------------------------------


def _build_parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _if_nesting_depth(node: ast.AST, parents: dict[ast.AST, ast.AST], root: ast.AST) -> int:
    """Count `ast.If` ancestors between `node` and `root`. Using raw AST node
    depth would overcount an `async_update_entry(...)` call by one level (it
    sits inside its own `ast.Expr` statement wrapper) relative to a bare
    `entry_data["_skip_reload"] = True` assignment, which is itself already a
    statement — so compare `if`-nesting specifically instead."""
    depth = 0
    current = node
    while current is not root:
        parent = parents.get(current)
        if parent is None:
            break
        if isinstance(parent, ast.If):
            depth += 1
        current = parent
    return depth


def _skip_reload_vs_update_entry_depth_deltas(
    method: ast.AST, parents: dict[ast.AST, ast.AST]
) -> list[int]:
    """For each `_skip_reload` write, find the next `async_update_entry` call
    after it (by source line) and return how much *more* deeply nested the
    write is than that call. A positive delta means the write sits behind an
    extra `if` guard the call is not subject to (the no-op gate); zero means
    the write is an unconditional sibling of the call (the OB-39 bug)."""
    assigns = sorted(
        (n for n in ast.walk(method) if _writes_skip_reload(n)), key=lambda n: n.lineno
    )
    calls = sorted(
        (n for n in ast.walk(method) if _is_async_update_entry_call(n)), key=lambda n: n.lineno
    )
    deltas = []
    for assign in assigns:
        paired = next((c for c in calls if c.lineno > assign.lineno), None)
        assert paired is not None, f"no async_update_entry call follows skip_reload write at line {assign.lineno}"
        deltas.append(_if_nesting_depth(assign, parents, method) - _if_nesting_depth(paired, parents, method))
    return deltas


# AEMO setting saves now use the normal reload path; their behaviour is
# exercised through the real POST and listener in test_provider_config_auto_sync.
def test_provider_config_view_post_skip_reload_gated_on_persisted_change():
    tree = ast.parse(INIT_PATH.read_text())
    method = _find_class_method(tree, "ProviderConfigView", "post")
    parents = _build_parents(tree)

    deltas = _skip_reload_vs_update_entry_depth_deltas(method, parents)

    assert len(deltas) == 1, "expected exactly one _skip_reload write in the tariff-provider save path"
    assert deltas[0] > 0, (
        "ProviderConfigView.post sets _skip_reload unconditionally — a no-op "
        "resubmit strands the flag and swallows the next genuine reload (OB-39)"
    )


def test_unclampable_tesla_export_paths_are_denied_by_network_envelope():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)

    force_discharge = ast.get_source_segment(
        source, _find_function(tree, "handle_force_discharge")
    )
    spike_entry = ast.get_source_segment(
        source, _find_class_method(tree, "AEMOSpikeManager", "_enter_spike_mode_locked")
    )
    session_entry = ast.get_source_segment(
        source,
        _find_class_method(
            tree, "SavingSessionTariffManager", "_enter_session_mode_locked"
        ),
    )

    assert force_discharge is not None
    assert spike_entry is not None
    assert session_entry is not None
    assert "Tesla tariff-driven force discharge blocked" in force_discharge
    for function_source in (spike_entry, session_entry):
        assert 'entry_runtime.get("network_export_guard")' in function_source
        assert "cannot be clamped to a watt-level headroom" in function_source


@pytest.mark.parametrize('mode', ['force_charge', 'force_discharge'])
@pytest.mark.parametrize('status', ['pending', 'accepted', 'restore_pending'])
def test_native_powerwall_mode_reports_acknowledgement_separately_from_physical_power(mode,status):
    source=SENSOR_PATH.read_text()
    method=_find_class_method(ast.parse(source),'BatteryModeSensor','extra_state_attributes')
    namespace={'DOMAIN':'power_sync','BATTERY_MODE_STATE_FORCE_CHARGE':'force_charge',
        'BATTERY_MODE_STATE_FORCE_DISCHARGE':'force_discharge','BATTERY_MODE_STATE_HOLD_SOC':'hold_soc',
        'BATTERY_MODE_STATE_SELF_CONSUMPTION':'self_consumption'}
    exec(textwrap.dedent(ast.get_source_segment(source,method)),namespace)
    force={'active':True,'native_tariff_force':True,'command_status':status,
           'startup_kick_w':-10000 if mode=='force_charge' else 10000,'handoff_phase':'tariff'}
    subject=SimpleNamespace(hass=SimpleNamespace(data={'power_sync':{'site':{mode+'_state':force}}}),
        _entry=SimpleNamespace(entry_id='site'),_get_current_mode=lambda:mode)
    attrs=namespace['extra_state_attributes'](subject)
    assert attrs['control_path']=='powerwall_native_tariff'
    assert attrs['physical_effect']=='unverified' and attrs['command_status']==status
    assert attrs['startup_kick_w']==force['startup_kick_w']
    assert 'being force' not in attrs['description']


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0), (1, 1), (1.0, 1), (2, 2), (0.2, 20), (80, 80), (81, 100), (100, 100), (None, 0)],
)
def test_tesla_reserve_target_treats_one_as_one_percent(value, expected):
    """Ticket-21: a 1% optimizer hold was written to the Powerwall as 100%."""
    from conftest import load_power_sync_function

    env = {}
    load_power_sync_function("_entry_percent_int", env)
    normalize = load_power_sync_function("_normalize_tesla_backup_reserve_percent", env)
    assert normalize(value) == expected


@pytest.mark.parametrize("reserve_verified,idle_reserve", [(True, 27), (False, 27), (True, 1)])
def test_tesla_optimizer_idle_confirms_floor_before_mode_and_pulses_same_floor(
    reserve_verified, idle_reserve,
):
    """Run the Tesla service branch with distinct hold and exit reserves."""
    handler = _find_function(ast.parse(INIT_PATH.read_text()), "handle_set_self_consumption")
    tesla_branch = next(
        node for node in handler.body
        if isinstance(node, ast.Try)
        and "_get_tesla_site_configs" in ast.unparse(node)
    )
    calls = []

    async def write_reserve(_sites, percent, *, reason, is_current):
        assert is_current()
        calls.append(("reserve", percent))
        return reserve_verified

    async def write_mode(_sites, mode, **_kwargs):
        calls.append(("mode", mode))
        return True

    async def pulse(_sites, percent, *, reason, is_current):
        assert is_current()
        calls.append(("pulse", percent))
        return True

    async def exit_reserve():
        return 20

    noop_logger = SimpleNamespace(info=lambda *_: None, error=lambda *_, **_kw: None)
    env = {
        "_get_tesla_site_configs": lambda *_: [("site", "token", "provider")],
        "hass": SimpleNamespace(data={"power_sync": {"entry": {
            "optimization_coordinator": SimpleNamespace(resolve_restore_target=exit_reserve),
        }}}),
        "entry": SimpleNamespace(entry_id="entry"),
        "DOMAIN": "power_sync",
        "_LOGGER": noop_logger,
        "_command_generation": [1],
        "_tesla_reserve_generation": [1],
        "self_consumption_reserve_generation": 1,
        "_guarded_self_consumption_write": object(),
        "internal_hold_soc_transition": False,
        "hold_soc_reserve_target": None,
        "optimizer_idle_reserve": idle_reserve,
        "_tesla_force_apply_backup_reserve": write_reserve,
        "_tesla_force_apply_operation_mode": write_mode,
        "_tesla_force_pulse_backup_reserve": pulse,
        "_tesla_force_result_all_confirmed": lambda result, _sites: result,
        "HomeAssistantError": RuntimeError,
    }
    from conftest import load_power_sync_function

    load_power_sync_function("_entry_percent_int", env)
    load_power_sync_function("_normalize_tesla_backup_reserve_percent", env)
    run = ast.parse("async def run(): pass").body[0]
    run.body = [copy.deepcopy(tesla_branch)]
    exec(compile(ast.fix_missing_locations(ast.Module([run], type_ignores=[])),
                 "<Tesla self-consumption service>", "exec"), env)

    if reserve_verified:
        asyncio.run(env["run"]())
        assert calls == [("reserve", idle_reserve), ("mode", "self_consumption"), ("pulse", idle_reserve)]
    else:
        with pytest.raises(RuntimeError, match="IDLE reserve did not verify"):
            asyncio.run(env["run"]())
        assert calls == [("reserve", idle_reserve)]


def _run_sungrow_timer_closure(name, state_name, force_type, source, optimizer_wants):
    """Execute the nested Sungrow expiry closure with stubbed free variables."""
    import asyncio
    import textwrap
    import types

    source_text = INIT_PATH.read_text()
    function = _find_function(ast.parse(source_text), name)
    closure_source = textwrap.dedent(ast.get_source_segment(source_text, function))

    restore_calls = []
    handoffs = []

    class _Services:
        async def async_call(self, domain, service, data, blocking=False):
            restore_calls.append((domain, service, data))

    async def _clear(kind, reason):
        handoffs.append((kind, reason))

    state = {"active": True, "source": source}
    namespace = {
        "hass": types.SimpleNamespace(data={}, services=_Services()),
        "entry": types.SimpleNamespace(entry_id="entry"),
        "call": None,
        "DOMAIN": "power_sync",
        "SERVICE_RESTORE_NORMAL": "restore_normal",
        "_LOGGER": types.SimpleNamespace(info=lambda *a, **k: None, debug=lambda *a, **k: None),
        "_command_generation": [1],
        "_restore_gen": 1,
        state_name: state,
        "_optimizer_current_force_action_matches": lambda kind: optimizer_wants and kind == force_type,
        "_clear_force_timer_state_without_restore": _clear,
    }
    exec(compile(closure_source, str(INIT_PATH), "exec"), namespace)
    asyncio.run(namespace[name](None))
    return restore_calls, handoffs


@pytest.mark.parametrize(
    ("name", "state_name", "force_type"),
    [
        ("auto_restore_discharge_sungrow", "force_discharge_state", "discharge"),
        ("auto_restore_charge_sungrow", "force_charge_state", "charge"),
    ],
)
def test_sungrow_user_force_timer_restores_even_when_optimizer_plan_matches(
    name, state_name, force_type
):
    """Ticket-191: a user force must not be handed to an optimizer that never owned it.

    The SH-RS cannot read EMS register 13049, so the optimizer's forced-mode
    readback check cannot detect a leftover forced discharge. Handing the user
    timer off left the inverter forced at reserve while the optimizer skipped
    its redundant self-consumption call and solar exported.
    """
    restore_calls, handoffs = _run_sungrow_timer_closure(
        name, state_name, force_type, source="user", optimizer_wants=True
    )
    assert handoffs == []
    assert len(restore_calls) == 1
    assert restore_calls[0][1] == "restore_normal"
    assert restore_calls[0][2]["source"] == "force_timer"


@pytest.mark.parametrize(
    ("name", "state_name", "force_type"),
    [
        ("auto_restore_discharge_sungrow", "force_discharge_state", "discharge"),
        ("auto_restore_charge_sungrow", "force_charge_state", "charge"),
    ],
)
def test_sungrow_optimizer_force_timer_still_hands_off_matching_plan(
    name, state_name, force_type
):
    restore_calls, handoffs = _run_sungrow_timer_closure(
        name, state_name, force_type, source="optimizer", optimizer_wants=True
    )
    assert restore_calls == []
    assert [kind for kind, _ in handoffs] == [force_type]


def _handler_statements(name, *markers):
    """Return the smallest statement of a service handler naming every marker."""
    source = INIT_PATH.read_text()
    lines = source.splitlines()
    found = []
    for node in ast.walk(_find_function(ast.parse(source), name)):
        if isinstance(node, (ast.If, ast.Assign)):
            text = "\n".join(lines[node.lineno - 1:node.end_lineno])
            if all(marker in text for marker in markers):
                found.append((len(text), node.lineno, node))
    return min(found, key=lambda item: item[:2])[2]


@pytest.mark.parametrize("state, source, kept", [
    ({"active": True, "source": "optimizer", "started_at": 1}, "optimizer", True),
    ({"active": False, "source": "optimizer", "started_at": 1}, "optimizer", False),
    ({"active": True, "source": "user", "started_at": 1}, "optimizer", False),
    ({"active": True, "source": "optimizer", "started_at": 1}, "user", False),
    ({"active": True, "source": "optimizer"}, "optimizer", False),
])
def test_tesla_charge_refresh_keeps_the_start_of_its_minimum_time(state, source, kept):
    node = _handler_statements("handle_force_charge", '"started_at"', "if not (")
    namespace = {
        "force_charge_state": dict(state), "source": source,
        "dt_util": SimpleNamespace(utcnow=lambda: 2),
    }
    exec(compile(ast.Module([node], []), "handler", "exec"), namespace)
    assert namespace["force_charge_state"]["started_at"] == (1 if kept else 2)


@pytest.mark.parametrize("all_success, unconfirmed, confirmed", [
    (True, [], True), (True, ["site"], False), (False, [], False),
])
def test_tesla_charge_is_confirmed_only_after_every_readback(
    all_success, unconfirmed, confirmed,
):
    node = _handler_statements("handle_force_charge", '"readback_confirmed"', "all_success")
    namespace = {"force_charge_state": {}, "all_success": all_success,
                 "unconfirmed_sites": unconfirmed}
    exec(compile(ast.Module([node], []), "handler", "exec"), namespace)
    assert namespace["force_charge_state"]["readback_confirmed"] is confirmed


@pytest.mark.parametrize("prior, mode_success, expected", [
    ({}, True, 2), ({"tariff_confirmed_at": 1}, True, 1),
    ({"tariff_confirmed_at": 1}, False, None),
])
def test_tesla_discharge_records_when_it_was_first_confirmed(prior, mode_success, expected):
    node = _handler_statements("handle_force_discharge", "setdefault", '"tariff_confirmed_at"')
    namespace = {
        "force_discharge_state": dict(prior), "all_success": True,
        "mode_success": mode_success, "reserve_success": True, "unconfirmed_sites": [],
        "dt_util": SimpleNamespace(utcnow=lambda: 2),
    }
    exec(compile(ast.Module([node], []), "handler", "exec"), namespace)
    assert namespace["force_discharge_state"].get("tariff_confirmed_at") == expected
