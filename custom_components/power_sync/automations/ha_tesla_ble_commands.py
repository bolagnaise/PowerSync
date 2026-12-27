"""Send Tesla charging commands through the ``ha-tesla-ble`` integration.

This is the command half of the ha-tesla-ble route; reading the car lives in
``..ha_tesla_ble``. The action handlers call :func:`async_run_command` and get
the same three answers as from the other local routes: ``True`` (the car took
it), ``False`` (it was not applied) or ``None`` (it may have been applied, so
the command journal keeps it and nothing else is sent).
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import math
import time
from typing import Any

from ..const import CONF_EV_PROVIDER, EV_PROVIDER_HA_TESLA_BLE
from ..ha_tesla_ble import (
    ROUTE_KIND,
    HaTeslaBleVehicle,
    async_refresh,
    async_send,
    command_available,
    configured_vehicle,
    entry_config,
    read_vehicle,
    stop_report,
)

_LOGGER = logging.getLogger(__name__)

# The home import limit check needs a draw reading under 15 s old. Without
# that check, one from the integration's normal polling is recent enough.
_LIMITED_SITE_READING_SECONDS = 10
_READING_SECONDS = 60
# The car's own words for "already in that state".
_ALREADY_DONE = {"start": "is_charging", "stop": "not_charging"}
# The car's own reasons for refusing to start. Any other route gets the same.
_CAR_REFUSAL_STATES = frozenset({"complete", "disconnected", "nopower", "no_power"})


def command_vehicle(hass: Any, entry: Any, params: dict[str, Any]) -> HaTeslaBleVehicle | None:
    """Return the ha-tesla-ble car a request is for, if this route serves it."""
    return configured_vehicle(
        hass, entry_config(entry), params.get("vehicle_vin") or params.get("vehicle_id"))


def is_sole_route(entry: Any) -> bool:
    """Whether ha-tesla-ble is the only control method, with no fallback."""
    return entry_config(entry).get(CONF_EV_PROVIDER) == EV_PROVIDER_HA_TESLA_BLE


def available(hass: Any, entry: Any, vin: Any, operation: str = "start") -> bool:
    """Whether this route can send ``operation`` to the car now."""
    return command_available(hass, configured_vehicle(hass, entry_config(entry), vin), operation)


def _refusal_key(vehicle: HaTeslaBleVehicle) -> str:
    return f"{ROUTE_KIND}:{vehicle.vin}"


def _reading_max_age(hass: Any, entry: Any) -> int:
    from ..native_rate_budget import RUNTIME_KEY, site_identity

    budget = hass.data.get(RUNTIME_KEY)
    site_armed = getattr(budget, "site_armed", None)
    if callable(site_armed) and site_armed(site_identity(entry)):
        return _LIMITED_SITE_READING_SECONDS
    return _READING_SECONDS


def _bounded_amps(hass: Any, entity_id: str, amps: int) -> int:
    """Keep a rate inside the range the car reports for its charger."""
    from . import actions

    state = hass.states.get(entity_id)
    low = (actions._tesla_charge_current_positive_floor(hass, entity_id)
           or actions.TESLA_UNKNOWN_CHARGER_SAFE_AMPS)
    try:
        high = math.floor(float(state.attributes.get("max")))
    except (AttributeError, TypeError, ValueError):
        high = 32
    return max(low, min(max(low, high), int(amps)))


async def _send(
    hass: Any, entry: Any, params: dict[str, Any], vehicle: HaTeslaBleVehicle,
    operation: str, entity_id: str, value: int | None,
) -> bool | None:
    from . import actions

    authorized = actions._tesla_legacy_transport_authorized
    if not await authorized():
        return False
    if operation in ("start", "rate"):
        await async_refresh(hass, vehicle, max_age=_reading_max_age(hass, entry))
        if operation == "rate":
            requested, value = value, _bounded_amps(hass, entity_id, value)
            if value < requested:
                params["_tesla_entity_range_fallback_amps"] = value
                params["max_charge_amps"] = value
        if not await actions.prepare_ev_submission(
                hass, entity_id, operation=operation,
                **({"amps": value} if operation == "rate" else {})):
            return False
        if operation == "start":
            await actions._release_sigenergy_backup_stop(hass)
        if not await authorized():
            return False

    async def submit() -> None:
        if operation in ("start", "stop"):
            await actions._tesla_call_service(
                hass, "switch", "turn_on" if operation == "start" else "turn_off",
                {"entity_id": entity_id}, blocking=True)
        else:
            await actions._tesla_call_service(
                hass, "number", "set_value",
                {"entity_id": entity_id, "value": value}, blocking=True)

    sent_at = time.time()
    result = await async_send(hass, vehicle, operation, submit, value=value)
    if result.outcome == "accepted":
        _LOGGER.info("ha-tesla-ble: %s%s accepted by Tesla ...%s", operation,
                     "" if value is None else f" {value}", vehicle.vin[-4:])
        return True
    if result.outcome == "unknown":
        _LOGGER.warning("ha-tesla-ble: no clear answer to %s for Tesla ...%s: %s",
                        operation, vehicle.vin[-4:], result.detail)
        return None
    # Not sent, or answered with a refusal: the car did not apply it.
    actions._tesla_submission_mark_prewrite_rejection()
    if result.outcome == "refused" and operation in ("start", "stop"):
        if _ALREADY_DONE[operation] in result.detail.lower():
            return True
        await async_refresh(hass, vehicle, max_age=0, timeout=10, wake=False)
        reading = read_vehicle(hass, vehicle)
        if reading is not None and reading.age_seconds <= _READING_SECONDS:
            if operation == "start":
                done_at = reading.observed_at.timestamp() if reading.is_charging else 0
            else:
                done_at = (stop_report(reading) or {}).get("timestamp", 0)
            if done_at > sent_at:
                # Refused because the car is already in the requested state. A
                # report from before the command cannot show that.
                return True
            if operation == "start" and reading.state_key in _CAR_REFUSAL_STATES:
                reason = f"car refused Start: {reading.charging_state}"
                params["_tesla_ble_car_refusal"] = reason
                actions._tesla_ble_note_start_refusal(hass, _refusal_key(vehicle), reason)
    _LOGGER.warning("ha-tesla-ble: %s not applied for Tesla ...%s: %s",
                    operation, vehicle.vin[-4:], result.detail)
    return False


def _start_held_by_refusal(hass: Any, params: dict[str, Any], vehicle: HaTeslaBleVehicle) -> bool:
    """Wait out the car's own refusal instead of repeating the same Start."""
    from . import actions

    key = _refusal_key(vehicle)
    params.pop("_tesla_ble_car_refusal", None)
    refused = actions._tesla_ble_start_refusal_backoff(hass, key)
    if refused is None:
        return False
    if params.get("_user_initiated"):
        actions._tesla_ble_clear_start_refusal(hass, key)
        return False
    params["_tesla_ble_car_refusal"] = refused
    actions._unmark_boost_start_submitted(params, "start", refused)
    return True


def _record_start_refusal(hass: Any, entry: Any, params: dict[str, Any]) -> None:
    from . import actions
    from .ev_ownership import record_ev_refusal

    record_ev_refusal(
        hass, entry, actions._ev_action_loadpoint_id(params), command="start",
        reason=params["_tesla_ble_car_refusal"], source="vehicle")


async def async_run_command(
    hass: Any, entry: Any, params: dict[str, Any], operation: str,
    authorize: Callable[[], Any], value: int | None = None,
) -> tuple[bool, bool | None]:
    """Run one journaled command. Returns ``(handled, result)``.

    ``handled`` is False when this route cannot serve the car now, or when a
    failure may be retried on the next route. A car that refused the Start
    itself would refuse it on every route, so that answer is final.
    """
    from . import actions

    sole = is_sole_route(entry)
    vehicle = command_vehicle(hass, entry, params)
    if not command_available(hass, vehicle, operation):
        if sole:
            _LOGGER.warning(
                "ha-tesla-ble: %s not sent; the car is not set up in that integration, "
                "is out of Bluetooth range, or its key does not allow it", operation)
        return sole, False
    if (params.get("vehicle_vin") or params.get("vehicle_id") or "_default") == "_default":
        # The only car: the journal and its authority checks need its identity.
        params["vehicle_vin"] = vehicle.vin
    entity_id = vehicle.command_entity(operation)
    if operation == "start" and _start_held_by_refusal(hass, params, vehicle):
        _record_start_refusal(hass, entry, params)
        return True, False
    if operation == "limit" and "_target_sync_current" in params:
        # A passive target sync never wakes the car, and never becomes a paid
        # cloud write while this route is available.
        reading = read_vehicle(hass, vehicle)
        if reading is None or not reading.awake_now:
            return True, None

    async def send() -> bool | None:
        return await actions._run_tesla_legacy_with_authority(
            authorize,
            lambda: _send(hass, entry, params, vehicle, operation, entity_id, value),
            hass=hass, entity_ids=(entity_id,))

    result, _ = await actions._run_teslemetry_bt_transport_command(
        hass, entry, params, None, operation, send,
        local_route={"kind": ROUTE_KIND}, command_entity=entity_id)
    if operation == "start":
        if result:
            actions._tesla_ble_clear_start_refusal(hass, _refusal_key(vehicle))
        elif result is False:
            actions._unmark_boost_start_submitted(
                params, "start",
                params.get("_tesla_ble_car_refusal") or "Start was refused before reaching the car")
            if params.get("_tesla_ble_car_refusal"):
                _record_start_refusal(hass, entry, params)
                return True, False
    if operation == "limit" and result is False and "_target_sync_current" in params:
        return True, None
    return sole or result is not False, result
