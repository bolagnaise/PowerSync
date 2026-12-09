"""Expected Solar Surplus charging for plugged-in cars, as optimiser demand.

Smart Schedule cars reach the battery optimiser through their charging plan.
A car charged by the standalone Solar Surplus mode has no plan: the live
controller follows surplus every few seconds and the optimiser never saw it.
The battery plan then assumed that solar would charge the home battery or be
exported, and the optimiser graph showed no EV charging at all.

This module turns each plugged-in Solar Surplus car into a forecast-only
:class:`EVChargePlan`. Forecast-only plans shape the battery plan and the
graph but never become EV directives, so the live controller keeps sole
control of the charger. The plan mirrors the controller's rules:

* solar only: no grid and no home battery energy;
* a new session waits until the home battery reaches the configured minimum,
  unless parallel charging lets the car start while the battery keeps its
  reserved charge rate; a running non-parallel session stops below the
  controller's pause level (minimum less 10 points);
* nothing is planned in slots whose export price is above the configured
  ceiling, because the controller leaves that solar to export.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable, Sequence

from .ev_load_plan import EVChargePlan, normalize_ev_charge_plan

# Pack-side energy is what SOC measures; the LP grosses it up by this loss.
SOLAR_SURPLUS_CHARGE_EFFICIENCY = 0.9
SOLAR_SURPLUS_WINDOW_SOURCE = "solar_surplus_mode"
SOLAR_SURPLUS_WAITING_SOURCE = "solar_surplus_mode_waiting"


@dataclass(frozen=True)
class SolarSurplusVehicle:
    """Live facts for one plugged-in car that Solar Surplus may charge."""

    vehicle_id: str
    soc_pct: float
    target_soc_pct: float
    capacity_kwh: float
    max_power_kw: float
    min_power_kw: float = 0.0
    priority: int = 999
    charging: bool = False
    # Charger wiring (voltage x phases / 1000) for shared-circuit limits.
    kw_per_amp: float | None = None


@dataclass(frozen=True)
class SolarSurplusPolicy:
    """The Solar Surplus settings that decide when the car may charge."""

    min_battery_soc_pct: float
    allow_parallel: bool = False
    # The controller pauses a running non-parallel session below this level.
    pause_below_soc_pct: float | None = None
    battery_reserve_kw: float = 0.0
    household_buffer_kw: float = 0.0
    max_export_price_cents: float | None = None


def _finite(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def solar_surplus_energy_needed_kwh(vehicle: SolarSurplusVehicle) -> float:
    """Return the pack energy needed to reach the car's charge limit."""
    gap = _finite(vehicle.target_soc_pct) - _finite(vehicle.soc_pct)
    return max(0.0, gap) / 100.0 * max(0.0, _finite(vehicle.capacity_kwh))


def _slot_surplus_kw(
    index: int,
    solar_kw: Sequence[float],
    load_kw: Sequence[float],
    buffer_kw: float,
) -> float:
    solar = _finite(solar_kw[index]) if index < len(solar_kw) else 0.0
    load = _finite(load_kw[index]) if index < len(load_kw) else 0.0
    return max(0.0, solar - max(0.0, load) - buffer_kw)


def _export_allowed(
    index: int,
    export_prices_cents: Sequence[float | None] | None,
    ceiling_cents: float | None,
) -> bool:
    if ceiling_cents is None or export_prices_cents is None:
        return True
    if index >= len(export_prices_cents):
        return True
    price = export_prices_cents[index]
    if price is None:
        # The controller fails closed on a missing live price, but a forecast
        # gap is not a decision to export: keep the car in the plan.
        return True
    value = _finite(price, math.nan)
    return not math.isfinite(value) or value <= ceiling_cents


def solar_surplus_ev_plans(
    vehicles: Iterable[SolarSurplusVehicle],
    policy: SolarSurplusPolicy,
    *,
    solar_kw: Sequence[float],
    load_kw: Sequence[float],
    export_prices_cents: Sequence[float | None] | None = None,
    n_slots: int | None = None,
) -> list[EVChargePlan]:
    """Return one forecast-only plan per car that still needs energy.

    ``solar_kw`` and ``load_kw`` are the optimiser's own per-slot forecasts
    (house load without EV). Each slot's capability is capped at the forecast
    surplus so the greedy fallback, which charges as soon as a slot allows,
    also lands the car in sunny slots. The LP still shares that surplus
    between the car, the home battery and export.
    """
    slots = n_slots if n_slots is not None else max(len(solar_kw), len(load_kw))
    if slots <= 0:
        return []
    buffer_kw = max(0.0, _finite(policy.household_buffer_kw))
    ceiling = (
        None
        if policy.max_export_price_cents is None
        else _finite(policy.max_export_price_cents, math.inf)
    )
    min_start = max(0.0, min(1.0, _finite(policy.min_battery_soc_pct) / 100.0))
    reserve_kw = (
        max(0.0, _finite(policy.battery_reserve_kw)) if policy.allow_parallel else 0.0
    )
    pause_floor = 0.0
    if not policy.allow_parallel:
        pause_pct = (
            policy.pause_below_soc_pct
            if policy.pause_below_soc_pct is not None
            else _finite(policy.min_battery_soc_pct) - 10.0
        )
        pause_floor = max(0.0, min(1.0, _finite(pause_pct) / 100.0))
    surplus = [
        _slot_surplus_kw(index, solar_kw, load_kw, buffer_kw)
        if _export_allowed(index, export_prices_cents, ceiling)
        else 0.0
        for index in range(slots)
    ]

    plans: list[EVChargePlan] = []
    ordered = sorted(vehicles, key=lambda vehicle: (vehicle.priority, vehicle.vehicle_id))
    if not policy.allow_parallel:
        # The controller runs one car at a time: the one already charging,
        # else the first by priority that still needs energy.
        needing = [
            vehicle for vehicle in ordered
            if solar_surplus_energy_needed_kwh(vehicle) > 1e-6
            and _finite(vehicle.max_power_kw) > 1e-6
        ]
        active = [vehicle for vehicle in needing if vehicle.charging]
        ordered = (active or needing)[:1]
    for vehicle in ordered:
        energy = solar_surplus_energy_needed_kwh(vehicle)
        maximum = max(0.0, _finite(vehicle.max_power_kw))
        minimum = max(0.0, min(maximum, _finite(vehicle.min_power_kw)))
        if energy <= 1e-6 or maximum <= 1e-6:
            continue
        powers = tuple(
            min(maximum, value) if value + 1e-9 >= minimum and value > 1e-6 else 0.0
            for value in surplus
        )
        plan = normalize_ev_charge_plan(
            EVChargePlan(
                vehicle_id=vehicle.vehicle_id,
                max_power_kw=powers,
                energy_needed_kwh=energy,
                charge_efficiency=SOLAR_SURPLUS_CHARGE_EFFICIENCY,
                min_power_kw=minimum,
                allow_grid=(False,) * slots,
                allow_solar=(True,) * slots,
                allow_battery=(False,) * slots,
                min_start_soc=(min_start,) * slots,
                battery_floor_soc=(pause_floor,) * slots,
                stop_at_battery_floor=(pause_floor > 0.0,) * slots,
                preserve_home_battery=(False,) * slots,
                limit_grid_import=(False,) * slots,
                allow_min_start_solar_exception=(policy.allow_parallel,) * slots,
                solar_battery_reserve_kw=(reserve_kw,) * slots,
                window_source=tuple(
                    SOLAR_SURPLUS_WINDOW_SOURCE if power > 0 else SOLAR_SURPLUS_WAITING_SOURCE
                    for power in powers
                ),
                initially_charging=bool(vehicle.charging),
                forecast_only=True,
            ),
            slots,
        )
        if plan is not None:
            plans.append(plan)
    return plans
