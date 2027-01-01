"""A held Bluetooth route in Both mode must still get its Stop to the car.

Ticket 275: a Tesla with only an ESPHome bridge ran in Both mode. A held or
re-paired Bluetooth route sent every Stop to the cloud charge switch, which the
car does not have. Each Stop ended in "Could not find Tesla charge switch
entity", and the finite cleanup it left behind refused every later Start.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_ocpp_actions import _Hass, _State, actions

VIN = "5YJTEST0000000101"
BRIDGE = "switch.tesla_ble_charger"
CLOUD = "switch.model_y_charge"
HELD = {
    "kind": "blocked", "vehicle_id": VIN, "reason": "ble_recovery",
    "prefix": "tesla_ble", "entity_id": BRIDGE, "entity_identity": None,
}


@pytest.fixture
def car(monkeypatch):
    import homeassistant.helpers.storage as ha_storage
    import power_sync.tesla_ev_recovery as recovery

    # Another test file's stub may be installed, depending on worker order.
    monkeypatch.setattr(ha_storage, "Store", lambda *_a, **_k: SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()), raising=False)
    entry = SimpleNamespace(
        entry_id="entry-1", data={},
        options={"ev_provider": "both", "tesla_ble_entity_prefix": "tesla_ble"})
    hass = _Hass([_State(BRIDGE, "on")])
    hass.data["power_sync"] = {"entry-1": {}}
    case = SimpleNamespace(
        hass=hass, entry=entry, held=dict(HELD), cloud=None,
        runtime=hass.data["power_sync"]["entry-1"], result=True, stops=[])

    async def send(_hass, _entry, _params, prefix, operation, _send, **_kwargs):
        case.stops.append((prefix, operation))
        return case.result, True

    async def cloud_entity(*_args, **_kwargs):
        return case.cloud

    monkeypatch.setattr(recovery, "get_vehicle_route", lambda *_a, **_k: case.held)
    monkeypatch.setattr(actions, "_resolve_ble_prefix_for_vehicle", lambda *_a: "tesla_ble")
    monkeypatch.setattr(actions, "_is_ble_available", lambda *_a: False)
    monkeypatch.setattr(actions, "_run_ble_transport_command", send)
    monkeypatch.setattr(actions, "_get_tesla_ev_entity", cloud_entity)
    monkeypatch.setattr(actions, "_wake_tesla_ev_for_command", AsyncMock(return_value=True))
    case.native = AsyncMock(return_value=SimpleNamespace(
        outcome="accepted_unconfirmed", error=None))
    monkeypatch.setattr(actions, "_run_native_tesla_service_command", case.native)
    return case


async def _stop(case, **params):
    return await actions._action_stop_ev_charging(
        case.hass, case.entry, {"vehicle_vin": VIN, "charger_type": "tesla", **params})


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["ble_recovery", "route_identity_changed"])
@pytest.mark.parametrize("params", [
    {"_user_initiated": True},
    {"owner_mode": "manual", "stop_untracked": True},
    {"_ev_cleanup_only": True, "quick_control": True, "_quick_control_obligation_id": "q1"},
])
async def test_stop_goes_to_the_bridge_when_there_is_no_cloud_switch(car, reason, params):
    car.held["reason"] = reason

    assert await _stop(car, **params) is True

    assert car.stops == [("tesla_ble", "stop")]
    car.native.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, False])
async def test_unconfirmed_bridge_stop_is_not_reported_as_stopped(car, result):
    car.result = result

    assert await _stop(car, _user_initiated=True) is result


@pytest.mark.asyncio
async def test_car_with_a_cloud_switch_keeps_using_it(car):
    car.cloud = CLOUD

    assert await _stop(car, _user_initiated=True) is True

    assert car.stops == []
    car.native.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "native_history", "bridge_missing", "bridge_unavailable",
    "recovery_running", "cloud_session"])
async def test_other_holds_still_refuse(car, case):
    params = {"_user_initiated": True}
    if case == "native_history":
        car.held.update(reason="native_recovery", prefix=None, entity_id=CLOUD)
    elif case == "bridge_missing":
        car.hass.states._states.pop(BRIDGE)
    elif case == "bridge_unavailable":
        car.hass.states._states[BRIDGE] = _State(BRIDGE, "unavailable")
    elif case == "recovery_running":
        from power_sync.tesla_ble_stop_recovery import ACTIVE_KEY

        car.runtime[ACTIVE_KEY] = {"token": "t", "vehicles": (VIN,)}
    elif case == "cloud_session":
        params["_tesla_command_entity_id"] = CLOUD

    assert await _stop(car, **params) is False

    assert car.stops == []
    car.native.assert_not_called()


@pytest.mark.asyncio
async def test_stop_never_goes_to_another_cars_bridge(car, monkeypatch):
    """Without a VIN the prefix falls back to the first configured bridge."""
    monkeypatch.setattr(
        actions, "_resolve_ble_prefix_for_vehicle",
        lambda _hass, _entry, vehicle: "second_car" if vehicle == VIN else "tesla_ble")

    result = await actions._action_stop_ev_charging(
        car.hass, car.entry,
        {"vehicle_id": VIN, "charger_type": "tesla", "_user_initiated": True})

    assert result is False
    assert car.stops == []
