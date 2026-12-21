"""Actual force-handler refusals satisfy HA's requested-response contract."""
from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import load_power_sync_submodule


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"


@pytest.fixture(scope="module")
def source_tree():
    return ast.parse((COMPONENT / "__init__.py").read_text())


@pytest.fixture
def force_handler(monkeypatch, source_tree):
    tree = source_tree
    package = ModuleType("tesla_force_response_probe")
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package.__name__, package)

    def load(direction, *, monitoring=True, monitoring_only=False):
        def find(name):
            return deepcopy(next(node for node in ast.walk(tree)
                                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                                 and node.name == name))

        handler = find(f"handle_force_{direction}")
        guard_index = next(index for index, node in enumerate(handler.body)
                           if isinstance(node, ast.If) and isinstance(node.test, ast.Call)
                           and isinstance(node.test.func, ast.Name)
                           and node.test.func.id == "_monitoring_mode_should_block_control")
        # Preserve the complete production prefix and monitoring branch. The
        # first downstream actuator boundary records whether routing continued.
        handler.body = handler.body[:guard_index + 1] + ast.parse(
            "return await downstream(call)").body
        downstream = AsyncMock(return_value={"success": True, "downstream": "unchanged"})
        runtime = {"force_charge_state": {"active": False}, "force_discharge_state": {"active": False},
                   "powerwall_settings_control_tasks": set()}
        namespace = {
            "__package__": package.__name__,
            "dt_util": SimpleNamespace(utcnow=lambda: datetime(2026, 10, 31, tzinfo=timezone.utc)),
            "hass": SimpleNamespace(data={"power_sync": {"entry": runtime}}),
            "entry": SimpleNamespace(entry_id="entry", data={"battery_system": "tesla"}, options={}),
            "DOMAIN": "power_sync", "_LOGGER": logging.getLogger(__name__),
            "DEFAULT_DISCHARGE_DURATION": 30, "DISCHARGE_DURATIONS": [5, 15, 30, 60], "HOLD_SOC_DURATIONS": [5, 15, 30, 60],
            "HomeAssistantError": RuntimeError,
            "asyncio": asyncio, "active_battery_system": "tesla", "BATTERY_SYSTEM_TESLA": "tesla",
            "_local_powerwall_runtime": runtime, "time": SimpleNamespace(time=lambda: 100),
            # The real force handlers validate manual durations before the
            # monitoring gate and therefore need the production clock helper.
            "dt_util": SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
            "_resolve_force_command_power_w": lambda direction, watts: int(watts),
            "_coerce_force_power_w": int,
            "battery_connection_profile": SimpleNamespace(monitoring_only=monitoring_only),
            "_is_monitoring_mode": lambda: monitoring, "downstream": downstream,
        }
        module = ast.Module(body=[find("_control_call_source"),
                                 find("_monitoring_mode_should_block_control"),
                                 find("_track_tesla_settings_control"), handler], type_ignores=[])
        exec(compile(ast.fix_missing_locations(module), "<actual force monitoring branch>", "exec",
                     flags=__import__("__future__").annotations.compiler_flag), namespace)
        return namespace[handler.name], downstream, runtime

    return load


def service_call(source):
    return SimpleNamespace(data={"source": source, "duration": 5, "power_w": 1000},
                           context=SimpleNamespace(user_id=None, parent_id=None))


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["charge", "discharge"])
@pytest.mark.parametrize("source", ["validation", "automation", "unknown"])
async def test_monitoring_refusal_returns_failure_response_without_actuator_routing(force_handler, direction, source):
    handler, downstream, runtime = force_handler(direction)
    before = deepcopy(runtime)
    response = await handler(service_call(source))
    assert isinstance(response, dict), "HA return_response=True requires a dictionary"
    assert response == {"success": False, "error": "blocked by monitoring mode"}
    downstream.assert_not_awaited()
    assert runtime == before


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["charge", "discharge"])
async def test_monitoring_only_connection_refuses_manual_call_with_failure_response(force_handler, direction):
    handler, downstream, _ = force_handler(direction, monitoring_only=True)
    assert await handler(service_call("manual")) == {"success": False, "error": "blocked by monitoring mode"}
    downstream.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["charge", "discharge"])
@pytest.mark.parametrize("monitoring,source", [(False, "validation"), (True, "manual"), (True, "user")])
async def test_allowed_control_continues_to_original_downstream_response(force_handler, direction, monitoring, source):
    handler, downstream, _ = force_handler(direction, monitoring=monitoring)
    call = service_call(source)
    assert await handler(call) == {"success": True, "downstream": "unchanged"}
    downstream.assert_awaited_once_with(call)


@pytest.mark.asyncio
async def test_optimizer_discharge_keeps_existing_monitoring_exception(force_handler):
    handler, downstream, _ = force_handler("discharge")
    with pytest.raises(RuntimeError, match="Optimizer force discharge blocked by monitoring mode"):
        await handler(service_call("optimizer"))
    downstream.assert_not_awaited()


@pytest.fixture
def restore_prefix(source_tree):
    pending_module = load_power_sync_submodule("powerwall_local.native_max_charge", "tesla_restore_response_probe")

    def load(*, stop=True, superseded=None):
        def find(name):
            return deepcopy(next(node for node in ast.walk(source_tree)
                                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name))
        handler = find("handle_restore_normal")
        boundary = next(index for index, node in enumerate(handler.body)
                        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                        and target.id == "solaredge_restore_coordinator" for target in node.targets))
        handler.body = handler.body[:boundary] + ast.parse("return await downstream(call)").body
        runtime = {"powerwall_settings_control_tasks": set(), "pending_tesla_restore": {"id": "owned"}}
        stop_call, downstream = AsyncMock(return_value=stop), AsyncMock(return_value={"success": "downstream"})
        namespace = {
            "__package__": "tesla_restore_response_probe", "asyncio": asyncio,
            "_LOGGER": logging.getLogger(__name__), "_command_generation": [1],
            "_tesla_charge_kick_generation": [1], "_tesla_operation_generation": [1],
            "hass": SimpleNamespace(data={"power_sync": {"entry": runtime}}),
            "entry": SimpleNamespace(entry_id="entry"), "DOMAIN": "power_sync",
            "active_battery_system": "tesla", "BATTERY_SYSTEM_TESLA": "tesla",
            "HomeAssistantError": RuntimeError, "_stop_local_powerwall_dispatch": stop_call,
            "downstream": downstream,
        }
        if superseded == "after_stop":
            async def stopped():
                namespace["_command_generation"][0] += 1
                return stop
            stop_call.side_effect = stopped
        elif superseded == "before_stop":
            namespace["_command_generation"][0] += 1
        module = ast.Module(body=[find("_control_call_source"), find("_track_tesla_settings_control"), handler], type_ignores=[])
        exec(compile(ast.fix_missing_locations(module), "<actual restore prefix>", "exec",
                     flags=__import__("__future__").annotations.compiler_flag), namespace)
        return namespace[handler.name], stop_call, downstream, runtime, pending_module.NativeMaxRestorePending

    return load


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["local", "native"])
async def test_completed_local_or_native_stop_returns_confirmed_workflow_response(restore_prefix, owner):
    handler, stop, downstream, runtime, _ = restore_prefix()
    runtime["powerwall_battery_dispatch" if owner == "local" else "powerwall_native_max_charge"] = SimpleNamespace(pending=True)
    call = service_call("validation")
    call.data["_confirm_restore"] = True
    response = await handler(call)
    assert response == {"success": True, "error": None}
    assert response.get("physical_effect_confirmed") is not True
    stop.assert_awaited_once()
    downstream.assert_not_awaited()
    assert runtime["pending_tesla_restore"] == {"id": "owned"}


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["local", "native"])
@pytest.mark.parametrize("requested", [False, True])
async def test_completed_stop_response_request_does_not_require_strict_confirmation(restore_prefix, owner, requested):
    handler, stop, downstream, runtime, _ = restore_prefix()
    runtime["powerwall_battery_dispatch" if owner == "local" else "powerwall_native_max_charge"] = SimpleNamespace(pending=True)
    call = service_call("user")
    call.return_response = requested
    response = await handler(call)
    if requested:
        assert isinstance(response, dict), "HA return_response=True requires a dictionary"
        assert response == {"success": True, "error": None}
        assert response.get("physical_effect_confirmed") is not True
    else:
        assert response is None
    stop.assert_awaited_once()
    downstream.assert_not_awaited()
    assert runtime["pending_tesla_restore"] == {"id": "owned"}


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["before_stop", "after_stop"])
async def test_superseded_confirmed_restore_returns_failure_without_further_routing(restore_prefix, moment):
    handler, stop, downstream, runtime, _ = restore_prefix(stop=False, superseded=moment)
    call = service_call("validation")
    call.data.update(_confirm_restore=True, _tesla_restore_generation=1)
    assert await handler(call) == {"success": False, "error": "restoration superseded"}
    assert stop.await_count == int(moment == "after_stop")
    downstream.assert_not_awaited()
    assert runtime["pending_tesla_restore"] == {"id": "owned"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source,confirm,raises", [("manual", True, True), ("validation", False, True),
                                                   ("user", False, False)])
async def test_pending_native_restore_preserves_existing_exception_and_background_rules(restore_prefix, source, confirm, raises):
    handler, stop, downstream, runtime, pending_error = restore_prefix()
    stop.side_effect = pending_error("physical settling remains pending")
    call = service_call(source)
    call.data["_confirm_restore"] = confirm
    if raises:
        with pytest.raises(pending_error, match="physical settling"):
            await handler(call)
    else:
        assert await handler(call) is None
    downstream.assert_not_awaited()
    assert runtime["pending_tesla_restore"] == {"id": "owned"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source,confirm,raises", [("manual", False, False), ("user", False, False),
                                                   ("manual", True, True), ("validation", False, True)])
async def test_requested_pending_native_restore_is_truthful_without_relaxing_strict_callers(
        restore_prefix, source, confirm, raises):
    handler, stop, downstream, runtime, pending_error = restore_prefix()
    stop.side_effect = pending_error("physical settling remains pending")
    call = service_call(source)
    call.return_response = True
    call.data["_confirm_restore"] = confirm
    if raises:
        with pytest.raises(pending_error, match="physical settling"):
            await handler(call)
    else:
        response = await handler(call)
        assert isinstance(response, dict), "HA return_response=True requires a dictionary"
        assert response == {"success": True, "error": None, "pending": True,
                            "physical_effect_confirmed": False}
    downstream.assert_not_awaited()
    assert runtime["pending_tesla_restore"] == {"id": "owned"}


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["before_stop", "after_stop"])
async def test_requested_superseded_stop_returns_failure_without_strict_flag(restore_prefix, moment):
    handler, stop, downstream, _, _ = restore_prefix(superseded=moment)
    call = service_call("user")
    call.return_response = True
    call.data["_tesla_restore_generation"] = 1
    assert await handler(call) == {"success": False, "error": "restoration superseded"}
    assert stop.await_count == int(moment == "after_stop")
    downstream.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("requested,confirm,expected", [
    (True, False, {"success": True, "error": None, "noop": True}),
    (True, True, {"success": False, "error": "nothing to restore"}),
    (False, True, {"success": False, "error": "nothing to restore"}),
    (False, False, None),
])
async def test_actual_tesla_noop_response_contract_preserves_strict_and_nonresponse_callers(requested, confirm, expected):
    from test_tesla_local_settings import restore_context
    namespace, runtime, _, call = restore_context()
    for key in ("force_charge_state", "force_discharge_state"):
        namespace[key].update(active=False, saved_tariff=None, saved_operation_mode=None,
                              saved_backup_reserve=None, saved_grid_charging_enabled=None,
                              saved_export_rule=None, saved_states={})
    runtime["pending_tesla_restore"] = None
    call.data = {"_confirm_restore": confirm}
    call.return_response = requested
    response = await namespace["handle_restore_normal"](call)
    if requested:
        assert isinstance(response, dict), "HA return_response=True requires a dictionary"
    assert response == expected
    for name in ("_tesla_force_apply_operation_mode", "_tesla_force_apply_grid_charging",
                 "_tesla_force_apply_export_rule", "send_tariff_to_tesla"):
        namespace[name].assert_not_awaited()


@pytest.mark.asyncio
async def test_completed_stop_does_not_report_success_for_superseded_restore(restore_prefix):
    handler, _, downstream, _, _ = restore_prefix(stop=True, superseded="after_stop")
    call = service_call("validation")
    call.data.update(_confirm_restore=True, _tesla_restore_generation=1)
    assert await handler(call) == {"success": False, "error": "restoration superseded"}
    downstream.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response_mode", ["confirmed", "requested", "unrequested"])
@pytest.mark.parametrize("outcome,error", [
    ("completed", None), ("write_error", "restore driver failed"),
    ("persist_initial", "restore state could not be persisted"),
    ("persist_completion", "restore completion could not be persisted"),
    ("superseded", "restoration superseded"), ("monitoring", "blocked by monitoring mode"),
    ("missing_site", "Tesla site configuration unavailable"),
    ("unverified", "one or more Tesla restore writes failed"),
    ("export_failed", "one or more Tesla restore writes failed"),
])
async def test_full_tesla_restore_returns_completed_or_failed_confirmed_workflow(outcome, error, response_mode):
    from test_tesla_local_settings import restore_context
    namespace, runtime, _, call = restore_context()
    call.data["_confirm_restore"] = response_mode == "confirmed"
    call.return_response = response_mode == "requested"
    original_active = namespace["force_discharge_state"]["active"]
    if outcome == "write_error":
        namespace["_tesla_force_apply_operation_mode"].side_effect = RuntimeError(error)
    elif outcome == "persist_initial":
        namespace["persist_force_mode_state"] = AsyncMock(return_value=False)
    elif outcome == "persist_completion":
        update_store = namespace["_update_powerwall_store"]
        async def fail_completion(store, updates, **kwargs):
            if updates.get("force_mode_state", "absent") is None:
                return False
            return await update_store(store, updates, **kwargs)
        namespace["_update_powerwall_store"] = fail_completion
    elif outcome == "superseded":
        async def superseded(*args, **kwargs):
            namespace["_command_generation"][0] += 1
            return {"confirmed_sites": ["site"], "failed_sites": []}
        namespace["_tesla_force_apply_operation_mode"].side_effect = superseded
    elif outcome == "monitoring":
        namespace["_monitoring_mode_should_block_control"] = lambda call: True
    elif outcome == "missing_site":
        namespace["_get_tesla_site_configs"] = lambda *args: []
    elif outcome == "unverified":
        namespace["_tesla_force_apply_operation_mode"].return_value = {"confirmed_sites": [], "failed_sites": ["site"]}
    elif outcome == "export_failed":
        namespace["_tesla_force_apply_export_rule"].return_value = False
    response = await namespace["handle_restore_normal"](call)
    if response_mode == "unrequested":
        assert response is None
    else:
        assert isinstance(response, dict), "HA return_response=True requires a dictionary"
        assert response == {"success": error is None, "error": error}
        assert response.get("physical_effect_confirmed") is not True
    if error is not None:
        assert namespace["force_discharge_state"]["active"] is original_active
    if outcome in ("persist_initial", "monitoring", "missing_site"):
        namespace["_tesla_force_apply_operation_mode"].assert_not_awaited()
    if outcome in ("unverified", "export_failed"):
        assert runtime["pending_tesla_restore"] is not None
        namespace["async_track_point_in_utc_time"].assert_called_once()
    if outcome == "completed":
        assert runtime["pending_tesla_restore"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("response_mode", ["confirmed", "requested", "unrequested"])
@pytest.mark.parametrize("outcome,error", [
    ("completed", None), ("missing_reserve", "saved backup reserve unavailable"),
    ("missing_site", "Tesla site configuration unavailable"),
    ("unverified", "saved reserve did not verify"), ("superseded", "restoration superseded"),
    ("persist_completion", "restore state could not be persisted"),
])
async def test_tesla_hold_cleanup_confirmed_response_does_not_invent_completion(outcome, error, response_mode):
    from test_tesla_local_settings import restore_context
    namespace, _, _, call = restore_context()
    call.data["_confirm_restore"] = response_mode == "confirmed"
    call.return_response = response_mode == "requested"
    for key in ("force_charge_state", "force_discharge_state"):
        namespace[key].update(active=False, saved_tariff=None, saved_operation_mode=None,
                              saved_grid_charging_enabled=None, saved_export_rule=None, saved_states={})
    hold = namespace["hold_soc_state"]
    hold.update(active=True, brand="tesla", saved_backup_reserve=None if outcome == "missing_reserve" else 30)
    namespace.update(
        _disabled_optimizer_backup_reserve_target=lambda entry: (None, "unavailable"),
        _clear_hold_soc_state=lambda: hold.update(active=False),
        _normalize_tesla_backup_reserve_percent=int,
        _tesla_force_pulse_backup_reserve=AsyncMock(return_value={"confirmed_sites": ["site"], "failed_sites": []}),
        _tesla_force_confirm_backup_reserve=AsyncMock(return_value=True),
    )
    if outcome == "missing_site":
        namespace["_get_tesla_site_configs"] = lambda *args: []
    elif outcome == "unverified":
        namespace["_tesla_force_pulse_backup_reserve"].return_value = {"confirmed_sites": [], "failed_sites": ["site"]}
    elif outcome == "superseded":
        async def superseded(*args, **kwargs):
            namespace["_tesla_reserve_generation"][0] += 1
            return {"confirmed_sites": ["site"], "failed_sites": []}
        namespace["_tesla_force_pulse_backup_reserve"].side_effect = superseded
    elif outcome == "persist_completion":
        persist = namespace["persist_force_mode_state"]
        async def fail_completion():
            return await persist() if hold["active"] else False
        namespace["persist_force_mode_state"] = fail_completion
    response = await namespace["handle_restore_normal"](call)
    if response_mode == "unrequested":
        assert response is None
    else:
        assert isinstance(response, dict), "HA return_response=True requires a dictionary"
        assert response == {"success": error is None, "error": error}
    if outcome in ("missing_reserve", "missing_site", "unverified"):
        assert hold["active"] is True
        namespace["async_track_point_in_utc_time"].assert_called_once()



def _find_function(source_tree, name):
    return deepcopy(next(node for node in ast.walk(source_tree)
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and node.name == name))


@pytest.mark.asyncio
@pytest.mark.parametrize("source,allow", [("user", True), ("manual", True), ("optimizer", False)])
async def test_only_user_reserve_writes_skip_force_charge_settling(source_tree, source, allow):
    handler = _find_function(source_tree, "handle_set_backup_reserve")
    boundary = next(index for index, node in enumerate(handler.body)
                    if isinstance(node, ast.Assign) and any(
                        isinstance(target, ast.Name) and target.id == "is_sigenergy"
                        for target in node.targets))
    # Keep the production prefix up to the first battery-specific write.
    handler.body = handler.body[:boundary] + ast.parse(
        "return await downstream(call, percent)").body
    stop = AsyncMock(return_value=True)
    downstream = AsyncMock(return_value={"success": True})
    namespace = {
        "_LOGGER": logging.getLogger(__name__),
        "hass": SimpleNamespace(data={}), "entry": SimpleNamespace(entry_id="entry"),
        "DOMAIN": "power_sync",
        "battery_connection_profile": SimpleNamespace(monitoring_only=False),
        "_monitoring_mode_should_block_control": lambda call: False,
        "hold_soc_state": {"active": False},
        "_tesla_reserve_generation": [0], "_command_generation": [0],
        "_supersede_tesla_charge_kick": lambda reason: 0,
        "_stop_native_max_charge": stop, "downstream": downstream,
    }
    module = ast.Module(body=[_find_function(source_tree, "_control_call_source"), handler],
                        type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<actual reserve prefix>", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), namespace)
    call = service_call(source)
    call.data["percent"] = 100
    assert await namespace[handler.name](call) == {"success": True}
    stop.assert_awaited_once_with(allow_settling=allow)
    downstream.assert_awaited_once_with(call, 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_native_stop_settling_is_done_only_when_allowed(source_tree, allow):
    pending_module = load_power_sync_submodule(
        "powerwall_local.native_max_charge", "tesla_stop_settling_probe"
    )
    native = SimpleNamespace(pending=True, revoke=lambda: None)
    locked = AsyncMock(side_effect=pending_module.NativeMaxRestorePending(
        "Native Max settings restored; physical settling is pending"))
    namespace = {
        "__package__": "tesla_stop_settling_probe",
        "_LOGGER": logging.getLogger(__name__),
        "_local_powerwall_runtime": {"powerwall_native_max_charge": native},
        "_local_powerwall_route_lock": asyncio.Lock(),
        "_stop_native_max_charge_locked": locked,
    }
    module = ast.Module(body=[_find_function(source_tree, "_stop_native_max_charge")],
                        type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<actual native stop>", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), namespace)
    stop = namespace["_stop_native_max_charge"]
    if allow:
        assert await stop(allow_settling=True) is True
    else:
        with pytest.raises(pending_module.NativeMaxRestorePending):
            await stop()
    locked.assert_awaited_once()


class _SettlingPending(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("source,pending_tries,expect", [
    ("user", 2, "ok"), ("manual", 1, "ok"), ("optimizer", 1, "raise"), ("user", 99, "raise"),
    ("user", 99, "newer_request")])
async def test_user_force_charge_waits_out_native_settling(source_tree, source, pending_tries, expect):
    """Live 2026-12-21 10:04: a force charge failed with "physical settling is
    pending" (HTTP 500) and charging paused; the retry at 10:07 worked."""
    import sys
    import types

    helper = _find_function(source_tree, "_try_native_max_charge_after_settling")
    calls = {"tries": 0, "sleeps": 0}

    async def try_native(call, duration, deadline):
        calls["tries"] += 1
        if calls["tries"] <= pending_tries:
            raise _SettlingPending("physical settling is pending")
        return {"success": True}

    runtime = {"native_rate_battery_transitions": 1}

    async def fake_sleep(seconds):
        calls["sleeps"] += 1
        if expect == "newer_request" and calls["sleeps"] == 2:
            # Restore Normal arrives and waits for the route lock.
            runtime["native_rate_battery_transitions"] = 2

    native = types.ModuleType("power_sync_probe.powerwall_local.native_max_charge")
    native.NativeMaxRestorePending = _SettlingPending
    package = types.ModuleType("power_sync_probe")
    package.__path__ = []
    local = types.ModuleType("power_sync_probe.powerwall_local")
    local.__path__ = []
    saved = {name: sys.modules.get(name) for name in (
        "power_sync_probe", "power_sync_probe.powerwall_local",
        "power_sync_probe.powerwall_local.native_max_charge")}
    sys.modules.update({"power_sync_probe": package,
                        "power_sync_probe.powerwall_local": local,
                        "power_sync_probe.powerwall_local.native_max_charge": native})
    try:
        scope = {
            "__name__": "power_sync_probe.handler", "__package__": "power_sync_probe",
            "_try_native_max_charge": try_native,
            "_control_call_source": lambda call: call.source,
            "NATIVE_SETTLING_RETRY_SECONDS": 10, "NATIVE_SETTLING_MAX_WAIT_SECONDS": 120,
            "time": SimpleNamespace(time=lambda: 0.0),
            "asyncio": SimpleNamespace(sleep=fake_sleep),
            "_LOGGER": SimpleNamespace(info=lambda *a, **k: None),
            "DOMAIN": "power_sync", "entry": SimpleNamespace(entry_id="e1"),
            "hass": SimpleNamespace(data={"power_sync": {"e1": runtime}}),
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=[helper], type_ignores=[])),
                     "<settling>", "exec"), scope)
        run = scope["_try_native_max_charge_after_settling"](
            SimpleNamespace(source=source), 240, 14400.0)
        if expect == "ok":
            assert await run == {"success": True}
            assert calls["sleeps"] == pending_tries
        else:
            with pytest.raises(_SettlingPending):
                await run
            expected_sleeps = {"optimizer": 0}.get(source, 2 if expect == "newer_request" else 12)
            assert calls["sleeps"] == expected_sleeps
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
