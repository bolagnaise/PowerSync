"""Read provider reports for one VIN without issuing vehicle commands."""
from __future__ import annotations

import math
import time

from .const import (
    CONF_EV_PROVIDER,
    CONF_TESLA_BLE_VEHICLE_MAPPING,
    EV_PROVIDER_BOTH,
    EV_PROVIDER_TESLA_BLE,
)
from .optimization.tesla_schedules import _section, _timestamp


def vehicle_sources(hass, vin, *, include_tessie=False):
    """Return matching Fleet/Teslemetry vehicle coordinators only."""
    normalized = str(vin or "").upper()
    sources = []
    domains = ("teslemetry", "tesla_fleet", "tessie") if include_tessie else ("teslemetry", "tesla_fleet")
    for domain in domains:
        for entry in hass.config_entries.async_entries(domain):
            for vehicle in getattr(getattr(entry, "runtime_data", None), "vehicles", ()):
                if str(getattr(vehicle, "vin", "")).upper() != normalized:
                    continue
                coordinator = getattr(vehicle, "data_coordinator" if domain == "tessie" else "coordinator", None)
                if coordinator is not None:
                    sources.append((domain, entry, vehicle, coordinator))
    return sources


def vehicle_reports(hass, vin):
    reports = []
    for _domain, _entry, _vehicle, coordinator in vehicle_sources(hass, vin):
        if getattr(coordinator, "last_update_success", False) is not True:
            continue
        data = getattr(coordinator, "data", None)
        if isinstance(data, dict):
            reports.append(data)
    return reports


def _native_charge_source(hass, vin, entity_id):
    """Pin the native entry/runtime/device which owns one registered entity."""
    return _native_charge_source_result(hass, vin, entity_id)[0]


def native_charge_source_status(hass, vin, entity_id):
    """Project the exact source-selection verdict without reads or runtime IDs."""
    return _native_charge_source_result(hass, vin, entity_id)[1]


def _native_charge_source_result(hass, vin, entity_id):
    from homeassistant.helpers import entity_registry as er
    from .tesla_ev_observation import _device_identity, _identifiers, _provider_identifiers

    registration = er.async_get(hass).async_get(entity_id)
    if registration is None:
        return None, {"available": False, "reason": "registration_missing", "matching_sources": 0}
    domain = getattr(registration, "platform", None)
    if domain not in {"tesla_fleet", "teslemetry"} or getattr(registration, "disabled_by", None) is not None:
        return None, {"available": False, "reason": "registration_not_enabled_native", "matching_sources": 0}
    entry_id = getattr(registration, "config_entry_id", None)
    device_id = getattr(registration, "device_id", None)
    unique_id = getattr(registration, "unique_id", None)
    if not all(isinstance(value, str) and value for value in (entry_id, device_id, unique_id)):
        return None, {"available": False, "reason": "registration_identity_incomplete", "matching_sources": 0}
    normalized = str(vin or "").upper()
    matching = [source for source in vehicle_sources(hass, normalized)
                if source[0] == domain
                and getattr(source[1], "entry_id", None) == entry_id
                and _device_identity(hass, source[2], domain, normalized)[0] == device_id]
    if len(matching) != 1:
        return None, {"available": False, "reason": "native_source_missing" if not matching else
                      "native_source_ambiguous", "matching_sources": len(matching)}
    _domain, entry, vehicle, coordinator = matching[0]
    device = getattr(vehicle, "device", None)
    if _provider_identifiers(device, domain) != frozenset({(domain, normalized)}):
        return None, {"available": False, "reason": "native_device_identity_mismatch", "matching_sources": 1}
    token = (domain, entry_id, device_id, unique_id,
             id(entry), id(getattr(entry, "runtime_data", None)),
             id(vehicle), id(coordinator), id(device), tuple(sorted(_identifiers(device))))
    return token, {"available": True, "reason": "available", "matching_sources": 1}


def native_charge_setting(hass, vin, entity_id, *, observation=None):
    """Read one exact native producer's charge document, never its HA projection."""
    from .tesla_ev_observation import get_tesla_vehicle_observation

    source = _native_charge_source(hass, vin, entity_id)
    if source is None:
        return None
    domain, entry_id, device_id = source[:3]
    normalized = str(vin or "").upper()
    if observation is None:
        observation = get_tesla_vehicle_observation(
            hass, normalized, preferred_entity_id=entity_id)
    if (observation is None or observation.vin != normalized
            or observation.domain != domain or observation.config_entry_id != entry_id
            or observation.device_id != device_id):
        return None
    current = observation.requested_current
    at = observation.source_charge_timestamp
    charge = dict(observation.raw_charge_state)
    raw_current = charge.get("charge_current_request", charge.get("charger_current_request"))
    if (type(current) not in (int, float) or not math.isfinite(current)
            or not float(current).is_integer() or not 0 <= current <= 80
            or type(raw_current) not in (int, float)
            or type(charge.get("timestamp")) not in (int, float)
            or type(at) not in (int, float) or not math.isfinite(at)
            or not 0 <= time.time() - at <= 15
            or observation.charge_state.lower() not in {
                "charging", "starting", "stopped", "complete", "disconnected", "nopower", "no_power"}
            or any(type(charge.get(field)) not in (int, float)
                   or not math.isfinite(charge[field]) or charge[field] < 0
                   for field in ("charger_actual_current", "charger_power"))):
        return None
    return {
        "amps": int(current), "at": at, "charge": charge,
        "observation": observation,
        "source": source,
        "coordinator": next(item[3] for item in vehicle_sources(hass, normalized)
                            if id(item[3]) == source[7]),
    }


def native_charge_setting_current(hass, vin, entity_id, captured):
    """Keep a pending admission/reconciliation on the same native evidence."""
    if not isinstance(captured, dict):
        return False
    if (_native_charge_source(hass, vin, entity_id) != captured["source"]
            or not 0 <= time.time() - captured["at"] <= 15):
        return False
    current = native_charge_setting(hass, vin, entity_id)
    if current is None or current["at"] < captured["at"]:
        # A direct cloud return is intentionally not published into HA's
        # coordinator. Its exact response remains usable while the older
        # cached document catches up, within the original freshness window.
        data = getattr(captured.get("coordinator"), "data", {})
        if not isinstance(data, dict) or ("vin" in data and str(data["vin"]).upper() != str(vin).upper()):
            return False
        stamp = _section(data, "charge_state").get("timestamp")
        return (captured.get("explicit_read") is True
                and type(stamp) in (int, float) and math.isfinite(stamp)
                and _timestamp(stamp) < captured["at"])
    if current["source"] != captured["source"]:
        return False
    before, after = captured["observation"], current["observation"]
    return all(getattr(before, field) == getattr(after, field) for field in (
        "requested_current", "charge_state", "charger_actual_current", "charger_power"))


def ble_native_setting_target(hass, entry, vin, entity_id, params):
    """Use only the native observation producer pinned by this BLE attempt."""
    from .tesla_ev_recovery import pending_ble_attempt, _compatible

    config = {**entry.data, **entry.options}
    runtime = hass.data.get("power_sync", {}).get(entry.entry_id)
    marker = params.get("_tesla_ble_native_observation_target")
    if (config.get(CONF_EV_PROVIDER) != EV_PROVIDER_BOTH
            or not isinstance(runtime, dict)
            or runtime.get("_tesla_ev_recovery_sidecar_hold") is not None
            or not isinstance(marker, dict)):
        return None
    ticket = pending_ble_attempt(hass, entry, vin)
    if (ticket is None or ticket.runtime_ref is not runtime
            or ticket.attempt_id != marker.get("attempt_id")
            or ticket.vehicle_id != vin or ticket.route.get("kind") != "ble"
            or ticket.route.get("entity_id") != entity_id):
        return None
    fallback = ticket.route.get("fallback")
    if (not isinstance(fallback, dict) or fallback.get("kind") != "ha"
            or fallback.get("entity_id") != marker.get("entity_id")
            or fallback.get("entity_identity") != marker.get("identity")
            or not _compatible(hass, entry, runtime, vin, fallback)
            or _native_charge_source(hass, vin, fallback["entity_id"]) is None):
        return None
    return fallback["entity_id"], ticket.attempt_id, ticket.route


async def async_refresh_native_charge_setting(hass, entry, vin, entity_id, *, authorize,
                                             timeout=5, deadline=None):
    """Explicit admission/recovery read; routine telemetry never spends credits."""
    from .const import EV_PROVIDER_FLEET_API
    from .tesla_ev_observation import async_read_tesla_vehicle, async_read_independent_tesla_vehicle

    runtime = hass.data.get("power_sync", {}).get(entry.entry_id)
    source = _native_charge_source(hass, vin, entity_id)
    if source is None:
        return None
    end = time.monotonic() + timeout

    def current():
        config = {**entry.data, **entry.options}
        return (hass.data.get("power_sync", {}).get(entry.entry_id) is runtime
                and not runtime.get("powerwall_local_dispatch_stopping")
                and config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API) in {EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH}
                and _native_charge_source(hass, vin, entity_id) == source
                and (deadline is None or type(deadline) in (int, float)
                     and math.isfinite(deadline) and time.time() < deadline)
                and authorize() is True and time.monotonic() < end)

    def remaining():
        value = end - time.monotonic()
        if deadline is not None:
            value = min(value, deadline - time.time())
        return max(0.001, value)

    if not isinstance(runtime, dict) or not current():
        return None
    observation = await async_read_tesla_vehicle(
        hass, vin, preferred_entity_id=entity_id, timeout=remaining())
    if not current():
        return None
    result = native_charge_setting(hass, vin, entity_id, observation=observation) if observation is not None else None
    if result is None:
        observation = await async_read_independent_tesla_vehicle(
            hass, vin, preferred_entity_id=entity_id, timeout=remaining(),
            allow_paid_refresh=source[0] == "teslemetry", authorize=current)
        if not current() or observation is None:
            return None
        result = native_charge_setting(hass, vin, entity_id, observation=observation)
    if result is not None:
        result["explicit_read"] = True
    return result


async def refresh_vehicle_sources(hass, vin, *, timeout=5):
    """Boundedly request matching provider coordinators to update themselves.

    This is used only on an explicit native Max admission. The ordinary
    lifecycle continues to consume cached coordinator reports and never polls
    a paid provider merely to clear a journal.
    """
    import asyncio
    calls = []
    from .tesla_ev_observation import _bridge_covers_vehicle, _sources
    # A Teslemetry refresh costs a credit; skip it while the car's own BLE
    # bridge is reporting. Tesla Fleet sources are still refreshed.
    skipped = {id(source.coordinator) for source in _sources(hass, str(vin or "").upper())
               if _bridge_covers_vehicle(hass, source)}
    for _domain, _entry, _vehicle, coordinator in vehicle_sources(hass, vin):
        if id(coordinator) in skipped:
            continue
        refresh = getattr(coordinator, "async_request_refresh", None)
        if callable(refresh):
            calls.append(asyncio.wait_for(refresh(), timeout=timeout))
    if not calls:
        return False
    results = await asyncio.gather(*calls, return_exceptions=True)
    return any(not isinstance(result, BaseException) for result in results)


def _ble_vehicle_report(hass, entry, vin, *, measured_draw=False):
    """Build a report only from an explicitly VIN-mapped BLE bridge.

    A configured first-prefix fallback is deliberately insufficient for a
    durable VIN reservation. Both current and charging-state receipts must be
    present and correlated; missing electrical metadata is acceptable only for
    the zero-current stopped proof.
    """
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    try:
        from .tesla_ble_mapping import configured_ble_prefixes, parse_tesla_ble_vehicle_mapping
        prefix = parse_tesla_ble_vehicle_mapping(
            config.get(CONF_TESLA_BLE_VEHICLE_MAPPING)
        ).get(str(vin).upper())
        if prefix is None or prefix not in configured_ble_prefixes(config):
            return None
        from .tesla_ble import (
            get_tesla_ble_charge_current_state,
            get_tesla_ble_charging_state,
            get_tesla_ble_companion_state,
            get_tesla_ble_observed_at,
        )
        current = get_tesla_ble_charge_current_state(hass, prefix)
        charging = get_tesla_ble_charging_state(hass, prefix)
        # HA update timestamps can replay an equal BLE value. Only the raw
        # per-field receipt entities establish a new vehicle observation.
        if (not getattr(charging, "entity_id", None)
                or get_tesla_ble_companion_state(hass, charging.entity_id, "_received") is None):
            return None
        if (getattr(current, "entity_id", None)
                and get_tesla_ble_companion_state(hass, current.entity_id, "_received") is not None):
            try:
                amps = float(current.state)
            except (TypeError, ValueError):
                return None
        else:
            # Bridges whose firmware receipts charge power but not current
            # (live 2026-11-30: both of the owner's bridges) can still prove
            # zero draw: a receipted 0 kW reading from the car's own bridge
            # means 0 A. Without it every BLE start needed a cloud read.
            from .tesla_ble import get_tesla_ble_charge_power_state, tesla_ble_states_share_bridge
            current = get_tesla_ble_charge_power_state(hass, prefix)
            if (not getattr(current, "entity_id", None)
                    or get_tesla_ble_companion_state(hass, current.entity_id, "_received") is None
                    or not tesla_ble_states_share_bridge(hass, prefix, current, charging)):
                return None
            try:
                power_kw = float(current.state)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(power_kw) or power_kw < 0:
                return None
            amps = 0.0
            if power_kw > 0 and not measured_draw:
                return None
            if power_kw > 0:
                # A charging car's receipted power is its measured draw.
                # Express it as current at the car's own reported voltage
                # so current x voltage gives back the measured watts. Tesla
                # rounds power down to whole kW, so this never overstates
                # the draw that offsets a headroom reservation.
                electrical = _ble_charger_electrical(hass, prefix)
                if electrical is None:
                    return None
                voltage, phases = electrical
                amps = power_kw * 1000 / (voltage * phases)
                current_at = get_tesla_ble_observed_at(hass, current)
                charging_at = get_tesla_ble_observed_at(hass, charging)
                state = str(getattr(charging, "state", "") or "").strip()
                if current_at is None or charging_at is None or not state:
                    return None
                return {"charge_state": {
                    "timestamp": min(current_at, charging_at).timestamp(),
                    "charging_state": state,
                    "charger_actual_current": amps,
                    "charger_voltage": voltage,
                    "charger_phases": phases,
                }}
        current_at = get_tesla_ble_observed_at(hass, current)
        charging_at = get_tesla_ble_observed_at(hass, charging)
        if current_at is None or charging_at is None:
            return None
        if not math.isfinite(amps) or amps < 0:
            return None
        state = str(getattr(charging, "state", "") or "").strip()
        if not state:
            return None
        observed = min(current_at, charging_at).timestamp()
        return {"charge_state": {
            "timestamp": observed,
            "charging_state": state,
            "charger_actual_current": amps,
        }}
    except Exception:
        return None


def _ha_tesla_ble_reading(hass, entry, vin):
    """Return this car's ha-tesla-ble report when no ESPHome bridge serves it.

    An explicitly mapped bridge stays the first local source while it works.
    """
    try:
        from .ha_tesla_ble import entry_reading, uses_ha_tesla_ble
        from .tesla_ble_mapping import configured_ble_prefixes, parse_tesla_ble_vehicle_mapping
        config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
        if not uses_ha_tesla_ble(config):
            return None
        prefix = parse_tesla_ble_vehicle_mapping(
            config.get(CONF_TESLA_BLE_VEHICLE_MAPPING)).get(str(vin).upper())
        if (config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
                and prefix is not None and prefix in configured_ble_prefixes(config)):
            from .automations.actions import _is_ble_available
            from .tesla_ble import tesla_ble_vehicle_out_of_reach

            if (_is_ble_available(hass, prefix)
                    and not tesla_ble_vehicle_out_of_reach(hass, prefix)):
                return None
        return entry_reading(hass, entry, vin)
    except Exception:
        return None


def _ble_charger_electrical(hass, prefix):
    """Return the bridge's plausible (voltage, phases), or None."""
    state = (hass.states.get(f"sensor.{prefix}_charger_voltage")
             or hass.states.get(f"sensor.{prefix}_charge_voltage"))
    try:
        voltage = float(state.state)
    except (AttributeError, TypeError, ValueError):
        return None
    if not math.isfinite(voltage) or not 90 <= voltage <= 300:
        return None
    phases_state = hass.states.get(f"sensor.{prefix}_charger_phases")
    try:
        phases = float(phases_state.state) if phases_state is not None else 1.0
    except (TypeError, ValueError):
        return None
    # Code 2 means three-phase for some cars and one split-phase current
    # path for others, so it cannot be resolved here. A missing count is
    # reported as an explicit 1, so a three-phase profile rejects it rather
    # than tripling the draw.
    if phases not in (1.0, 3.0):
        return None
    return voltage, int(phases)


def ble_stop_report(hass, entry, vin):
    """Return a receipted stop or unplug from the exact VIN-mapped BLE bridge.

    Only receipt-backed readings count, so a reconnect replay or an old held
    value cannot renew them. Disconnected needs only its charging-state
    receipt, because an unplugged car cannot draw. Stopped and Complete also
    need a receipted 0 A or 0 W reading. Any receipted nonzero draw refuses.
    """
    local = _ha_tesla_ble_reading(hass, entry, vin)
    if local is not None:
        from .ha_tesla_ble import stop_report
        # A sleeping car is reported by ble_asleep_report instead.
        return None if local.asleep_now else stop_report(local)
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    if config.get(CONF_EV_PROVIDER) not in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        return None
    try:
        from .tesla_ble_mapping import configured_ble_prefixes, parse_tesla_ble_vehicle_mapping
        prefix = parse_tesla_ble_vehicle_mapping(
            config.get(CONF_TESLA_BLE_VEHICLE_MAPPING)
        ).get(str(vin).upper())
        if prefix is None or prefix not in configured_ble_prefixes(config):
            return None
        from .tesla_ble import (
            get_tesla_ble_charge_current_state,
            get_tesla_ble_charge_power_state,
            get_tesla_ble_charging_state,
            get_tesla_ble_companion_state,
            get_tesla_ble_observed_at,
        )

        def receipted_at(state):
            entity_id = getattr(state, "entity_id", None)
            if not entity_id or not any(
                    get_tesla_ble_companion_state(hass, entity_id, suffix) is not None
                    for suffix in ("_sample", "_received")):
                return None
            observed = get_tesla_ble_observed_at(hass, state)
            return observed.timestamp() if observed is not None else None

        charging = get_tesla_ble_charging_state(hass, prefix)
        state = str(getattr(charging, "state", "") or "").strip().lower().replace(" ", "_")
        at = receipted_at(charging)
        if at is None or state not in {"stopped", "complete", "disconnected", "nopower", "no_power"}:
            return None
        draw_at = None
        for reading in (get_tesla_ble_charge_current_state(hass, prefix),
                        get_tesla_ble_charge_power_state(hass, prefix)):
            reading_at = receipted_at(reading)
            if reading_at is None:
                continue
            value = float(reading.state)
            if not math.isfinite(value) or value != 0:
                return None
            draw_at = reading_at if draw_at is None else max(draw_at, reading_at)
        if state != "disconnected":
            if draw_at is None:
                return None
            at = min(at, draw_at)
        return {"prefix": prefix, "timestamp": at, "charging_state": state}
    except Exception:
        return None


def ble_asleep_report(hass, entry, vin):
    """Return a current "asleep" report from the exact VIN-mapped BLE bridge.

    A Tesla cannot sleep while it charges. While the bridge holds its BLE link
    to the car, its asleep sensor is a current state even though HA's
    timestamps stop at the transition (the same rule the EV load observation
    uses), so it is current zero-draw evidence. A sleeping car's charge
    readings are never refreshed, so without this an uncertain headroom
    reservation outlived the session by days (live 2026-12-22: W3RT1E's
    7.5 kW from Monday 15:37 blocked TESSY's 04:20 start).
    """
    local = _ha_tesla_ble_reading(hass, entry, vin)
    if local is not None:
        from .ha_tesla_ble import stop_report
        return stop_report(local) if local.asleep_now else None
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    if config.get(CONF_EV_PROVIDER) not in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        return None
    try:
        from .const import TESLA_BLE_BINARY_ASLEEP
        from .tesla_ble import get_tesla_ble_connection_state
        from .tesla_ble_mapping import configured_ble_prefixes, parse_tesla_ble_vehicle_mapping
        prefix = parse_tesla_ble_vehicle_mapping(
            config.get(CONF_TESLA_BLE_VEHICLE_MAPPING)
        ).get(str(vin).upper())
        if prefix is None or prefix not in configured_ble_prefixes(config):
            return None
        asleep = hass.states.get(TESLA_BLE_BINARY_ASLEEP.format(prefix=prefix))
        # Only the bridge's vehicle-specific BLE link counts: an online
        # ESPHome node alone says nothing about contact with the car.
        link = get_tesla_ble_connection_state(hass, prefix)
        if (asleep is None or str(asleep.state).lower() != "on"
                or link is None or str(link.state).lower() != "on"):
            return None
        return {"prefix": prefix, "timestamp": time.time(), "charging_state": "asleep"}
    except Exception:
        return None


def vehicle_report_for_entry(hass, entry, vin, *, measured_draw=False):
    """Return the newest cloud or exact local report for this VIN.

    ``measured_draw`` admits a charging car's BLE power report. That report
    carries only charge-state draw (no location, battery level or limit),
    so only consumers that read the draw alone may ask for it.
    """
    reports = vehicle_reports(hass, vin)
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    provider = config.get(CONF_EV_PROVIDER)
    local = None
    if provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        local = _ble_vehicle_report(hass, entry, vin, measured_draw=measured_draw)
    if local is not None:
        reports.append(local)
    from .ha_tesla_ble import charge_document
    document = charge_document(_ha_tesla_ble_reading(hass, entry, vin))
    if document is not None and (measured_draw or not document["charger_actual_current"]):
        reports.append({"charge_state": document})
    return max(reports,
        key=lambda data: _timestamp(_section(data, "charge_state").get("timestamp")), default=None)


def vehicle_report(hass, vin):
    """Use the newest charge report independently of schedule freshness."""
    return max(vehicle_reports(hass, vin),
        key=lambda data: _timestamp(_section(data, "charge_state").get("timestamp")), default=None)


def newer_schedule_report(hass, vin, cached_at):
    """A newer disabled/edited rule invalidates the old cached window."""
    latest, stamp = None, cached_at
    for data in vehicle_reports(hass, vin):
        section = _section(data, "charge_schedule_data")
        at = _timestamp(section.get("timestamp_seconds", section.get("timestamp")))
        if at > stamp:
            latest, stamp = data, at
    return latest, stamp


def charging_unit_w(charge, profile):
    """Use explicit electrical metadata; missing phases cannot mean one phase."""
    reported_voltage = charge.get("charger_voltage")
    voltage = reported_voltage or profile.get("voltage")
    # A stopped Tesla can report a small standby voltage before the EVSE is
    # energized. Use the explicit configured electrical bound for prospective
    # demand only with a fresh, independently zero-effect charge document.
    # Invalid active readings must never gain measured power or headroom.
    if (type(reported_voltage) in (int, float) and 0 < reported_voltage < 90
            and "voltage" in profile and "phases" in profile
            and str(charge.get("charging_state", "")).lower() in {
                "stopped", "complete", "disconnected", "nopower", "no_power"}
            and all(type(charge.get(field)) in (int, float) and charge[field] == 0
                    for field in ("charger_actual_current", "charger_power"))
            and 0 <= time.time() - _timestamp(charge.get("timestamp")) <= 15):
        voltage = profile["voltage"]
    phases = profile.get("phases", charge.get("charger_phases"))
    if isinstance(voltage, bool) or isinstance(phases, bool):
        return 0.0
    try:
        voltage = float(voltage)
        phases = float(phases)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(voltage) or not 90 <= voltage <= 300 or phases not in (1, 2, 3):
        return 0.0
    # Tesla reports three-phase charging as either two or three, depending
    # on the vehicle/provider. An explicit user profile accepts only 1 or 3.
    if "phases" in profile and phases not in (1, 3):
        return 0.0
    reported = charge.get("charger_phases")
    if "phases" in profile and reported in (1, 2, 3):
        if phases != (3 if reported in (2, 3) else 1):
            return 0.0
    return voltage * (3 if phases in (2, 3) else 1)
