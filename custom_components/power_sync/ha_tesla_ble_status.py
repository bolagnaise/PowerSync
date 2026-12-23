"""Vehicle status rows built from ``ha-tesla-ble`` readings.

These turn one :class:`~.ha_tesla_ble.HaTeslaBleReading` into the forms the
status collectors, the app's vehicle list and automation triggers use.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from .ev_load import EV_TELEMETRY_LIVE_MAX_AGE, is_current_ev_power_observation
from .ha_tesla_ble import (
    REPORT_MAX_AGE_SECONDS,
    ROUTE_KIND,
    HaTeslaBleReading,
    at_home,
    command_available,
    configured_vehicle,
    configured_vins,
    entry_config,
    entry_reading,
    plugged_in,
    resolve_vehicle,
)

# Only explicit settled states prove a stop to control code.
_CONTROL_STATES = {"charging": True, "stopped": False, "complete": False, "disconnected": False}


def _draw_kw(reading: HaTeslaBleReading) -> tuple[float, bool]:
    """Return ``(kW, measured now)``. A sleeping or stopped car draws nothing."""
    if reading.asleep_now:
        return 0.0, True
    current = is_current_ev_power_observation(reading.observed_at)
    if reading.is_stopped and not reading.reports_draw:
        return 0.0, current
    if not (reading.is_charging or reading.reports_draw) or reading.power_kw is None:
        return 0.0, False
    return (reading.power_kw, True) if current else (0.0, False)


def power_by_vin(hass: Any, entry: Any) -> dict[str, tuple[float, datetime | None]]:
    """Return each car's draw and when it was measured."""
    result = {}
    for vin in configured_vins(hass, entry_config(entry)):
        reading = entry_reading(hass, entry, vin)
        if reading is not None:
            draw, measured = _draw_kw(reading)
            if measured:
                result[vin] = (
                    draw, reading.status_observed_at if reading.asleep_now else reading.observed_at)
    return result


def status_rows(
    hass: Any, entry: Any, *, include_control_evidence: bool = False,
) -> list[dict[str, Any]]:
    """Return one status row per car, in the form the EV status collector uses."""
    rows = []
    for vin in configured_vins(hass, entry_config(entry)):
        reading = entry_reading(hass, entry, vin)
        if reading is None:
            continue
        asleep = reading.asleep_now
        live = is_current_ev_power_observation(
            reading.observed_at, max_age=EV_TELEMETRY_LIVE_MAX_AGE)
        plugged = plugged_in(hass, entry, vin)
        charging = reading.is_charging and reading.age_seconds <= REPORT_MAX_AGE_SECONDS
        draw, measured = _draw_kw(reading)
        observed_at = reading.status_observed_at if asleep else reading.observed_at
        row: dict[str, Any] = {
            "vehicle_id": vin,
            "vehicle_name": reading.name,
            "ev_power_kw": draw,
            "ev_soc": None if reading.soc is None else int(reading.soc),
            "is_connected": plugged is True,
            "is_charging": charging,
            "_charging_state_known": plugged is not None,
            "_observed_at": observed_at,
            "_charging_observed_at": observed_at,
            "_connected_observed_at": reading.observed_at if plugged is not None else None,
            "_positive_native_reported_at": reading.observed_at if plugged else None,
            "telemetry_state": "asleep" if asleep else "live" if live else "stale",
            "_telemetry_observed_at": observed_at,
            "_soc_observed_at": reading.observed_at,
            "power_available": measured,
        }
        if at_home(hass, entry, vin):
            row["site_presence"] = "home"
            row["_site_presence_observed_at"] = observed_at
        if include_control_evidence and reading.state_key:
            state = _CONTROL_STATES.get(reading.state_key)
            if state is False and reading.reports_draw:
                state = None  # The report contradicts itself, so it proves no stop.
            row["_boost_charging_state_evidence"] = (
                {"known": False, "charging": None, "observed_at": observed_at}
                if asleep and state is True else
                {"known": state is not None, "charging": state, "observed_at": reading.observed_at})
        rows.append(row)
    return rows


def app_vehicle(hass: Any, entry: Any, vin: str) -> dict[str, Any] | None:
    """Return one car as the app's vehicle list shows it."""
    vehicle = configured_vehicle(hass, entry_config(entry), vin)
    if vehicle is None:
        return None
    from homeassistant.helpers import device_registry as dr

    device = dr.async_get(hass).async_get(vehicle.device_id)
    name = getattr(device, "name_by_user", None) or getattr(device, "name", None)
    online = command_available(hass, vehicle, "start")
    row: dict[str, Any] = {
        "id": vin, "vehicle_id": vin, "vin": vin,
        "display_name": name or f"Tesla {vin[-6:]}",
        "model": getattr(device, "model", None),
        "battery_level": None, "charging_state": "Unknown", "charge_limit_soc": None,
        "is_plugged_in": False, "plugged_in_definitive": False, "charger_power": None,
        "is_online": online, "connection_usable": online,
        "data_updated_at": datetime.now(timezone.utc).isoformat(),
        "source": ROUTE_KIND, "brand": "tesla",
    }
    reading = entry_reading(hass, entry, vin)
    if reading is None or reading.observed_at is None:
        return row
    stamp = reading.observed_at.isoformat()
    plugged = plugged_in(hass, entry, vin)
    draw, measured = _draw_kw(reading)
    limit = reading.charge.get("charge_limit_soc")
    state = reading.charging_state or "Unknown"
    if reading.state_key in ("charging", "starting") and not (
            reading.is_charging and reading.age_seconds <= REPORT_MAX_AGE_SECONDS):
        state = "Stopped" if reading.asleep_now else "Unknown"
    row.update({
        "battery_level": None if reading.soc is None else int(reading.soc),
        "charging_state": state,
        "charge_limit_soc": int(limit) if isinstance(limit, (int, float)) else None,
        "is_plugged_in": plugged is True,
        "plugged_in_definitive": plugged is not None,
        "charger_power": draw if measured and reading.is_charging else None,
        "data_updated_at": stamp,
        **{f"{field}_updated_at": stamp for field in (
            "battery_level", "charging_state", "charge_limit_soc", "is_plugged_in",
            "charger_power")},
    })
    return row


def merge_app_vehicles(
    hass: Any, entry: Any, vehicles: list[dict[str, Any]],
    supplement: Callable[[dict[str, Any], dict[str, Any]], None],
) -> None:
    """Add ha-tesla-ble cars to the app's list, merging a car already in it."""
    listed = {str(row.get("vin") or "").upper(): row for row in vehicles}
    for vin in configured_vins(hass, entry_config(entry)):
        row = app_vehicle(hass, entry, vin)
        if row is None:
            continue
        if vin in listed:
            supplement(listed[vin], row)
        else:
            vehicles.append(row)


def trigger_state(
    hass: Any, entry: Any, charging_entity_id: str | None = None,
) -> dict[str, Any] | None:
    """Return automation trigger values, for a charging car first.

    With ``charging_entity_id``, only the car that sensor belongs to counts.
    """
    best = None
    for vin in configured_vins(hass, entry_config(entry)):
        vehicle = resolve_vehicle(hass, vin)
        if charging_entity_id is not None and (
                vehicle is None or charging_entity_id not in vehicle.entities.values()):
            continue
        reading = entry_reading(hass, entry, vin)
        if reading is None:
            continue
        charging = reading.is_charging and reading.age_seconds <= REPORT_MAX_AGE_SECONDS
        state = {
            "vehicle_id": vin,
            "is_plugged_in": plugged_in(hass, entry, vin) is True,
            "is_charging": charging,
            "charging_state": "charging" if charging
            else reading.state_key if reading.is_stopped else "",
            "location": "home" if at_home(hass, entry, vin) else "unknown",
        }
        if reading.soc is not None:
            state["battery_level"] = reading.soc
        if best is None or (charging and not best["is_charging"]):
            best = state
    return best
