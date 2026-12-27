"""Read and control a Tesla through the ``ha-tesla-ble`` integration.

``yoziru/ha-tesla-ble`` talks to the car over Home Assistant's own Bluetooth
adapters and proxies, without an ESPHome Tesla BLE bridge. Its Home Assistant
domain is ``tesla_ble``, which is also the name of PowerSync's ESPHome control
method, so PowerSync calls this route ``ha_tesla_ble`` everywhere.

Two things differ from the other local routes:

* Every entity is rewritten on each integration update, including a Bluetooth
  signal change, so Home Assistant's timestamps say nothing about when the car
  was read. The integration records the real time per telemetry group; only
  that time is used as evidence here.
* A service call returns once the request is written to the radio. The car's
  answer arrives later in the integration's "last command" text.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
import re
import time
from typing import Any

from .const import (
    CONF_EV_PROVIDER,
    DOMAIN,
    EV_PROVIDER_BOTH,
    EV_PROVIDER_HA_TESLA_BLE,
    HA_TESLA_BLE_DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

ROUTE_KIND = "ha_tesla_ble"
# Names this source where other local reports name their bridge prefix.
SOURCE_NAME = "ha-tesla-ble"
COMMAND_NAMES = {
    "start": "Start Charging",
    "stop": "Stop Charging",
    "rate": "Set Charging Amps",
    "limit": "Set Charging Limit",
    "wake": "Wake",
}
COMMAND_KEYS = {
    "start": "switch_charging",
    "stop": "switch_charging",
    "rate": "number_charge_amps",
    "limit": "number_charge_limit",
    "wake": "button_wake",
}
# The car may need waking first, so a command can take this long to answer.
COMMAND_RESULT_SECONDS = 60
READBACK_SECONDS = 20
REFRESH_SECONDS = 40
ASLEEP_STATUS_MAX_AGE_SECONDS = 180
# A charge report older than this no longer describes a car out of range.
REPORT_MAX_AGE_SECONDS = 600
_POLL_SECONDS = 0.25
_CHARGING_STATES = frozenset({"charging", "starting"})
_STOPPED_STATES = frozenset({"stopped", "complete", "disconnected", "nopower", "no_power"})
_VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def uses_ha_tesla_ble(config: Mapping[str, Any]) -> bool:
    """Whether the selected Tesla control method may use ha-tesla-ble."""
    return config.get(CONF_EV_PROVIDER) in (EV_PROVIDER_HA_TESLA_BLE, EV_PROVIDER_BOTH)


def entry_config(entry: Any) -> dict[str, Any]:
    """Return a config entry's data with its options applied."""
    return {**(getattr(entry, "data", None) or {}), **(getattr(entry, "options", None) or {})}


@dataclass(frozen=True, slots=True)
class HaTeslaBleVehicle:
    """One car's exact ha-tesla-ble config entry, device and entities."""

    vin: str
    config_entry_id: str
    device_id: str
    entities: Mapping[str, str]

    def command_entity(self, operation: str) -> str | None:
        """Return the entity that carries out one command, if the key allows it."""
        return self.entities.get(COMMAND_KEYS[operation])


@dataclass(frozen=True, slots=True)
class HaTeslaBleReading:
    """The car's last charging report and when the car sent it."""

    vin: str
    name: str
    observed_at: datetime | None
    asleep: bool | None
    status_observed_at: datetime | None
    charge: Mapping[str, Any]

    @property
    def charging_state(self) -> str:
        return str(self.charge.get("charging_state") or "").strip()

    @property
    def state_key(self) -> str:
        return self.charging_state.lower().replace(" ", "_")

    @property
    def is_charging(self) -> bool:
        return self.state_key in _CHARGING_STATES and not self.asleep_now

    @property
    def is_stopped(self) -> bool:
        """The car's state word alone; ``stop_report`` also checks the draw."""
        return self.state_key in _STOPPED_STATES

    @property
    def reports_draw(self) -> bool:
        """The report shows current or power, whatever its state word says."""
        return bool(_finite(self.charge.get("charger_actual_current")) or self.power_kw)

    @property
    def asleep_now(self) -> bool:
        """A recent status report shows the car asleep, so it cannot charge.

        A newer charge report that shows charging or draw means it woke since.
        """
        if self.asleep is not True or not (
                0 <= _age(self.status_observed_at) <= ASLEEP_STATUS_MAX_AGE_SECONDS):
            return False
        woke = self.observed_at is not None and self.observed_at > self.status_observed_at
        return not (woke and (self.state_key in _CHARGING_STATES or self.reports_draw))

    @property
    def awake_now(self) -> bool:
        """A recent status report shows the car awake; an old one proves nothing."""
        return self.asleep is False and 0 <= _age(self.status_observed_at) <= ASLEEP_STATUS_MAX_AGE_SECONDS

    @property
    def soc(self) -> float | None:
        value = _finite(self.charge.get("battery_level"))
        return value if value is not None and value <= 100 else None

    @property
    def power_kw(self) -> float | None:
        """Measured draw, preferring the value derived from volts and amps."""
        watts = _finite(self.charge.get("charger_power_w"))
        if watts is not None:
            return watts / 1000
        return _finite(self.charge.get("charger_power"))

    @property
    def current_amps(self) -> float | None:
        """Measured current per phase; a sleeping car draws nothing."""
        return 0.0 if self.asleep_now else _finite(self.charge.get("charger_actual_current"))

    @property
    def age_seconds(self) -> float:
        """Seconds since the car sent this report; infinite when unknown."""
        return _age(self.observed_at)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _age(value: datetime | None) -> float:
    return math.inf if value is None else time.time() - value.timestamp()


def _registrations(hass: Any) -> list[Any]:
    from homeassistant.helpers import entity_registry as er

    try:
        entities = er.async_get(hass).entities
        rows = list(entities.values())
    except (AttributeError, KeyError, TypeError):
        return []
    return [
        row for row in rows
        if getattr(row, "platform", None) == HA_TESLA_BLE_DOMAIN
        and getattr(row, "disabled_by", None) is None
    ]


def resolve_vehicle(hass: Any, vin: Any) -> HaTeslaBleVehicle | None:
    """Return one VIN's exact ha-tesla-ble entities, or None.

    Entities are matched by the integration's own ``<VIN>_<key>`` unique ID, so
    renamed entities keep working. Anything ambiguous returns None.
    """
    wanted = str(vin or "").strip().upper()
    if not _VIN.fullmatch(wanted):
        return None
    entities: dict[str, str] = {}
    owners: set[tuple[str, str]] = set()
    for row in _registrations(hass):
        unique_id = str(getattr(row, "unique_id", None) or "")
        if unique_id[:18].upper() != f"{wanted}_":
            continue
        entry_id = getattr(row, "config_entry_id", None)
        device_id = getattr(row, "device_id", None)
        key = unique_id[18:]
        if not entry_id or not device_id or key in entities:
            return None
        owners.add((str(entry_id), str(device_id)))
        entities[key] = str(row.entity_id)
    if len(owners) != 1:
        return None
    entry_id, device_id = owners.pop()
    return HaTeslaBleVehicle(wanted, entry_id, device_id, entities)


def known_vins(hass: Any) -> list[str]:
    """Return every VIN that ha-tesla-ble has entities for."""
    found = {
        str(getattr(row, "unique_id", None) or "")[:17].upper()
        for row in _registrations(hass)
        if str(getattr(row, "unique_id", None) or "")[17:18] == "_"
    }
    return sorted(vin for vin in found if _VIN.fullmatch(vin))


def configured_vins(hass: Any, config: Mapping[str, Any]) -> list[str]:
    """Return ha-tesla-ble VINs when the selected control method uses them."""
    return known_vins(hass) if uses_ha_tesla_ble(config) else []


def configured_vehicle(
    hass: Any, config: Mapping[str, Any], vin: Any,
) -> HaTeslaBleVehicle | None:
    """Resolve a car for this PowerSync entry's selected control method.

    A command with no VIN is accepted only when ha-tesla-ble is the sole
    control method and it has exactly one car.
    """
    if not uses_ha_tesla_ble(config):
        return None
    if not vin or vin == "_default":
        if config.get(CONF_EV_PROVIDER) != EV_PROVIDER_HA_TESLA_BLE:
            return None
        vins = known_vins(hass)
        if len(vins) != 1:
            return None
        vin = vins[0]
    return resolve_vehicle(hass, vin)


def _manager(hass: Any, vehicle: HaTeslaBleVehicle) -> Any:
    """Return the loaded integration's vehicle manager for this exact VIN."""
    try:
        entry = hass.config_entries.async_get_entry(vehicle.config_entry_id)
    except AttributeError:
        return None
    manager = getattr(entry, "runtime_data", None)
    if str(getattr(manager, "vin", "") or "").upper() != vehicle.vin:
        return None
    return manager


def command_available(hass: Any, vehicle: HaTeslaBleVehicle | None, operation: str) -> bool:
    """Whether the car is reachable and its key may carry out ``operation``.

    The integration marks its controls unavailable once the car stops
    answering or rejects the key. ``unknown`` is a reachable car that has not
    reported charging yet.
    """
    entity_id = vehicle.command_entity(operation) if vehicle is not None else None
    state = hass.states.get(entity_id) if entity_id else None
    return state is not None and str(state.state).lower() != "unavailable"


def read_vehicle(hass: Any, vehicle: HaTeslaBleVehicle | None) -> HaTeslaBleReading | None:
    """Return the car's last charging report with the time the car sent it."""
    manager = _manager(hass, vehicle) if vehicle is not None else None
    charge = getattr(manager, "charge_state", None)
    observed = getattr(manager, "state_observed_at", None)
    if not isinstance(charge, Mapping) or not isinstance(observed, Mapping):
        return None
    status = getattr(manager, "vehicle_status", None)
    asleep = status.get("asleep") if isinstance(status, Mapping) else None
    return HaTeslaBleReading(
        vin=vehicle.vin,
        name=str(getattr(manager, "device_name", None) or f"Tesla {vehicle.vin[-6:]}"),
        observed_at=_utc(observed.get("charge_state")),
        asleep=asleep if isinstance(asleep, bool) else None,
        status_observed_at=_utc(observed.get("vehicle_status")),
        charge=dict(charge),
    )


def entry_reading(hass: Any, entry: Any, vin: Any) -> HaTeslaBleReading | None:
    """Return a reading when this entry's control method uses ha-tesla-ble."""
    return read_vehicle(hass, configured_vehicle(hass, entry_config(entry), vin))


def domain_reading(hass: Any, vin: Any) -> HaTeslaBleReading | None:
    """Return a reading when any PowerSync entry uses ha-tesla-ble.

    For readers that are given a car but no config entry.
    """
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except AttributeError:
        return None
    for entry in entries if isinstance(entries, (list, tuple)) else ():
        reading = entry_reading(hass, entry, vin)
        if reading is not None:
            return reading
    return None


def at_home(hass: Any, entry: Any, vin: Any) -> bool:
    """Whether the car is in Bluetooth range now.

    Out of range is not proof that the car is away: a car asleep behind a wall
    or a busy adapter looks the same, so callers treat it as unknown.
    """
    vehicle = configured_vehicle(hass, entry_config(entry), vin)
    entity_id = vehicle.entities.get("tracker") if vehicle is not None else None
    state = hass.states.get(entity_id) if entity_id else None
    return state is not None and str(state.state).lower() == "home"


def plugged_in(hass: Any, entry: Any, vin: Any) -> bool | None:
    """Return whether the car reports a plugged-in cable, or None if unknown.

    A sleeping car sends no new charge report, so its last one stands while the
    car stays in Bluetooth range. Once it is out of range, an old report says
    nothing about now.
    """
    reading = entry_reading(hass, entry, vin)
    if reading is None or not reading.state_key:
        return None
    if reading.age_seconds > REPORT_MAX_AGE_SECONDS and not at_home(hass, entry, vin):
        return None
    return reading.state_key != "disconnected"


def charging_now(
    hass: Any, entry: Any, vin: Any = None, *, max_age: float | None = None,
) -> bool:
    """Whether the car (or, without a VIN, any car) reports that it is charging."""
    vins = [vin] if vin else configured_vins(hass, entry_config(entry))
    limit = REPORT_MAX_AGE_SECONDS if max_age is None else min(max_age, REPORT_MAX_AGE_SECONDS)
    return any(
        reading is not None and reading.is_charging and reading.age_seconds <= limit
        for reading in (entry_reading(hass, entry, item) for item in vins))


def battery_level(
    hass: Any, entry: Any, vin: Any = None, *, max_age: float | None = None,
) -> float | None:
    """Return the car's last battery level, or the only car's without a VIN."""
    vins = [vin] if vin else configured_vins(hass, entry_config(entry))
    if len(vins) != 1:
        return None
    reading = entry_reading(hass, entry, vins[0])
    if reading is None or (max_age is not None and reading.age_seconds > max_age):
        return None
    return reading.soc


def setting_observed_at(hass: Any, registration: Any) -> float | None:
    """When the car last reported the value of one ha-tesla-ble entity.

    None means the entity is not from ha-tesla-ble. A missing time returns 0,
    because Home Assistant's own timestamps would look falsely fresh.
    """
    if getattr(registration, "platform", None) != HA_TESLA_BLE_DOMAIN:
        return None
    reading = read_vehicle(
        hass, resolve_vehicle(hass, str(getattr(registration, "unique_id", None) or "")[:17]))
    if reading is None or reading.observed_at is None:
        return 0.0
    return reading.observed_at.timestamp()


def charge_document(reading: HaTeslaBleReading | None) -> dict[str, Any] | None:
    """Return the report in the Tesla ``charge_state`` form other readers use."""
    if reading is None or reading.observed_at is None or not reading.charging_state:
        return None
    current = _finite(reading.charge.get("charger_actual_current"))
    if current is None:
        return None
    phases = reading.charge.get("charger_effective_phases")
    if phases not in (1, 3):
        phases = reading.charge.get("charger_phases")
    return {
        "timestamp": reading.observed_at.timestamp(),
        "charging_state": reading.charging_state,
        "charger_actual_current": current,
        "charger_voltage": _finite(reading.charge.get("charger_voltage")),
        "charger_phases": phases,
        "charger_power": reading.power_kw,
        "charge_current_request": _finite(reading.charge.get("charge_current_request")),
        "charge_current_request_max": _finite(reading.charge.get("charge_current_request_max")),
        "charge_limit_soc": _finite(reading.charge.get("charge_limit_soc")),
        "battery_level": reading.soc,
    }


def charger_capability(
    hass: Any, entry: Any, vin: Any,
) -> tuple[bool, float, dict[str, Any]] | None:
    """Return plug state, report time and the attached charger's limits.

    None when the car's plug state is unknown. The current limit is the one the
    car reports for the charger it is connected to.
    """
    plugged = plugged_in(hass, entry, vin)
    document = charge_document(entry_reading(hass, entry, vin))
    if plugged is None or document is None:
        return None
    stamp = document["timestamp"]
    limit = document["charge_current_request_max"]
    voltage = document["charger_voltage"]
    capability: dict[str, Any] = {
        "max_amps": int(limit) if limit is not None and limit >= 1 else None,
        "voltage": int(voltage) if voltage is not None and 100 <= voltage <= 500 else None,
        "phases": document["charger_phases"] if document["charger_phases"] in (1, 3) else None,
        "capability_observed_at": stamp,
        "measured_current": document["charger_actual_current"],
        "measured_current_observed_at": stamp,
    }
    if document["charger_power"] is not None:
        capability["measured_power_kw"] = document["charger_power"]
        capability["measured_power_observed_at"] = stamp
    return plugged, stamp, capability


def stop_report(reading: HaTeslaBleReading | None) -> dict[str, Any] | None:
    """Return the car's own report that it draws nothing, or None.

    A sleeping car cannot charge, so a current asleep status counts. Otherwise
    the report must show a stopped state with no current and no power.
    """
    if reading is None:
        return None
    if reading.asleep_now:
        return {"prefix": SOURCE_NAME, "charging_state": "asleep",
                "timestamp": reading.status_observed_at.timestamp()}
    if reading.observed_at is None or not reading.is_stopped:
        return None
    draw = [value for value in (_finite(reading.charge.get("charger_actual_current")),
                                reading.power_kw) if value is not None]
    if any(value != 0 for value in draw) or (not draw and reading.state_key != "disconnected"):
        return None
    return {"prefix": SOURCE_NAME, "charging_state": reading.state_key,
            "timestamp": reading.observed_at.timestamp()}


def observation(hass: Any, vehicle: HaTeslaBleVehicle, *, max_age: float, after: float | None = None):
    """Return a current report in the form command recovery compares."""
    from .tesla_ev_observation import TeslaVehicleObservation

    document = charge_document(read_vehicle(hass, vehicle))
    if document is None:
        return None
    stamp = document["timestamp"]
    if not 0 <= time.time() - stamp <= max_age or (after is not None and stamp <= after):
        return None
    return TeslaVehicleObservation(
        vin=vehicle.vin,
        domain=HA_TESLA_BLE_DOMAIN,
        config_entry_id=vehicle.config_entry_id,
        device_id=vehicle.device_id,
        producer_identity=f"{HA_TESLA_BLE_DOMAIN}:{vehicle.config_entry_id}:{vehicle.device_id}",
        source_charge_timestamp=stamp,
        charge_state=document["charging_state"],
        charger_actual_current=document["charger_actual_current"],
        charger_power=document["charger_power"],
        charge_limit_soc=document["charge_limit_soc"],
        requested_current=document["charge_current_request"],
        raw_charge_state=document,
    )


async def _wait_for(check: Callable[[], Any], seconds: float) -> Any:
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value is not None or time.monotonic() >= end:
            return value
        await asyncio.sleep(_POLL_SECONDS)


async def async_refresh(
    hass: Any, vehicle: HaTeslaBleVehicle, *, max_age: float = 10,
    timeout: float = REFRESH_SECONDS, wake: bool = True,
) -> bool:
    """Ask the car for a new report unless the last one is recent enough.

    The integration wakes a sleeping car to answer, so ``wake=False`` leaves a
    car that may be asleep alone.
    """
    def fresh() -> bool | None:
        current = read_vehicle(hass, vehicle)
        return True if current is not None and 0 <= current.age_seconds <= max_age else None

    if fresh():
        return True
    reading = read_vehicle(hass, vehicle)
    before = reading.observed_at if reading is not None else None

    def answered() -> bool | None:
        current = read_vehicle(hass, vehicle)
        observed = current.observed_at if current is not None else None
        return True if observed is not None and (before is None or observed > before) else None

    if not wake and (reading is None or not reading.awake_now):
        return False
    entity_id = vehicle.entities.get("button_force_update")
    state = hass.states.get(entity_id) if entity_id else None
    if state is None or state.state == "unavailable":
        return False
    try:
        async with asyncio.timeout(timeout):
            await hass.services.async_call(
                "button", "press", {"entity_id": entity_id}, blocking=True)
            return bool(await _wait_for(answered, timeout))
    except Exception as err:  # noqa: BLE001 - a refresh is evidence only
        _LOGGER.debug("ha-tesla-ble refresh for ...%s failed: %s", vehicle.vin[-4:], err)
        return False


async def async_wake(hass: Any, vehicle: HaTeslaBleVehicle, *, timeout: float = 45) -> bool:
    """Wake the car and wait until it reports that it is awake."""
    def awake() -> bool | None:
        current = read_vehicle(hass, vehicle)
        return True if current is not None and current.awake_now else None

    if awake():
        return True
    if not command_available(hass, vehicle, "wake"):
        return False
    try:
        async with asyncio.timeout(timeout):
            await hass.services.async_call(
                "button", "press", {"entity_id": vehicle.command_entity("wake")}, blocking=True)
            return bool(await _wait_for(awake, timeout))
    except Exception as err:  # noqa: BLE001 - the caller picks another wake
        _LOGGER.debug("ha-tesla-ble wake for ...%s failed: %s", vehicle.vin[-4:], err)
        return False


@dataclass(frozen=True, slots=True)
class CommandResult:
    """What the car said about one command.

    ``outcome`` is ``accepted``, ``refused`` (the car answered no), ``not_sent``
    or ``unknown`` (it may have reached the car).
    """

    outcome: str
    detail: str = ""


def parse_last_command(text: Any, operation: str) -> CommandResult | None:
    """Read the integration's result text, or None while there is no answer."""
    name = f"{COMMAND_NAMES[operation]}: "
    if not isinstance(text, str) or not text.startswith(name):
        return None
    result = text[len(name):]
    if result == "ok":
        return CommandResult("accepted")
    if result == "skipped":
        return CommandResult("not_sent", "the integration skipped the command")
    if result.startswith("failed"):
        if result.endswith("; outcome unknown"):
            return CommandResult("unknown", result)
        return CommandResult("refused", result)
    return None


def _effect_seen(reading: HaTeslaBleReading, operation: str, value: Any) -> bool:
    if operation == "start":
        return reading.is_charging
    if operation == "stop":
        return stop_report(reading) is not None
    field = "charge_current_request" if operation == "rate" else "charge_limit_soc"
    return _finite(reading.charge.get(field)) == value


async def async_send(
    hass: Any, vehicle: HaTeslaBleVehicle, operation: str,
    submit: Callable[[], Awaitable[Any]], *, value: Any = None,
) -> CommandResult:
    """Send one command and wait for the car's answer.

    The service call returning only means the request reached the radio. When
    the answer is lost, a car report newer than the command decides if it shows
    the requested effect; otherwise the outcome stays unknown.
    """
    def last_command() -> Any:
        return getattr(_manager(hass, vehicle), "last_command", None)

    before = last_command()
    pending = f"{COMMAND_NAMES[operation]}: pending"
    error: Exception | None = None
    try:
        await submit()
    except Exception as err:  # noqa: BLE001 - classified below
        if getattr(err, "site_import_admission_denied", False):
            raise
        error = err
        if last_command() == before and before != pending:
            # Rejected by Home Assistant, the key's role or the connection
            # attempt: the integration marks a command pending before it writes.
            return CommandResult("not_sent", str(err))
    submitted_at = time.time()
    result = await _wait_for(
        lambda: parse_last_command(last_command(), operation),
        0 if error is not None else COMMAND_RESULT_SECONDS)
    if result is not None and result.outcome != "unknown":
        return result

    def confirmed() -> bool | None:
        reading = read_vehicle(hass, vehicle)
        if (reading is None or reading.observed_at is None
                or reading.observed_at.timestamp() <= submitted_at):
            return None
        return True if _effect_seen(reading, operation, value) else None

    await async_refresh(hass, vehicle, max_age=0, timeout=READBACK_SECONDS / 2)
    if await _wait_for(confirmed, READBACK_SECONDS / 2):
        return CommandResult("accepted", "confirmed by the car's next report")
    detail = result.detail if result is not None else str(error or "no answer from the car")
    return CommandResult("unknown", detail)
