"""Learn a Tesla's battery size from data its Home Assistant integration holds.

Reads only what Tesla Fleet, Teslemetry or Tessie already has in memory. It
makes no API request, sends no command and never wakes the car.

* Tessie reports the energy in the battery, so size = energy / charge level.
  Teslemetry does too, once its "Energy remaining" sensor is turned on.
* All three report Tesla's model and trim badge (``Model Y``, ``74d``), which
  ``ev_vehicle_capacity`` turns into an estimate.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Iterator, Mapping

_LOGGER = logging.getLogger(__name__)

# Below this charge, whole-percent rounding makes a measured size too coarse.
MIN_MEASURED_SOC = 30.0
# Smaller differences are temperature and rounding noise, not a new size.
CAPACITY_CHANGE_KWH = 1.5
MEASURED_ORIGIN = "tesla_measured"

# Teslemetry streams energy and charge level separately. Both must have stopped
# changing, or a charging car's older energy reading would be paired with a newer level.
SETTLED_SECONDS = 600
_KWH_PER_UNIT = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}

_REMEMBERED = "power_sync_teslemetry_battery_kwh"

_MODELS = {
    "model3": "Model 3",
    "modely": "Model Y",
    "models": "Model S",
    "models2": "Model S",
    "lychee": "Model S",
    "modelx": "Model X",
    "tamarind": "Model X",
}


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def measured_capacity_kwh(charge: Mapping[str, Any]) -> float | None:
    """Pack size from energy held and charge level in one report."""
    energy = _finite(charge.get("energy_remaining"))
    soc = _finite(charge.get("battery_level"))
    if soc is None:
        soc = _finite(charge.get("usable_battery_level"))
    if energy is None or soc is None or not MIN_MEASURED_SOC <= soc <= 100:
        return None
    capacity = round(energy / soc * 100, 1)
    # No Tesla pack is this small or large; treat it as a bad reading.
    return capacity if 40 <= capacity <= 250 else None


def _section(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Accept both nested Fleet JSON and Home Assistant's flattened form."""
    nested = data.get(name)
    if isinstance(nested, Mapping):
        return nested
    prefix = f"{name}_"
    return {key[len(prefix):]: value for key, value in data.items()
            if isinstance(key, str) and key.startswith(prefix)}


def _reports(hass: Any, vin: str) -> Iterator[Mapping[str, Any]]:
    """Yield each Tesla integration's in-memory report for one VIN.

    Planners call this, so it stays free of the heavier telemetry imports.
    """
    for domain, coordinator_name in (
        ("tessie", "data_coordinator"), ("teslemetry", "coordinator"), ("tesla_fleet", "coordinator"),
    ):
        for entry in hass.config_entries.async_entries(domain):
            for vehicle in getattr(getattr(entry, "runtime_data", None), "vehicles", None) or ():
                if str(getattr(vehicle, "vin", "")).upper() != vin:
                    continue
                data = getattr(getattr(vehicle, coordinator_name, None), "data", None)
                if isinstance(data, Mapping):
                    yield data


def _teslemetry_measured_kwh(hass: Any, vin: str) -> float | None:
    """Pack size from Teslemetry's streamed sensors, when both are settled."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.util import dt as dt_util

    registry = er.async_get(hass)

    def settled(key: str) -> Any:
        entity_id = registry.async_get_entity_id("sensor", "teslemetry", f"{vin}-{key}")
        state = hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        age = (dt_util.utcnow() - state.last_changed).total_seconds()
        return state if age >= SETTLED_SECONDS else None

    energy = settled("energy_remaining")
    level = settled("charge_state_battery_level") or settled("charge_state_usable_battery_level")
    if energy is None or level is None:
        return None
    scale = _KWH_PER_UNIT.get(energy.attributes.get("unit_of_measurement"))
    value = _finite(energy.state)
    if scale is None or value is None:
        return None
    return measured_capacity_kwh(
        {"energy_remaining": value * scale, "battery_level": level.state}
    )


def detected_identity(hass: Any, vehicle_id: Any) -> dict[str, Any]:
    """Return what the Tesla integrations know about one VIN's battery."""
    vin = str(vehicle_id or "").strip().upper()
    if len(vin) != 17 or not vin.isalnum():
        return {}
    found: dict[str, Any] = {}
    try:
        reports = list(_reports(hass, vin))
    except Exception:
        _LOGGER.debug("Tesla battery size lookup failed", exc_info=True)
        return {}
    for data in reports:
        config = _section(data, "vehicle_config")
        model = _MODELS.get(str(config.get("car_type") or "").strip().lower())
        trim = str(config.get("trim_badging") or "").strip().lower()
        # The Model Y L: same badge as other Model Ys, larger pack. Kept in the trim
        # because a sleeping car's model is refreshed from the device list.
        package = str(config.get("efficiency_package") or "").strip().lower()
        if model == "Model Y" and trim == "74d" and package.endswith("cnplus"):
            trim = "74d L"
        if model and trim and "vehicle_trim" not in found:
            found["vehicle_model"] = model
            found["vehicle_trim"] = trim
        measured = measured_capacity_kwh(_section(data, "charge_state"))
        if measured is not None and "provider_battery_capacity_kwh" not in found:
            found["provider_battery_capacity_kwh"] = measured
    if "provider_battery_capacity_kwh" not in found:
        try:
            measured = _teslemetry_measured_kwh(hass, vin)
        except Exception:
            _LOGGER.debug("Teslemetry battery size lookup failed", exc_info=True)
            measured = None
        # Keep the last result while the car charges or drives, so a car without
        # a saved profile doesn't fall back to its badge mid-charge.
        remembered = hass.data.setdefault(_REMEMBERED, {})
        if measured is not None:
            remembered[vin] = measured
        measured = remembered.get(vin)
        if measured is not None:
            found["provider_battery_capacity_kwh"] = measured
    return found


def with_detected_identity(
    hass: Any, vehicle_id: Any, config: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Fill gaps in a stored vehicle profile; saved values always win."""
    merged = dict(config or {})
    for key, value in detected_identity(hass, vehicle_id).items():
        if merged.get(key) is None:
            merged[key] = value
    return merged


def update_profile(profile: dict[str, Any], found: Mapping[str, Any]) -> bool:
    """Remember detected details in one stored profile. True when changed."""
    before = dict(profile)
    if found.get("vehicle_trim"):
        profile["vehicle_model"] = found["vehicle_model"]
        profile["vehicle_trim"] = found["vehicle_trim"]
    measured = found.get("provider_battery_capacity_kwh")
    if measured is not None:
        saved = _finite(profile.get("provider_battery_capacity_kwh"))
        ours = profile.get("provider_capacity_origin") == MEASURED_ORIGIN
        # A size from another entity (a user's capacity sensor) is left alone.
        if saved is None or (ours and abs(saved - measured) >= CAPACITY_CHANGE_KWH):
            profile["provider_battery_capacity_kwh"] = measured
            profile["provider_capacity_origin"] = MEASURED_ORIGIN
    return profile != before


async def async_refresh(hass: Any, entry: Any) -> int:
    """Save detected battery details on this entry's vehicle profiles."""
    from .const import DOMAIN

    store = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get("automation_store")
    data = getattr(store, "_data", None)
    profiles = data.get("vehicle_charging_configs") if isinstance(data, dict) else None
    if not isinstance(profiles, list):
        return 0
    changed = sum(
        update_profile(profile, detected_identity(hass, profile.get("vehicle_id")))
        for profile in profiles
        if isinstance(profile, dict)
    )
    if changed:
        await store.async_save()
        _LOGGER.info("Updated battery size details for %d Tesla profile(s)", changed)
    return changed


FIRST_CHECK_DELAY_SECONDS = 90
CHECK_INTERVAL_SECONDS = 30 * 60


def start(hass: Any, entry: Any) -> None:
    """Check after setup settles and every 30 minutes until the entry unloads."""
    from datetime import timedelta

    from homeassistant.helpers.event import async_call_later, async_track_time_interval

    async def _run(_now=None) -> None:
        try:
            await async_refresh(hass, entry)
        except Exception:
            # Battery-size detection must never disturb charging control.
            _LOGGER.debug("Tesla battery size check failed", exc_info=True)

    entry.async_on_unload(async_call_later(hass, FIRST_CHECK_DELAY_SECONDS, _run))
    entry.async_on_unload(
        async_track_time_interval(hass, _run, timedelta(seconds=CHECK_INTERVAL_SECONDS))
    )
