"""Ticket 492: a manual EV Start can keep the home battery for the house.

The option holds the home battery (no discharge, charging still allowed)
through the existing EV preserve path while the manual session runs.
"""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
ACTIONS_PATH = ROOT / "automations" / "actions.py"
COORDINATOR_PATH = ROOT / "optimization" / "coordinator.py"


class _StripImports(ast.NodeTransformer):
    def visit_ImportFrom(self, node):
        return ast.Pass()


def _function(path: Path, name: str, namespace: dict, class_name: str | None = None):
    tree = ast.parse(path.read_text())
    body = tree.body
    if class_name:
        body = next(
            node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == class_name
        ).body
    node = copy.deepcopy(next(
        item for item in body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    ))
    node.decorator_list = []
    node.returns = None
    for arg in [*node.args.args, *node.args.kwonlyargs]:
        arg.annotation = None
    node = _StripImports().visit(node)
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    scope = dict(namespace)
    exec(compile(module, str(path), "exec"), scope)
    return scope[name]


def _owner_family(mode=None):
    mode = str(mode or "dynamic")
    return "manual" if mode.startswith("manual") else mode


def _preserve_active(state):
    return _function(
        ACTIONS_PATH,
        "manual_ev_preserve_active",
        {"_dynamic_ev_state": state, "owner_family": _owner_family},
    )


def _session(owner_mode="manual", preserve=True, **extra):
    params = {"owner_mode": owner_mode}
    if preserve is not None:
        params["preserve_home_battery"] = preserve
    return {"active": True, "paused": False, "params": params, **extra}


def test_running_manual_start_with_keep_home_battery_holds_the_battery():
    for owner_mode in ("manual", "manual_limited_grid_solar"):
        check = _preserve_active({"entry": {"car": _session(owner_mode)}})
        assert check("entry") is True


def test_hold_ends_with_the_session_and_ignores_other_owners():
    cases = [
        {},
        {"car": _session(preserve=None)},
        {"car": _session(preserve=False)},
        {"car": _session(active=False)},
        {"car": _session(paused=True)},
        # Another mode's session never borrows the manual option.
        {"car": _session(owner_mode="smart_schedule", preserve=True)},
        {"car": _session(owner_mode="price_level", preserve=True)},
        {"car": "not-a-session"},
    ]
    for sessions in cases:
        check = _preserve_active({"entry": sessions})
        assert check("entry") is False, sessions
    # Another config entry's manual hold does not leak.
    assert _preserve_active({"other": {"car": _session()}})("entry") is False


def _coordinator_preserve(state: dict, manual: bool):
    method = _function(
        COORDINATOR_PATH,
        "_scheduled_ev_preserve_active",
        {"manual_ev_preserve_active": lambda _entry_id: manual},
        class_name="OptimizationCoordinator",
    )
    coordinator = SimpleNamespace(
        entry_id="entry",
        hass=SimpleNamespace(data={"power_sync": {"entry": {"scheduled_ev_preserve_state": state}}}),
    )
    return method(coordinator)


def test_optimiser_applies_the_manual_hold_through_the_ev_preserve_path():
    # The manual hold is honoured even when no EV mode requested one, and a
    # mode releasing its own hold does not end the manual session's hold.
    assert _coordinator_preserve({}, manual=True) is True
    assert _coordinator_preserve({"active": False, "source": "scheduled_charging"}, manual=True) is True
    assert _coordinator_preserve({"active": True}, manual=False) is True
    assert _coordinator_preserve({"active": False}, manual=False) is False


def test_stopping_a_holding_manual_session_releases_the_hold_promptly():
    source = ACTIONS_PATH.read_text()
    node = next(
        item for item in ast.parse(source).body
        if isinstance(item, ast.AsyncFunctionDef)
        and item.name == "_action_stop_ev_charging_dynamic"
    )
    stop_source = ast.get_source_segment(source, node)
    assert '.get("preserve_home_battery") is True' in stop_source
    assert "request_ev_preservation_refresh(hass, entry_id)" in stop_source
