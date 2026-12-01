"""A cloud Stop to an offline car must not hold its charging (live 2026-11-30).

W3RT1E's Fleet Stops at 18:26 and 21:24 came back "The vehicle is not
'online'". Both were recorded as outcome unknown and held every charging
command, while recovery waited for Fleet data that an offline car never sends.
The car's own BLE bridge read it Stopped the whole time.
"""
from __future__ import annotations

import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from test_tesla_ble_attempt_expiry import fake_ownership  # noqa: F401  (fixture import)
from test_tesla_ev_stock_recovery import (  # noqa: F401  (fixture import)
    VIN_A,
    _Entity,
    _State,
    harness,
    recovery,
)

SETTLE = recovery.BLE_ATTEMPT_SETTLE_SECONDS


def _seed(hass, entry, *, operation="stop", outcome="sent_unknown", age=SETTLE + 600, kind="ha"):
    runtime = hass.data["power_sync"][entry.entry_id]
    sidecar = runtime["_tesla_ev_recovery_sidecar"]
    submitted = time.time() - age
    route = {"kind": kind, "entity_id": "switch.car_a_charge"}
    sidecar["recovery"]["vehicles"] = {VIN_A: {"attempts": {"attempt-1": {
        "attempt_id": "attempt-1", "operation": operation, "outcome": outcome,
        "submitted_epoch": submitted, "route": route,
    }}, "hazards": {}, "route": {"kind": "ha", "entity_id": "switch.car_a_charge"}}}
    runtime[recovery.RECOVERY_KEY] = deepcopy(sidecar["recovery"])
    return runtime, submitted


def _bridge_reads(hass, state="Stopped", *, received_age=60, device="device-a"):
    now = datetime.now(timezone.utc)
    received = (now - timedelta(seconds=received_age)).replace(microsecond=0)
    values = {
        "sensor.bridge_a_charging_state": state,
        "sensor.bridge_a_charging_state_sample":
            '{"v":1,"t":"%s","x":"%s"}' % (received.strftime("%Y-%m-%dT%H:%M:%SZ"), state),
    }
    for entity_id, value in values.items():
        hass.entities[entity_id] = _Entity(entity_id, device=device)
        hass.states_by_id[entity_id] = _State(entity_id, value, now)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["Stopped", "No Power", "Complete"])
async def test_bridge_reading_stopped_after_the_stop_retires_it(harness, state):
    hass, entry = harness
    runtime, _ = _seed(hass, entry)
    _bridge_reads(hass, state)
    assert recovery.get_vehicle_route(hass, entry, VIN_A)["reason"] == "native_recovery"

    retired, reason = await recovery.async_expire_native_stops_from_bridge(hass, entry, VIN_A)

    assert retired, reason
    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
    saved = runtime["_tesla_ev_recovery_sidecar_store"].value
    record = saved["recovery"]["vehicles"][VIN_A]["attempts"]["attempt-1"]
    assert record["outcome"] == "sent_unknown" and record["recovery_retired"]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed,bridge,expected", [
    ({}, {"state": "Charging"}, "reads the car as charging"),
    ({}, {"device": "device-b"}, "not from the car's own bridge"),
    ({}, {"received_age": SETTLE + 1200}, "no receipted bridge charging state"),
    ({"age": 30}, {}, "waiting for the stop to settle"),
    ({"operation": "start"}, {}, "not a settled native stop"),
    ({"kind": "ble"}, {}, "not a settled native stop"),
])
async def test_unproven_or_other_attempts_stay_held(harness, seed, bridge, expected):
    hass, entry = harness
    runtime, _ = _seed(hass, entry, **seed)
    _bridge_reads(hass, **bridge)
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    retired, reason = await recovery.async_expire_native_stops_from_bridge(hass, entry, VIN_A)

    assert not retired and expected in reason
    assert runtime[recovery.RECOVERY_KEY] == before


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"ev_provider": "fleet_api"},
    {"tesla_ble_vehicle_mapping": ""},
])
async def test_bridge_must_be_paired_with_this_car(harness, options):
    """Fleet-only, or Both without a pairing for this VIN, never reads a bridge."""
    hass, entry = harness
    entry.data = {**entry.data, **options}
    _seed(hass, entry)
    _bridge_reads(hass)

    retired, reason = await recovery.async_expire_native_stops_from_bridge(hass, entry, VIN_A)

    assert not retired and "no paired BLE bridge" in reason


def _seed_native_pin(hass, entry):
    runtime = hass.data["power_sync"][entry.entry_id]
    sidecar = runtime["_tesla_ev_recovery_sidecar"]
    sidecar["recovery"]["vehicles"] = {VIN_A: {"attempts": {}, "hazards": {}, "route": {
        "kind": "ha", "entity_id": "switch.car_a_charge", "vehicle_id": VIN_A,
        "session_scope": {"owner_mode": "smart_schedule", "session_id": "s1"}}}}
    runtime[recovery.RECOVERY_KEY] = deepcopy(sidecar["recovery"])
    return runtime


def _bridge_power(hass, power="0", *, received_age=5):
    now = datetime.now(timezone.utc)
    received = (now - timedelta(seconds=received_age)).replace(microsecond=0)
    for entity_id, value in (
        ("sensor.bridge_a_charge_power", power),
        ("sensor.bridge_a_charge_power_sample",
         '{"v":1,"t":"%s","x":%s}' % (received.strftime("%Y-%m-%dT%H:%M:%SZ"), power)),
    ):
        hass.entities[entity_id] = _Entity(entity_id, device="device-a")
        hass.states_by_id[entity_id] = _State(entity_id, value, now)


@pytest.mark.asyncio
@pytest.mark.parametrize("state,power,released", [
    ("Stopped", "0", True), ("No Power", "0", True), ("Charging", "7", False)])
async def test_bridge_stopped_report_releases_a_settled_cloud_pin(harness, state, power, released):
    """Live 2026-12-01: W3RT1E's session was pinned to Fleet with no fresh
    Fleet data, so every Start was withheld while the bridge read Stopped."""
    hass, entry = harness
    runtime = _seed_native_pin(hass, entry)
    _bridge_reads(hass, state, received_age=5)
    _bridge_power(hass, power)

    result = await recovery.async_release_native_route_bridge_stopped(
        hass, entry, VIN_A, authorize=lambda: True)

    assert result is released
    route = runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"]
    assert (route is None) is released
