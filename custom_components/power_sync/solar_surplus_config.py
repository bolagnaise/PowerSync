"""Shared helpers for EV solar-surplus charging configuration."""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any


DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC = 80
DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS = 15.0

DEFAULT_SOLAR_SURPLUS_CONFIG: dict[str, Any] = {
    "enabled": False,
    "household_buffer_kw": 0.5,
    "surplus_calculation": "grid_based",
    "sustained_surplus_minutes": 2,
    "stop_delay_minutes": 5,
    "dual_vehicle_strategy": "priority_first",
    "home_battery_minimum": DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    "min_battery_soc": DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    "allow_parallel_charging": False,
    "max_battery_charge_rate_kw": 5.0,
    "max_export_price_cents": DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS,
}


def _coerce_percentage(value: Any) -> int | None:
    """Coerce a value to a clamped percentage, returning None if invalid."""
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return None


def get_solar_surplus_min_battery_soc(
    config: Mapping[str, Any] | None,
    default: int = DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
) -> int:
    """Return the configured home-battery SOC threshold for solar EV charging."""
    if config:
        for key in ("home_battery_minimum", "min_battery_soc"):
            if key in config:
                value = _coerce_percentage(config[key])
                if value is not None:
                    return value

    value = _coerce_percentage(default)
    return value if value is not None else DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC


def get_solar_surplus_max_export_price_cents(
    config: Mapping[str, Any] | None,
) -> float:
    """Return the maximum export value allowed for automatic solar charging."""
    raw = (
        config.get(
            "max_export_price_cents",
            DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS,
        )
        if config
        else DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS
    )
    if isinstance(raw, bool):
        return DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS
    if not math.isfinite(value):
        return DEFAULT_SOLAR_SURPLUS_MAX_EXPORT_PRICE_CENTS
    return max(0.0, min(200.0, value))


def solar_surplus_price_allows_charging(
    export_price_cents: float | None,
    config: Mapping[str, Any] | None,
    *,
    deadline_override: bool = False,
) -> bool:
    """Return whether export opportunity cost permits automatic solar charging."""
    if deadline_override:
        return True
    if export_price_cents is None or isinstance(export_price_cents, bool):
        return False
    try:
        export_price = float(export_price_cents)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(export_price):
        return False
    return export_price <= get_solar_surplus_max_export_price_cents(config)


def normalize_solar_surplus_config(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge solar-surplus config with defaults and keep threshold aliases aligned."""
    min_battery_soc = get_solar_surplus_min_battery_soc(config)
    normalized = dict(DEFAULT_SOLAR_SURPLUS_CONFIG)
    if config:
        normalized.update(dict(config))

    normalized["home_battery_minimum"] = min_battery_soc
    normalized["min_battery_soc"] = min_battery_soc
    normalized["max_export_price_cents"] = (
        get_solar_surplus_max_export_price_cents(config)
    )
    return normalized


def get_stored_solar_surplus_config(entry_data: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return normalized solar-surplus config from runtime entry data."""
    stored_config: Mapping[str, Any] | None = None
    if entry_data:
        automation_store = entry_data.get("automation_store")
        if automation_store:
            stored_data = getattr(automation_store, "_data", {}) or {}
            stored_config = stored_data.get("solar_surplus_config")
        if not stored_config:
            stored_config = entry_data.get("solar_surplus_config")

    return normalize_solar_surplus_config(stored_config)


# --- What every surplus calculation withholds from the EV -----------------------
#
# Live control, the Smart Schedule forecast and the optimizer all estimate how
# much solar the EV may use. They read different inputs (meters or forecasts),
# but the amounts withheld for the household and for the home battery must be
# the same, or a plan promises solar that live control will not hand out.

# At or above this SOC the battery cannot absorb a parallel-charge reserve.
BATTERY_FULL_RESERVE_BYPASS_SOC = 99.0


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def get_household_buffer_kw(config: Mapping[str, Any] | None) -> float:
    """Return the household margin kept back from every EV surplus estimate."""
    default = DEFAULT_SOLAR_SURPLUS_CONFIG["household_buffer_kw"]
    value = _finite_float((config or {}).get("household_buffer_kw", default))
    return max(0.0, default if value is None else value)


def get_parallel_charge_rate_kw(config: Mapping[str, Any] | None) -> float:
    """Return the battery charge rate reserved while parallel charging is on."""
    if not (config or {}).get("allow_parallel_charging", False):
        return 0.0
    default = DEFAULT_SOLAR_SURPLUS_CONFIG["max_battery_charge_rate_kw"]
    value = _finite_float((config or {}).get("max_battery_charge_rate_kw", default) or 0.0)
    return max(0.0, default if value is None else value)


def parallel_battery_reserve_kw(
    config: Mapping[str, Any] | None,
    battery_soc: Any,
    battery_charge_kw: float,
    method: str,
) -> float:
    """Return the live battery reserve to withhold from EV surplus.

    The reserve applies only while the battery is below the configured minimum
    or is charging, and never once it is full. The direct method already counts
    measured battery charging as load, so it only tops the reserve up.
    """
    max_charge_kw = get_parallel_charge_rate_kw(config)
    if max_charge_kw <= 0:
        return 0.0
    soc = _finite_float(battery_soc) if battery_soc is not None else None
    if soc is not None and soc >= BATTERY_FULL_RESERVE_BYPASS_SOC:
        return 0.0
    battery_below_min = soc is not None and soc < get_solar_surplus_min_battery_soc(config)
    if not battery_below_min and battery_charge_kw <= BATTERY_CHARGING_THRESHOLD_KW:
        return 0.0
    if method == "direct":
        return max(0.0, max_charge_kw - battery_charge_kw)
    return max_charge_kw


# Same "battery is charging" threshold live control uses (kW).
BATTERY_CHARGING_THRESHOLD_KW = 0.05


def forecast_ev_surplus_kw(
    pv_kw: float,
    load_kw: float,
    config: Mapping[str, Any] | None,
    planned_battery_charge_kw: float | None = None,
) -> float:
    """Return forecast solar the EV may use, withholding what live control would.

    Live control (``parallel_battery_reserve_kw``) withholds the full
    parallel-charge rate while the battery is charging and nothing once it
    stops or is full. With the optimizer's planned battery charge for the hour,
    the forecast does the same. Without a plan there is no battery state to go
    on, so the full rate is withheld. Live 2026-12-02: a flat 15 kW reserve in
    every hour forecast no solar for a car charging on 13 kW of real surplus
    while the battery was not charging.
    """
    reserve = get_parallel_charge_rate_kw(config)
    if planned_battery_charge_kw is not None:
        planned = _finite_float(planned_battery_charge_kw)
        if planned is None or planned <= BATTERY_CHARGING_THRESHOLD_KW:
            reserve = 0.0
    return max(0.0, pv_kw - load_kw - get_household_buffer_kw(config) - reserve)
