"""``power_sync.restore_normal`` must return a dictionary when one is requested.

Home Assistant's Actions tool always asks an OPTIONAL-response service for its
response. Every non-Tesla brand branch ended in a bare ``return``, so a restore
that worked on a Sungrow still showed "expected a dictionary, but got
<class 'NoneType'>" (ticket 191).
"""

from __future__ import annotations

import ast
import asyncio
import copy
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

INIT_PATH = Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py"


class HomeAssistantError(Exception):
    pass


@lru_cache(maxsize=1)
def _handler():
    tree = ast.parse(INIT_PATH.read_text())
    return next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_restore_normal"
    )


BRANDS = [
    ("is_sigenergy", None),
    ("is_foxess", "foxess_coordinator"),
    ("is_goodwe", "goodwe_coordinator"),
    ("is_alphaess", "alphaess_coordinator"),
    ("is_esy_sunhome", "esy_sunhome_coordinator"),
    ("is_solax_local", "solax_coordinator"),
    ("is_saj_h2_local", "saj_h2_coordinator"),
    ("is_fronius_reserva_local", "fronius_reserva_coordinator"),
    ("is_neovolt_local", "neovolt_coordinator"),
    ("is_solaredge_local", "solaredge_coordinator"),
    ("is_anker_solix_local", "anker_solix_coordinator"),
    ("is_sungrow", "sungrow_coordinator"),
]


def _branch(flag):
    return next(
        node for node in _handler().body
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == flag
    )


def _invoke(flag, key, *, requested=True, superseded=False, result=True):
    """Run one real brand branch with the handler's own response helpers."""
    helpers = [
        copy.deepcopy(node) for node in _handler().body
        if getattr(node, "name", None) in ("_restore_not_completed", "_restore_completed")
    ]
    wrapper = ast.parse("async def invoke(): pass").body[0]
    wrapper.body = copy.deepcopy(_branch(flag).body)
    module = ast.Module(body=[*helpers, wrapper], type_ignores=[])
    namespace = {
        "dict": dict, "Any": object,
        "confirm_restore": False, "response_requested": requested,
        "HomeAssistantError": HomeAssistantError,
        "hass": SimpleNamespace(
            data={"power_sync": {"entry": {
                key: SimpleNamespace(restore_normal=AsyncMock(return_value=result))}}},
            async_create_task=lambda coro: coro.close(),
        ),
        "entry": SimpleNamespace(entry_id="entry", data={}, options={}),
        "DOMAIN": "power_sync", "_LOGGER": Mock(), "source": "user",
        "call": SimpleNamespace(data={}), "opt_coordinator": None,
        "suppress_notification": True, "restore_was_hold_soc": False,
        "force_charge_state": {"active": True}, "force_discharge_state": {"active": False},
        "self_consumption_state": {"active": False},
        "_restore_superseded": lambda _stage: superseded,
        "persist_force_mode_state": AsyncMock(), "async_dispatcher_send": Mock(),
        "_notify_api_error": AsyncMock(),
    }
    exec(  # noqa: S102 - Execute repository code without importing Home Assistant.
        compile(ast.fix_missing_locations(module), str(INIT_PATH), "exec"), namespace)
    return asyncio.run(namespace["invoke"]())


# Sigenergy builds its own controller and SolarEdge has its own response suite.
COORDINATOR_BRANDS = [b for b in BRANDS if b[0] not in ("is_sigenergy", "is_solaredge_local")]


@pytest.mark.parametrize(("flag", "key"), COORDINATOR_BRANDS)
def test_completed_restore_returns_success(flag, key):
    assert _invoke(flag, key) == {"success": True, "error": None}


@pytest.mark.parametrize(("flag", "key"), COORDINATOR_BRANDS)
def test_superseded_restore_is_not_reported_as_success(flag, key):
    assert _invoke(flag, key, superseded=True) == {
        "success": False, "error": "restoration superseded"}


@pytest.mark.parametrize(("flag", "key"), COORDINATOR_BRANDS)
def test_no_response_when_none_was_requested(flag, key):
    assert _invoke(flag, key, requested=False) is None


def test_sungrow_hardware_failure_still_raises():
    with pytest.raises(HomeAssistantError, match="Sungrow restore_normal failed"):
        _invoke("is_sungrow", "sungrow_coordinator", result=False)


def test_unconfirmed_alphaess_restore_is_not_reported_as_success():
    assert _invoke("is_alphaess", "alphaess_coordinator", result=False)["success"] is False


@pytest.mark.parametrize("flag", [flag for flag, _ in BRANDS])
def test_no_brand_branch_returns_without_a_response(flag):
    bare = [
        node.lineno for node in ast.walk(_branch(flag))
        if isinstance(node, ast.Return) and node.value is None
    ]
    assert bare == []
