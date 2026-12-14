"""A withheld unload reopens what it already stopped (live 2026-12-14).

A Monitoring Mode reload was withheld for Native Max cleanup after the
optimiser had been detached from licensing. The entry stayed loaded but
Smart Optimization could not be turned back on until HA restarted.
"""

import ast
import asyncio
import logging
import sys
import types
from pathlib import Path

from conftest import load_source_node

INIT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync" / "__init__.py"


class _Worker:
    closed = True


class _Manager:
    def __init__(self):
        self.calls = []

    def attach(self, coordinator):
        self.calls.append(("attach", coordinator))

    def entry_loaded(self, entry_id):
        self.calls.append(("entry_loaded", entry_id))


def _load(started):
    node = load_source_node(INIT, "_resume_after_withheld_unload")
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)

    auto = types.ModuleType("fake_auto_recovery")
    auto.WORKER_KEY = "_worker"
    runtime = {"_worker": _Worker()}
    auto.recovery = types.SimpleNamespace(_runtime=lambda hass, entry: runtime)
    auto.start = lambda hass, entry: started.append("auto") or runtime.__setitem__("_worker", object())
    rate = types.ModuleType("fake_native_rate")

    async def async_start(hass, entry):
        started.append("rate")

    rate.async_start = async_start
    rate.RUNTIME_KEY = "native_rate"
    pkg = types.ModuleType("fake_pkg")
    pkg.__path__ = []
    sys.modules["fake_pkg"] = pkg
    sys.modules["fake_pkg.tesla_ev_auto_recovery"] = auto
    sys.modules["fake_pkg.tesla_native_rate"] = rate
    pkg.tesla_ev_auto_recovery = auto
    namespace = {
        "__name__": "fake_pkg.init", "__package__": "fake_pkg",
        "_LOGGER": logging.getLogger("test"),
        "HomeAssistant": object, "ConfigEntry": object,
    }
    exec(compile(module, str(INIT), "exec"), namespace)
    return namespace["_resume_after_withheld_unload"], runtime


def test_withheld_unload_reattaches_optimiser_and_restarts_workers():
    started = []
    resume, runtime = _load(started)
    manager = _Manager()
    coordinator = object()
    hass = types.SimpleNamespace(data={"power_sync_license_manager": manager})
    entry = types.SimpleNamespace(entry_id="entry-1")
    controller = types.SimpleNamespace(stopping=True)
    entry_data = {
        "powerwall_local_dispatch_stopping": True,
        "optimization_coordinator": coordinator,
        "native_rate": controller,
    }

    asyncio.run(resume(hass, entry, entry_data))

    assert entry_data["powerwall_local_dispatch_stopping"] is False
    assert manager.calls == [("attach", coordinator)]
    assert started == ["auto", "rate"]
    assert controller.stopping is False
    assert not isinstance(runtime["_worker"], _Worker)


def test_withheld_unload_without_optimiser_reopens_licensing_entry():
    started = []
    resume, _runtime = _load(started)
    manager = _Manager()
    hass = types.SimpleNamespace(data={"power_sync_license_manager": manager})
    entry = types.SimpleNamespace(entry_id="entry-1")

    asyncio.run(resume(hass, entry, {}))

    assert manager.calls == [("entry_loaded", "entry-1")]
