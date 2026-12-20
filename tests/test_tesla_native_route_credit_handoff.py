"""A credit-exhausted cloud pin must hand a Both-mode car to its BLE bridge.

Live 2026-12-21: TESSY's route was pinned to Teslemetry by an earlier charge
limit write. The Teslemetry account ran out of command credits, so the 03:12
departure top-up failed on "credits exhausted" eleven times until 05:00 while
the car's mapped BLE bridge stayed connected.
"""
from __future__ import annotations

import time
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from test_ev_ocpp_actions import _Entry, actions
from test_tesla_ble_attempt_expiry import fake_ownership  # noqa: F401  (fixture import)
from test_tesla_ev_stock_recovery import (  # noqa: F401  (fixture import)
    VIN_A,
    harness,
    recovery,
)

ROUTE = {"kind": "ha", "entity_id": "number.car_a_charge_limit"}


def _seed_pin(hass, entry, *, attempts=None, hazards=None):
    runtime = hass.data["power_sync"][entry.entry_id]
    sidecar = runtime["_tesla_ev_recovery_sidecar"]
    sidecar["recovery"]["vehicles"] = {VIN_A: {
        "attempts": attempts or {}, "hazards": hazards or {}, "route": dict(ROUTE)}}
    runtime[recovery.RECOVERY_KEY] = deepcopy(sidecar["recovery"])
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("unusable,released", [(True, True), (False, False)])
async def test_settled_cloud_pin_is_released_only_when_its_provider_is_unusable(
        harness, unusable, released):
    hass, entry = harness
    runtime = _seed_pin(hass, entry)
    seen = []

    def check(route):
        seen.append(route.get("entity_id"))
        return unusable

    result = await recovery.async_release_native_route_provider_unusable(
        hass, entry, VIN_A, authorize=lambda: True, unusable=check)

    assert result is released
    assert seen == [ROUTE["entity_id"]]
    route = runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"]
    assert (route is None) is released


@pytest.mark.asyncio
async def test_unresolved_cloud_attempt_keeps_the_pin(harness):
    """An unknown cloud write could still land, so BLE must not take over."""
    hass, entry = harness
    runtime = _seed_pin(hass, entry, attempts={"attempt-1": {
        "attempt_id": "attempt-1", "operation": "start", "outcome": "sent_unknown",
        "submitted_epoch": time.time() - 30, "route": dict(ROUTE)}})
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    result = await recovery.async_release_native_route_provider_unusable(
        hass, entry, VIN_A, authorize=lambda: True, unusable=lambda route: True)

    assert result is False
    assert runtime[recovery.RECOVERY_KEY] == before


@pytest.mark.asyncio
async def test_ble_pin_is_never_released_as_a_cloud_pin(harness):
    hass, entry = harness
    runtime = _seed_pin(hass, entry)
    runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"] = {
        "kind": "ble", "entity_id": "switch.bridge_a_charger"}
    before = deepcopy(runtime[recovery.RECOVERY_KEY])

    result = await recovery.async_release_native_route_provider_unusable(
        hass, entry, VIN_A, authorize=lambda: True, unusable=lambda route: True)

    assert result is False
    assert runtime[recovery.RECOVERY_KEY] == before


# --- Route selection in actions.py ---------------------------------------


@pytest.fixture
def handoff(monkeypatch):
    """Isolate the actions helper from HA: bridge, credits and the release."""
    entry = _Entry()
    entry.data = {}
    entry.options = {"ev_provider": "both"}
    state = {"ble_available": True, "released": []}
    monkeypatch.setattr(actions, "_api_credit_exhausted", {})
    monkeypatch.setattr(actions, "_api_credit_last_exhausted", {})
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle",
                        lambda hass, entry, vin: "bridge_a")
    monkeypatch.setattr(actions, "_is_ble_available",
                        lambda hass, prefix: state["ble_available"])
    monkeypatch.setattr(actions, "_tesla_credit_scope", lambda hass, entity: "teslemetry")
    monkeypatch.setattr(actions, "_tesla_transport_authority",
                        lambda *args, **kwargs: (lambda: True))

    async def release(hass, entry, vehicle, *, authorize, unusable):
        state["released"].append((vehicle, unusable(dict(ROUTE)), authorize()))
        return True

    import power_sync.tesla_ev_recovery as recovery_module
    monkeypatch.setattr(recovery_module, "async_release_native_route_provider_unusable", release)
    return entry, state


async def _select(entry, operation="rate", route=None, params=None):
    return await actions._tesla_release_native_route_without_credits(
        object(), entry, {"vehicle_vin": VIN_A} if params is None else params,
        operation, VIN_A, dict(ROUTE) if route is None else route)


@pytest.mark.asyncio
async def test_credit_failure_hands_the_car_to_ble_after_the_cooldown_ends(handoff):
    """The 15-minute retry cooldown ended before each 15-minute retry overnight."""
    entry, state = handoff
    actions._mark_api_credits_exhausted("teslemetry")
    expired = datetime.now() - timedelta(minutes=actions.API_CREDIT_COOLDOWN_MINUTES + 1)
    actions._api_credit_exhausted["teslemetry"] = expired
    actions._api_credit_last_exhausted["teslemetry"] = expired
    assert actions._is_api_credit_available("teslemetry")

    for operation in ("start", "rate", "limit"):
        assert await _select(entry, operation) is True

    assert state["released"] == [(VIN_A, True, True)] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "no_credit_failure", "fleet_only", "ble_unavailable", "stop", "ble_route", "window_over"])
async def test_cloud_pin_is_kept_otherwise(handoff, case):
    entry, state = handoff
    if case != "no_credit_failure":
        actions._mark_api_credits_exhausted("teslemetry")
    if case == "fleet_only":
        entry.options = {"ev_provider": "fleet_api"}
    if case == "ble_unavailable":
        state["ble_available"] = False
    if case == "window_over":
        old = datetime.now() - timedelta(hours=actions.API_CREDIT_BLE_HANDOFF_HOURS, minutes=1)
        actions._api_credit_exhausted["teslemetry"] = old
        actions._api_credit_last_exhausted["teslemetry"] = old
    operation = "stop" if case == "stop" else "rate"
    route = {"kind": "ble", "entity_id": "switch.bridge_a_charger"} if case == "ble_route" else None

    assert await _select(entry, operation, route) is False
    assert state["released"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("released", [True, False])
async def test_handoff_retires_a_carried_native_start_anchor(handoff, monkeypatch, released):
    """A carried Start anchor would rebuild the cloud route right after release."""
    entry, state = handoff
    actions._mark_api_credits_exhausted("teslemetry")
    if not released:
        state["ble_available"] = False
    params = {"vehicle_vin": VIN_A, "_tesla_command_entity_id": "switch.car_a_charge"}

    assert await _select(entry, "rate", params=params) is released

    assert ("_tesla_command_entity_id" in params) is not released
