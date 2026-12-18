"""The automation scheduler journals exact versioned requests, never Force."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import time

import pytest
from conftest import load_power_sync_submodule

m = load_power_sync_submodule("powerwall_local.automation_controls", "advanced_automation_test")
OUTPUT = {"action_type": "battery_output", "parameters": {"schema_version": 1, "power_w": 1800, "duration_seconds": 60}}
CAP = {"action_type": "native_site_limits", "parameters": {"schema_version": 1, "export_limit_w": 0, "approval_revision": "b" * 64}}


@pytest.mark.parametrize("action", [OUTPUT, CAP])
def test_versioned_action_validation_and_sequence_ownership(action):
    assert m.validate_actions([action]) is None
    assert m.validate_actions([action, {"action_type": "send_notification"}]) is None
    assert m.validate_actions([action, action])
    assert m.validate_actions([action, {"action_type": "restore_normal"}])
    assert m.validate_actions([{**action, "parameters": {**action["parameters"], "schema_version": 0}}])


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [OUTPUT, CAP])
async def test_exact_request_is_durable_before_submission_and_not_replayed(action):
    journal, persisted, receipts, calls = {}, [], {}, []

    async def save():
        persisted.append(deepcopy(journal))

    async def submit(data, **kwargs):
        if action is CAP:
            assert kwargs == {"automatic": True}
        assert persisted[-1][data["request_id"]] == data
        calls.append(deepcopy(data))
        receipts[data["request_id"]] = {"phase": "active" if action is OUTPUT else "readback_confirmed"}
        return {"success": True}

    async def load():
        return {"requests": deepcopy(receipts)}

    control = SimpleNamespace(load=load, read=AsyncMock(return_value={"control_revision": "a" * 64,
        "configuration_revision": "c" * 64, "approval_revision": "b" * 64}), dispatch=submit, execute=submit)
    runtime = {"battery_output_control": control, "native_site_limits_control": control}
    hass, entry = SimpleNamespace(data={"power_sync": {"entry": runtime}}), SimpleNamespace(entry_id="entry")
    context = {"battery_run_id": "run", "battery_run_started": time.time(), "battery_request_journal": journal,
               "save_battery_request_journal": save, "action_index": 0}
    assert await m.execute(hass, entry, action["action_type"], action["parameters"], context)
    assert await m.execute(hass, entry, action["action_type"], action["parameters"], context)
    assert len(calls) == 1
    if action is OUTPUT:
        assert calls[0]["power_w"] == 1800
        assert 1 <= calls[0]["duration_seconds"] <= 60
        assert "takeover" not in calls[0]
    else:
        assert calls[0]["export_limit_w"] == 0
        assert "import_limit_w" not in calls[0]


@pytest.mark.asyncio
async def test_unknown_receipt_never_replays_and_expired_unsent_request_never_starts(monkeypatch):
    control = SimpleNamespace(load=AsyncMock(return_value={"requests": {}}), read=AsyncMock(return_value={"control_revision": "a" * 64}), dispatch=AsyncMock())
    hass, entry = SimpleNamespace(data={"power_sync": {"entry": {"battery_output_control": control}}}), SimpleNamespace(entry_id="entry")
    context = {"battery_run_id": "run", "battery_run_started": 1000, "battery_request_journal": {},
               "save_battery_request_journal": AsyncMock(), "action_index": 0}
    monkeypatch.setattr(m.time, "time", lambda: 1100)
    assert await m.execute(hass, entry, "battery_output", OUTPUT["parameters"], context) is False
    control.dispatch.assert_not_awaited()
    request_id = "auto:" + m.digest({"run": "run", "index": 0, "action": OUTPUT})
    control.load.return_value = {"requests": {request_id: {"phase": "recovery_required"}}}
    control.read.reset_mock()
    assert await m.execute(hass, entry, "battery_output", OUTPUT["parameters"], context) is False
    control.read.assert_not_awaited()
    control.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_revision_change_prevents_scheduled_limits():
    control = SimpleNamespace(load=AsyncMock(return_value={}), read=AsyncMock(return_value={"approval_revision": "d" * 64}), execute=AsyncMock())
    hass, entry = SimpleNamespace(data={"power_sync": {"entry": {"native_site_limits_control": control}}}), SimpleNamespace(entry_id="entry")
    context = {"battery_run_id": "run", "battery_request_journal": {}, "save_battery_request_journal": AsyncMock()}
    assert await m.execute(hass, entry, "native_site_limits", CAP["parameters"], context) is False
    control.execute.assert_not_awaited()
    context["save_battery_request_journal"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [OUTPUT, CAP])
@pytest.mark.parametrize("unresolved", [False, True])
async def test_real_scheduler_retries_a_refused_run_but_retains_unknown_request(action, unresolved):
    import ast
    import logging
    from pathlib import Path
    from typing import Dict, Any
    tree = ast.parse((Path(__file__).parents[1] / "custom_components/power_sync/automations/__init__.py").read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_async_execute_automation")
    class Imports(ast.NodeTransformer):
        def visit_ImportFrom(self, n):
            return None if n.module == "powerwall_local.automation_controls" else n
    node = Imports().visit(node)
    receipts, calls = {}, []
    revision = ["a" * 64]
    async def submit(data, **kwargs):
        if action is CAP:
            assert kwargs == {"automatic": True}
        calls.append(deepcopy(data))
        if len(calls) == 1:
            if unresolved:
                receipts[data["request_id"]] = {"phase": "recovery_required"}
            raise ValueError("refused or unknown")
        receipts[data["request_id"]] = {"phase": "active" if action is OUTPUT else "readback_confirmed"}
        return {"success": True}
    async def read():
        return {"control_revision": revision[0], "configuration_revision": revision[0], "approval_revision": "b" * 64}
    control = SimpleNamespace(load=AsyncMock(side_effect=lambda: {"requests": deepcopy(receipts)}), read=read, dispatch=submit, execute=submit)
    hass = SimpleNamespace(data={"power_sync": {"entry": {"battery_output_control": control, "native_site_limits_control": control}}})
    entry = SimpleNamespace(entry_id="entry")
    async def execute_actions(h, e, actions, context):
        try:
            return await m.execute(h, e, actions[0]["action_type"], actions[0]["parameters"], context)
        except ValueError:
            return False
    ns = {"Dict": Dict, "Any": Any, "_LOGGER": logging.getLogger(__name__), "execute_actions": execute_actions,
          "validate_actions": m.validate_actions, "run_has_unresolved_request": m.run_has_unresolved_request}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "<scheduler>", "exec"), ns)
    scheduler = SimpleNamespace(_hass=hass, _config_entry=entry, _store=SimpleNamespace(async_save=AsyncMock()),
                                _battery_runs_in_flight=set())
    rule = {"name": "Synthetic", "actions": [deepcopy(action)]}
    assert await ns["_async_execute_automation"](scheduler, rule, set(), {}) is False
    assert ("_advanced_battery_run" in rule) is unresolved
    revision[0] = "c" * 64  # Another control or a restart changed the revision.
    assert await ns["_async_execute_automation"](scheduler, rule, set(), {}) is (not unresolved)
    assert len(calls) == (1 if unresolved else 2)
    if not unresolved:
        assert calls[0]["request_id"] != calls[1]["request_id"]
        key = "expected_control_revision" if action is OUTPUT else "expected_config_revision"
        assert calls[1][key] == revision[0]



def _scheduler_class(execute_actions, trigger):
    """The real evaluation loop and executor, with the module's imports stubbed."""
    import ast
    import logging
    from pathlib import Path
    from typing import Dict, Any, Optional, List
    from datetime import datetime, timezone
    tree = ast.parse((Path(__file__).parents[1] / "custom_components/power_sync/automations/__init__.py").read_text())
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "AutomationEngine")
    class Imports(ast.NodeTransformer):
        def visit_ImportFrom(self, n):
            return None if n.module in ("powerwall_local.automation_controls", "actions") else n
    keep = {"__init__", "async_evaluate_all", "_async_execute_automation"}
    cls.body = [Imports().visit(n) for n in cls.body if getattr(n, "name", None) in keep]
    ns = {"Dict": Dict, "Any": Any, "Optional": Optional, "List": List, "datetime": datetime, "timezone": timezone,
          "HomeAssistant": object, "AutomationStore": object, "_LOGGER": logging.getLogger(__name__), "execute_actions": execute_actions,
          "validate_actions": m.validate_actions, "run_has_unresolved_request": m.run_has_unresolved_request,
          "evaluate_trigger": trigger, "evaluate_conditions": None, "_send_expo_push": AsyncMock()}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])), "<engine>", "exec"), ns)
    return ns["AutomationEngine"], ns["_send_expo_push"]


@pytest.mark.asyncio
async def test_ticket_236_automation_fired_during_native_max_restore_starts_once_released(monkeypatch):
    """21:00:01 trigger lands in the 16 s restore after a force discharge expired at 20:59:56."""
    output = load_power_sync_submodule("powerwall_local.battery_output", "advanced_automation_output_test")
    monkeypatch.setattr(m, "BatteryOutputError", output.BatteryOutputError)
    now = [1000.0]
    monkeypatch.setattr(m.time, "time", lambda: now[0])
    restoring, saved, starts = [True], [{}], []

    async def load():
        return deepcopy(saved[0])

    async def save(value):
        saved[0] = deepcopy(value)

    async def start(operation, context):
        starts.append(deepcopy(operation))
        return {"success": True}

    control = output.BatteryOutputControl(load=load, save=save, revision=lambda: "a" * 64,
        status=lambda: {"active": False, "release_pending": False}, start=start, stop=AsyncMock(),
        allowed=lambda: not restoring[0], clock=lambda: now[0])
    hass = SimpleNamespace(data={"power_sync": {"entry": {"battery_output_control": control}}})

    async def execute_actions(h, e, actions, context):
        try:
            return await m.execute(h, e, actions[0]["action_type"], actions[0]["parameters"], {**context, "action_index": 0})
        except ValueError:
            return False

    fires = [True]
    trigger = lambda *a: SimpleNamespace(triggered=fires.pop(0) if fires else False, reason="21:00")
    Engine, _ = _scheduler_class(execute_actions, trigger)
    store = SimpleNamespace(async_save=AsyncMock(), mark_triggered=lambda i: marked.append(i), runtime_dirty=False)
    marked = []
    hold = {"id": 1, "name": "Hold charge until midnight", "enabled": True, "trigger": {"type": "time"},
            "actions": [{"action_type": "battery_output",
                         "parameters": {"schema_version": 1, "power_w": 0, "duration_seconds": 10800}}]}
    store.get_all = lambda: [hold]
    engine = Engine(hass, store, SimpleNamespace(entry_id="entry"))
    engine._async_get_current_state = AsyncMock(return_value={})

    assert await engine.async_evaluate_all() == 0  # Refused during the restore; kept for retry.
    assert hold["_advanced_battery_run"]["retry_pending"] is True and not starts and not marked
    assert hold["_advanced_battery_run"]["requests"] == {}  # Never admitted: no stale payload kept.
    restoring[0] = False  # Restore completed at 21:00:17.
    now[0] += 30
    assert await engine.async_evaluate_all() == 1
    assert len(starts) == 1 and marked == [1] and "_advanced_battery_run" not in hold
    assert starts[0]["power_w"] == 0
    assert starts[0]["expires_at"] == pytest.approx(1000 + 10800)  # Window still counts from the trigger.
    now[0] += 30
    assert await engine.async_evaluate_all() == 0 and len(starts) == 1


@pytest.mark.asyncio
async def test_handover_retry_is_bounded_and_other_refusals_fail_immediately(monkeypatch):
    output = load_power_sync_submodule("powerwall_local.battery_output", "advanced_automation_output_bound_test")
    monkeypatch.setattr(m, "BatteryOutputError", output.BatteryOutputError)
    now = [1000.0]
    monkeypatch.setattr(m.time, "time", lambda: now[0])
    code = ["battery_output_unavailable"]
    control = SimpleNamespace(load=AsyncMock(return_value={"requests": {}}),
                              read=AsyncMock(return_value={"control_revision": "a" * 64}),
                              dispatch=AsyncMock(side_effect=lambda data: (_ for _ in ()).throw(output.BatteryOutputError(code[0]))))
    hass, entry = SimpleNamespace(data={"power_sync": {"entry": {"battery_output_control": control}}}), SimpleNamespace(entry_id="entry")
    run = {"id": "run", "started": 1000.0, "requests": {}}
    context = {"battery_run_id": "run", "battery_run_started": 1000.0, "battery_run": run,
               "battery_request_journal": run["requests"], "save_battery_request_journal": AsyncMock(), "action_index": 0}
    params = {"schema_version": 1, "power_w": 0, "duration_seconds": 10800}
    assert await m.execute(hass, entry, "battery_output", params, context) is None and run.pop("retry_pending")
    now[0] = 1000.0 + m.HANDOVER_RETRY_SECONDS
    with pytest.raises(output.BatteryOutputError):
        await m.execute(hass, entry, "battery_output", params, context)
    assert "retry_pending" not in run
    now[0], code[0] = 1000.0, "explicit_takeover_required"
    with pytest.raises(output.BatteryOutputError):
        await m.execute(hass, entry, "battery_output", params, context)
    assert "retry_pending" not in run
    # A refusal that left a control receipt is never retried as a fresh request.
    code[0] = "battery_output_unavailable"
    control.load.return_value = {"requests": {next(iter(run["requests"])): {"phase": "rejected"}}}
    assert await m.execute(hass, entry, "battery_output", params, context) is False


# Ticket-172: automations can run "Discharge up to" through contract version 3.
UP_TO = {"action_type": "battery_output",
         "parameters": {"schema_version": 1, "power_w": 2500, "duration_seconds": 60, "output_mode": "up_to"}}


@pytest.mark.parametrize("params,valid", [
    ({"output_mode": "up_to"}, True), ({"output_mode": "fixed"}, True), ({"output_mode": "up_to", "target_soc": 30}, True),
    ({"output_mode": "maximum"}, False), ({"output_mode": "up_to", "power_w": -2500}, False),
    ({"output_mode": "up_to", "power_w": 0}, False),
])
def test_up_to_automation_action_validation(params, valid):
    action = {**UP_TO, "parameters": {**UP_TO["parameters"], **params}}
    assert (m.validate_actions([action]) is None) is valid


@pytest.mark.asyncio
async def test_up_to_automation_request_carries_the_output_mode():
    journal, calls = {}, []

    async def save():
        pass

    async def dispatch(data):
        calls.append(deepcopy(data))
        return {"success": True}

    control = SimpleNamespace(load=AsyncMock(return_value={}), read=AsyncMock(return_value={"control_revision": "a" * 64}),
                              dispatch=dispatch)
    hass = SimpleNamespace(data={"power_sync": {"entry": {"battery_output_control": control}}})
    context = {"battery_run_id": "run", "battery_run_started": time.time(), "battery_request_journal": journal,
               "save_battery_request_journal": save, "action_index": 0}
    assert await m.execute(hass, SimpleNamespace(entry_id="entry"), "battery_output", UP_TO["parameters"], context)
    assert calls[0]["output_mode"] == "up_to" and calls[0]["power_w"] == 2500
    assert await m.execute(hass, SimpleNamespace(entry_id="entry"), "battery_output", OUTPUT["parameters"],
                           {**context, "battery_run_id": "fixed-run"})
    assert "output_mode" not in calls[1]


def test_up_to_automation_needs_contract_three_and_older_clients_cannot_overwrite_it():
    from conftest import load_power_sync_function
    package = "advanced_automation_contract_test"
    load_power_sync_submodule("powerwall_local.automation_controls", package)
    validate = load_power_sync_function("_automation_battery_action_validation_error",
                                        {"__package__": package, "__name__": f"{package}.probe"})
    assert validate({"actions": [UP_TO], "battery_action_contract_version": 3}) is None
    for version in (1, 2, None):
        assert validate({"actions": [UP_TO], "battery_action_contract_version": version})
        # A version-2 client editing an automation that holds an up-to action is refused.
        assert validate({"actions": [OUTPUT], "battery_action_contract_version": version}, previous={"actions": [UP_TO]})
    assert validate({"actions": [OUTPUT], "battery_action_contract_version": 1}) is None
