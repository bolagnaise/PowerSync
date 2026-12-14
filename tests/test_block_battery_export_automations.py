"""Ticket 483: automations obey the Block battery export switch."""

from __future__ import annotations

import ast
import asyncio
import logging
import sys
import types
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "power_sync"
FUNCTIONS = (
    "battery_export_blocked",
    "stand_down_automation_discharge_if_export_blocked",
    "_is_tesla_battery",
    "_action_force_discharge",
    "_action_force_charge",
)
CONSTANTS = (
    "DOMAIN",
    "SERVICE_FORCE_DISCHARGE",
    "SERVICE_FORCE_CHARGE",
    "SERVICE_RESTORE_NORMAL",
    "CONF_BATTERY_SYSTEM",
    "BATTERY_SYSTEM_TESLA",
    "CONF_OPTIMIZATION_BLOCK_BATTERY_EXPORT",
)


def _real_constants():
    tree = ast.parse((COMPONENT / "const.py").read_text())
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in CONSTANTS:
                values[target.id] = ast.literal_eval(node.value)
    assert set(values) == set(CONSTANTS)
    return values


def _actions():
    """Exec the real action functions with the real constants."""
    package = "_block_export_test_pkg"
    pkg = types.ModuleType(package)
    pkg.__path__ = []
    sub = types.ModuleType(package + ".automations")
    sub.__path__ = []
    const = types.ModuleType(package + ".const")
    const.__dict__.update(_real_constants())
    sys.modules.update({package: pkg, package + ".automations": sub, package + ".const": const})
    source = (COMPONENT / "automations" / "actions.py").read_text()
    tree = ast.parse(source)
    nodes = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in FUNCTIONS
    ]
    assert {node.name for node in nodes} == set(FUNCTIONS)
    namespace = {
        "__name__": package + ".automations.actions",
        "__package__": package + ".automations",
        "_LOGGER": logging.getLogger("block-export-test"),
        "HomeAssistant": Any, "ConfigEntry": Any, "Dict": Dict, "Any": Any,
        "Mapping": Mapping,
    }
    module = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
    exec(compile(module, str(COMPONENT / "automations" / "actions.py"), "exec"), namespace)
    return SimpleNamespace(**{name: namespace[name] for name in FUNCTIONS})


class _Services:
    def __init__(self):
        self.calls = []

    async def async_call(self, domain, service, data, **kwargs):
        self.calls.append((domain, service, dict(data)))
        return {"success": True, "error": None}


def _hass(force_discharge_state=None):
    entry_data = {}
    if force_discharge_state is not None:
        entry_data["force_discharge_state"] = force_discharge_state
    return SimpleNamespace(
        data={"power_sync": {"entry-1": entry_data}},
        services=_Services(),
    )


def _entry(blocked, *, in_data=False):
    key = "optimization_block_battery_export"
    data = {"battery_system": "sigenergy"}
    options = {}
    (data if in_data else options)[key] = blocked
    return SimpleNamespace(entry_id="entry-1", data=data, options=options)


@pytest.mark.parametrize("in_data", [False, True])
def test_automation_force_discharge_is_skipped_while_export_blocked(in_data):
    actions = _actions()
    hass = _hass()

    result = asyncio.run(
        actions._action_force_discharge(
            hass, _entry(True, in_data=in_data), {"duration": 30}
        )
    )

    # None is the "skipped" result: no failure push, no discharge command.
    assert result is None
    assert hass.services.calls == []


def test_automation_force_discharge_runs_when_export_not_blocked():
    actions = _actions()
    hass = _hass()

    result = asyncio.run(
        actions._action_force_discharge(hass, _entry(False), {"duration": 30})
    )

    assert result is True
    assert [call[1] for call in hass.services.calls] == ["force_discharge"]
    assert hass.services.calls[0][2]["source"] == "automation"


def test_automation_force_charge_is_not_affected_by_export_block():
    actions = _actions()
    hass = _hass()

    result = asyncio.run(
        actions._action_force_charge(hass, _entry(True), {"duration": 30})
    )

    assert result is True
    assert [call[1] for call in hass.services.calls] == ["force_charge"]


def test_turning_block_on_ends_a_running_automation_discharge():
    actions = _actions()
    hass = _hass({"active": True, "source": "automation"})

    ended = asyncio.run(
        actions.stand_down_automation_discharge_if_export_blocked(hass, _entry(True))
    )

    assert ended is True
    assert hass.services.calls == [
        (
            "power_sync",
            "restore_normal",
            {
                "entry_id": "entry-1",
                "source": "block_battery_export",
                "_allow_monitoring_restore": True,
            },
        )
    ]


@pytest.mark.parametrize(
    "state,blocked",
    [
        ({"active": True, "source": "user"}, True),
        ({"active": True, "source": "manual"}, True),
        ({"active": False, "source": "automation"}, True),
        ({"active": True, "source": "automation"}, False),
        (None, True),
    ],
)
def test_block_leaves_user_discharges_and_idle_state_alone(state, blocked):
    actions = _actions()
    hass = _hass(state)

    ended = asyncio.run(
        actions.stand_down_automation_discharge_if_export_blocked(
            hass, _entry(blocked)
        )
    )

    assert ended is False
    assert hass.services.calls == []


def test_options_listener_stands_down_before_reload_decision():
    source = (COMPONENT / "__init__.py").read_text()
    tree = ast.parse(source)
    listener = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_async_options_update_listener"
    )
    body = ast.get_source_segment(source, listener)
    assert body.index("_stand_down_automation_discharge_if_export_blocked") < body.index(
        '_skip_reload'
    )
