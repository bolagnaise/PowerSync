"""Force actions must return a dictionary when one is requested (ticket 191)."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
_spec = importlib.util.spec_from_file_location(
    "power_sync_force_service_response", ROOT / "force_service_response.py")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

OLD = datetime(2026, 12, 8, 13, 0)


def _run(state, change=None, *, result=None, requested=True):
    async def handler(_call):
        state.update(change or {})
        return result

    wrapped = _module.with_force_response(handler, state)
    return asyncio.run(wrapped(SimpleNamespace(return_response=requested)))


def _idle():
    return {"active": False, "expires_at": None}


def _running():
    return {"active": True, "expires_at": OLD}


@pytest.mark.parametrize("state", [_idle(), _running()])
def test_started_window_reports_success(state):
    change = {"active": True, "expires_at": OLD + timedelta(hours=1)}
    assert _run(state, change) == {"success": True, "error": None}


@pytest.mark.parametrize(("state", "change"), [
    (_idle(), {}),
    (_running(), {}),  # refused while an earlier window is still running
    (_running(), {"active": False}),
    (_running(), {"active": False, "expires_at": None}),
])
def test_refused_or_failed_command_is_not_success(state, change):
    assert _run(state, change)["success"] is False


def test_handler_response_is_kept():
    blocked = {"success": False, "error": "blocked by monitoring mode"}
    assert _run(_idle(), result=blocked) == blocked


def test_no_response_when_none_was_requested():
    change = {"active": True, "expires_at": OLD}
    assert _run(_idle(), change, requested=False) is None


def test_handler_errors_still_raise():
    async def handler(_call):
        raise ValueError("hardware")

    with pytest.raises(ValueError, match="hardware"):
        asyncio.run(_module.with_force_response(handler, _idle())(
            SimpleNamespace(return_response=True)))


@pytest.mark.parametrize("kind", ["charge", "discharge"])
def test_registered_services_use_the_matching_state(kind):
    calls = {
        tuple(ast.unparse(arg) for arg in node.args)
        for node in ast.walk(ast.parse((ROOT / "__init__.py").read_text()))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "with_force_response"
    }
    assert (f"handle_force_{kind}", f"force_{kind}_state") in calls
