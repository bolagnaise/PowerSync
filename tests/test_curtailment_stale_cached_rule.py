"""Ticket #205: a persisted cached_export_rule='never' restored after reload
must be reconciled when the live Tesla read already shows normal export.

Before the fix, the "already in normal mode" branch of both curtailment
handlers left the stale 'never' cache in place, so the DC Solar Curtailment
sensor stayed "Active" (control_state curtailed) indefinitely while every
check logged NORMAL OPERATION with export rule battery_ok.
"""

from __future__ import annotations

import ast
import asyncio
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
HANDLERS = (
    "handle_solar_curtailment_check",
    "handle_solar_curtailment_with_websocket_data",
)


def _function_source(name: str) -> str:
    source = INIT_PATH.read_text()
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry":
            for child in node.body:
                if isinstance(child, (ast.AsyncFunctionDef, ast.FunctionDef)) and child.name == name:
                    segment = ast.get_source_segment(source, child)
                    assert segment is not None
                    return segment
    raise AssertionError(f"{name} not found")


def _normal_branch(name: str):
    handler = _function_source(name)
    marker = "_LOGGER.debug(f\"Already in normal mode"
    start = handler.rindex("\n", 0, handler.index(marker)) + 1
    end = handler.index("Action summary: No change needed", start)
    end = handler.index("\n", end) + 1
    body = textwrap.dedent(handler[start:end])
    src = (
        "async def _normal(hass, entry, DOMAIN, _LOGGER, current_export_rule,\n"
        "                  using_cached_rule, export_earnings,\n"
        "                  update_cached_export_rule, apply_inverter_curtailment):\n"
        + textwrap.indent(body, "    ")
    )
    ns: dict = {}
    exec(src, ns)
    return ns["_normal"]


class _Log:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def _run(name, *, cached, live, using_cached):
    fn = _normal_branch(name)
    entry_data = {"cached_export_rule": cached}
    hass = SimpleNamespace(data={"power_sync": {"e1": entry_data}})
    entry = SimpleNamespace(entry_id="e1")
    writes = []

    async def update_cached_export_rule(rule, **_kw):
        writes.append(rule)
        entry_data["cached_export_rule"] = rule
        return True

    async def apply_inverter_curtailment(**_kw):
        return None

    asyncio.run(
        fn(hass, entry, "power_sync", _Log(), live, using_cached, 0.0,
           update_cached_export_rule, apply_inverter_curtailment)
    )
    return writes, entry_data["cached_export_rule"]


@pytest.mark.parametrize("handler", HANDLERS)
def test_stale_never_cache_reconciled_from_live_read(handler):
    writes, cached = _run(handler, cached="never", live="battery_ok", using_cached=False)
    assert writes == ["battery_ok"]
    assert cached == "battery_ok"


@pytest.mark.parametrize("handler", HANDLERS)
def test_matching_cache_is_not_rewritten(handler):
    writes, cached = _run(handler, cached="battery_ok", live="battery_ok", using_cached=False)
    assert writes == []
    assert cached == "battery_ok"


@pytest.mark.parametrize("handler", HANDLERS)
def test_unverified_cached_fallback_is_not_written_back(handler):
    writes, _cached = _run(handler, cached="pv_only", live="pv_only", using_cached=True)
    assert writes == []
