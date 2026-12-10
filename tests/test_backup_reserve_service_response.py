"""``power_sync.set_backup_reserve`` must always return a response dictionary.

The service is registered with ``SupportsResponse.OPTIONAL``. Home Assistant's
Actions tool asks for the response, so a handler that falls off the end with
``None`` makes the UI report "Failed to process the returned action response
data, expected a dictionary" even after a verified hardware write. Only the
Tesla branch built a response; GoodWe (ticket 225) and every other brand
returned ``None``, and a failed non-Tesla write was still persisted as the
canonical hardware reserve.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

INIT_PATH = (
    Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py"
)
BRAND_FLAGS = ("is_goodwe", "is_foxess", "is_sungrow", "is_sigenergy")


def _setup_entry() -> ast.AsyncFunctionDef:
    tree = ast.parse(INIT_PATH.read_text(), filename=str(INIT_PATH))
    return next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )


def _named(parent: ast.AST, name: str):
    return next(
        node for node in ast.walk(parent)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


def _brand_chain(handler: ast.AsyncFunctionDef) -> ast.If:
    return next(
        node for node in ast.walk(handler)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_goodwe"
    )


def _branches(chain: ast.If):
    node = chain
    while True:
        yield node.body
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            node = node.orelse[0]
            continue
        yield node.orelse  # Tesla fallback
        return


def _last_if(chain: ast.If) -> ast.If:
    node = chain
    while len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
        node = node.orelse[0]
    return node


def _runner(goodwe_coord):
    setup = _setup_entry()
    handler = _named(setup, "handle_set_backup_reserve")
    chain = _brand_chain(handler)
    _last_if(chain).orelse = [ast.parse("response = 'tesla'").body[0]]
    run = ast.parse(
        "async def _run():\n    response = None\n    pass\n    return response\n"
    ).body[0]
    run.body[1] = chain
    module = ast.Module(
        body=[_named(setup, "_backup_reserve_result"),
              _named(setup, "_backup_reserve_failure"), run],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    entry_data = {"goodwe_coordinator": goodwe_coord} if goodwe_coord else {}
    namespace = {
        "Any": object,
        "DOMAIN": "power_sync",
        "hass": SimpleNamespace(data={"power_sync": {"entry": entry_data}}),
        "entry": SimpleNamespace(entry_id="entry", data={}, options={}),
        "percent": 20,
        "_LOGGER": SimpleNamespace(
            info=lambda *a, **k: None, error=lambda *a, **k: None,
            debug=lambda *a, **k: None, warning=lambda *a, **k: None,
        ),
        **{flag: flag == "is_goodwe" for flag in BRAND_FLAGS},
    }
    exec(compile(module, str(INIT_PATH), "exec"), namespace)
    return asyncio.run(namespace["_run"]())


class _GoodWe:
    def __init__(self, result=True, error=None):
        self.result, self.error, self.calls = result, error, []

    async def set_backup_reserve(self, percent):
        self.calls.append(percent)
        if self.error:
            raise self.error
        return self.result


def test_confirmed_goodwe_reserve_write_returns_success_dictionary():
    coord = _GoodWe(True)

    assert _runner(coord) == {"success": True, "error": None}
    assert coord.calls == [20]


@pytest.mark.parametrize(
    "coord",
    [_GoodWe(False), _GoodWe(error=RuntimeError("modbus timeout")), None],
    ids=["unconfirmed", "exception", "no-coordinator"],
)
def test_failed_goodwe_reserve_write_returns_failure_dictionary(coord):
    response = _runner(coord)

    assert isinstance(response, dict)
    assert response["success"] is False
    assert response["error"]


def _solplanet_runner(coord):
    setup = _setup_entry()
    handler = _named(setup, "handle_set_backup_reserve")
    branch = next(
        node for node in ast.walk(_brand_chain(handler))
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_solplanet"
    )
    run = ast.parse(
        "async def _run():\n    response = None\n    pass\n    return response\n"
    ).body[0]
    run.body[1:2] = branch.body
    module = ast.Module(
        body=[_named(setup, "_backup_reserve_result"),
              _named(setup, "_backup_reserve_failure"), run],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    entry_data = {"solplanet_coordinator": coord} if coord else {}
    namespace = {
        "Any": object,
        "DOMAIN": "power_sync",
        "hass": SimpleNamespace(data={"power_sync": {"entry": entry_data}}),
        "entry": SimpleNamespace(entry_id="entry"),
        "percent": 20,
        "_LOGGER": SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None),
    }
    exec(compile(module, str(INIT_PATH), "exec"), namespace)
    return asyncio.run(namespace["_run"]())


@pytest.mark.parametrize(
    "coord,success",
    [(_GoodWe(True), True), (_GoodWe(False), False),
     (_GoodWe(error=RuntimeError("write failed")), False), (None, False)],
    ids=["accepted", "failed", "exception", "no-coordinator"],
)
def test_solplanet_reserve_write_returns_controller_result(coord, success):
    response = _solplanet_runner(coord)

    assert response["success"] is success
    if success:
        assert response["error"] is None
    else:
        assert response["error"]
    if coord is not None:
        assert coord.calls == [20]


def test_every_brand_branch_builds_a_response():
    handler = _named(_setup_entry(), "handle_set_backup_reserve")
    for node in ast.walk(handler):
        if isinstance(node, ast.Return):
            assert node.value is not None, f"bare return at line {node.lineno}"
    for body in _branches(_brand_chain(handler)):
        assigned = any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "response" for t in node.targets)
            for stmt in body for node in ast.walk(stmt)
        )
        raises = any(isinstance(node, ast.Raise) for stmt in body for node in ast.walk(stmt))
        assert assigned or raises, f"branch at line {body[0].lineno} returns None"


def test_unconfirmed_write_is_not_persisted_as_hardware_reserve():
    handler = _named(_setup_entry(), "handle_set_backup_reserve")
    source = ast.get_source_segment(INIT_PATH.read_text(), handler)
    guard = source.index('response.get("success") is not True')
    assert guard < source.index("Persisted canonical hardware backup reserve")
