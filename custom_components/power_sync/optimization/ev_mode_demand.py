"""Forecast-only optimiser demand for Scheduled Charging and manual sessions.

Both modes run on their own controllers: Scheduled Charging charges a
plugged-in car at full rate inside its daily window whenever the import price
is at or below its ceiling, and a manual session holds the rate the user
chose until the car is full. Neither takes optimiser directives, so these
plans are forecast-only: they let the battery plan and the graph account for
the charging without the optimiser ever moving it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .ev_load_plan import EVChargePlan, normalize_ev_charge_plan
from .solar_surplus_demand import SolarSurplusVehicle, solar_surplus_energy_needed_kwh

SCHEDULED_CHARGING_WINDOW_SOURCE = "scheduled_charging"
MANUAL_SESSION_WINDOW_SOURCE = "manual_session"
MODE_CHARGE_EFFICIENCY = 0.9


@dataclass(frozen=True)
class ScheduledChargingPolicy:
    """Stored Scheduled Charging settings (local HH:MM window, price ceiling)."""

    start_time: str = "00:00"
    end_time: str = "06:00"
    max_price_cents: float = 30.0
    preserve_home_battery: bool = False
    no_grid_import: bool = False


def _minutes(clock: str) -> int:
    hours, minutes = str(clock).split(":", 1)
    return int(hours) * 60 + int(minutes)


def in_scheduled_window(moment: datetime, start_time: str, end_time: str) -> bool:
    """Match ScheduledChargingExecutor._is_in_time_window (overnight aware)."""
    start, end = _minutes(start_time), _minutes(end_time)
    now = moment.hour * 60 + moment.minute
    if start <= end:
        return start <= now < end
    return now >= start or now < end


def _price_allows(price: float | None, ceiling: float) -> bool:
    # The live executor never starts on an unknown price.
    if price is None:
        return False
    try:
        value = float(price)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value <= ceiling


def _plan(
    vehicle: SolarSurplusVehicle,
    powers: tuple[float, ...],
    *,
    energy: float,
    allow_grid: bool,
    allow_battery: bool,
    preserve: bool,
    source: str,
) -> EVChargePlan | None:
    slots = len(powers)
    if slots == 0 or energy <= 1e-6 or not any(power > 1e-6 for power in powers):
        return None
    minimum = max(0.0, min(max(powers), float(vehicle.min_power_kw or 0.0)))
    return normalize_ev_charge_plan(
        EVChargePlan(
            vehicle_id=vehicle.vehicle_id,
            max_power_kw=powers,
            energy_needed_kwh=energy,
            charge_efficiency=MODE_CHARGE_EFFICIENCY,
            min_power_kw=minimum,
            allow_grid=(allow_grid,) * slots,
            allow_solar=(True,) * slots,
            allow_battery=(allow_battery and not preserve,) * slots,
            min_start_soc=(0.0,) * slots,
            battery_floor_soc=(0.0,) * slots,
            stop_at_battery_floor=(False,) * slots,
            preserve_home_battery=(preserve,) * slots,
            limit_grid_import=(False,) * slots,
            allow_min_start_solar_exception=(False,) * slots,
            solar_battery_reserve_kw=(0.0,) * slots,
            window_source=(source,) * slots,
            initially_charging=bool(vehicle.charging),
            forecast_only=True,
        ),
        slots,
    )


def scheduled_charging_ev_plan(
    vehicle: SolarSurplusVehicle,
    policy: ScheduledChargingPolicy,
    *,
    timestamps: Sequence[datetime],
    import_prices_cents: Sequence[float | None],
    solar_kw: Sequence[float] | None = None,
    load_kw: Sequence[float] | None = None,
) -> EVChargePlan | None:
    """Return the car's Scheduled Charging demand, or None.

    ``timestamps`` are slot starts in the site's local time zone. A slot is
    usable inside the window when its import price is at or below the
    ceiling. With No grid import the car can only take forecast surplus.
    """
    energy = solar_surplus_energy_needed_kwh(vehicle)
    maximum = max(0.0, float(vehicle.max_power_kw or 0.0))
    ceiling = float(policy.max_price_cents)
    powers: list[float] = []
    for index, moment in enumerate(timestamps):
        price = import_prices_cents[index] if index < len(import_prices_cents) else None
        if not in_scheduled_window(moment, policy.start_time, policy.end_time) or not _price_allows(price, ceiling):
            powers.append(0.0)
            continue
        power = maximum
        if policy.no_grid_import:
            solar = float((solar_kw or ())[index]) if index < len(solar_kw or ()) else 0.0
            load = float((load_kw or ())[index]) if index < len(load_kw or ()) else 0.0
            power = min(maximum, max(0.0, solar - load))
            if power + 1e-9 < float(vehicle.min_power_kw or 0.0):
                power = 0.0
        powers.append(power)
    return _plan(
        vehicle, tuple(powers), energy=energy,
        allow_grid=not policy.no_grid_import,
        allow_battery=not policy.no_grid_import,
        preserve=policy.preserve_home_battery,
        source=SCHEDULED_CHARGING_WINDOW_SOURCE,
    )


def manual_session_ev_plan(
    vehicle: SolarSurplusVehicle,
    *,
    power_kw: float,
    n_slots: int,
    interval_minutes: int,
) -> EVChargePlan | None:
    """Return a running manual session's demand: its fixed rate from now.

    Only the slots the session needs at that rate are open, so the plan's
    deadline matches when the car will be full.
    """
    energy = solar_surplus_energy_needed_kwh(vehicle)
    power = max(0.0, min(float(power_kw or 0.0), float(vehicle.max_power_kw or power_kw or 0.0)))
    if energy <= 1e-6 or power <= 1e-6 or n_slots <= 0:
        return None
    hours = max(1, int(interval_minutes)) / 60.0
    needed_slots = max(1, math.ceil(energy / (power * MODE_CHARGE_EFFICIENCY * hours) - 1e-9))
    powers = tuple(power if index < needed_slots else 0.0 for index in range(n_slots))
    return _plan(
        vehicle, powers, energy=energy,
        allow_grid=True, allow_battery=True, preserve=False,
        source=MANUAL_SESSION_WINDOW_SOURCE,
    )
