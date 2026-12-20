"""In Both mode a settled cloud pin must not keep a car off its BLE bridge.

Live 2026-12-21: TESSY's route was pinned to Teslemetry by an earlier passive
charge-limit sync while the car slept. The Teslemetry account then ran out of
command credits, so the 03:12 departure top-up failed on "credits exhausted"
eleven times until 05:00 while the car's mapped BLE bridge stayed connected.
BLE is always the first path in Both mode.
"""
from __future__ import annotations

import time
from copy import deepcopy

import pytest

from test_ev_ocpp_actions import _Entry, actions
from test_tesla_ble_attempt_expiry import fake_ownership  # noqa: F401  (fixture import)
from test_tesla_ev_stock_recovery import (  # noqa: F401  (fixture import)
    VIN_A,
    harness,
    recovery,
)

ROUTE = {"kind": "ha", "entity_id": "number.car_a_charge_limit"}


def _seed_pin(hass, entry, *, attempts=None, route=None):
    runtime = hass.data["power_sync"][entry.entry_id]
    sidecar = runtime["_tesla_ev_recovery_sidecar"]
    sidecar["recovery"]["vehicles"] = {VIN_A: {
        "attempts": attempts or {}, "hazards": {}, "route": dict(route or ROUTE)}}
    runtime[recovery.RECOVERY_KEY] = deepcopy(sidecar["recovery"])
    return runtime


@pytest.mark.asyncio
async def test_settled_cloud_pin_is_released_for_ble(harness):
    hass, entry = harness
    runtime = _seed_pin(hass, entry)

    result = await recovery.async_release_native_route_for_ble(
        hass, entry, VIN_A, authorize=lambda: True)

    assert result is True
    assert runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unresolved_cloud_attempt", "ble_pin", "no_authority"])
async def test_cloud_pin_is_kept_when_release_is_unsafe(harness, case):
    """An unknown cloud write could still land, so BLE must not take over."""
    hass, entry = harness
    attempts = None
    route = None
    if case == "unresolved_cloud_attempt":
        attempts = {"attempt-1": {
            "attempt_id": "attempt-1", "operation": "start", "outcome": "sent_unknown",
            "submitted_epoch": time.time() - 30, "route": dict(ROUTE)}}
    if case == "ble_pin":
        route = {"kind": "ble", "entity_id": "switch.bridge_a_charger"}
    runtime = _seed_pin(hass, entry, attempts=attempts, route=route)
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    result = await recovery.async_release_native_route_for_ble(
        hass, entry, VIN_A, authorize=lambda: case != "no_authority")

    assert result is False
    assert runtime[recovery.RECOVERY_KEY] == before


# --- Route selection in actions.py ---------------------------------------


@pytest.fixture
def handoff(monkeypatch):
    """Isolate the actions helper from HA: bridge and the release."""
    entry = _Entry()
    entry.data = {}
    entry.options = {"ev_provider": "both"}
    state = {"ble_available": True, "released": [], "release_result": True}
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle",
                        lambda hass, entry, vin: "bridge_a")
    monkeypatch.setattr(actions, "_is_ble_available",
                        lambda hass, prefix: state["ble_available"])
    monkeypatch.setattr(actions, "_tesla_transport_authority",
                        lambda *args, **kwargs: (lambda: True))

    async def release(hass, entry, vehicle, *, authorize):
        state["released"].append((vehicle, authorize()))
        return state["release_result"]

    import power_sync.tesla_ev_recovery as recovery_module
    monkeypatch.setattr(recovery_module, "async_release_native_route_for_ble", release)
    return entry, state


async def _select(entry, operation="rate", route=None, params=None):
    return await actions._tesla_release_native_route_for_ble(
        object(), entry, {"vehicle_vin": VIN_A} if params is None else params,
        operation, VIN_A, dict(ROUTE) if route is None else route)


@pytest.mark.asyncio
async def test_ble_goes_first_for_start_rate_and_limit(handoff):
    entry, state = handoff

    for operation in ("start", "rate", "limit"):
        assert await _select(entry, operation) is True

    assert state["released"] == [(VIN_A, True)] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("credits,released", [(True, False), (False, True)])
async def test_live_session_pin_moves_to_ble_only_when_its_provider_has_no_credits(
        handoff, monkeypatch, credits, released):
    entry, state = handoff
    monkeypatch.setattr(actions, "_tesla_credit_scope", lambda hass, entity: "teslemetry")
    monkeypatch.setattr(actions, "_is_api_credit_available", lambda scope: credits)
    route = {**ROUTE, "session_scope": {"owner_mode": "scheduled", "session_id": "s1"}}

    assert await _select(entry, "rate", route) is released

    assert len(state["released"]) == int(released)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["fleet_only", "ble_unavailable", "stop", "ble_route"])
async def test_cloud_pin_is_kept_otherwise(handoff, case):
    entry, state = handoff
    if case == "fleet_only":
        entry.options = {"ev_provider": "fleet_api"}
    if case == "ble_unavailable":
        state["ble_available"] = False
    operation = "stop" if case == "stop" else "rate"
    route = {"kind": "ble", "entity_id": "switch.bridge_a_charger"} if case == "ble_route" else None

    assert await _select(entry, operation, route) is False
    assert state["released"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("released", [True, False])
async def test_release_retires_a_carried_native_start_anchor(handoff, released):
    """A carried Start anchor would rebuild the cloud route right after release."""
    entry, state = handoff
    state["release_result"] = released
    params = {"vehicle_vin": VIN_A, "_tesla_command_entity_id": "switch.car_a_charge"}

    assert await _select(entry, "rate", params=params) is released

    assert ("_tesla_command_entity_id" in params) is not released


# --- Wake goes over BLE first --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("case,ble_wakes,cloud_wakes", [
    ("ble_wakes", 1, 0),
    ("ble_wake_fails", 1, 1),
    ("fleet_only", 0, 1),
    ("ble_unavailable", 0, 1),
])
async def test_command_wake_uses_the_paired_bridge_first(monkeypatch, case, ble_wakes, cloud_wakes):
    from types import SimpleNamespace

    entry = _Entry()
    entry.data = {}
    entry.options = {"ev_provider": "fleet_api" if case == "fleet_only" else "both"}
    hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_get_entry=lambda entry_id: entry if entry_id == entry.entry_id else None))
    calls = {"ble": [], "cloud": 0}
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle",
                        lambda hass, entry, vin: "bridge_a")
    monkeypatch.setattr(actions, "_is_ble_available",
                        lambda hass, prefix: case != "ble_unavailable")

    async def ble_wake(hass, prefix, *args, **kwargs):
        calls["ble"].append(prefix)
        return case == "ble_wakes"

    async def cloud_wake(hass, vin, *args, **kwargs):
        calls["cloud"] += 1
        return True

    monkeypatch.setattr(actions, "_wake_tesla_ble", ble_wake)
    monkeypatch.setattr(actions, "_wake_tesla_ev", cloud_wake)
    registry = SimpleNamespace(entities={})
    monkeypatch.setattr(actions.er, "async_get", lambda hass: registry)

    assert await actions._wake_tesla_ev_for_command(
        hass, VIN_A, "number.car_a_charge_current", entry.entry_id) is True

    assert calls["ble"] == ["bridge_a"] * ble_wakes
    assert calls["cloud"] == cloud_wakes
