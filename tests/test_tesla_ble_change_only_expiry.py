"""A bridge that publishes only changes must still settle a lost command (#480).

The multi-car firmware has a per-car Present sensor, no connection sensor and
no receipt sensors. Its Stopped car never published a newer charging state, so
one lost Start or Stop blocked Solar Surplus and kept Home Load unknown.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from test_tesla_ble_attempt_expiry import _seed, _worker, fake_ownership  # noqa: F401
from test_tesla_ev_stock_recovery import (  # noqa: F401
    VIN_A, _Entity, _State, harness, recovery,
)

SETTLE = recovery.BLE_ATTEMPT_SETTLE_SECONDS
AGE = SETTLE + 3600


def _reads(hass, state="Stopped", *, state_age=7200, evidence="sensor.bridge_a_range",
           value="210.4", evidence_age=600, present="on", device="device-a", power="0"):
    """Publish a change-only bridge: no connection, sample or receipt entity."""
    now = datetime.now(timezone.utc)
    for key in list(hass.states_by_id):
        if key.startswith("binary_sensor.bridge_a_") or key.endswith(("_sample", "_received")):
            hass.states_by_id.pop(key)
            hass.entities.pop(key, None)
    for entity_id, item, age in (
        ("binary_sensor.bridge_a_present", present, 9000),
        ("sensor.bridge_a_charging", state, state_age),
        ("sensor.bridge_a_charger_power", power, state_age),
        (evidence, value, evidence_age),
    ):
        stamp = now - timedelta(seconds=age)
        hass.entities[entity_id] = _Entity(entity_id, device=device)
        hass.states_by_id[entity_id] = _State(entity_id, item, stamp)
        hass.states_by_id[entity_id].last_changed = stamp
        hass.states_by_id[entity_id].attributes = {}
    hass.states_by_id.pop("sensor.bridge_a_charging_state", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,reads", [
    ("start", {}),
    ("stop", {}),
    ("stop", {"evidence": "binary_sensor.bridge_a_asleep", "value": "on"}),
    # The car was unplugged and has since driven away.
    ("stop", {"state": "Disconnected", "present": "off",
              "evidence": "binary_sensor.bridge_a_present", "value": "off"}),
])
async def test_later_change_from_the_same_car_settles_the_attempt(harness, operation, reads):
    hass, entry = harness
    _seed(hass, entry, operation=operation, age=AGE)
    _reads(hass, **reads)
    assert recovery.get_vehicle_route(hass, entry, VIN_A)["kind"] == "blocked"

    retired, reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)

    assert retired, reason
    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,reads", [
    ("start", {"state": "Charging", "evidence_age": AGE}),
    ("start", {"state": "Charging", "evidence": "binary_sensor.bridge_a_asleep", "value": "on"}),
    # Waking is reported separately from the charging state.
    ("start", {"evidence": "binary_sensor.bridge_a_asleep", "value": "off"}),
    ("start", {"state": "No Power"}),
    ("stop", {"power": "7"}),
    ("stop", {"evidence_age": AGE}),  # before the command settled
    ("stop", {"state_age": 610, "evidence_age": 600}),  # reconnect replay
    ("stop", {"value": "unavailable"}),
    ("stop", {"device": "device-b"}),
    # Present going off says nothing about a car that is still plugged in.
    ("stop", {"present": "off", "evidence": "binary_sensor.bridge_a_present", "value": "off"}),
])
async def test_unproven_reading_keeps_the_attempt_held(harness, operation, reads):
    hass, entry = harness
    _seed(hass, entry, operation=operation, age=AGE)
    _reads(hass, **reads)

    retired, _reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)

    assert not retired
    assert recovery.get_vehicle_route(hass, entry, VIN_A)["reason"] == "ble_recovery"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["start", "stop"])
async def test_car_found_charging_is_released_but_not_as_stopped(harness, operation):
    """A Start that landed late must not hold the charging car."""
    hass, entry = harness
    runtime, _ = _seed(hass, entry, operation=operation, age=AGE)
    _reads(hass, "Charging", evidence="sensor.bridge_a_energy_added", value="3.2", power="7")

    retired, reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)

    assert retired, reason
    record = runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"]["attempt-1"]
    assert record["recovery_retired"].get("stopped_proven") is not True


@pytest.mark.asyncio
async def test_bridge_with_a_connection_or_receipt_sensor_keeps_its_own_rule(harness):
    hass, entry = harness
    _seed(hass, entry, age=AGE)
    for extra, value in (("binary_sensor.bridge_a_ble_status", "on"),
                         ("sensor.bridge_a_charging_received", "bad")):
        _reads(hass)
        hass.entities[extra] = _Entity(extra, device="device-a")
        hass.states_by_id[extra] = _State(extra, value, datetime.now(timezone.utc))
        retired, _reason = await recovery.async_expire_settled_ble_attempts(hass, entry, VIN_A, None)
        assert not retired


@pytest.mark.asyncio
async def test_worker_releases_the_car_without_a_cloud_read(harness, monkeypatch):
    hass, entry = harness
    runtime, _ = _seed(hass, entry, operation="stop", age=AGE)
    _reads(hass)
    reads = []
    worker, restarts = _worker(hass, entry, runtime, monkeypatch, reads)

    await worker.async_tick()

    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
    assert reads == [] and restarts == []
