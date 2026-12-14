"""Telemetry-only vehicles discovered from companion HA car integrations.

BYD (hass-byd-vehicle) and Geely (Geely Connect) cars supply SOC, plug and
charging state for display and capacity configuration. They are provider
profiles: a charger (generic, OCPP, Zaptec, Sigenergy) owns every command,
so these rows must never become Tesla control profiles.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from homeassistant.util import dt as dt_util

from .const import BYD_INTEGRATION, GEELY_INTEGRATION

# Vehicle-id prefix -> brand. Ids are ``<prefix><HA device id>``.
PROVIDER_ID_PREFIXES: dict[str, str] = {"byd_": "byd", "geely_": "geely"}
PROVIDER_BRANDS = frozenset(PROVIDER_ID_PREFIXES.values())
PROVIDER_PREFIX_TUPLE = tuple(PROVIDER_ID_PREFIXES)

_UNAVAILABLE = {"", "unknown", "unavailable", "none"}


def provider_brand_for_vehicle_id(vehicle_id: Any) -> str | None:
    """Return the provider brand of a telemetry-only vehicle id, if any."""
    text = str(vehicle_id or "").strip().lower()
    for prefix, brand in PROVIDER_ID_PREFIXES.items():
        if text.startswith(prefix):
            return brand
    return None


def is_provider_vehicle_id(vehicle_id: Any) -> bool:
    return provider_brand_for_vehicle_id(vehicle_id) is not None


def _usable(state: Any) -> bool:
    return state is not None and str(getattr(state, "state", "")).strip().lower() not in _UNAVAILABLE


def _number(state: Any, low: float | None = None, high: float | None = None) -> float | None:
    if not _usable(state):
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    if value != value or (low is not None and value < low) or (high is not None and value > high):
        return None
    return value


# Geely Connect unique ids are ``geely_<vin>_<key>``; match on the key so a
# user renaming the entity id doesn't break discovery.
_GEELY_KEYS = {
    "battery": "battery",
    "range": "range",
    "charger_connected": "connection",
    "time_to_full_min": "time_to_full",
    "charge_power": "charger_power",
    "bs_charger_plugged_in": "plug",
    "bs_plugged_in_reported": "plug_reported",
    "bs_connected": "online",
    "car_reported_at": "reported_at",
    "full_range": "full_range",
    "tracker": "tracker",
}


def geely_unique_id_key(unique_id: Any) -> str | None:
    """Return the entity key of a Geely Connect unique id ``geely_<vin>_<key>``.

    A VIN has no underscore, so the key is everything after the second one.
    Exact keys matter: ``mileage_on_battery`` must never read as ``battery``.
    """
    parts = str(unique_id or "").split("_", 2)
    if len(parts) != 3 or parts[0] != "geely" or not parts[1]:
        return None
    return parts[2]


def _geely_role(unique_id: Any) -> str | None:
    return _GEELY_KEYS.get(geely_unique_id_key(unique_id) or "")


def _reported_at(state: Any) -> str | None:
    if not _usable(state):
        return None
    try:
        parsed = datetime.fromisoformat(str(state.state).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def geely_vehicle_from_states(
    device: Any, entities: Iterable[Any], states: Any, index: int,
) -> dict[str, Any]:
    """Build one telemetry-only vehicle row from Geely Connect entities."""
    found: dict[str, Any] = {}
    for entity in entities:
        role = _geely_role(getattr(entity, "unique_id", None))
        if role and role not in found:
            found[role] = states.get(entity.entity_id)

    battery = _number(found.get("battery"), 0, 100)
    connection = str(getattr(found.get("connection"), "state", "") or "").strip().lower()
    plugged = any(
        _usable(found.get(role)) and found[role].state == "on"
        for role in ("plug", "plug_reported")
    ) or connection in ("plugged in", "charging")
    charging = connection == "charging"
    power_kw = _number(found.get("charger_power"), 0, 400)
    if power_kw and power_kw > 0.05:
        charging = True
        plugged = True
    capacity = None
    full_range = found.get("full_range")
    if full_range is not None:
        try:
            value = float((full_range.attributes or {}).get("battery_capacity_kwh"))
            capacity = value if 1 <= value <= 250 else None
        except (TypeError, ValueError):
            capacity = None
    online_state = found.get("online")
    reported_at = _reported_at(found.get("reported_at"))
    return {
        "id": f"geely_{device.id}",
        "vehicle_id": f"geely_{device.id}",
        "vin": None,
        "display_name": getattr(device, "name_by_user", None) or device.name or f"Geely Vehicle {index}",
        "model": getattr(device, "model", None) or "Geely",
        "battery_level": int(battery) if battery is not None else None,
        "battery_range": _number(found.get("range"), 0),
        "charging_state": "Charging" if charging else ("Stopped" if plugged else "Disconnected"),
        "charge_limit_soc": None,
        "is_plugged_in": plugged,
        "charger_power": power_kw if charging else None,
        "time_to_full_charge": _number(found.get("time_to_full"), 0),
        "provider_battery_capacity_kwh": capacity,
        "is_online": _usable(online_state) and online_state.state == "on",
        # The car's own timestamp: a parked Geely republishes old snapshots.
        "data_updated_at": reported_at or dt_util.now().isoformat(),
        "car_reported_at": reported_at,
        "location_entity": getattr(found.get("tracker"), "entity_id", None),
        "source": "geely_cloud",
        "brand": "geely",
        "provider_only": True,
    }


def discover_geely_vehicles(hass: Any, device_registry: Any, entity_registry: Any,
                            devices: Iterable[Any], start_id: int = 1) -> list[dict[str, Any]]:
    """Return Geely Connect cars as telemetry-only vehicle rows."""
    if GEELY_INTEGRATION not in hass.config_entries.async_domains():
        return []
    by_device: dict[str, list[Any]] = {}
    for entity in entity_registry.entities.values():
        if getattr(entity, "platform", None) == GEELY_INTEGRATION and entity.device_id:
            by_device.setdefault(entity.device_id, []).append(entity)
    vehicles = []
    for device in devices:
        if not any(ident[0] == GEELY_INTEGRATION for ident in device.identifiers):
            continue
        vehicles.append(geely_vehicle_from_states(
            device, by_device.get(device.id, []), hass.states, start_id + len(vehicles)))
    return vehicles


def provider_device_count(devices: Iterable[Any], domain: str) -> int:
    return sum(1 for device in devices if any(i[0] == domain for i in device.identifiers))


def provider_integration_domains() -> Mapping[str, str]:
    """Brand -> HA integration domain for telemetry-only providers."""
    return {"byd": BYD_INTEGRATION, "geely": GEELY_INTEGRATION}
