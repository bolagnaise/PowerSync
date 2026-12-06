"""Normalisation helpers for persisted demand-charge configuration."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from itertools import chain
from math import isfinite
from typing import Any, NamedTuple


DEMAND_CHARGE_DAYS_ALL = "All Days"
DEMAND_CHARGE_DAYS_WEEKDAYS = "Weekdays Only"
DEMAND_CHARGE_DAYS_WEEKENDS = "Weekends Only"


class DemandChargeWindow(NamedTuple):
    start: int
    end: int
    days: str

    def contains(self, when: datetime) -> bool:
        weekend = when.weekday() >= 5
        if (self.days == DEMAND_CHARGE_DAYS_WEEKDAYS and weekend
                or self.days == DEMAND_CHARGE_DAYS_WEEKENDS and not weekend):
            return False
        minute = when.hour * 60 + when.minute
        if self.start >= self.end:
            return minute >= self.start or minute < self.end
        return self.start <= minute < self.end

    def overlaps(self, start: datetime, minutes: int) -> bool:
        absolute = start.astimezone(timezone.utc) if start.tzinfo else start
        for offset in range(minutes):
            sample = absolute + timedelta(minutes=offset)
            if self.contains(sample.astimezone(start.tzinfo) if start.tzinfo else sample):
                return True
        return False


def configured_demand_window(entry: Any) -> DemandChargeWindow | None:
    """Read the current demand window from a config entry, including old values."""
    if entry is None:
        return None
    options = getattr(entry, "options", {})
    data = getattr(entry, "data", {})
    if not options.get("demand_charge_enabled", data.get("demand_charge_enabled", False)):
        return None
    try:
        start = options.get("demand_charge_start_time", data.get("demand_charge_start_time", "14:00"))
        end = options.get("demand_charge_end_time", data.get("demand_charge_end_time", "20:00"))
        start_hour, start_minute = (int(part) for part in start.split(":")[:2])
        end_hour, end_minute = (int(part) for part in end.split(":")[:2])
    except (AttributeError, ValueError, TypeError):
        return None
    if not (0 <= start_hour <= 23 and 0 <= start_minute <= 59
            and 0 <= end_hour <= 24 and 0 <= end_minute <= 59
            and (end_hour < 24 or end_minute == 0)):
        return None
    days = options.get("demand_charge_days", data.get("demand_charge_days", DEMAND_CHARGE_DAYS_ALL))
    return DemandChargeWindow(start_hour * 60 + start_minute, end_hour * 60 + end_minute, normalize_demand_charge_days(days))


def demand_import_objective_prices(
    import_prices: list[float],
    export_prices: list[float],
    demand_slots: list[bool] | None,
    round_trip_efficiency: float,
) -> list[float]:
    """Value avoiding demand imports above buying replacement battery energy."""
    if demand_slots is None or not any(demand_slots):
        return import_prices
    outside_imports = (
        price for price, protected in zip(import_prices, demand_slots, strict=True)
        if not protected
    )
    forecast_prices = chain(outside_imports, export_prices)
    highest_price = max((price for price in forecast_prices if isfinite(price)), default=0.0)
    demand_floor = max(0.3, highest_price) / max(0.01, round_trip_efficiency) + 0.01
    return [
        max(price, demand_floor) if protected else price
        for price, protected in zip(import_prices, demand_slots, strict=True)
    ]


def normalize_demand_charge_days(value: Any) -> str:
    """Return a current demand-charge day selector value.

    Older releases stored lower-case values such as ``all`` and some API
    surfaces exposed weekday-number lists.  Treat unknown legacy values as
    all-days, which matches the historical runtime behaviour.
    """
    if isinstance(value, str):
        normalized = " ".join(value.strip().lower().replace("_", " ").split())
        aliases = {
            "all": DEMAND_CHARGE_DAYS_ALL,
            "all day": DEMAND_CHARGE_DAYS_ALL,
            "all days": DEMAND_CHARGE_DAYS_ALL,
            "weekday": DEMAND_CHARGE_DAYS_WEEKDAYS,
            "weekdays": DEMAND_CHARGE_DAYS_WEEKDAYS,
            "weekdays only": DEMAND_CHARGE_DAYS_WEEKDAYS,
            "weekend": DEMAND_CHARGE_DAYS_WEEKENDS,
            "weekends": DEMAND_CHARGE_DAYS_WEEKENDS,
            "weekends only": DEMAND_CHARGE_DAYS_WEEKENDS,
        }
        return aliases.get(normalized, DEMAND_CHARGE_DAYS_ALL)

    if isinstance(value, Collection) and not isinstance(value, (bytes, bytearray)):
        try:
            weekdays = {int(day) for day in value}
        except (TypeError, ValueError):
            return DEMAND_CHARGE_DAYS_ALL
        if weekdays == set(range(5)):
            return DEMAND_CHARGE_DAYS_WEEKDAYS
        if weekdays == {5, 6}:
            return DEMAND_CHARGE_DAYS_WEEKENDS

    return DEMAND_CHARGE_DAYS_ALL


def normalize_demand_charge_billing_day(value: Any) -> int:
    """Return a safe integer billing-cycle reset day."""
    try:
        billing_day = int(float(value))
    except (TypeError, ValueError, OverflowError):
        billing_day = 1
    return max(1, min(31, billing_day))
