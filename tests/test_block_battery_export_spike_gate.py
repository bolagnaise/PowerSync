"""Ticket 483: Block battery export stands down automatic AEMO spike export.

Both spike managers export stored energy automatically (Tesla through a spike
tariff, other brands through force discharge). Their command gate must refuse
while the user's Block battery export setting is on, so an active spike is
restored and a new spike is not entered. AST extraction keeps this test free
of the Home Assistant runtime.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

INIT_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components" / "power_sync" / "__init__.py"
)
BLOCK_KEY = "optimization_block_battery_export"


def _namespace():
    source = INIT_PATH.read_text()
    module = ast.parse(source)
    wanted: list[ast.stmt] = []
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name in {
            "AEMOSpikeManager", "GenericAEMOSpikeManager",
        }:
            gate = next(
                f for f in node.body
                if isinstance(f, ast.FunctionDef) and f.name == "_spike_commands_allowed"
            )
            wanted.append(ast.ClassDef(
                name=node.name, bases=[], keywords=[], body=[gate],
                decorator_list=[], type_params=[],
            ))
    tree = ast.fix_missing_locations(ast.Module(body=wanted, type_ignores=[]))
    namespace: dict = {}
    exec(compile(tree, str(INIT_PATH), "exec"), namespace)
    assert {"AEMOSpikeManager", "GenericAEMOSpikeManager"} <= namespace.keys()
    return namespace


def _manager(cls, options):
    manager = object.__new__(cls)
    manager.entry = SimpleNamespace(options=options, data={})
    manager._monitoring = lambda: False
    return manager


@pytest.mark.parametrize("class_name", ["AEMOSpikeManager", "GenericAEMOSpikeManager"])
def test_block_battery_export_refuses_spike_commands_ticket_483(class_name):
    cls = _namespace()[class_name]

    assert _manager(cls, {"aemo_spike_enabled": True})._spike_commands_allowed() is True
    assert _manager(
        cls, {"aemo_spike_enabled": True, BLOCK_KEY: False}
    )._spike_commands_allowed() is True
    assert _manager(
        cls, {"aemo_spike_enabled": True, BLOCK_KEY: True}
    )._spike_commands_allowed() is False
