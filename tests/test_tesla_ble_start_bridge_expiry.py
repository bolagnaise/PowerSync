"""The car's own bridge settles an unconfirmed BLE Start or Stop (live 2026-12-01).

TESSY's Smart Schedule Start at 15:36 went out while the Wall Connector gave
no power, so it was never confirmed. Recovery waited for a cloud report that
an asleep, then unplugged, car never sent, and every later command was held.
The bridge read the car Disconnected the whole time.
"""
from __future__ import annotations

import pytest

from test_tesla_ble_attempt_expiry import _seed, fake_ownership  # noqa: F401
from test_tesla_ev_stock_recovery import VIN_A, harness, recovery  # noqa: F401
from test_tesla_native_stop_bridge_expiry import _bridge_reads

SETTLE = recovery.BLE_ATTEMPT_SETTLE_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,state", [
    ("start", "Disconnected"), ("start", "Stopped"), ("start", "Complete"),
    ("stop", "No Power"), ("stop", "Stopped"),
])
async def test_settled_bridge_reading_retires_without_a_cloud_report(harness, operation, state):
    hass, entry = harness
    runtime, _ = _seed(hass, entry, operation=operation, age=SETTLE + 600)
    _bridge_reads(hass, state)
    assert recovery.get_vehicle_route(hass, entry, VIN_A)["reason"] == "ble_recovery"

    retired, reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)

    assert retired, reason
    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,seed_age,bridge", [
    ("start", SETTLE + 600, {"state": "No Power"}),  # could still start on power
    ("start", SETTLE + 600, {"state": "Charging"}),
    ("start", SETTLE + 600, {"device": "device-b"}),  # not the car's bridge
    ("start", SETTLE + 600, {"received_age": SETTLE + 1200}),  # predates settle
])
async def test_unsettled_bridge_reading_keeps_the_attempt_held(harness, operation, seed_age, bridge):
    hass, entry = harness
    _seed(hass, entry, operation=operation, age=seed_age)
    _bridge_reads(hass, **bridge)

    retired, _reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)

    assert not retired
    assert recovery.get_vehicle_route(hass, entry, VIN_A)["reason"] == "ble_recovery"


@pytest.mark.asyncio
async def test_worker_retires_from_the_bridge_without_a_cloud_read(harness, monkeypatch):
    from test_tesla_ble_attempt_expiry import _worker

    hass, entry = harness
    runtime, _ = _seed(hass, entry, operation="start", age=SETTLE + 600)
    _bridge_reads(hass, "Disconnected")
    reads = []
    worker, restarts = _worker(hass, entry, runtime, monkeypatch, reads)

    await worker.async_tick()

    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
    assert reads == [] and restarts == []


def test_worker_attaches_before_the_sidecar_is_ready(harness, monkeypatch):
    """A worker refused at setup never retried, leaving holds unrecovered."""
    import importlib
    import sys
    import types

    hass, entry = harness
    automatic = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime.pop(automatic.WORKER_KEY, None)
    runtime[recovery._SIDECAR_LOADED_KEY] = False
    calls = []
    event = types.ModuleType("homeassistant.helpers.event")
    event.async_track_time_interval = lambda *args, **kwargs: calls.append(args) or (lambda: None)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.event", event)

    automatic.start(hass, entry)

    worker = runtime.get(automatic.WORKER_KEY)
    assert isinstance(worker, automatic.NativeRecoveryWorker) and calls
    assert not worker.current()


@pytest.mark.asyncio
async def test_a_rebound_bridge_does_not_settle_the_original_command(harness):
    """Codex P2: the prefix moved to another device speaks for another car."""
    from test_tesla_ev_stock_recovery import _Entity

    hass, entry = harness
    _seed(hass, entry, operation="start", age=SETTLE + 600)
    for entity_id in [e for e in hass.entities if e.startswith(("switch.bridge_a_", "sensor.bridge_a_",
                                                                  "binary_sensor.bridge_a_"))]:
        hass.entities[entity_id] = _Entity(entity_id, device="device-b")
    _bridge_reads(hass, "Disconnected", device="device-b")

    retired, reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)

    assert not retired, reason
