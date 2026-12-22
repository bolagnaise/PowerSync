"""Regression tests for optimizer restore-path retry contracts.

Two stuck-state bugs shared the same shape — a restore that failed once was
recorded as done and never re-attempted:

* ``_release_scheduled_ev_no_discharge_mode`` cleared its active flag BEFORE
  the hardware await, so an exception/False left the flag cleared and the
  early-return made every later call a no-op (stuck 0 W discharge cap).
* The self-consumption branch of ``_execute_optimizer_action`` ignored the
  return of ``set_self_consumption_mode()`` and advanced
  ``_last_executed_action`` unconditionally, so the change-detection skipped
  the command forever after a single failure (inverter left in prior forced
  mode on brands without drift checks).

Both must keep their pending state on failure so the next cycle retries.
"""

from __future__ import annotations

import asyncio
import ast
import copy
import importlib
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

# Reuse the HA/power_sync stub scaffolding from the sibling regression file
# (pytest prepends this directory to sys.path, so the import is stable).
from test_battery_export_allowed_slots import (
    _SENTINEL,
    _STUB_MODULE_NAMES,
    _install_ha_stubs,
    _install_power_sync_stubs,
)


_ROOT = Path(__file__).resolve().parent.parent
_INIT_PATH = _ROOT / "custom_components" / "power_sync" / "__init__.py"
_BATTERY_CONTROLLER_PATH = (
    _ROOT / "custom_components" / "power_sync" / "optimization" / "battery_controller.py"
)


def _load_ast_node(node, namespace, filename):
    node = copy.deepcopy(node)
    node.returns = None
    for arg in node.args.args:
        arg.annotation = None
    exec(  # noqa: S102 - Execute the repository function under test.
        compile(
            ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
            str(filename),
            "exec",
        ),
        namespace,
    )
    return namespace[node.name]


def _foxess_service_handler_node():
    module = ast.parse(_INIT_PATH.read_text())
    setup = next(
        node
        for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    handler = next(
        node
        for node in setup.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_set_self_consumption"
    )
    foxess_branch = next(
        node
        for node in ast.walk(handler)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_foxess"
    )
    handler.body = copy.deepcopy(foxess_branch.body)
    return handler


def _fronius_service_handler_node():
    module = ast.parse(_INIT_PATH.read_text())
    setup = next(
        node
        for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    handler = next(
        node
        for node in setup.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_set_self_consumption"
    )
    fronius_branch = next(
        node
        for node in ast.walk(handler)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_fronius_reserva_sc"
    )
    handler.body = copy.deepcopy(fronius_branch.body)
    return handler


def _foxess_wrapper_method_node():
    module = ast.parse(_BATTERY_CONTROLLER_PATH.read_text())
    wrapper = next(
        node
        for node in ast.walk(module)
        if isinstance(node, ast.ClassDef)
        and node.name == "BatteryControllerWrapper"
    )
    return next(
        node
        for node in wrapper.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "set_self_consumption_mode"
    )


def _fronius_runtime(*, outcome="true", coordinator=True, user_owned_override=False):
    """Load the real Fronius service branch and wrapper with fake transport."""
    restore_calls = []
    state = {"outcome": outcome}

    async def restore_normal():
        restore_calls.append(True)
        if state["outcome"] == "exception":
            raise TimeoutError("simulated Modbus timeout")
        return state["outcome"] == "true"

    cleanup_calls = []

    def clear_self_consumption_state():
        cleanup_calls.append("clear")

    async def persist_force_mode_state():
        cleanup_calls.append("persist")

    entry_data = {}
    if coordinator:
        entry_data["fronius_reserva_coordinator"] = SimpleNamespace(
            restore_normal=restore_normal
        )
    service_hass = SimpleNamespace(data={"power_sync": {"entry": entry_data}})
    handler = _load_ast_node(
        _fronius_service_handler_node(),
        {
            "hass": service_hass,
            "entry": SimpleNamespace(entry_id="entry"),
            "DOMAIN": "power_sync",
            "user_owned_override": user_owned_override,
            "_clear_self_consumption_state": clear_self_consumption_state,
            "persist_force_mode_state": persist_force_mode_state,
            "_guarded_self_consumption_write": lambda writer: writer(),
            "_LOGGER": logging.getLogger(__name__),
            "HomeAssistantError": RuntimeError,
        },
        _INIT_PATH,
    )

    service_calls = []

    async def async_call(domain, service, data, blocking):
        service_calls.append((domain, service, data, blocking))
        return await handler(None)

    wrapper_self = SimpleNamespace(
        hass=SimpleNamespace(services=SimpleNamespace(async_call=async_call))
    )
    wrapper = _load_ast_node(
        _foxess_wrapper_method_node(),
        {
            "_LOGGER": logging.getLogger(__name__),
            "optimizer_command": lambda method: method,
            "optimizer_service_data": lambda _controller, data: data,
        },
        _BATTERY_CONTROLLER_PATH,
    )

    async def set_self_consumption_mode():
        return await wrapper(wrapper_self)

    return (
        SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode),
        entry_data,
        restore_calls,
        service_calls,
        state,
        restore_normal,
        cleanup_calls,
    )


def _foxess_runtime(*, outcome="true", coordinator=True, curtailment=False):
    """Load the real service branch and wrapper with a fake transport boundary."""
    restore_calls = []
    state = {"outcome": outcome}

    async def restore_normal():
        restore_calls.append(True)
        if state["outcome"] == "exception":
            raise TimeoutError("simulated Modbus timeout")
        return state["outcome"] == "true"

    entry_data = {}
    if coordinator:
        entry_data["foxess_coordinator"] = SimpleNamespace(
            restore_normal=restore_normal
        )
    if curtailment:
        entry_data["foxess_curtailment_state"] = "curtailed"
    service_hass = SimpleNamespace(data={"power_sync": {"entry": entry_data}})
    handler = _load_ast_node(
        _foxess_service_handler_node(),
        {
            "hass": service_hass,
            "entry": SimpleNamespace(entry_id="entry"),
            "source": "optimizer",
            "DOMAIN": "power_sync",
            "_guarded_self_consumption_write": lambda writer: writer(),
            "_LOGGER": logging.getLogger(__name__),
            "HomeAssistantError": RuntimeError,
        },
        _INIT_PATH,
    )

    service_calls = []

    async def async_call(domain, service, data, blocking):
        service_calls.append((domain, service, data, blocking))
        return await handler(None)

    wrapper_self = SimpleNamespace(
        hass=SimpleNamespace(services=SimpleNamespace(async_call=async_call))
    )
    wrapper = _load_ast_node(
        _foxess_wrapper_method_node(),
        {
            "_LOGGER": logging.getLogger(__name__),
            # This extracted method tests acknowledgement propagation. Licensing
            # admission and entry routing have their own runtime regressions.
            "optimizer_command": lambda method: method,
            "optimizer_service_data": lambda _controller, data: data,
        },
        _BATTERY_CONTROLLER_PATH,
    )

    async def set_self_consumption_mode():
        return await wrapper(wrapper_self)

    return (
        SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode),
        entry_data,
        restore_calls,
        service_calls,
        state,
    )


@pytest.fixture()
def opt_module():
    saved_modules = {
        name: sys.modules.get(name, _SENTINEL)
        for name in _STUB_MODULE_NAMES
    }
    for name in _STUB_MODULE_NAMES:
        sys.modules.pop(name, None)

    _install_ha_stubs()
    _install_power_sync_stubs()
    module = importlib.import_module("power_sync.optimization.coordinator")
    try:
        yield module
    finally:
        for name in _STUB_MODULE_NAMES:
            if saved_modules[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_modules[name]


# ---------------------------------------------------------------------------
# _release_scheduled_ev_no_discharge_mode
# ---------------------------------------------------------------------------


def _release_coordinator(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._scheduled_ev_no_discharge_active = True
    coordinator._monitoring_mode_active = lambda: False
    coordinator.energy_coordinator = None
    coordinator._executor = None
    return coordinator


def test_ev_release_exception_keeps_flag_and_retries(opt_module):
    async def _run():
        coordinator = _release_coordinator(opt_module)
        calls = []

        async def restore_no_discharge_mode():
            calls.append(True)
            if len(calls) == 1:
                raise TimeoutError("modbus timeout")
            return True

        coordinator.energy_coordinator = SimpleNamespace(
            restore_no_discharge_mode=restore_no_discharge_mode,
        )

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is False
        # Failure must keep the mode active so the next cycle re-attempts.
        assert coordinator._scheduled_ev_no_discharge_active is True

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is True
        assert coordinator._scheduled_ev_no_discharge_active is False
        # The second call must actually reach the hardware again.
        assert len(calls) == 2

    asyncio.run(_run())


def test_ev_release_false_result_keeps_flag(opt_module):
    async def _run():
        coordinator = _release_coordinator(opt_module)

        async def restore_no_discharge_mode():
            return False

        coordinator.energy_coordinator = SimpleNamespace(
            restore_no_discharge_mode=restore_no_discharge_mode,
        )

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is False
        assert coordinator._scheduled_ev_no_discharge_active is True

    asyncio.run(_run())


def test_ev_release_noop_when_inactive(opt_module):
    async def _run():
        coordinator = _release_coordinator(opt_module)
        coordinator._scheduled_ev_no_discharge_active = False

        async def restore_no_discharge_mode():  # pragma: no cover - must not run
            raise AssertionError("hardware call issued while mode inactive")

        coordinator.energy_coordinator = SimpleNamespace(
            restore_no_discharge_mode=restore_no_discharge_mode,
        )

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# _execute_optimizer_action self-consumption marker
# ---------------------------------------------------------------------------


def _execute_coordinator(opt_module, battery):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._executor = SimpleNamespace(battery_controller=battery)
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "test-entry"
    coordinator.battery_system = "solax"
    coordinator.energy_coordinator = None
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=5,
        horizon_hours=24,
    )
    coordinator._entry = SimpleNamespace(options={}, data={})
    coordinator._monitoring_mode_active = lambda: False
    coordinator._get_active_force_state = lambda: None
    coordinator._scheduled_ev_preserve_active = lambda: False
    coordinator._scheduled_ev_no_discharge_active = False
    coordinator._last_executed_action = "charge"
    coordinator._last_executed_planned_action = "charge"
    coordinator._pre_idle_backup_reserve = None
    coordinator._idle_hold_reserve = None
    return coordinator


def _self_consumption_action():
    return SimpleNamespace(
        timestamp=datetime(2026, 7, 6, 18, 0, tzinfo=timezone.utc),
        action="self_consumption",
        power_w=0.0,
        soc=0.8,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
    )


def _ev_preserve_refresh_coordinator(opt_module, *, failure=False):
    """Exercise the real command routing with a fake FoxESS adapter."""
    calls = []

    async def hold():
        calls.append("hold")
        return not failure

    async def restore():
        calls.append("restore")
        return True

    async def self_consumption():
        return True

    coordinator = _execute_coordinator(
        opt_module, SimpleNamespace(set_self_consumption_mode=self_consumption)
    )
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = SimpleNamespace(
        set_no_discharge_mode=hold, restore_no_discharge_mode=restore
    )
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_action = "self_consumption"
    coordinator._last_executed_planned_action = "self_consumption"
    intent = {"active": False}
    coordinator._scheduled_ev_preserve_active = lambda: intent["active"]
    coordinator._get_current_action = _self_consumption_action
    coordinator._seconds_until_initial_optimization_allowed = lambda: 0
    coordinator.hass.async_create_background_task = (
        lambda coro, name: asyncio.create_task(coro, name=name)
    )
    coordinator.get_api_data = lambda: {}
    coordinator.async_set_updated_data = lambda data: None
    return coordinator, intent, calls


def test_ev_preserve_refresh_handles_repeated_price_stop_restart(opt_module):
    """Each new accepted session holds the battery without a five-minute tick."""
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        for active in (True, False, True, False, True):
            intent["active"] = active
            coordinator.request_ev_preservation_refresh()
            await coordinator._ev_preserve_refresh_task
            assert coordinator._scheduled_ev_no_discharge_active is active
        assert calls == ["hold", "restore", "hold", "restore", "hold"]
        assert coordinator._last_executed_action == "no_discharge"

    asyncio.run(run())


def test_ev_preserve_refresh_leaves_zero_watt_idle_hold_alone(opt_module):
    """Ticket 480: the 0 W idle hold already does what the request asks for."""
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        executed = []

        async def execute(action, execution_trigger=None):
            executed.append(execution_trigger)

        coordinator._execute_optimizer_action = execute
        holding = {"active": True}
        coordinator._optimizer_idle_zero_hold_continues = (
            lambda action, runtime_action: holding["active"]
        )
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert executed == []
        holding["active"] = False
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert executed == ["ev_preservation"]

    asyncio.run(run())


def test_ev_preserve_refresh_coalesces_and_rechecks_after_solve(opt_module):
    """Waiting work uses the latest intent and shares the hardware lock."""
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        await coordinator._optimization_lock.acquire()
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        assert calls == []
        intent["active"] = False
        coordinator.request_ev_preservation_refresh()
        assert coordinator._ev_preserve_refresh_task is task
        coordinator._optimization_lock.release()
        await task
        assert calls == []

        await coordinator._execute_lock.acquire()
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        assert calls == []
        coordinator.request_ev_preservation_refresh()
        coordinator._execute_lock.release()
        await task
        assert calls == ["hold"]

    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["disabled", "monitoring", "manual_force"])
def test_ev_preserve_refresh_respects_control_blockers(opt_module, blocker):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        intent["active"] = True
        if blocker == "disabled":
            coordinator._enabled = False
        elif blocker == "monitoring":
            coordinator._monitoring_mode_active = lambda: True
        else:
            coordinator._get_active_force_state = lambda: {
                "active": True, "source": "manual", "mode": "charge",
            }
        coordinator.request_ev_preservation_refresh()
        task = getattr(coordinator, "_ev_preserve_refresh_task", None)
        if task:
            await task
        assert calls == []
        assert coordinator._scheduled_ev_no_discharge_active is False

    asyncio.run(run())


def test_ev_preserve_refresh_failure_remains_retryable(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(
            opt_module, failure=True
        )
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert calls == ["hold"]
        assert coordinator._scheduled_ev_no_discharge_active is False
        assert coordinator._last_executed_action == "self_consumption"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == ["hold", "hold"]

    asyncio.run(run())


def test_ev_preserve_refresh_waits_for_startup_restore(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        restoring = asyncio.Event()

        async def restore_startup():
            await restoring.wait()

        coordinator._deferred_restore_task = asyncio.create_task(restore_startup())
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        assert calls == []
        restoring.set()
        await task
        assert calls == ["hold"]

    asyncio.run(run())


def test_ev_preserve_refresh_skips_hold_already_applied_by_solve(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        await coordinator._optimization_lock.acquire()
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        await coordinator._execute_optimizer_action(_self_consumption_action())
        coordinator._optimization_lock.release()
        await task
        assert calls == ["hold"]

    asyncio.run(run())


def test_ev_preserve_refresh_does_not_reissue_battery_charge(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        action = _self_consumption_action()
        action.action = "charge"
        coordinator._get_current_action = lambda: action
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert calls == []

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["false", "exception"])
@pytest.mark.parametrize("previous_action", ["charge", "self_consumption"])
def test_failed_foxess_ev_preserve_keeps_action_and_retries(
    opt_module, failure, previous_action
):
    """A rejected hold must not become the displayed executed action."""
    async def _run():
        calls = []

        async def set_no_discharge_mode():
            calls.append(True)
            if len(calls) == 1:
                if failure == "exception":
                    raise TimeoutError("simulated FoxESS Modbus timeout")
                return False
            return True

        coordinator = _execute_coordinator(opt_module, SimpleNamespace())
        coordinator.battery_system = "foxess"
        coordinator.energy_coordinator = SimpleNamespace(
            set_no_discharge_mode=set_no_discharge_mode
        )
        coordinator._scheduled_ev_preserve_active = lambda: True
        coordinator._last_executed_action = previous_action
        coordinator._last_executed_planned_action = previous_action

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]
        assert coordinator._scheduled_ev_no_discharge_active is False
        assert coordinator._last_executed_action == previous_action
        assert coordinator._last_executed_planned_action == previous_action

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True, True]
        assert coordinator._scheduled_ev_no_discharge_active is True
        assert coordinator._last_executed_action == "no_discharge"
        assert coordinator._last_executed_planned_action == "self_consumption"

        # An accepted hold remains active without a duplicate hardware write.
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True, True]

    asyncio.run(_run())


def test_failed_self_consumption_restore_keeps_marker_and_retries(opt_module):
    async def _run():
        calls = []

        async def set_self_consumption_mode():
            calls.append(True)
            # First attempt fails (base BatteryController returns False
            # instead of raising), second succeeds.
            return len(calls) > 1

        battery = SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode)
        coordinator = _execute_coordinator(opt_module, battery)

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]
        # Failure must not advance the marker — that masked the failure and
        # the change-detection then skipped the command forever.
        assert coordinator._last_executed_action == "charge"

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(calls) == 2
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


@pytest.mark.parametrize('pending', [True, False])
def test_cancelled_force_retains_retry_state_and_distinguishes_settling(opt_module, caplog, pending):
    from unittest.mock import AsyncMock
    battery = SimpleNamespace(restore_normal=AsyncMock(return_value=False),
                              restore_pending=pending,
                              set_self_consumption_mode=AsyncMock(return_value=True))
    coordinator = _execute_coordinator(opt_module, battery)
    state = {'active': True, 'source': 'optimizer', 'type': 'discharge',
             'scope': 'optimizer', 'power_w': 20000}
    coordinator._optimizer_force_state = dict(state)
    coordinator._get_active_force_state = lambda: dict(state)
    coordinator._optimizer_force_discharge_commitment_remaining = lambda *_: None
    caplog.set_level(logging.INFO, logger=opt_module.__name__)
    asyncio.run(coordinator._execute_optimizer_action(_self_consumption_action()))
    battery.restore_normal.assert_awaited_once()
    battery.set_self_consumption_mode.assert_not_called()
    assert coordinator._optimizer_force_state == state
    assert coordinator._last_executed_action == 'charge'
    if pending:
        assert 'Physical settling after canceling force discharge is pending' in caplog.text
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    else:
        assert 'Restore after canceling force discharge failed' in caplog.text
        assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_successful_self_consumption_restore_advances_marker(opt_module):
    async def _run():
        calls = []

        async def set_self_consumption_mode():
            calls.append(True)
            return True

        battery = SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode)
        coordinator = _execute_coordinator(opt_module, battery)

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]
        assert coordinator._last_executed_action == "self_consumption"

        # Marker recorded — the redundant-call dedup must now hold.
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]

    asyncio.run(_run())


@pytest.mark.parametrize("demand_starts", [False, True])
def test_negative_import_uses_native_hold_and_releases_it_when_protection_starts(opt_module, demand_starts):
    from unittest.mock import AsyncMock

    async def run():
        battery = SimpleNamespace(set_self_consumption_mode=AsyncMock(return_value=True))
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "foxess"
        coordinator._config.disable_idle_enabled = True
        coordinator._get_battery_state = AsyncMock(return_value=(0.80, 10000))
        apply_hold = AsyncMock(side_effect=[False, True])
        restore_hold = AsyncMock(return_value=True)
        coordinator.energy_coordinator = SimpleNamespace(
            set_backup_mode=apply_hold, restore_work_mode_from_idle=restore_hold,
        )
        confirmed = True
        production = SimpleNamespace(
            optimizer_stop_active=lambda: confirmed,
            can_stop_for_optimizer=lambda: confirmed,
        )
        coordinator.hass.data = {"power_sync": {"test-entry": {"solar_production_runtime": production}}}
        action = _self_consumption_action()
        action.action = "idle"
        action.reason = "negative_import_grid_only"

        await coordinator._execute_optimizer_action(action)
        assert coordinator._last_executed_action == "charge"
        await coordinator._execute_optimizer_action(action)
        assert coordinator._last_executed_action == "idle"
        assert apply_hold.await_count == 2

        if demand_starts:
            # A stale solar readback must not keep battery discharge held.
            coordinator._is_in_demand_window = lambda: True
        else:
            confirmed = False
        await coordinator._execute_optimizer_action(action)
        restore_hold.assert_awaited_once()
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(run())


@pytest.mark.parametrize("owner", ["optimizer", "user"])
def test_demand_window_cancels_only_optimizer_owned_grid_charge(opt_module, owner):
    from unittest.mock import AsyncMock

    battery = SimpleNamespace(
        restore_normal=AsyncMock(return_value=True),
        set_self_consumption_mode=AsyncMock(return_value=True),
        force_charge=AsyncMock(return_value=True),
    )
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator._is_in_demand_window = lambda: True
    force = {"active": True, "type": "charge", "source": owner, "scope": owner, "power_w": 5000}
    coordinator._optimizer_force_state = force if owner == "optimizer" else None
    coordinator._get_active_force_state = lambda: force
    action = _self_consumption_action()
    action.action = "charge"
    action.power_w = 5000

    asyncio.run(coordinator._execute_optimizer_action(action))

    battery.force_charge.assert_not_awaited()
    if owner == "optimizer":
        battery.restore_normal.assert_awaited_once()
        assert coordinator._optimizer_force_state["active"] is False
        assert coordinator._last_executed_action == "self_consumption"
    else:
        battery.restore_normal.assert_not_awaited()


@pytest.mark.parametrize("source", ["optimizer", "user"])
@pytest.mark.parametrize("planned_action", ["charge", "export"])
def test_degraded_plan_restores_optimizer_force_and_respects_manual_force(
    opt_module, source, planned_action,
):
    from unittest.mock import AsyncMock

    battery = SimpleNamespace(
        restore_normal=AsyncMock(return_value=True),
        set_self_consumption_mode=AsyncMock(return_value=True),
        force_charge=AsyncMock(return_value=True),
        force_discharge=AsyncMock(return_value=True),
    )
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator._last_optimizer_result = SimpleNamespace(degraded=True)
    coordinator.price_coordinator = type("OctopusPriceCoordinator", (), {
        "last_update_success": False,
        "data": {"revision": "new"},
    })()
    coordinator._octopus_schedule_revision = "old"
    state = {
        "active": True, "source": source, "type": "discharge",
        "scope": source, "power_w": 12000,
    }
    coordinator._optimizer_force_state = dict(state) if source == "optimizer" else None
    coordinator._get_active_force_state = lambda: state
    coordinator._optimizer_force_discharge_commitment_remaining = lambda *_: None
    action = _self_consumption_action()
    action.action = planned_action
    action.power_w = 12600.0

    asyncio.run(coordinator._execute_optimizer_action(action))

    battery.force_charge.assert_not_awaited()
    battery.force_discharge.assert_not_awaited()
    if source == "optimizer":
        battery.restore_normal.assert_awaited_once()
        assert coordinator._last_executed_action == "self_consumption"
    else:
        battery.restore_normal.assert_not_awaited()
        battery.set_self_consumption_mode.assert_not_awaited()


@pytest.mark.parametrize("failure", ["false", "exception"])
def test_foxess_service_failure_reaches_optimizer_retry(opt_module, failure):
    """A FoxESS restore failure must cross service and wrapper boundaries."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, state = _foxess_runtime(
            outcome=failure
        )
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "foxess"

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 1
        assert len(restore_calls) == 1
        assert coordinator._last_executed_action == "charge"

        state["outcome"] = "true"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 2
        assert len(restore_calls) == 2
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


@pytest.mark.parametrize("outcome", ["false", "exception"])
def test_foxess_service_failure_returns_false_from_wrapper(outcome):
    """The wrapper must not acknowledge an unconfirmed FoxESS restore."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state = _foxess_runtime(
            outcome=outcome
        )
        assert await battery.set_self_consumption_mode() is False
        assert len(service_calls) == 1
        assert len(restore_calls) == 1

    asyncio.run(_run())


def test_foxess_missing_coordinator_is_not_acknowledged():
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state = _foxess_runtime(
            coordinator=False
        )
        assert await battery.set_self_consumption_mode() is False
        assert len(service_calls) == 1
        assert restore_calls == []

    asyncio.run(_run())


@pytest.mark.parametrize("failure", ["false", "exception"])
def test_fronius_service_failure_reaches_optimizer_retry(opt_module, failure):
    """A Fronius restore failure must cross service and wrapper boundaries."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, state, _restore_normal, _cleanup_calls = (
            _fronius_runtime(outcome=failure)
        )
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "fronius_reserva"

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 1
        assert len(restore_calls) == 1
        assert coordinator._last_executed_action == "charge"

        state["outcome"] = "true"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 2
        assert len(restore_calls) == 2
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


def test_fronius_missing_coordinator_reaches_optimizer_retry(opt_module):
    async def _run():
        battery, entry_data, restore_calls, service_calls, _state, restore_normal, _cleanup_calls = (
            _fronius_runtime(coordinator=False)
        )
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "fronius_reserva"

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 1
        assert restore_calls == []
        assert coordinator._last_executed_action == "charge"

        entry_data["fronius_reserva_coordinator"] = SimpleNamespace(
            restore_normal=restore_normal
        )
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 2
        assert len(restore_calls) == 1
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


@pytest.mark.parametrize("outcome", ["false", "exception"])
def test_fronius_service_failure_returns_false_from_wrapper(outcome):
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state, _restore_normal, _cleanup_calls = (
            _fronius_runtime(outcome=outcome)
        )
        assert await battery.set_self_consumption_mode() is False
        assert len(service_calls) == 1
        assert len(restore_calls) == 1

    asyncio.run(_run())


def test_fronius_missing_coordinator_is_not_acknowledged():
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state, _restore_normal, _cleanup_calls = (
            _fronius_runtime(coordinator=False)
        )
        assert await battery.set_self_consumption_mode() is False
        assert len(service_calls) == 1
        assert restore_calls == []

    asyncio.run(_run())


def test_fronius_manual_failure_clears_self_consumption_state():
    async def _run():
        battery, _entry_data, _restore_calls, _service_calls, _state, _restore_normal, cleanup_calls = (
            _fronius_runtime(outcome="false", user_owned_override=True)
        )
        assert await battery.set_self_consumption_mode() is False
        assert cleanup_calls == ["clear", "persist"]

    asyncio.run(_run())


def test_foxess_optimizer_curtailment_ownership_blocks_restore():
    """Optimizer-owned curtailment remains an explicit no-write boundary."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state = _foxess_runtime(
            curtailment=True
        )
        assert await battery.set_self_consumption_mode() is True
        assert len(service_calls) == 1
        assert restore_calls == []

    asyncio.run(_run())


def test_calibration_holds_active_optimizer_force_without_hardware_refresh(opt_module):
    """An expiring optimizer force must not refresh while calibration is active."""
    async def _run():
        calls = []

        async def force_charge(**kwargs):
            calls.append(kwargs)
            return True

        battery = SimpleNamespace(force_charge=force_charge)
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.hass.data = {
            "power_sync": {"test-entry": {"calibration_suspected": True}}
        }
        coordinator._get_active_force_state = lambda: {
            "active": True, "source": "optimizer", "type": "charge"
        }

        await coordinator._execute_optimizer_action(
            SimpleNamespace(
                timestamp=datetime(2026, 7, 6, 18, 0, tzinfo=timezone.utc),
                action="charge", power_w=20_000.0, soc=0.8,
                battery_charge_w=20_000.0, battery_discharge_w=0.0,
            )
        )

        assert calls == []

    asyncio.run(_run())


def test_monitoring_action_events_distinguish_plan_from_runtime_target(opt_module):
    from unittest.mock import Mock
    battery = SimpleNamespace(set_self_consumption_mode=Mock())
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator.hass.bus = SimpleNamespace(async_fire=Mock())
    coordinator._monitoring_mode_active = lambda: True
    action = _self_consumption_action()
    asyncio.run(coordinator._execute_optimizer_action(action))
    calls = coordinator.hass.bus.async_fire.call_args_list
    assert [c.args[1]["status"] for c in calls] == ["evaluating", "monitoring"]
    assert all(c.args[1]["physical_confirmation"] is False for c in calls)
    assert calls[-1].args[1]["effective_action"] == "self_consumption"
    battery.set_self_consumption_mode.assert_not_called()


@pytest.mark.parametrize("failed_reapply", [False, True])
def test_goodwe_ev_preserve_reapplies_after_charge_mode(opt_module, failed_reapply):
    """A charge action replaces conserve; the next preserve action must reapply it."""
    async def run():
        calls = []
        mode = {"value": "auto"}

        async def hold():
            calls.append("conserve")
            if failed_reapply and len(calls) == 2:
                return False
            mode["value"] = "conserve"
            return True

        coordinator, intent, _ = _ev_preserve_refresh_coordinator(opt_module)
        coordinator.battery_system = "goodwe"
        coordinator.energy_coordinator = SimpleNamespace(set_backup_mode=hold)
        async def battery_state():
            return 0.98, 49.0
        coordinator._get_battery_state = battery_state
        intent["active"] = True
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == ["conserve"]
        assert coordinator._last_executed_action == "no_discharge"
        # An accepted GoodWe charge command replaces conserve with charge_pv.
        mode["value"] = "charge_pv"
        coordinator._last_executed_action = "charge"
        coordinator._last_executed_planned_action = "charge"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        if failed_reapply:
            assert mode["value"] == "charge_pv"
            assert coordinator._last_executed_action == "charge"
            await coordinator._execute_optimizer_action(_self_consumption_action())
        assert mode["value"] == "conserve"
        assert coordinator._last_executed_action == "no_discharge"
        assert len(calls) == (3 if failed_reapply else 2)
        # Stable preservation still avoids duplicate commands.
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(calls) == (3 if failed_reapply else 2)

    asyncio.run(run())


@pytest.mark.parametrize("force_active", [False, True])
def test_tesla_ev_preserve_refresh_after_unaccepted_charge_plan(opt_module, force_active):
    """A planned charge without an accepted force must not suppress the hold."""
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        coordinator.battery_system = "tesla"
        action = _self_consumption_action()
        action.action = "charge"
        coordinator._get_current_action = lambda: action
        coordinator._get_active_force_state = lambda: {
            "active": force_active, "source": "optimizer", "type": "charge",
        }

        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task

        assert calls == ([] if force_active else ["hold"])
        assert coordinator._last_executed_action == (
            "self_consumption" if force_active else "no_discharge"
        )
        assert action.action == "charge"

    asyncio.run(run())


def test_tesla_idle_retains_reserve_when_tariff_charge_lacks_ev_headroom(opt_module):
    """A known tariff admission refusal must not release a live IDLE hold."""
    from unittest.mock import AsyncMock
    from test_powerwall_battery_dispatch import call, load_routing

    async def run():
        routing, _, _, _ = load_routing(tesla_control_method="tariff")
        budget_module = importlib.import_module("power_sync.native_rate_budget")
        budget = budget_module.SharedRateBudget(SimpleNamespace(async_load=AsyncMock(return_value=None)))
        site = budget_module.site_identity(routing["entry"])
        budget.armed_sites.add(site)
        routing["site_identity"] = budget_module.site_identity
        routing["RUNTIME_KEY"] = budget_module.RUNTIME_KEY
        routing["hass"].data[budget_module.RUNTIME_KEY] = budget

        async def force_charge(**kwargs):
            try:
                await routing["_prepare_cloud_tariff_control"]("charge", call(**kwargs))
            except RuntimeError as err:
                assert "shared EV headroom" in str(err)
                return False
            pytest.fail("Tariff charge must be refused for the armed site")

        battery = SimpleNamespace(set_backup_reserve=AsyncMock(return_value=True),
                                  force_charge=AsyncMock(side_effect=force_charge))
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "tesla"
        coordinator.hass = routing["hass"]
        coordinator._entry = routing["entry"]
        coordinator._last_executed_action = "idle"
        coordinator._pre_idle_backup_reserve = 5
        coordinator._idle_hold_reserve = 41
        coordinator._powerwall_service_power = lambda *_: 0
        coordinator._cloud_tariff_charge_headroom_blocked = routing["_cloud_tariff_charge_headroom_blocked"]
        coordinator._grid_charge_soc_cap_reached = AsyncMock(return_value=(False, 0.41, 1.0))
        coordinator._tesla_force_charge_should_yield_to_live_solar = lambda _: False
        coordinator._supports_target_charge_power = lambda: True
        coordinator._minutes_to_demand_start = lambda: None
        coordinator._is_in_demand_window = lambda: False
        action = _self_consumption_action()
        action.action = "charge"
        action.power_w = 3330

        await coordinator._execute_optimizer_action(action)

        battery.set_backup_reserve.assert_not_awaited()
        battery.force_charge.assert_not_awaited()
        assert coordinator._idle_hold_reserve == 41
        assert coordinator._last_executed_action == "idle"

    asyncio.run(run())


@pytest.mark.parametrize("flag", ["calibration_suspected", "calibration_export_refused"])
def test_calibration_releases_refused_optimizer_force_discharge(opt_module, flag):
    """Tesla refuses a forced export during calibration and imports instead.

    Owner site 2026-11-27: the native force discharge held the battery while
    the house imported at peak. The optimiser must not keep that force alive;
    it restores normal self-consumption, which the gateway still follows.
    """
    async def _run():
        calls = []

        async def force_discharge(**kwargs):
            calls.append(("force_discharge", kwargs))
            return True

        async def restore_normal():
            calls.append(("restore_normal", None))
            return True

        battery = SimpleNamespace(
            force_discharge=force_discharge, restore_normal=restore_normal,
            set_self_consumption_mode=restore_normal,
        )
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "tesla"
        coordinator.hass.data = {"power_sync": {"test-entry": {flag: True}}}
        coordinator._get_active_force_state = lambda: {
            "active": True, "source": "optimizer", "type": "discharge",
            "scope": "external",
        }
        coordinator._force_state_clearer = lambda: calls.append(("clear", None))
        coordinator._last_executed_action = "export"
        coordinator._last_executed_planned_action = "export"

        await coordinator._execute_optimizer_action(
            SimpleNamespace(
                timestamp=datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc),
                action="export", power_w=10_000.0, soc=0.77,
                battery_charge_w=0.0, battery_discharge_w=10_000.0,
            )
        )

        assert not [c for c in calls if c[0] == "force_discharge"]
        assert ("restore_normal", None) in calls

    asyncio.run(_run())


@pytest.mark.parametrize("flag", ["calibration_suspected", "calibration_export_refused"])
def test_calibration_blocks_planned_battery_export(opt_module, flag):
    """Plans stay self-consumption while Tesla calibration refuses export."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.entry_id = "test-entry"
    coordinator.hass = SimpleNamespace(data={"power_sync": {"test-entry": {flag: True}}})
    assert coordinator._battery_export_allowed_slots(6, [5.0] * 6) == [False] * 6
    assert coordinator._priority_export_slots_for_run(6, [5.0] * 6) == [False] * 6



def _managed_ev_refusal_coordinator(opt_module, *, reason="managed_ev_charging"):
    """Tesla charge refused because PowerSync charges a car on the same site."""
    from unittest.mock import AsyncMock

    failure = {"value": None}

    async def force_charge(**_kwargs):
        if reason is not None:
            failure["value"] = {
                "command": "force_charge",
                "reason": reason,
                "message": "Native Powerwall control did not start: managed_ev_ownership_present",
            }
            return False
        failure["value"] = None
        return True

    battery = SimpleNamespace(
        force_charge=AsyncMock(side_effect=force_charge),
        set_tesla_idle_hold=AsyncMock(return_value=True),
        set_backup_reserve=AsyncMock(return_value=True),
        restore_normal=AsyncMock(return_value=True),
        recent_command_failure=lambda: failure["value"],
    )
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator.battery_system = "tesla"
    coordinator._last_executed_action = "self_consumption"
    coordinator._last_executed_planned_action = "self_consumption"
    coordinator._startup_backup_reserve = 20
    coordinator._get_battery_state = AsyncMock(return_value=(0.63, None))
    coordinator._powerwall_service_power = lambda *_: 0
    coordinator._grid_charge_soc_cap_reached = AsyncMock(return_value=(False, 0.63, 1.0))
    coordinator._tesla_force_charge_should_yield_to_live_solar = lambda _: False
    coordinator._mains_limit_blocks_grid_charge = lambda _: False
    coordinator._supports_target_charge_power = lambda: True
    coordinator._minutes_to_demand_start = lambda: None
    coordinator._is_in_demand_window = lambda: False
    action = _self_consumption_action()
    action.action = "charge"
    action.power_w = 5000
    return coordinator, battery, failure, action


def test_tesla_charge_refused_for_managed_ev_holds_battery(opt_module):
    """Ticket 223: a refused charge must not leave the battery feeding the car.

    In a 0c window Smart Schedule owned the car and native Max charge was
    refused (managed_ev_ownership_present). The old marker kept the Powerwall
    in self-consumption, so it discharged into the car.
    """
    async def run():
        coordinator, battery, failure, action = _managed_ev_refusal_coordinator(opt_module)

        await coordinator._execute_optimizer_action(action)

        battery.force_charge.assert_awaited_once()
        battery.set_tesla_idle_hold.assert_awaited_once_with(63)
        assert coordinator._last_executed_action == "idle"
        assert coordinator._last_executed_planned_action == "charge"
        assert coordinator._pre_idle_backup_reserve == 20

        # While the refusal is recent the hold stays: no reserve restore, no
        # retry that would let the battery feed the car in between.
        await coordinator._execute_optimizer_action(action)
        battery.force_charge.assert_awaited_once()
        battery.set_backup_reserve.assert_not_awaited()
        battery.set_tesla_idle_hold.assert_awaited_once()
        assert coordinator._last_executed_action == "idle"

        # Once the refusal is no longer recent (the car stopped), the next
        # cycle leaves the hold and the charge goes ahead.
        failure["value"] = None
        battery.force_charge.side_effect = None
        battery.force_charge.return_value = True
        coordinator._restore_pre_idle_backup_reserve = AsyncMock(return_value=True)
        await coordinator._execute_optimizer_action(action)
        coordinator._restore_pre_idle_backup_reserve.assert_awaited_once()
        assert battery.force_charge.await_count == 2
        assert coordinator._last_executed_action == "charge"
        assert coordinator._managed_ev_refusal_hold is False

    from unittest.mock import AsyncMock
    asyncio.run(run())


@pytest.mark.parametrize("reason", ["gateway_unreachable", "command_failed", "no_grid_import_headroom"])
def test_tesla_charge_refused_for_other_reasons_charges_with_a_full_reserve(opt_module, reason):
    """Owner's choice (2026-12-22): a refused force charge falls back to a
    100% backup reserve so the battery charges instead of feeding the cars.

    Live 22 Dec 10:07-10:20: every local force charge was refused ("No grid
    import headroom") and the Powerwall drained to 1% into TESSY. Before, the
    marker kept the battery in self-consumption.
    """
    from unittest.mock import AsyncMock

    async def run():
        coordinator, battery, failure, action = _managed_ev_refusal_coordinator(
            opt_module, reason=reason
        )
        coordinator._monitoring_mode_active = lambda: False

        await coordinator._execute_optimizer_action(action)

        battery.set_tesla_idle_hold.assert_not_awaited()
        battery.set_backup_reserve.assert_awaited_once_with(100)
        assert coordinator._last_executed_action == "idle"
        assert coordinator._last_executed_planned_action == "charge"
        assert coordinator._pre_idle_backup_reserve == 20
        assert coordinator._idle_hold_reserve == 100

        # Inside the retry window the reserve charge is left alone.
        await coordinator._execute_optimizer_action(action)
        battery.force_charge.assert_awaited_once()
        battery.set_backup_reserve.assert_awaited_once()
        assert coordinator._last_executed_action == "idle"

        # After it, the force charge is retried once; when it is admitted the
        # user's reserve is restored and the hold ends.
        coordinator._charge_refusal_reserve_hold -= (
            opt_module.CHARGE_REFUSAL_RESERVE_RETRY_SECONDS + 1
        )
        failure["value"] = None
        battery.force_charge.side_effect = None
        battery.force_charge.return_value = True
        coordinator._restore_pre_idle_backup_reserve = AsyncMock(return_value=True)
        await coordinator._execute_optimizer_action(action)
        coordinator._restore_pre_idle_backup_reserve.assert_awaited_once()
        assert battery.force_charge.await_count == 2
        assert coordinator._last_executed_action == "charge"
        assert coordinator._charge_refusal_reserve_hold is None

    asyncio.run(run())


def test_full_reserve_fallback_restores_when_the_charge_slot_ends(opt_module):
    from unittest.mock import AsyncMock

    async def run():
        coordinator, battery, _, action = _managed_ev_refusal_coordinator(
            opt_module, reason="command_failed"
        )
        coordinator._monitoring_mode_active = lambda: False
        await coordinator._execute_optimizer_action(action)
        assert coordinator._last_executed_action == "idle"

        coordinator._restore_pre_idle_backup_reserve = AsyncMock(return_value=True)
        await coordinator._execute_optimizer_action(_self_consumption_action())
        coordinator._restore_pre_idle_backup_reserve.assert_awaited_once()
        assert coordinator._charge_refusal_reserve_hold is None
        assert coordinator._last_executed_action != "idle"

    asyncio.run(run())


@pytest.mark.parametrize("block", [None, "blackout", "soc_cap", "cap_check_error"])
def test_full_reserve_fallback_obeys_blackout_and_soc_cap(opt_module, block):
    """The reserve charge is grid charging: a blackout or SOC cap ends it."""
    from unittest.mock import AsyncMock

    async def run():
        coordinator, battery, _, action = _managed_ev_refusal_coordinator(
            opt_module, reason="command_failed"
        )
        coordinator._monitoring_mode_active = lambda: False
        await coordinator._execute_optimizer_action(action)
        assert coordinator._charge_refusal_reserve_hold is not None

        coordinator._grid_charge_blackout_active_now = lambda: block == "blackout"

        async def cap(_action=None):
            if block == "cap_check_error":
                raise RuntimeError("soc unavailable")
            return (block == "soc_cap", 0.9, 0.9)

        coordinator._grid_charge_soc_cap_reached = cap
        coordinator._restore_pre_idle_backup_reserve = AsyncMock(return_value=True)
        await coordinator._execute_optimizer_action(action)
        if block is None:
            coordinator._restore_pre_idle_backup_reserve.assert_not_awaited()
            assert coordinator._charge_refusal_reserve_hold is not None
            assert coordinator._last_executed_action == "idle"
        else:
            coordinator._restore_pre_idle_backup_reserve.assert_awaited()
            assert coordinator._charge_refusal_reserve_hold is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "demand, expected",
    [(None, True), (60, True), (16, False), (5, False), ("in_window", False), ("error", False)],
)
def test_full_reserve_fallback_stays_clear_of_demand_windows(opt_module, demand, expected):
    """A reserve write has no restore deadline, so it never runs into demand."""

    async def run():
        coordinator, battery, _, action = _managed_ev_refusal_coordinator(
            opt_module, reason="command_failed"
        )
        coordinator._monitoring_mode_active = lambda: False
        coordinator._is_in_demand_window = lambda: demand == "in_window"

        def mins():
            if demand == "error":
                raise RuntimeError("tariff unavailable")
            return 0 if demand == "in_window" else demand

        coordinator._minutes_to_demand_start = mins
        assert await coordinator._hold_reserve_after_charge_refusal(battery, action) is expected
        if not expected:
            battery.set_backup_reserve.assert_not_awaited()

        # A running fallback also ends once demand comes within reach.
        coordinator._grid_charge_blackout_active_now = lambda: False

        async def cap(_action=None):
            return (False, 0.5, 1.0)

        coordinator._grid_charge_soc_cap_reached = cap
        assert await coordinator._charge_refusal_reserve_hold_permitted(action) is expected

    asyncio.run(run())


def test_planned_idle_ends_the_reserve_fallback_retry_wait(opt_module):
    """IDLE replaces the reserve charge, so a new charge must not be held back."""
    async def run():
        coordinator, battery, _, action = _managed_ev_refusal_coordinator(
            opt_module, reason="command_failed"
        )
        coordinator._monitoring_mode_active = lambda: False
        await coordinator._execute_optimizer_action(action)
        assert coordinator._charge_refusal_reserve_hold is not None

        idle = _self_consumption_action()
        idle.action = "idle"
        await coordinator._execute_optimizer_action(idle)
        assert coordinator._charge_refusal_reserve_hold is None
        assert coordinator._charge_refusal_reserve_hold_continues() is False

    asyncio.run(run())


@pytest.mark.parametrize("case", ["monitoring", "unknown_reserve", "user_reserve_full", "reserve_unconfirmed", "not_tesla"])
def test_full_reserve_fallback_is_skipped_when_it_cannot_be_safely_restored(opt_module, case):
    async def run():
        coordinator, battery, _, action = _managed_ev_refusal_coordinator(
            opt_module, reason="command_failed"
        )
        coordinator._monitoring_mode_active = lambda: case == "monitoring"
        if case == "unknown_reserve":
            coordinator._startup_backup_reserve = None
            coordinator._configured_startup_backup_reserve = lambda: (None, "none")
        if case == "user_reserve_full":
            coordinator._startup_backup_reserve = 100
        if case == "reserve_unconfirmed":
            battery.set_backup_reserve.return_value = False
        if case == "not_tesla":
            coordinator.battery_system = "sigenergy"
        assert await coordinator._hold_reserve_after_charge_refusal(battery, action) is False
        assert coordinator._last_executed_action == "self_consumption"
        assert getattr(coordinator, "_charge_refusal_reserve_hold", None) is None

    asyncio.run(run())


def test_non_tesla_charge_refusal_does_not_use_tesla_hold(opt_module):
    async def run():
        coordinator, battery, _, action = _managed_ev_refusal_coordinator(opt_module)
        coordinator.battery_system = "sigenergy"
        assert await coordinator._hold_after_managed_ev_charge_refusal(battery, action) is False
        battery.set_tesla_idle_hold.assert_not_awaited()

    asyncio.run(run())


def test_managed_ev_refusal_message_is_classified():
    module = importlib.import_module("power_sync.optimization.battery_controller")
    assert module.classify_command_failure(
        "Native Powerwall control did not start: managed_ev_ownership_present"
    ) == "managed_ev_charging"


def test_tesla_refusal_hold_then_planned_ev_grid_hold_keeps_one_no_discharge_hold(opt_module):
    """A managed-EV refusal hold and a planned EV grid hold share one hold.

    Ticket 223's refusal hold and ticket 477's planned ``ev_grid_battery_hold``
    IDLE both use the no-discharge hold. When a planned EV hold follows a
    refusal, the hold must stay in place (no reserve restore in between) and
    the refusal guard must keep blocking a charge retry while the refusal is
    recent. Leaving IDLE releases the hold once and clears both owners.
    """
    from unittest.mock import AsyncMock

    async def run():
        coordinator, battery, failure, action = _managed_ev_refusal_coordinator(opt_module)
        hold_reason = opt_module.EV_GRID_BATTERY_HOLD_REASON

        await coordinator._execute_optimizer_action(action)
        assert coordinator._last_executed_action == "idle"
        assert coordinator._managed_ev_refusal_hold is True
        assert getattr(coordinator, "_idle_ev_grid_hold_applied", False) is False

        ev_hold = _self_consumption_action()
        ev_hold.action = "idle"
        ev_hold.power_w = 0
        ev_hold.reason = hold_reason
        # The boundary dedup must not skip the planned EV hold as "same idle".
        assert coordinator._idle_hold_kind_changed(ev_hold, "idle") is True

        await coordinator._execute_optimizer_action(ev_hold)
        assert coordinator._last_executed_action == "idle"
        assert coordinator._idle_ev_grid_hold_applied is True
        battery.set_backup_reserve.assert_not_awaited()
        assert battery.set_tesla_idle_hold.await_count == 2
        assert all(c.args == (63,) for c in battery.set_tesla_idle_hold.await_args_list)

        # Charge planned again while the refusal is still recent: stay held.
        await coordinator._execute_optimizer_action(action)
        battery.force_charge.assert_awaited_once()
        battery.set_backup_reserve.assert_not_awaited()
        assert coordinator._last_executed_action == "idle"

        # Refusal no longer recent: leave the hold once, clear both owners.
        failure["value"] = None
        battery.force_charge.side_effect = None
        battery.force_charge.return_value = True
        coordinator._restore_pre_idle_backup_reserve = AsyncMock(return_value=True)
        await coordinator._execute_optimizer_action(action)
        coordinator._restore_pre_idle_backup_reserve.assert_awaited_once()
        assert coordinator._last_executed_action == "charge"
        assert coordinator._managed_ev_refusal_hold is False
        assert coordinator._idle_ev_grid_hold_applied is False

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Settings that forbid the running action stop it without waiting for a solve
# ---------------------------------------------------------------------------


def _blocked_action_coordinator(opt_module, force_type, *, source="optimizer"):
    from unittest.mock import AsyncMock

    battery = SimpleNamespace(
        restore_normal=AsyncMock(return_value=True),
        set_self_consumption_mode=AsyncMock(return_value=True),
    )
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator._enabled = True
    coordinator._execute_lock = asyncio.Lock()
    coordinator._optimizer = None
    coordinator._should_block_export_for_demand = lambda: False
    # A slow solve holds this lock for the whole test.
    coordinator._optimization_lock = asyncio.Lock()
    state = {
        "active": True, "source": source, "type": force_type,
        "scope": "optimizer", "power_w": 5000,
        "started_at": datetime.now(timezone.utc),
    }
    coordinator._optimizer_force_state = state
    coordinator._get_active_force_state = lambda: dict(
        coordinator._optimizer_force_state
    )
    planned = _self_consumption_action()
    planned.action = "export" if force_type == "discharge" else "charge"
    planned.power_w = 5000.0
    coordinator._get_current_action = lambda: planned
    # The cached plan still wants the action for the rest of the commitment.
    coordinator._schedule_has_future_action = lambda *_: True
    coordinator._last_executed_action = planned.action
    coordinator.hass.async_create_background_task = (
        lambda coro, name: asyncio.create_task(coro, name=name)
    )
    coordinator.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda *_, **__: None
    )
    coordinator.get_api_data = lambda: {}
    coordinator.async_set_updated_data = lambda data: None
    replans = []
    coordinator._schedule_settings_reoptimization = lambda: replans.append(True)
    return coordinator, battery, planned, replans


@pytest.mark.parametrize(
    "force_type, settings",
    [
        ("discharge", {"block_battery_export": True}),
        ("charge", {"allow_grid_charge": False}),
    ],
)
def test_blocking_setting_stops_running_force_during_a_slow_solve(
    opt_module, force_type, settings
):
    async def _run():
        coordinator, battery, planned, replans = _blocked_action_coordinator(
            opt_module, force_type
        )
        async with coordinator._optimization_lock:
            result = await coordinator.set_settings(settings)
            assert result["success"] is True
            await coordinator._blocked_action_stop_task

        battery.restore_normal.assert_awaited_once()
        assert coordinator._last_executed_action == "self_consumption"
        assert not coordinator._optimizer_force_state.get("active")
        assert planned.power_w == 5000.0  # the cached plan is not edited
        assert replans == [True]

    asyncio.run(_run())


def test_blocking_setting_stops_a_force_whose_command_is_still_being_sent(opt_module):
    async def _run():
        coordinator, battery, _planned, _replans = _blocked_action_coordinator(
            opt_module, "discharge"
        )
        coordinator._optimizer_force_state["active"] = False
        async with coordinator._execute_lock:
            await coordinator.set_settings({"block_battery_export": True})
            coordinator._optimizer_force_state["active"] = True
        await coordinator._blocked_action_stop_task

        battery.restore_normal.assert_awaited_once()
        assert not coordinator._optimizer_force_state.get("active")

    asyncio.run(_run())


@pytest.mark.parametrize(
    "force_type, source, settings",
    [
        ("discharge", "user", {"block_battery_export": True}),
        ("charge", "optimizer", {"block_battery_export": True}),
        ("discharge", "optimizer", {"allow_grid_charge": False}),
        ("discharge", "optimizer", {"block_battery_export": False}),
    ],
)
def test_blocking_setting_leaves_other_forces_running(
    opt_module, force_type, source, settings
):
    async def _run():
        coordinator, battery, _planned, replans = _blocked_action_coordinator(
            opt_module, force_type, source=source
        )
        await coordinator.set_settings(settings)
        task = getattr(coordinator, "_blocked_action_stop_task", None)
        if task is not None:
            await task

        battery.restore_normal.assert_not_called()
        battery.set_self_consumption_mode.assert_not_called()
        assert coordinator._optimizer_force_state["active"] is True
        assert replans == [True]

    asyncio.run(_run())


@pytest.mark.parametrize(
    "settings, committed, dropped",
    [
        ({"block_battery_export": True}, False, True),
        ({"min_export_price": 12}, False, True),
        ({"allow_grid_charge": False}, False, True),
        # Re-sending the current value must not restart the solve.
        ({"block_battery_export": False}, False, False),
        # A published plan may be mid-command; never interrupt it.
        ({"block_battery_export": True}, True, False),
    ],
)
def test_changed_setting_drops_only_an_unfinished_solve(
    opt_module, settings, committed, dropped
):
    async def _run():
        coordinator, _battery, _planned, replans = _blocked_action_coordinator(
            opt_module, "discharge"
        )
        run = opt_module.OptimizationRun()
        run.committed = committed
        coordinator._active_optimization_run = run

        await coordinator.set_settings(settings)

        assert run.superseded.is_set() is dropped
        assert replans == [True]

    asyncio.run(_run())


@pytest.mark.parametrize("stale", [
    "octopus_revision", "octopus_failed", "tesla_route", "no_schedule",
])
def test_blocking_setting_stops_force_without_a_fresh_plan(opt_module, stale):
    async def _run():
        coordinator, battery, _planned, _replans = _blocked_action_coordinator(
            opt_module, "discharge"
        )
        if stale == "tesla_route":
            coordinator.battery_system = "tesla"
            coordinator._powerwall_plan_routes = {"charge": "old", "discharge": "old"}
            coordinator._powerwall_plan_method = "old"
        elif stale == "no_schedule":
            # A mode change in the same save clears the cached plan.
            coordinator._get_current_action = lambda: None
        else:
            coordinator.price_coordinator = type(
                "OctopusPriceCoordinator", (), {}
            )()
            coordinator.price_coordinator.data = {"revision": 2, "current": []}
            coordinator.price_coordinator.last_update_success = (
                stale != "octopus_failed"
            )
            coordinator._octopus_schedule_revision = 1

        await coordinator.set_settings({"block_battery_export": True})
        await coordinator._blocked_action_stop_task

        battery.restore_normal.assert_awaited_once()
        assert not coordinator._optimizer_force_state.get("active")

    asyncio.run(_run())


def test_stale_plan_cannot_restart_a_grid_charge_the_owner_turned_off(opt_module):
    from unittest.mock import AsyncMock

    async def _run():
        coordinator, battery, planned, _replans = _blocked_action_coordinator(
            opt_module, "charge"
        )
        battery.force_charge = AsyncMock(return_value=True)
        coordinator._is_in_demand_window = lambda: False
        coordinator._minutes_to_demand_start = lambda: None
        coordinator._grid_charge_soc_cap_reached = AsyncMock(
            return_value=(False, 0.5, 1.0)
        )
        coordinator._get_battery_state = AsyncMock(return_value=(0.5, 13500))
        await coordinator.set_settings({"allow_grid_charge": False})
        await coordinator._blocked_action_stop_task

        # A near-term repair or refresh of the old plan still says charge.
        await coordinator._execute_optimizer_action(planned)

        battery.force_charge.assert_not_called()
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())
