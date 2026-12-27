"""Stop an unreachable Tesla at the Sigenergy AC charger it is plugged into.

PowerSync normally controls a Tesla directly. When every configured route to
the car is down, a car that starts charging by itself cannot be stopped. With
the opt-in ``sigenergy_backup_stop_enabled`` setting, PowerSync may stop the
EVAC instead. It never starts charging this way: the only start command sent
undoes PowerSync's own backup stop, just before it starts the reachable car.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .const import (
    CONF_EV_PROVIDER,
    CONF_SIGENERGY_BACKUP_STOP_ENABLED,
    DOMAIN,
    EV_PROVIDER_BOTH,
    EV_PROVIDER_FLEET_API,
    EV_PROVIDER_HA_TESLA_BLE,
    EV_PROVIDER_TESLA_BLE,
    EV_PROVIDER_TESLEMETRY_BT,
    SIGENERGY_CHARGER_EVAC,
)

_LOGGER = logging.getLogger(__name__)

_RUNTIME_KEY = "power_sync_sigenergy_backup_stop"
# Several planners ask within one cycle; share one Modbus read between them.
_READ_CACHE_SECONDS = 15.0
_MIN_CHARGING_KW = 0.5
_STOPPED_KW = 0.1
# Bounds the whole charger exchange; it runs while EV control is held.
_EXCHANGE_SECONDS = 25.0
_CONFIRM_INTERVAL_SECONDS = 2.0
_EVAC_UNPLUGGED_STATE = 0x01  # A1/A2: no car connected
_EVAC_DELIVERING_STATE = 0x05  # C2: the charger is supplying the car


@dataclass
class _Runtime:
    store: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The charger PowerSync stopped and has not yet released.
    hold: dict[str, Any] | None = None
    loaded: bool = False
    read_at: float | None = None
    charging: bool = False
    warned: set[str] = field(default_factory=set)


def _config(entry: Any) -> dict[str, Any]:
    return {**(getattr(entry, "data", None) or {}), **(getattr(entry, "options", None) or {})}


def backup_stop_enabled(entry: Any) -> bool:
    """Whether the user allowed the backup stop."""
    return _config(entry).get(CONF_SIGENERGY_BACKUP_STOP_ENABLED) is True


def store_key(entry_id: str) -> str:
    return f"power_sync.sigenergy_backup_stop.{entry_id}"


async def _runtime(hass: Any, entry: Any) -> _Runtime:
    runtimes = hass.data.setdefault(_RUNTIME_KEY, {})
    runtime = runtimes.get(entry.entry_id)
    if runtime is None:
        from homeassistant.helpers.storage import Store

        runtime = runtimes[entry.entry_id] = _Runtime(Store(hass, 1, store_key(entry.entry_id)))
    if not runtime.loaded:
        stored = await runtime.store.async_load()
        if not runtime.loaded:
            runtime.hold = stored if isinstance(stored, dict) and stored.get("host") else None
            runtime.loaded = True
    return runtime


async def _set_hold(runtime: _Runtime, hold: dict[str, Any] | None) -> None:
    runtime.hold = hold
    await runtime.store.async_save(hold or {})


def _connection(hass: Any, entry: Any) -> dict[str, Any] | None:
    """Return the EVAC connection. An EVDC needs a replug after a stop."""
    from .sigenergy_charger_config import resolve_sigenergy_charger_connection

    config = resolve_sigenergy_charger_connection(entry, hass=hass)
    if (
        not str(config.get("host") or "").strip()
        or str(config.get("charger_type") or "").lower() != SIGENERGY_CHARGER_EVAC
    ):
        return None
    return {
        "host": str(config["host"]).strip(),
        "port": int(config["port"]),
        "slave_id": int(config["slave_id"]),
        "charger_type": SIGENERGY_CHARGER_EVAC,
    }


def _controller(connection: dict[str, Any]) -> Any:
    from .sigenergy_charger import SigenergyEVChargerController

    return SigenergyEVChargerController(**connection)


def _is_charging(state: Any) -> bool:
    """Whether a charger reading proves a car is drawing power from it."""
    power = getattr(state, "power_kw", None)
    return bool(getattr(state, "is_connected", False) and power is not None
                and power >= _MIN_CHARGING_KW)


def _is_stopped(state: Any) -> bool:
    power = getattr(state, "power_kw", None)
    return bool(power is not None and abs(power) <= _STOPPED_KW
                and getattr(state, "raw_state", None) != _EVAC_DELIVERING_STATE)


async def _only_tesla(hass: Any, entry: Any, vehicle_vin: str | None) -> bool:
    """Whether this is the site's only Tesla, so the charger must be its."""
    from .automations.ev_charging_planner import discover_all_tesla_vehicles
    from .tesla_ble_mapping import resolve_ble_prefixes

    wanted = str(vehicle_vin or "").upper()
    is_vin = len(wanted) == 17 and wanted.isalnum()
    if not (is_vin or wanted in ("", "_DEFAULT") or wanted.startswith("BLE_")):
        return False  # another kind of charger
    config = _config(entry)
    if (config.get(CONF_EV_PROVIDER) in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH)
            and len(resolve_ble_prefixes(hass, config)) > 1):
        return False
    vins = {
        str(vehicle.get("vin") or "").upper()
        for vehicle in await discover_all_tesla_vehicles(hass, entry)
    } - {""}
    if len(vins) > 1:
        return False
    # A Bluetooth-only car may be listed by its bridge and asked for by VIN.
    known_vins = {vin for vin in vins if not vin.startswith("BLE_")}
    return not (is_vin and known_vins and wanted not in known_vins)


async def car_unreachable(hass: Any, entry: Any, vehicle_vin: str | None) -> bool:
    """Whether every configured route to the car is down right now."""
    from .automations import actions
    from .tesla_ble import tesla_ble_vehicle_out_of_reach

    provider = _config(entry).get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)
    known = False
    if provider in (EV_PROVIDER_HA_TESLA_BLE, EV_PROVIDER_BOTH):
        from .ha_tesla_ble import command_available, configured_vehicle

        vehicle = configured_vehicle(hass, _config(entry), vehicle_vin)
        if command_available(hass, vehicle, "stop"):
            return False
        known = vehicle is not None
    if provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        prefix = actions._resolve_ble_prefix_for_vehicle(hass, entry, vehicle_vin)
        # In Both, a car set up in ha-tesla-ble needs no ESPHome bridge.
        if not prefix and not known:
            return False
        known = True
        if (prefix and actions._is_ble_available(hass, prefix)
                and not tesla_ble_vehicle_out_of_reach(hass, prefix)):
            return False
    if provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        from .teslemetry_bluetooth_commands import resolve_command

        known = True
        if resolve_command(hass, vehicle_vin, "stop") is not None:
            return False
        prefix = actions._resolve_teslemetry_bt_prefix_for_vehicle(hass, entry, vehicle_vin)
        if actions._is_teslemetry_bt_available(hass, prefix):
            return False
    if provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        known = True
        entity_id = await actions._tesla_ha_command_entity(
            hass, entry, {"vehicle_vin": vehicle_vin}, "stop"
        )
        state = hass.states.get(entity_id) if entity_id else None
        if (state is not None and str(state.state).lower() != "unavailable"
                and actions._is_api_credit_available(
                    actions._tesla_credit_scope(hass, entity_id))):
            return False
    return known


def _last_known_away(hass: Any, vehicle_vin: str | None) -> bool:
    """Whether the car was last seen somewhere else, so another car may be charging."""
    cache = (hass.data.get(DOMAIN) or {}).get("_ev_location_cache") or {}
    return cache.get(vehicle_vin or "_default") not in (None, "home", "unknown", "unavailable")


async def _forget_finished_hold(runtime: _Runtime, state: Any) -> None:
    """Drop a hold once the car was unplugged or charging was started again."""
    if runtime.hold is not None and (
        getattr(state, "raw_state", None) == _EVAC_UNPLUGGED_STATE or _is_charging(state)
    ):
        await _set_hold(runtime, None)


async def _applies(hass: Any, entry: Any, vehicle_vin: str | None, runtime: _Runtime) -> bool:
    if _last_known_away(hass, vehicle_vin) or not await car_unreachable(hass, entry, vehicle_vin):
        return False
    if not await _only_tesla(hass, entry, vehicle_vin):
        if "several" not in runtime.warned:
            runtime.warned.add("several")
            _LOGGER.warning(
                "Sigenergy backup stop is not used: PowerSync knows more than one "
                "Tesla and cannot tell which one is on the charger"
            )
        return False
    return True


async def unreachable_car_charging(hass: Any, entry: Any, vehicle_vin: str | None) -> bool:
    """Whether the unreachable Tesla is charging, as measured by the EVAC."""
    if entry is None or not backup_stop_enabled(entry):
        return False
    try:
        runtime = await _runtime(hass, entry)
        if not await _applies(hass, entry, vehicle_vin, runtime):
            return False
        async with runtime.lock:
            now = time.monotonic()
            if runtime.read_at is not None and now - runtime.read_at < _READ_CACHE_SECONDS:
                return runtime.charging
            connection = _connection(hass, entry)
            if connection is None:
                return False
            controller = _controller(connection)
            try:
                state = await controller.read_state()
            finally:
                await controller.disconnect()
            runtime.read_at = time.monotonic()
            runtime.charging = _is_charging(state)
            await _forget_finished_hold(runtime, state)
            return runtime.charging
    except Exception as err:  # evidence only; never blocks normal control
        _LOGGER.debug("Sigenergy backup stop: charger check failed: %s", err)
        return False


async def async_backup_stop(hass: Any, entry: Any, params: dict[str, Any]) -> bool:
    """Stop the EVAC after a Tesla Stop failed. True only once confirmed."""
    if (not backup_stop_enabled(entry) or params.get("_ev_cleanup_only")
            or params.get("_force_tesla_stop_request")):
        return False
    vehicle_vin = params.get("vehicle_vin") or params.get("vehicle_id")
    try:
        runtime = await _runtime(hass, entry)
        if not await _applies(hass, entry, vehicle_vin, runtime):
            return False
        connection = _connection(hass, entry)
        if connection is None:
            _LOGGER.warning("Sigenergy backup stop needs a Sigenergy EVAC host in EV Charging options")
            return False
        async with runtime.lock:
            controller = _controller(connection)
            try:
                async with asyncio.timeout(_EXCHANGE_SECONDS):
                    state = await controller.read_state()
                await _forget_finished_hold(runtime, state)
                if not _is_charging(state):
                    # Only a stop PowerSync itself made may report success.
                    return runtime.hold is not None and _is_stopped(state)
                # Record the hold first: a write with a lost reply may still
                # have stopped the charger, and must be undone later.
                await _set_hold(runtime, {**connection, "vehicle": str(vehicle_vin or "")})
                try:
                    async with asyncio.timeout(_EXCHANGE_SECONDS):
                        if not await controller.stop_charging():
                            _LOGGER.warning("Sigenergy backup stop was not accepted by the charger")
                            return False
                        while True:
                            await asyncio.sleep(_CONFIRM_INTERVAL_SECONDS)
                            if _is_stopped(await controller.read_state()):
                                break
                except TimeoutError:
                    _LOGGER.warning(
                        "Sigenergy backup stop was sent but the charger did not confirm it")
                    return False
                _LOGGER.warning(
                    "The car could not be reached, so PowerSync stopped "
                    "charging at the Sigenergy charger"
                )
                return True
            finally:
                runtime.read_at = None
                await controller.disconnect()
    except Exception as err:
        _LOGGER.error("Sigenergy backup stop failed: %s", err)
        return False


async def async_release_backup_stop(hass: Any, entry: Any) -> None:
    """Undo PowerSync's own backup stop as it sends the car a Start.

    Runs even when the setting has since been turned off, so a stop never
    outlives it.
    """
    try:
        runtime = await _runtime(hass, entry)
    except Exception as err:
        _LOGGER.debug("Sigenergy backup stop record could not be read: %s", err)
        return
    if runtime.hold is None:
        return
    try:
        async with runtime.lock:
            hold = runtime.hold
            if hold is None:
                return
            # The charger may have a new address since the stop.
            controller = _controller(_connection(hass, entry) or {
                key: hold[key] for key in ("host", "port", "slave_id", "charger_type")
            })
            try:
                async with asyncio.timeout(_EXCHANGE_SECONDS):
                    state = await controller.read_state()
                    await _forget_finished_hold(runtime, state)
                    if runtime.hold is None:
                        return
                    # A fault or starting charger keeps the hold for the next Start.
                    if getattr(state, "is_connected", False) and await controller.start_charging():
                        await _set_hold(runtime, None)
                        _LOGGER.info("Re-enabled the Sigenergy charger after a backup stop")
                        return
            finally:
                runtime.read_at = None
                await controller.disconnect()
    except Exception as err:
        _LOGGER.debug("Sigenergy backup stop release failed: %s", err)
    _LOGGER.warning(
        "Could not re-enable the Sigenergy charger after a backup stop. "
        "If the car does not charge, start it in the Sigenergy app"
    )
