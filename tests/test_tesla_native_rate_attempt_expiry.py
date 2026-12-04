"""A lost Tessie charge-current write must not stop a charging car (ticket 410).

Live 2026-12-04 10:02:27: a Solar Surplus amps write through Tessie returned
"Failed to connect" and was recorded as outcome unknown. Native recovery only
releases from fresh reports of a stopped car, so every rate command stayed
blocked while the car charged, Solar Surplus gave the car 0 kW (with 4.1 kW of
surplus available) and stopped it at 10:07:50 as "insufficient surplus". A
manual restart hit the same hold and was stopped again.
"""
from __future__ import annotations

import time
from copy import deepcopy

import pytest

from test_tesla_ble_attempt_expiry import _worker, fake_ownership  # noqa: F401
from test_tesla_ev_stock_recovery import (  # noqa: F401  (fixture import)
    VIN_A,
    harness,
    recovery,
)


def _seed(hass, entry, attempts, *, hazards=None):
    runtime = hass.data["power_sync"][entry.entry_id]
    sidecar = runtime["_tesla_ev_recovery_sidecar"]
    rows = {}
    for index, spec in enumerate(attempts, 1):
        aid = f"attempt-{index}"
        rows[aid] = {
            "attempt_id": aid, "operation": spec.get("operation", "rate"),
            "outcome": spec.get("outcome", "sent_unknown"),
            "submitted_epoch": spec.get("submitted", time.time() - 5),
            "route": {"kind": spec.get("kind", "ha"), "entity_id": "number.car_a_charge_current"},
        }
    sidecar["recovery"]["vehicles"] = {VIN_A: {
        "attempts": rows, "hazards": hazards or {},
        "route": {"kind": "ha", "entity_id": "number.car_a_charge_current"}}}
    runtime[recovery.RECOVERY_KEY] = deepcopy(sidecar["recovery"])
    return runtime


@pytest.mark.asyncio
async def test_unknown_native_rate_write_is_retired_at_once(harness):
    hass, entry = harness
    runtime = _seed(hass, entry, [{}])
    assert recovery.get_vehicle_route(hass, entry, VIN_A)["reason"] == "native_recovery"

    retired, reason = await recovery.async_expire_native_rate_attempts(hass, entry, VIN_A)

    assert retired, reason
    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
    saved = runtime["_tesla_ev_recovery_sidecar_store"].value
    record = saved["recovery"]["vehicles"][VIN_A]["attempts"]["attempt-1"]
    # The historical outcome stays unknown; only the operational hold ends.
    assert record["outcome"] == "sent_unknown" and record["recovery_retired"]


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts,expected", [
    ([{"operation": "stop"}], "not a submitted native rate write"),
    ([{"operation": "start"}], "not a submitted native rate write"),
    ([{"operation": "limit"}], "not a submitted native rate write"),
    ([{}, {"operation": "start"}], "not a submitted native rate write"),
    ([{"kind": "ble"}], "not a submitted native rate write"),
    ([{"submitted": None}], "not a submitted native rate write"),
])
async def test_start_stop_or_unsubmitted_uncertainty_stays_held(harness, attempts, expected):
    hass, entry = harness
    runtime = _seed(hass, entry, attempts)
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    retired, reason = await recovery.async_expire_native_rate_attempts(hass, entry, VIN_A)

    assert not retired and expected in reason
    assert runtime[recovery.RECOVERY_KEY] == before


@pytest.mark.asyncio
async def test_retained_hazard_keeps_the_hold(harness):
    hass, entry = harness
    runtime = _seed(hass, entry, [{}], hazards={"h1": {
        "hazard_id": "h1", "kind": "ble_quarantine", "state": "pending"}})
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    retired, reason = await recovery.async_expire_native_rate_attempts(hass, entry, VIN_A)

    assert not retired and "hazard" in reason
    assert runtime[recovery.RECOVERY_KEY] == before


@pytest.mark.asyncio
async def test_unsaved_journal_rolls_back(harness, monkeypatch):
    hass, entry = harness
    runtime = _seed(hass, entry, [{}])
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    async def refuse(*_args, **_kwargs):
        return False

    monkeypatch.setattr(recovery, "_save_sidecar", refuse)
    retired, reason = await recovery.async_expire_native_rate_attempts(hass, entry, VIN_A)

    assert not retired and "could not be saved" in reason
    assert runtime[recovery.RECOVERY_KEY] == before


@pytest.mark.asyncio
async def test_worker_releases_the_hold_while_the_car_is_still_charging(harness, monkeypatch):
    """The reported variant: no stopped report exists, the car keeps charging."""
    hass, entry = harness
    runtime = _seed(hass, entry, [{}])
    reads = []
    worker, restarts = _worker(hass, entry, runtime, monkeypatch, reads, owned=True)

    await worker.async_tick()

    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
    assert reads == [] and restarts == []
