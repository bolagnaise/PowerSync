"""Shared EV state of charge sources for chargers that cannot read the car.

Generic, OCPP and Sigenergy chargers share the owner-chosen EV SoC sensors.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..const import (
    CONF_GENERIC_CHARGER_SOC_ENTITY,
    CONF_GENERIC_CHARGER_SOC_ENTITY_2,
)


UNAVAILABLE_STATES = {"", "unavailable", "unknown", "none", "None"}


def generic_charger_soc_entities(opts: Mapping[str, Any]) -> list[str]:
    """Return configured generic charger SOC entities in priority order."""
    entities: list[str] = []
    for key in (CONF_GENERIC_CHARGER_SOC_ENTITY, CONF_GENERIC_CHARGER_SOC_ENTITY_2):
        entity_id = str(opts.get(key) or "").strip()
        if entity_id:
            entities.append(entity_id)
    return entities


def _valid_soc(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if text in UNAVAILABLE_STATES or text.lower() in UNAVAILABLE_STATES:
        return None
    try:
        soc = float(text)
    except (TypeError, ValueError):
        return None
    if 0 <= soc <= 100:
        return soc
    return None


def ev_soc_from_state(state: Any) -> float | None:
    """Accept percentage states, preserving legacy sensors without units."""
    unit = (getattr(state, "attributes", {}) or {}).get("unit_of_measurement")
    if unit is not None and str(unit).strip().lower() not in ("", "%", "percent"):
        return None
    return _valid_soc(getattr(state, "state", None))


def resolve_configured_ev_soc(hass: Any, opts: Mapping[str, Any]) -> float | None:
    """Return the owner's EV SoC sensor reading, primary then fallback.

    Unlike ``resolve_generic_charger_soc`` this ignores the Generic charger's
    shared-vehicle profiles, which belong to that physical charger.
    """
    states = getattr(hass, "states", None)
    if states is None:
        return None
    for entity_id in generic_charger_soc_entities(opts):
        soc = ev_soc_from_state(states.get(entity_id))
        if soc is not None:
            return soc
    return None


def _sigenergy_sensor_soc(hass: Any, opts: Mapping[str, Any]) -> float | None:
    """Owner's EV SoC sensor for the Sigenergy car, unless it is another car's.

    The global sensor pair describes one car. With a Generic or OCPP charger
    also enabled it may belong to that charger's car, so it isn't shared.
    """
    if opts.get("generic_charger_enabled") or opts.get("ocpp_enabled"):
        return None
    return resolve_configured_ev_soc(hass, opts)


def with_configured_ev_soc(hass: Any, opts: Mapping[str, Any], state: Any) -> Any:
    """Fill a Sigenergy charger state's missing vehicle SoC from EV SoC sensors.

    The EVAC (AC) never reports the car's SoC and the EVDC can omit it, so the
    owner's sensor stands in. A SoC the charger reports always wins.
    """
    if state is None or getattr(state, "vehicle_soc", None) is not None:
        return state
    soc = _sigenergy_sensor_soc(hass, opts)
    if soc is None:
        return state
    from dataclasses import replace

    return replace(state, vehicle_soc=soc, vehicle_soc_from_sensor=True)


SIGENERGY_OBSERVED_SOC_MAX_AGE_SECONDS = 15 * 60


def resolve_sigenergy_charger_soc(hass: Any, entry: Any) -> float | None:
    """Return the Sigenergy charger car's SoC: fresh charger reading, else sensor.

    The last Modbus read is used only for a SoC the charger itself reported,
    while fresh; a sensor-filled copy is never preferred over the live sensor.
    """
    if entry is None:
        return None
    opts = {**entry.data, **entry.options}
    runtime = (
        (getattr(hass, "data", None) or {})
        .get("power_sync", {})
        .get(getattr(entry, "entry_id", None), {})
    )
    observed = runtime.get("observed_sigenergy_charger_state")
    observed_at = runtime.get("observed_sigenergy_charger_state_at")
    observed_soc = (
        None
        if getattr(observed, "vehicle_soc_from_sensor", False)
        else getattr(observed, "vehicle_soc", None)
    )
    if observed_soc is not None and observed_at is not None:
        from datetime import datetime, timezone

        try:
            age = (datetime.now(timezone.utc) - observed_at).total_seconds()
        except TypeError:
            age = None
        if age is not None and 0 <= age <= SIGENERGY_OBSERVED_SOC_MAX_AGE_SECONDS:
            soc = _valid_soc(observed_soc)
            if soc is not None:
                return soc
    return _sigenergy_sensor_soc(hass, opts)


def resolve_generic_charger_soc(hass: Any, opts: Mapping[str, Any]) -> float | None:
    """Return the first valid generic charger SOC from primary then fallback."""
    from .shared_generic_charger import context_for_options, profile_soc

    shared = context_for_options(hass, opts)
    if shared is not None:
        return profile_soc(hass, shared)
    for entity_id in generic_charger_soc_entities(opts):
        state = hass.states.get(entity_id)
        if state is None:
            continue
        soc = ev_soc_from_state(state)
        if soc is not None:
            return soc
    return None


def resolve_ocpp_charger_soc(
    hass: Any, entry: Any, vehicle_id: str | None = None,
) -> float | None:
    """Read native OCPP SoC, then the single charger's configured EV sensors.

    A global primary/fallback pair describes one car, not two chargers. Include
    offline chargers in discovery so losing telemetry cannot reassign that car.
    Generic shared-vehicle selection belongs to its own physical charger.
    """
    from homeassistant.helpers import entity_registry as er
    from .ocpp_status import extract_hacs_ocpp_prefix
    from .shared_generic_charger import context_for_options

    opts = {**entry.data, **entry.options}
    if not opts.get("ocpp_enabled"):
        return None
    registry = er.async_get(hass)
    entities = tuple(getattr(registry, "entities", {}).values())
    prefixes = {
        prefix
        for entity in entities
        if getattr(entity, "platform", None) == "ocpp"
        and (prefix := extract_hacs_ocpp_prefix(entity.entity_id))
    }
    runtime = getattr(hass, "data", {}).get("power_sync", {}).get(entry.entry_id, {})
    server = runtime.get("ocpp_server")
    prefixes.update(str(cp_id) for cp_id in getattr(server, "charge_points", {}))
    requested = str(vehicle_id or "ocpp_charger")
    if requested in ("ocpp_charger", "_default", "ev"):
        if len(prefixes) != 1:
            return None
        prefix = next(iter(prefixes))
    else:
        prefix = requested.removeprefix("ocpp_")
        if not requested.startswith("ocpp_") or prefix not in prefixes:
            return None

    # The standard HACS OCPP SoC measurand is scoped to this exact connector.
    native_entity = f"sensor.{prefix}_soc"
    if any(
        entity.entity_id == native_entity and getattr(entity, "platform", None) == "ocpp"
        for entity in entities
    ):
        state = hass.states.get(native_entity)
        native_soc = ev_soc_from_state(state)
        if native_soc is not None:
            return native_soc

    if (
        len(prefixes) != 1
        or opts.get("generic_charger_enabled")
        or opts.get("sigenergy_charger_enabled")
    ):
        return None
    if context_for_options(hass, opts) is not None:
        return None
    return resolve_generic_charger_soc(hass, opts)
