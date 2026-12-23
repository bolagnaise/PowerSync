"""Shared Tesla BLE entity resolution helpers."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from .const import (
    TESLA_BLE_BINARY_CHARGE_FLAP,
    TESLA_BLE_BINARY_CHARGER,
    TESLA_BLE_BINARY_CONNECTION_STATUS,
    TESLA_BLE_BINARY_PRESENT,
    TESLA_BLE_BINARY_STATUS,
    TESLA_BLE_SENSOR_BATTERY,
    TESLA_BLE_SENSOR_CHARGE_LEVEL,
    TESLA_BLE_SENSOR_CHARGE_POWER,
    TESLA_BLE_SENSOR_CHARGE_CURRENT,
    TESLA_BLE_SENSOR_CHARGER_CURRENT,
    TESLA_BLE_SENSOR_CHARGER_POWER,
    TESLA_BLE_SENSOR_CHARGING,
    TESLA_BLE_SENSOR_CHARGING_STATE,
    TESLA_BLE_SENSOR_BLE_DISCONNECTED_TIME,
    TESLA_BLE_SWITCH_CHARGER,
    TESLA_BLE_TEXT_RUNTIME_VIN,
)

_COMPANION_SUFFIXES = {"_sample": "sample", "_received": "received"}


def _entity_registry(hass: Any) -> Any | None:
    """Return HA's entity registry, or None where it is unavailable."""
    try:
        from homeassistant.helpers import entity_registry as er

        return er.async_get(hass)
    except Exception:  # noqa: BLE001 - registry absence keeps exact-name lookup
        return None


def _registry_entries_for_device(registry: Any, device_id: str) -> list[Any]:
    entities = getattr(registry, "entities", None)
    getter = getattr(entities, "get_entries_for_device_id", None)
    if callable(getter):
        try:
            return list(getter(device_id, include_disabled_entities=False))
        except TypeError:
            return list(getter(device_id))
    values = entities.values() if hasattr(entities, "values") else ()
    return [entry for entry in values if getattr(entry, "device_id", None) == device_id]


def _normalized_name(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


# Firmware wire format v1 from command_result.h:
#   1;<seq>;<command>;<param>;refused;<reason>
_COMMAND_RESULT_FIELDS = 6
_COMMAND_RESULT_MAX_LENGTH = 255


def parse_tesla_ble_command_result(value: Any) -> dict[str, str] | None:
    """Parse the companion's car-refusal report, or None when it is not one.

    Unknown versions, results and malformed values return None so a newer or
    corrupted report can never be read as a refusal.
    """
    if not isinstance(value, str) or len(value) > _COMMAND_RESULT_MAX_LENGTH:
        return None
    parts = value.strip().split(";", _COMMAND_RESULT_FIELDS - 1)
    if len(parts) != _COMMAND_RESULT_FIELDS:
        return None
    version, seq, command, param, result, reason = (part.strip() for part in parts)
    if (
        version != "1"
        or result != "refused"
        or not seq.isdigit()
        or not command
        or not reason
        or not (param == "?" or param.lstrip("-").isdigit())
    ):
        return None
    return {
        "seq": seq,
        "command": command,
        "param": param,
        "result": result,
        "reason": reason,
    }


def get_tesla_ble_companion_state(hass: Any, entity_id: str, suffix: str) -> Any | None:
    """Return the freshness companion (``_sample``/``_received``) of a raw entity.

    The exact ``<entity>_suffix`` name is authoritative. When it is absent, the
    companion may still exist under a different entity-ID prefix: HA names new
    entities from the *current* device name, so a bridge renamed before the
    freshness package was installed yields e.g. ``garage_<prefix>_charge_power_sample``
    beside the original ``<prefix>_charge_power``. Resolve that through the
    entity registry, restricted to the same device, and only when exactly one
    candidate matches. The packet/value checks in ``get_tesla_ble_observed_at``
    still fail closed on any mismatched pairing.
    """
    if not entity_id or suffix not in _COMPANION_SUFFIXES:
        return None
    exact = hass.states.get(f"{entity_id}{suffix}")
    if exact is not None:
        return exact
    registry = _entity_registry(hass)
    if registry is None:
        return None
    try:
        raw_entry = registry.async_get(entity_id)
        device_id = getattr(raw_entry, "device_id", None)
        if raw_entry is None or not device_id:
            return None
        domain, _, raw_object = entity_id.partition(".")
        raw_name = _normalized_name(
            getattr(raw_entry, "original_name", None) or getattr(raw_entry, "name", None)
        )
        expected_name = f"{raw_name} {_COMPANION_SUFFIXES[suffix]}" if raw_name else None
        matches = set()
        for entry in _registry_entries_for_device(registry, device_id):
            candidate = str(getattr(entry, "entity_id", "") or "")
            cand_domain, _, cand_object = candidate.partition(".")
            if cand_domain != domain or candidate == entity_id:
                continue
            if getattr(entry, "disabled_by", None) is not None:
                continue
            if cand_object.endswith(f"_{raw_object}{suffix}") or (
                expected_name is not None
                and _normalized_name(getattr(entry, "original_name", None)) == expected_name
            ):
                matches.add(candidate)
        if len(matches) != 1:
            return None
        return hass.states.get(next(iter(matches)))
    except Exception:  # noqa: BLE001 - registry quirks must not break telemetry reads
        return None


def get_tesla_ble_observed_at(hass: Any, state: Any) -> datetime | None:
    """Read a bridge's receipt time, without renewing a replayed HA value.

    The optional charging-freshness package publishes ``<entity>_received``
    timestamp values on raw samples, including equal measurements which HA's
    ESPHome integration suppresses. Its state value is the receipt, not its HA
    update time. The newer ``<entity>_sample`` packet pairs a raw value and
    its timestamp; a mismatched filtered value is not fresh evidence.
    Once present, an invalid receipt must fail closed. Older
    bridges without these entities retain their existing HA timestamp contract.
    """
    if state is None:
        return None
    entity_id = getattr(state, "entity_id", "")
    sample = get_tesla_ble_companion_state(hass, entity_id, "_sample")
    if sample is not None:
        # Separate HA entities can arrive in either order. Never join a new
        # receipt to an older value while the filtered sensor is catching up.
        try:
            packet = json.loads(sample.state)
            if not isinstance(packet, dict) or type(packet.get("v")) is not int or packet["v"] != 1:
                return None
            native = packet["x"]
            if type(native) in (int, float):
                current = float(state.state)
                if not math.isfinite(native) or not math.isfinite(current) or not math.isclose(native, current, rel_tol=1e-6, abs_tol=1e-6):
                    return None
            elif not isinstance(native, str) or native != state.state:
                return None
            observed = datetime.fromisoformat(packet["t"].replace("Z", "+00:00"))
            if observed.tzinfo is None or observed.utcoffset() is None:
                return None
            observed = observed.astimezone(timezone.utc)
            return observed if observed <= datetime.now(timezone.utc) else None
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            return None
    receipt = get_tesla_ble_companion_state(hass, entity_id, "_received")
    if receipt is not None:
        try:
            observed = datetime.fromisoformat(str(receipt.state).replace("Z", "+00:00"))
            if observed.tzinfo is None or observed.utcoffset() is None:
                return None
            observed = observed.astimezone(timezone.utc)
            return observed if observed <= datetime.now(timezone.utc) else None
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None
    observed = (
        getattr(state, "last_reported", None)
        or getattr(state, "last_updated", None)
        or getattr(state, "last_changed", None)
    )
    if not isinstance(observed, datetime):
        return None
    if observed.tzinfo is None:
        return observed.replace(tzinfo=timezone.utc)
    return observed.astimezone(timezone.utc)


def get_tesla_ble_native_sample_time(hass: Any, state: Any) -> datetime | None:
    """Return the bridge-stamped time of a paired native ``_sample`` packet.

    Only the paired packet qualifies: its value and timestamp come from one
    raw vehicle response, so HA's suppression of equal values cannot age it
    and a reconnect cannot replay it as new. A bare ``_received`` receipt or
    an HA ``last_reported`` time returns None.
    """
    if state is None:
        return None
    if get_tesla_ble_companion_state(hass, getattr(state, "entity_id", ""), "_sample") is None:
        return None
    return get_tesla_ble_observed_at(hass, state)


def _first_available_state(hass: Any, entity_ids: tuple[str, ...]) -> Any | None:
    """Return the first current HA state from compatibility entity names."""
    unavailable_state = None
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None:
            continue
        if state.state not in ("unavailable", "unknown", "None", None):
            return state
        if unavailable_state is None:
            unavailable_state = state
    return unavailable_state


def _newest_finite_state(hass: Any, entity_ids: tuple[str, ...]) -> Any | None:
    """Return the newest finite compatibility reading without trusting order."""
    selected = None
    selected_at = None
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown", "None", None):
            continue
        try:
            if not math.isfinite(float(state.state)):
                continue
        except (TypeError, ValueError):
            continue
        observed_at = get_tesla_ble_observed_at(hass, state)
        if (
            selected is None
            or (
                observed_at is not None
                and (selected_at is None or observed_at > selected_at)
            )
        ):
            selected = state
            selected_at = observed_at
    return selected


def tesla_ble_status_entity_ids(prefix: str) -> tuple[str, str]:
    """Return supported bridge-status entities in compatibility order."""
    return (
        TESLA_BLE_BINARY_STATUS.format(prefix=prefix),
        TESLA_BLE_BINARY_CONNECTION_STATUS.format(prefix=prefix),
    )


class _TeslaBleLinkState:
    """BLE link state derived from the bridge's disconnected-time sensor."""

    __slots__ = ("entity_id", "state", "attributes", "last_changed",
                 "last_updated", "last_reported")

    def __init__(self, source: Any, state: str, last_changed: Any) -> None:
        self.entity_id = getattr(source, "entity_id", None)
        self.state = state
        self.attributes = {}
        self.last_updated = getattr(source, "last_updated", None)
        self.last_reported = getattr(source, "last_reported", None)
        self.last_changed = last_changed


def get_tesla_ble_connection_state(hass: Any, prefix: str) -> Any | None:
    """Return the bridge's BLE link to the car (``on`` while connected).

    PowerSync installer-image bridges (runtime ``Tesla VIN`` text entity) learn
    the car's address at runtime, but their upstream ``BLE Status`` entity is an
    advertisement-presence sensor bound to the compile-time placeholder MAC, so
    it reads ``off`` forever. On those bridges the component's own
    ``BLE Disconnected Time`` sensor is the link state: it publishes 0 once the
    link is established and counts seconds while disconnected.
    """
    connection = hass.states.get(TESLA_BLE_BINARY_CONNECTION_STATUS.format(prefix=prefix))
    if connection is None or hass.states.get(TESLA_BLE_TEXT_RUNTIME_VIN.format(prefix=prefix)) is None:
        return connection
    duration = hass.states.get(TESLA_BLE_SENSOR_BLE_DISCONNECTED_TIME.format(prefix=prefix))
    if duration is None:
        return connection
    try:
        seconds = float(duration.state)
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        return _TeslaBleLinkState(duration, "unavailable", getattr(duration, "last_changed", None))
    if seconds == 0:
        return _TeslaBleLinkState(duration, "on", getattr(duration, "last_changed", None))
    updated = getattr(duration, "last_updated", None)
    since = updated - timedelta(seconds=seconds) if isinstance(updated, datetime) else updated
    return _TeslaBleLinkState(duration, "off", since)


def get_tesla_ble_status_state(hass: Any, prefix: str) -> Any | None:
    """Return vehicle connectivity, respecting both node and BLE status.

    Older/example ESPHome bridge YAML exposes a generic node ``Status`` entity,
    while the Tesla BLE component itself exposes ``BLE Status``. A connected
    Wi-Fi node does not prove a vehicle BLE connection. When both exist they
    must both be on; retain node-only compatibility and component-only discovery.

    A bridge with neither entity may publish per-car ``Present`` instead. It is
    used here only, for discovery and nearby evidence: it stays on for minutes
    after the link drops, so it is never a connection state or connection time.
    """
    node_id, _connection_id = tesla_ble_status_entity_ids(prefix)
    node = hass.states.get(node_id)
    connection = get_tesla_ble_connection_state(hass, prefix)
    if node is not None and str(node.state).lower() != "on":
        return node
    if connection is not None:
        return connection
    if node is not None:
        return node
    return hass.states.get(TESLA_BLE_BINARY_PRESENT.format(prefix=prefix))


def tesla_ble_vehicle_out_of_reach(hass: Any, prefix: str) -> bool:
    """Whether the bridge's own vehicle signal says it cannot reach the car.

    Its last plug and charge readings are then stale. A node-only bridge has no
    vehicle signal and never qualifies.
    """
    status = get_tesla_ble_status_state(hass, prefix)
    if status is None:
        return False
    value = str(status.state).strip().lower()
    if hass.states.get(TESLA_BLE_BINARY_CONNECTION_STATUS.format(prefix=prefix)) is not None:
        return value != "on"
    # Unknown after a bridge restart is not absence; only an explicit off is.
    return (
        getattr(status, "entity_id", None) == TESLA_BLE_BINARY_PRESENT.format(prefix=prefix)
        and value == "off"
    )


def get_tesla_ble_connected_at(hass: Any, prefix: str) -> datetime | None:
    """Return when the bridge's BLE link to the car last came up, if it is up."""
    connection = get_tesla_ble_connection_state(hass, prefix)
    if connection is None or connection.state != "on":
        return None
    connected_at = getattr(connection, "last_changed", None) or getattr(connection, "last_updated", None)
    if not isinstance(connected_at, datetime):
        return None
    return connected_at if connected_at.tzinfo is not None else connected_at.replace(tzinfo=timezone.utc)


def get_tesla_ble_nearby_since(hass: Any, prefix: str) -> datetime | None:
    """Return since when a Present-only bridge has continuously heard the car.

    Not a link time. It may only justify leaving a car alone: a car that left
    turns Present off, so an older reading is then no longer trusted.
    """
    if hass.states.get(TESLA_BLE_BINARY_CONNECTION_STATUS.format(prefix=prefix)) is not None:
        return None
    present = hass.states.get(TESLA_BLE_BINARY_PRESENT.format(prefix=prefix))
    if present is None or str(present.state).strip().lower() != "on":
        return None
    since = getattr(present, "last_changed", None)
    if not isinstance(since, datetime):
        return None
    return since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)


def tesla_ble_states_share_bridge(hass: Any, prefix: str, *states: Any) -> bool:
    """Whether the states (and their companion entities) come from the car's own bridge.

    The bridge is the ESPHome device that owns the charger switch and the
    connection sensor. A same-named entity from another device proves nothing.
    """
    registry = _entity_registry(hass)
    if registry is None:
        return False

    def binding(entity_id: str) -> tuple[str, str] | None:
        entry = registry.async_get(entity_id)
        if entry is None or entry.platform != "esphome" or entry.disabled_by is not None:
            return None
        if not entry.config_entry_id or not entry.device_id:
            return None
        return entry.config_entry_id, entry.device_id

    bridge = binding(TESLA_BLE_SWITCH_CHARGER.format(prefix=prefix))
    if bridge is None or binding(TESLA_BLE_BINARY_CONNECTION_STATUS.format(prefix=prefix)) != bridge:
        return False
    for state in states:
        if state is None or binding(state.entity_id) != bridge:
            return False
        for suffix in ("_sample", "_received"):
            companion = get_tesla_ble_companion_state(hass, state.entity_id, suffix)
            if companion is not None and binding(companion.entity_id) != bridge:
                return False
    return True


def get_tesla_ble_connected_charge_sample_time(
    hass: Any, prefix: str, charge_state: Any, power_state: Any, *,
    require_paired_charge_state: bool = True,
    require_paired_measurement: bool = True,
) -> datetime | None:
    """Find contemporaneous samples from the currently connected bridge.

    By default the measurement requires the native paired packet. Callers
    can explicitly accept contemporaneous, producer-bound ESPHome reports.
    """
    if charge_state is None or power_state is None:
        return None
    connected_at = get_tesla_ble_connected_at(hass, prefix)
    if connected_at is None:
        return None
    if not tesla_ble_states_share_bridge(hass, prefix, charge_state, power_state):
        return None
    stamps = []
    for state, required in ((charge_state, require_paired_charge_state), (power_state, require_paired_measurement)):
        if required and get_tesla_ble_companion_state(hass, state.entity_id, "_sample") is None:
            return None
        stamp = get_tesla_ble_observed_at(hass, state)
        if stamp is None or stamp <= connected_at:
            return None
        stamps.append(stamp)
    state_at, power_at = stamps
    # Fields from one reply are timestamped separately with second precision.
    if abs(state_at - power_at) > timedelta(seconds=1):
        return None
    return min(stamps)


def get_tesla_ble_battery_state(hass: Any, prefix: str) -> Any | None:
    """Resolve legacy charge-level and current Tesla BLE battery entities."""
    return _first_available_state(
        hass,
        (
            TESLA_BLE_SENSOR_CHARGE_LEVEL.format(prefix=prefix),
            TESLA_BLE_SENSOR_BATTERY.format(prefix=prefix),
        ),
    )


def get_tesla_ble_charging_state(hass: Any, prefix: str) -> Any | None:
    """Resolve legacy and current Tesla BLE charging-state entities."""
    return _first_available_state(
        hass,
        (
            TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=prefix),
            TESLA_BLE_SENSOR_CHARGING.format(prefix=prefix),
        ),
    )


def get_tesla_ble_charge_power_state(hass: Any, prefix: str) -> Any | None:
    """Resolve the freshest finite legacy/current BLE power reading."""
    return _newest_finite_state(
        hass,
        (
            TESLA_BLE_SENSOR_CHARGE_POWER.format(prefix=prefix),
            TESLA_BLE_SENSOR_CHARGER_POWER.format(prefix=prefix),
        ),
    )


def get_tesla_ble_charge_current_state(hass: Any, prefix: str) -> Any | None:
    """Resolve legacy and current Tesla BLE measured-current entities.

    ``number.*_charging_amps`` is a writable requested-current control, not a
    physical-current readback, so it is deliberately not a fallback here.
    """
    return _newest_finite_state(
        hass,
        (
            TESLA_BLE_SENSOR_CHARGE_CURRENT.format(prefix=prefix),
            TESLA_BLE_SENSOR_CHARGER_CURRENT.format(prefix=prefix),
        ),
    )


# Tesla reports ``charger_power`` in whole kilowatts, rounded down: 8 A at
# 240 V reads 1 kW and 4 A reads 0 kW. Solar following needs the measured
# current instead, which the car reports to the amp from the same sample.
_MIN_PLAUSIBLE_AC_VOLTAGE = 90.0
_MAX_PLAUSIBLE_AC_VOLTAGE = 500.0


def _reported_charger_phases(hass: Any, prefix: str) -> int | None:
    """Return the car's own reported AC phase count (1 or 3), or None."""
    state = hass.states.get(f"sensor.{prefix}_charger_phases")
    if state is None:
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    # Some cars report 2 on a split-phase single circuit, which is one
    # current path at the full voltage: only 1 and 3 are taken as given.
    if not math.isfinite(value) or value not in (1.0, 3.0):
        return None
    return int(value)


def get_tesla_ble_measured_charge_power(
    hass: Any, prefix: str, *, default_voltage: float, phases: int
) -> tuple[float, datetime] | None:
    """Return (kW, observed_at) from the bridge's measured current, or None.

    Power is measured current x voltage x phases. The car's own charger
    voltage is used while it reports a plausible mains value, otherwise the
    configured voltage. Returns None without a finite current in amps and a
    receipt time, so callers keep their existing power source.
    """
    if not prefix:
        return None
    current = get_tesla_ble_charge_current_state(hass, prefix)
    if current is None:
        return None
    unit = str(getattr(current, "attributes", {}).get("unit_of_measurement", "") or "")
    if unit and unit.lower() != "a":
        return None
    try:
        amps = float(current.state)
        voltage = float(default_voltage)
        configured_phases = int(phases)
    except (TypeError, ValueError):
        return None
    phase_count = _reported_charger_phases(hass, prefix)
    if phase_count is None:
        if configured_phases != 1:
            # The configured value can be the home's phase count, not the
            # car's. Without the car's own count, keep the existing reading
            # rather than risk a threefold overestimate.
            return None
        phase_count = 1
    if not math.isfinite(amps) or amps < 0 or not math.isfinite(voltage) or voltage <= 0:
        return None
    observed_at = get_tesla_ble_observed_at(hass, current)
    if observed_at is None:
        return None
    reported = hass.states.get(f"sensor.{prefix}_charger_voltage") or hass.states.get(
        f"sensor.{prefix}_charge_voltage"
    )
    if reported is not None:
        try:
            reported_voltage = float(reported.state)
        except (TypeError, ValueError):
            reported_voltage = None
        if (
            reported_voltage is not None
            and math.isfinite(reported_voltage)
            and _MIN_PLAUSIBLE_AC_VOLTAGE <= reported_voltage <= _MAX_PLAUSIBLE_AC_VOLTAGE
            and amps > 0
        ):
            voltage = reported_voltage
    return amps * voltage * phase_count / 1000, observed_at


def get_tesla_ble_plug_state(hass: Any, prefix: str) -> Any | None:
    """Resolve a physical plug-state entity without treating a control as state."""
    return _first_available_state(
        hass,
        (
            TESLA_BLE_BINARY_CHARGE_FLAP.format(prefix=prefix),
            TESLA_BLE_BINARY_CHARGER.format(prefix=prefix),
        ),
    )
