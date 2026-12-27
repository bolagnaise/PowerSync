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
    # Tesla on Bluetooth only: skip the stop delay while the home battery discharges.
    "stop_on_battery_discharge": False,
    "dual_vehicle_strategy": "priority_first",
    "home_battery_minimum": DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    "min_battery_soc": DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    "allow_parallel_charging": False,
    "max_battery_charge_rate_kw": 5.0,
    # Tesla sites: step the car up while the export rule hides spare solar.
    "raise_rate_when_export_blocked": False,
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


def battery_discharge_stop_applies(
    params: Mapping[str, Any],
    live_status: Mapping[str, Any],
    *,
    bluetooth_only: bool,
) -> bool:
    """Return whether low surplus should stop the car without the stop delay.

    Only for a Tesla commanded over Bluetooth alone: the extra stops and starts
    would use up paid cloud command credits. Smart Schedule is left out because
    it can plan the home battery for the car.
    """
    if (
        params.get("stop_on_battery_discharge") is not True
        or not bluetooth_only
        or params.get("charger_type", "tesla") != "tesla"
        or params.get("owner_mode") == "smart_schedule_solar_surplus"
    ):
        return False
    battery_w = _finite_float(live_status.get("battery_power"))
    return battery_w is not None and battery_w / 1000 > BATTERY_CHARGING_THRESHOLD_KW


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


# Export at least this large (kW) shows the battery is declining spare solar.
BATTERY_ACCEPTANCE_EXPORT_KW = 0.2
# The learned acceptance is forgotten once the battery has fallen this many
# SOC points below where it was learned, since a lower battery takes more.
BATTERY_ACCEPTANCE_RELEASE_SOC_DROP = 1.0

# Learned battery acceptance per site: {"cap_kw": float, "soc": float | None}.
_battery_acceptance: dict[str, dict[str, float | None]] = {}


def reset_battery_acceptance(key: str | None = None) -> None:
    """Forget learned battery acceptance for one site, or for every site."""
    if key is None:
        _battery_acceptance.clear()
    else:
        _battery_acceptance.pop(key, None)


def _battery_acceptance_cap_kw(
    key: str | None,
    soc: float | None,
    battery_charge_kw: float,
    grid_kw: float | None,
) -> float | None:
    """Return how much charge the battery has shown it will take, if known.

    In self-consumption the battery charges before the site exports, so export
    while the battery charges proves it is taking all it will at that moment:
    a near-full battery tapering, or a charge rate below the configured
    reserve. That rate is remembered, because once the EV uses the export there
    is nothing left to prove it again. It rises if the battery is later seen
    taking more, is replaced by the next export reading, and is forgotten once
    the battery has fallen far enough to want more.
    """
    exporting = grid_kw is not None and grid_kw <= -BATTERY_ACCEPTANCE_EXPORT_KW
    if key is None:
        return battery_charge_kw if exporting else None
    learned = _battery_acceptance.get(key)
    if learned is not None:
        learned_soc = learned.get("soc")
        if (
            soc is None
            or learned_soc is None
            or soc < learned_soc - BATTERY_ACCEPTANCE_RELEASE_SOC_DROP
        ):
            _battery_acceptance.pop(key, None)
            learned = None
    if exporting:
        _battery_acceptance[key] = {"cap_kw": battery_charge_kw, "soc": soc}
        return battery_charge_kw
    if learned is None:
        return None
    cap_kw = max(float(learned["cap_kw"] or 0.0), battery_charge_kw)
    learned["cap_kw"] = cap_kw
    if soc is not None and (learned.get("soc") is None or soc > learned["soc"]):
        learned["soc"] = soc
    return cap_kw


def parallel_battery_reserve_kw(
    config: Mapping[str, Any] | None,
    battery_soc: Any,
    battery_charge_kw: float,
    method: str,
    *,
    grid_kw: float | None = None,
    acceptance_key: str | None = None,
) -> float:
    """Return the live battery reserve to withhold from EV surplus.

    The reserve applies only while the battery is below the configured minimum
    or is charging, and never once it is full. The direct method already counts
    measured battery charging as load, so it only tops the reserve up.

    With a grid reading, the reserve never exceeds what the battery has shown
    it will take (see ``_battery_acceptance_cap_kw``). Live 2026-12-03: a
    Powerwall holding at 98.9% took 0.4 kW while the site exported 7 kW, and
    the 15 kW reserve kept the EV stopped on all of it.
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
    reserve_kw = max_charge_kw
    if not battery_below_min:
        cap_kw = _battery_acceptance_cap_kw(
            acceptance_key, soc, max(0.0, battery_charge_kw), _finite_float(grid_kw)
        )
        if cap_kw is not None:
            reserve_kw = min(max_charge_kw, cap_kw)
    if method == "direct":
        return max(0.0, reserve_kw - battery_charge_kw)
    return reserve_kw


# Same "battery is charging" threshold live control uses (kW).
BATTERY_CHARGING_THRESHOLD_KW = 0.05


def forecast_ev_surplus_kw(
    pv_kw: float,
    load_kw: float,
    config: Mapping[str, Any] | None,
    planned_battery_charge_kw: float | None = None,
) -> float:
    """Return forecast solar the EV may use beside the planned battery charge.

    With the optimizer's planned battery charge for the hour, the forecast
    withholds that much, up to the parallel-charge rate. Without a plan there
    is no battery state to go on, so the full rate is withheld. Live
    2026-12-02: a flat 15 kW reserve in every hour forecast no solar for a car
    charging on 13 kW of real surplus while the battery was not charging.

    The reserve must follow the plan, not switch on with it. The optimizer
    plans the battery around the car, so a full reserve for any planned charge
    let the two plans reverse each other. Live 2026-12-27: 0.1 kW of planned
    battery charge withheld 15 kW, and a car due by 11:00 was started and
    stopped every few minutes for two hours.
    """
    reserve = get_parallel_charge_rate_kw(config)
    if planned_battery_charge_kw is not None:
        planned = _finite_float(planned_battery_charge_kw) or 0.0
        reserve = min(reserve, max(0.0, planned))
    return max(0.0, pv_kw - load_kw - get_household_buffer_kw(config) - reserve)
