"""Ticket #244: Tesla reported 'never' while a full Powerwall 3 exported.

Both curtailment handlers skipped re-sending the rule for 15 minutes whenever
read-back already said 'never', even though the same check measured export.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import re
import textwrap
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

ROOT = Path(__file__).resolve().parent.parent
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
HANDLERS = (
    "handle_solar_curtailment_check",
    "handle_solar_curtailment_with_websocket_data",
)
_SPEC = importlib.util.spec_from_file_location(
    "tesla_export_reapply_under_test", INIT_PATH.parent / "tesla_export_reapply.py"
)
reapply = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(reapply)


def _without_helper_imports(source: str) -> str:
    """The helper's names are supplied directly to the extracted code."""
    return re.sub(
        r"from \.tesla_export_reapply import (\([^)]*\)|[^\n]*)", "pass", source
    )


def _function_source(name: str) -> str:
    source = INIT_PATH.read_text()
    for node in ast.parse(source).body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry":
            for child in node.body:
                if isinstance(child, ast.AsyncFunctionDef) and child.name == name:
                    return ast.get_source_segment(source, child)
    raise AssertionError(f"{name} not found")


def _curtail_branch(name: str) -> str:
    source = _function_source(name)
    start = source.index("dc_should_curtail = await should_curtail_dc(export_earnings)")
    start = source.rindex("\n", 0, start) + 1
    end = source.index('_LOGGER.error(f"Error applying curtailment: {err}")', start)
    end = source.index("return", end) + len("return")
    return textwrap.dedent(source[start:end])


class _Response:
    status = 200

    def __init__(self, body):
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def json(self):
        return self._body

    async def text(self):
        return ""


class _Session:
    def __init__(self):
        self.posts = []

    def post(self, _url, json=None, **_kw):
        self.posts.append(json["customer_preferred_export_rule"])
        return _Response({"response": {"result": True}})

    def get(self, _url, **_kw):
        return _Response({"response": {"customer_preferred_export_rule": "never"}})


class _Log:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def _harness(handler: str, entry_data: dict):
    """Run the real predicate and the real apply branch together."""
    clock = SimpleNamespace(now=10_000.0)
    status = {"battery_soc": 100, "battery_power": 0, "grid_power": 0}
    session = _Session()

    async def get_live_status():
        return dict(status) if status else None

    async def noop(*_a, **_kw):
        return True

    ns = {
        **vars(reapply),
        "aiohttp": aiohttp,
        "hass": SimpleNamespace(data={"power_sync": {"e1": entry_data}}),
        "entry": SimpleNamespace(entry_id="e1", data={"site": "s1"}),
        "DOMAIN": "power_sync",
        "CONF_TESLA_ENERGY_SITE_ID": "site",
        "_LOGGER": _Log(),
        "get_live_status": get_live_status,
        "session": session,
        "headers": {},
        "api_base_url": "https://example.invalid",
        "curtailment_current": lambda: True,
        "update_cached_export_rule": noop,
        "apply_inverter_curtailment": noop,
        "entry_data": entry_data,
    }
    branch = _without_helper_imports(_curtail_branch(handler)).replace(
        "import time as _time_mod", "_time_mod = clock"
    )
    ns["clock"] = SimpleNamespace(monotonic=lambda: clock.now)
    exec(_without_helper_imports(_function_source("should_curtail_dc")), ns)
    exec(
        "async def _apply(export_earnings, import_price, current_export_rule,\n"
        "                 using_cached_rule):\n" + textwrap.indent(branch, "    "),
        ns,
    )

    def check(grid_power, *, after=0.0, live=True):
        clock.now += after
        status.clear()
        if live:
            status.update(battery_soc=100, battery_power=0, grid_power=grid_power)
        before = len(session.posts)
        asyncio.run(ns["_apply"](-1.35, 26.9, "never", False))
        return len(session.posts) - before

    return check


@pytest.mark.parametrize("handler", HANDLERS)
def test_measured_export_resends_never_inside_periodic_window(handler):
    check = _harness(handler, {reapply.LAST_REAPPLY_KEY: 10_000.0})
    assert check(-60, after=300) == 0
    assert check(-2700, after=300) == 1


@pytest.mark.parametrize("handler", HANDLERS)
def test_no_export_keeps_periodic_cadence(handler):
    check = _harness(handler, {reapply.LAST_REAPPLY_KEY: 10_000.0})
    assert [check(50, after=300) for _ in range(3)] == [0, 0, 1]


@pytest.mark.parametrize("handler", HANDLERS)
def test_back_to_back_checks_send_once(handler):
    check = _harness(handler, {reapply.LAST_REAPPLY_KEY: 10_000.0})
    assert check(-2700, after=300) == 1
    assert check(-2700, after=1) == 0


@pytest.mark.parametrize("handler", HANDLERS)
def test_persistent_export_falls_back_to_periodic_cadence(handler):
    check = _harness(handler, {reapply.LAST_REAPPLY_KEY: 10_000.0})
    sent = [check(-2700, after=300) for _ in range(8)]
    assert sent == [1, 1, 0, 0, 1, 0, 0, 1]
    # Export stopping re-arms the fast response.
    assert check(0, after=300) == 0
    assert check(-2700, after=300) == 1


@pytest.mark.parametrize("handler", HANDLERS)
def test_unavailable_live_status_is_not_treated_as_export(handler):
    check = _harness(handler, {reapply.LAST_REAPPLY_KEY: 10_000.0})
    assert check(-60, after=300) == 0
    assert check(0, after=300, live=False) == 0
