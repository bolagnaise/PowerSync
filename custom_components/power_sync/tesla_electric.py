"""Tesla Electric Dynamic Plan (Australia) pricing.

Import is a fixed time-of-use rate that applies every day of the year. Export
is credited at a share of AEMO's five-minute price, never below zero. Tesla
publishes different windows and rates for each network and can vary them at
short notice, so the network presets only prefill an editable form.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import re
from typing import Any
from zoneinfo import ZoneInfo

PROVIDER = "tesla_electric"
# Tesla's plan terms bar other Powerwall optimisation programs, so PowerSync
# shows prices, costs and its plan here but never sends a battery command.
MONITORING_ONLY_MESSAGE = (
    "PowerSync only monitors on Tesla Electric's plan and doesn't control the battery"
)

CONF_NETWORK = "tesla_electric_network"
CONF_PEAK_RATE = "tesla_electric_peak_rate"
CONF_OFFPEAK_RATE = "tesla_electric_offpeak_rate"
CONF_MIDDAY_RATE = "tesla_electric_midday_rate"
CONF_PEAK_WINDOWS = "tesla_electric_peak_windows"
CONF_MIDDAY_WINDOWS = "tesla_electric_midday_windows"
CONF_EXPORT_PERCENT = "tesla_electric_export_percent"
RATE_KEYS = (CONF_PEAK_RATE, CONF_OFFPEAK_RATE, CONF_MIDDAY_RATE)
WINDOW_KEYS = (CONF_PEAK_WINDOWS, CONF_MIDDAY_WINDOWS)
PLAN_KEYS = (CONF_NETWORK, *RATE_KEYS, *WINDOW_KEYS, CONF_EXPORT_PERCENT)


def is_active(data: Mapping[str, Any], options: Mapping[str, Any]) -> bool:
    """Whether a config entry uses this plan, which permits monitoring only."""
    return options.get("electricity_provider", data.get("electricity_provider")) == PROVIDER
DEFAULT_EXPORT_PERCENT = 90.0

REGION_TIMEZONES = {
    "NSW1": "Australia/Sydney",
    "QLD1": "Australia/Brisbane",
    "SA1": "Australia/Adelaide",
    "VIC1": "Australia/Melbourne",
}

_VIC_PEAK = "16:00-21:00"
_VIC_MIDDAY = "11:00-16:00"


@dataclass(frozen=True)
class NetworkPreset:
    """Published offer for one network. Rates are c/kWh including GST."""

    label: str
    region: str
    peak_rate: float | None = None
    offpeak_rate: float | None = None
    midday_rate: float | None = None
    peak_windows: str = ""
    midday_windows: str = ""
    daily_supply: float | None = None  # dollars


# Tesla's plan sheets, October 2026. SA Power Networks is from a September 2026
# review. No Energex sheet was available, so its rates are left for the owner.
NETWORKS: dict[str, NetworkPreset] = {
    "ausgrid": NetworkPreset(
        "Ausgrid (NSW)", "NSW1", 60.20, 19.60, 12.40, "15:00-21:00", "10:00-14:00", 1.35),
    "endeavour": NetworkPreset(
        "Endeavour Energy (NSW)", "NSW1", 38.90, 28.10, 11.20, "16:00-20:00", "10:00-14:00", 1.41),
    "essential": NetworkPreset(
        "Essential Energy (NSW)", "NSW1", 39.30, 21.50, 13.70,
        "07:00-10:00, 15:00-22:00", "10:00-14:00", 2.07),
    "evoenergy": NetworkPreset(
        "Evoenergy (ACT)", "NSW1", 37.20, 22.60, 8.60,
        "07:00-09:00, 17:00-21:00", "11:00-15:00", 1.75),
    "citipower": NetworkPreset(
        "CitiPower (VIC)", "VIC1", 38.30, 16.40, 8.10, _VIC_PEAK, _VIC_MIDDAY, 1.01),
    "powercor": NetworkPreset(
        "Powercor (VIC)", "VIC1", 41.70, 17.40, 8.10, _VIC_PEAK, _VIC_MIDDAY, 1.14),
    "ausnet": NetworkPreset(
        "AusNet (VIC)", "VIC1", 47.60, 18.30, 8.10, _VIC_PEAK, _VIC_MIDDAY, 1.00),
    "jemena": NetworkPreset(
        "Jemena (VIC)", "VIC1", 37.50, 16.40, 8.10, _VIC_PEAK, _VIC_MIDDAY, 0.77),
    "united": NetworkPreset(
        "United Energy (VIC)", "VIC1", 40.30, 17.20, 8.10, _VIC_PEAK, _VIC_MIDDAY, 1.00),
    "sapn": NetworkPreset(
        "SA Power Networks (SA)", "SA1", 65.33, 39.03, 17.61, "17:00-21:00", "10:00-16:00", 1.1261),
    "energex": NetworkPreset("Energex (South East QLD)", "QLD1"),
}

_WINDOW = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")


def parse_windows(value: Any) -> tuple[tuple[int, int], ...]:
    """Parse "07:00-10:00, 15:00-22:00" into minutes of the day.

    Boundaries must be on the hour or half hour, like the market forecast.
    An end of 00:00 or 24:00 means midnight; a window may cross midnight.
    """
    windows: list[tuple[int, int]] = []
    for part in str(value or "").split(","):
        if not part.strip():
            continue
        match = _WINDOW.fullmatch(part.strip())
        if match is None:
            raise ValueError(f"invalid window: {part.strip()}")
        start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        if start >= 1440 or end > 1440 or {start_minute, end_minute} - {0, 30}:
            raise ValueError(f"invalid window: {part.strip()}")
        end = end or 1440
        if start == end:
            raise ValueError(f"empty window: {part.strip()}")
        if end > start:
            windows.append((start, end))
        else:
            windows.extend(((start, 1440), (0, end)))
    return tuple(windows)


def _overlap(first, second) -> bool:
    return any(a < d and c < b for a, b in first for c, d in second)


def _number(value: Any, low: float, high: float) -> float:
    if isinstance(value, bool):
        raise ValueError("not a number")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError("out of range")
    return number


def validate_plan(values: Mapping[str, Any]) -> dict[str, str]:
    """Return form errors keyed by field."""
    errors: dict[str, str] = {}
    if values.get(CONF_NETWORK) not in NETWORKS:
        errors[CONF_NETWORK] = "tesla_electric_network"
    parsed = {}
    for key in WINDOW_KEYS:
        try:
            parsed[key] = parse_windows(values.get(key))
        except ValueError:
            errors[key] = "tesla_electric_windows"
    if parsed.get(CONF_PEAK_WINDOWS) == ():
        errors[CONF_PEAK_WINDOWS] = "tesla_electric_windows"
    if not errors and _overlap(*parsed.values()):
        errors[CONF_MIDDAY_WINDOWS] = "tesla_electric_overlap"
    for key in RATE_KEYS:
        if key == CONF_MIDDAY_RATE and not parsed.get(CONF_MIDDAY_WINDOWS):
            continue
        try:
            _number(values.get(key), 0, 200)
        except (TypeError, ValueError):
            errors[key] = "tesla_electric_rate"
    try:
        _number(values.get(CONF_EXPORT_PERCENT, DEFAULT_EXPORT_PERCENT), 0, 100)
    except (TypeError, ValueError):
        errors[CONF_EXPORT_PERCENT] = "tesla_electric_rate"
    return errors


@dataclass(frozen=True)
class TeslaElectricPlan:
    """One owner's plan."""

    region: str
    peak_rate: float
    offpeak_rate: float
    midday_rate: float
    peak_windows: tuple[tuple[int, int], ...]
    midday_windows: tuple[tuple[int, int], ...]
    export_share: float

    @classmethod
    def from_config(cls, values: Mapping[str, Any]) -> TeslaElectricPlan:
        """Build a plan from saved settings; raise ValueError if incomplete."""
        errors = validate_plan(values)
        if errors:
            raise ValueError(f"Tesla Electric settings need attention: {', '.join(sorted(errors))}")
        midday = parse_windows(values.get(CONF_MIDDAY_WINDOWS))
        offpeak = float(values[CONF_OFFPEAK_RATE])
        return cls(
            region=NETWORKS[values[CONF_NETWORK]].region,
            peak_rate=float(values[CONF_PEAK_RATE]),
            offpeak_rate=offpeak,
            midday_rate=float(values[CONF_MIDDAY_RATE]) if midday else offpeak,
            peak_windows=parse_windows(values[CONF_PEAK_WINDOWS]),
            midday_windows=midday,
            export_share=float(values.get(CONF_EXPORT_PERCENT, DEFAULT_EXPORT_PERCENT)) / 100,
        )

    def import_rate(self, when: datetime) -> float:
        """Return the import rate in c/kWh at an aware time."""
        local = when.astimezone(ZoneInfo(REGION_TIMEZONES[self.region]))
        minute = local.hour * 60 + local.minute
        if any(start <= minute < end for start, end in self.peak_windows):
            return self.peak_rate
        if any(start <= minute < end for start, end in self.midday_windows):
            return self.midday_rate
        return self.offpeak_rate

    def export_rate(self, wholesale_cents: float) -> float:
        """Return the export credit in c/kWh; Tesla never charges for exports."""
        return max(0.0, wholesale_cents * self.export_share)

    def _pair(self, start: datetime, end: datetime, wholesale: float, kind: str) -> list[dict]:
        shared = {
            "type": kind,
            "startTime": start.isoformat(),
            "nemTime": end.isoformat(),
            "duration": int((end - start).total_seconds() // 60),
        }
        credit = self.export_rate(wholesale)
        return [
            {**shared, "channelType": "general", "perKwh": self.import_rate(start)},
            # Amber convention: a negative feed-in price is money earned.
            {**shared, "channelType": "feedIn", "perKwh": -credit if credit else 0.0},
        ]

    def price_rows(
        self,
        wholesale_cents: float | None,
        interval_end: datetime | None,
        forecast: list[dict[str, Any]],
    ) -> tuple[list[dict], list[dict]]:
        """Turn wholesale prices into retail (current, forecast) rows.

        The half-hour forecast is trimmed to begin where the settled
        five-minute interval ends, so no two rows describe the same time.
        """
        current: list[dict] = []
        if wholesale_cents is not None and interval_end is not None:
            current = self._pair(
                interval_end - timedelta(minutes=5), interval_end,
                wholesale_cents, "CurrentInterval",
            )
        rows: list[dict] = []
        for row in forecast:
            if row.get("channelType") != "general":
                continue
            end = datetime.fromisoformat(row["nemTime"])
            start = end - timedelta(minutes=row.get("duration", 30))
            if interval_end is not None:
                start = max(start, interval_end)
            if start < end:
                rows.extend(self._pair(start, end, float(row["perKwh"]), "ForecastInterval"))
        return current, rows
