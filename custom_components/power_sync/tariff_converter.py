"""Convert Amber Electric pricing to Tesla tariff format."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import math

from homeassistant.util import dt as dt_util
import logging
from typing import Any, Dict

from .currency import DEFAULT_CURRENCY, currency_for_provider
from .const import (
    FLOW_POWER_EXPORT_RATES,
    flow_power_happy_hour_periods,
    resolve_flow_power_happy_hour_end,
)

# Import aemo_to_tariff library for automatic network tariff calculation
try:
    from aemo_to_tariff import spot_to_tariff, get_daily_fee
    AEMO_TARIFF_AVAILABLE = True
except ImportError:
    AEMO_TARIFF_AVAILABLE = False

_LOGGER = logging.getLogger(__name__)

_MAX_MISSING_PRICE_PERIODS = 10


def _numeric_tariff_rates(values: Any) -> dict[str, int | float]:
    """Keep only values that Tesla can accept as tariff rates."""
    if not isinstance(values, dict):
        return {}

    rates: dict[str, int | float] = {}
    for period, value in values.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            if math.isfinite(float(value)):
                rates[str(period)] = value
            continue
        # Config/API round trips can represent a number as a string. Convert
        # those values while dropping UI metadata and other non-rate fields.
        try:
            numeric_value = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(numeric_value):
            rates[str(period)] = numeric_value
    return rates


def _finite_tariff_rate(value: Any) -> int | float | None:
    """Coerce one tariff rate, rejecting booleans and non-finite values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(float(value)) else None
    if isinstance(value, str) and value.strip():
        try:
            numeric_value = float(value)
        except ValueError:
            return None
        return numeric_value if math.isfinite(numeric_value) else None
    return None


def _nonnegative_finite_tariff_amount(value: Any) -> float | None:
    """Return a Tesla-safe daily amount in major tariff-currency units."""
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def resolve_static_tariff_daily_supply_charge(
    custom_tariff: dict[str, Any] | None,
) -> float | None:
    """Resolve a saved static tariff's optional daily supply charge.

    A saved ``daily_supply_charge`` is an explicit override in major
    tariff-currency units per day.  When it is absent or unusable, retain
    compatibility with template-backed tariffs by using the selected
    template's default.  Legacy tariffs without a valid value or template
    intentionally return ``None`` so their existing amount-less Tesla row is
    preserved.
    """
    if not isinstance(custom_tariff, dict):
        return None

    explicit_amount = _nonnegative_finite_tariff_amount(
        custom_tariff.get("daily_supply_charge")
    )
    if explicit_amount is not None:
        return explicit_amount

    template_id = custom_tariff.get("template_id")
    if not isinstance(template_id, str) or not template_id.strip():
        return None

    from .tariff_templates import get_template

    template = get_template(template_id)
    if not isinstance(template, dict):
        return None
    return _nonnegative_finite_tariff_amount(template.get("daily_supply_charge"))


def _raw_rate_map(section: Any) -> dict[str, Any] | None:
    """Return a raw direct/nested rate map without dropping bad values."""
    if not isinstance(section, dict):
        return None
    if "rates" in section:
        rates = section.get("rates")
        return rates if isinstance(rates, dict) else None
    return section


def _valid_raw_rate_map(section: Any) -> dict[str, Any] | None:
    """Validate a non-empty raw rate map and return it unchanged."""
    rates = _raw_rate_map(section)
    if not rates:
        return None
    for period, value in rates.items():
        if not isinstance(period, str) or not period.strip():
            return None
        if _finite_tariff_rate(value) is None:
            return None
    return rates


def _valid_day_or_month(value: Any, minimum: int, maximum: int) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    )


def _valid_tou_range(range_data: Any) -> bool:
    """Validate one config-flow/Tesla TOU range without normalizing it."""
    if not isinstance(range_data, dict):
        return False
    required = {
        "fromDayOfWeek",
        "toDayOfWeek",
        "fromHour",
        "toHour",
    }
    allowed = required | {"fromMinute", "toMinute"}
    if set(range_data) - allowed:
        return False
    if not required.issubset(range_data):
        return False
    if not _valid_day_or_month(range_data["fromDayOfWeek"], 0, 6):
        return False
    if not _valid_day_or_month(range_data["toDayOfWeek"], 0, 6):
        return False
    if not _valid_day_or_month(range_data["fromHour"], 0, 23):
        return False
    if not _valid_day_or_month(range_data["toHour"], 0, 24):
        return False
    for field in ("fromMinute", "toMinute"):
        if field in range_data and not _valid_day_or_month(range_data[field], 0, 59):
            return False
    if ("fromMinute" in range_data) != ("toMinute" in range_data):
        return False
    # An equal start/end boundary is empty; overnight ranges use distinct
    # hour values (for example 22:00-07:00).
    if (
        range_data["fromHour"] == range_data["toHour"]
        and range_data.get("fromMinute", 0) == range_data.get("toMinute", 0)
    ):
        return False
    return True


def _valid_tou_periods(tou_periods: Any) -> set[str] | None:
    """Validate all TOU period names and ranges, returning their names."""
    if not isinstance(tou_periods, dict) or not tou_periods:
        return None
    period_names: set[str] = set()
    for period_name, raw_ranges in tou_periods.items():
        if not isinstance(period_name, str) or not period_name.strip():
            return None
        ranges = raw_ranges
        if isinstance(raw_ranges, dict):
            if set(raw_ranges) != {"periods"}:
                return None
            ranges = raw_ranges.get("periods")
        if not isinstance(ranges, list) or not ranges:
            return None
        if not all(_valid_tou_range(range_data) for range_data in ranges):
            return None
        period_names.add(period_name)
    return period_names


def _valid_season_metadata(season_data: Any) -> bool:
    if not isinstance(season_data, dict):
        return False
    for field in ("fromMonth", "toMonth"):
        if not _valid_day_or_month(season_data.get(field), 1, 12):
            return False
    for field in ("fromDay", "toDay"):
        if field in season_data and not _valid_day_or_month(season_data[field], 1, 31):
            return False
    if ("fromDay" in season_data) != ("toDay" in season_data):
        return False
    return True


def _valid_raw_custom_tariff(custom_tariff: Any) -> bool:
    """Validate the complete required custom/AGL tariff graph."""
    if not isinstance(custom_tariff, dict):
        return False
    raw_seasons = custom_tariff.get("seasons")
    raw_energy = custom_tariff.get("energy_charges")
    raw_sell = custom_tariff.get("sell_tariff")
    if not isinstance(raw_seasons, dict) or not raw_seasons:
        return False
    if not isinstance(raw_energy, dict) or set(raw_energy) != set(raw_seasons):
        return False
    if not isinstance(raw_sell, dict):
        return False
    raw_sell_energy = raw_sell.get("energy_charges")
    if not isinstance(raw_sell_energy, dict) or set(raw_sell_energy) != set(raw_seasons):
        return False

    for season_name, season_data in raw_seasons.items():
        if not isinstance(season_name, str) or not season_name.strip():
            return False
        if not _valid_season_metadata(season_data):
            return False
        period_names = _valid_tou_periods(season_data.get("tou_periods"))
        buy_rates = _valid_raw_rate_map(raw_energy.get(season_name))
        sell_rates = _valid_raw_rate_map(raw_sell_energy.get(season_name))
        if period_names is None or buy_rates is None or sell_rates is None:
            return False
        if set(buy_rates) != period_names or set(sell_rates) != period_names:
            return False
    return True


def _safe_tariff_string(value: Any, fallback: str) -> str:
    """Return a usable user label without forwarding malformed values."""
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def _normalise_tariff_charge_sections(sections: Any) -> dict[str, dict[str, Any]]:
    """Normalize direct season maps and Tesla ``rates`` season maps alike."""
    if not isinstance(sections, dict):
        return {}

    normalised: dict[str, dict[str, Any]] = {}
    for season, charge_data in sections.items():
        if not isinstance(charge_data, dict):
            continue
        rates = charge_data.get("rates")
        if not isinstance(rates, dict):
            rates = charge_data
        normalised[str(season)] = {"rates": _numeric_tariff_rates(rates)}
    return normalised


def _default_tariff_demand_charges(
    seasons: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Return a non-user-controlled zero-demand envelope for Tesla."""
    normalised = {"ALL": {"rates": {"ALL": 0}}}
    for season in seasons:
        normalised.setdefault(season, {})
    return normalised


def _has_usable_static_tariff_content(
    seasons: dict[str, dict[str, Any]],
    energy_charges: dict[str, dict[str, Any]],
) -> bool:
    """Require at least one season with related rates and TOU ranges."""
    if not seasons or not energy_charges:
        return False

    for season_name, season_data in seasons.items():
        if not isinstance(season_data, dict):
            continue
        tou_periods = season_data.get("tou_periods")
        season_rates = energy_charges.get(season_name, {}).get("rates", {})
        if not isinstance(tou_periods, dict) or not isinstance(season_rates, dict):
            continue
        for period_name, ranges in tou_periods.items():
            if period_name not in season_rates:
                continue
            if isinstance(ranges, dict):
                ranges = ranges.get("periods", [])
            if isinstance(ranges, dict):
                ranges = [ranges]
            if not isinstance(ranges, list):
                continue
            if any(
                isinstance(period, dict)
                and "fromHour" in period
                and "toHour" in period
                for period in ranges
            ):
                return True
    return False


def convert_custom_tariff_to_tesla_tariff(
    custom_tariff: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Convert a saved custom tariff to a Tesla ``tariff_content_v2`` payload.

    Custom tariffs are also used as PowerSync/UI state and may contain AGL
    reward baselines, quota metadata, timestamps, and other fields that must
    not be sent to Tesla. Build a fresh payload from the accepted Tesla
    envelope instead of mutating (or reusing) the saved object. Every season
    is retained, and direct season rate maps are wrapped in ``rates``.
    """
    if not isinstance(custom_tariff, dict):
        return None
    if not _valid_raw_custom_tariff(custom_tariff):
        _LOGGER.warning("Saved custom tariff failed static Tesla payload validation")
        return None

    raw_seasons = custom_tariff.get("seasons", {})
    seasons: dict[str, dict[str, Any]] = {}
    if isinstance(raw_seasons, dict):
        for season, season_data in raw_seasons.items():
            if not isinstance(season_data, dict):
                continue
            # Keep only fields in Tesla's season contract. In particular, do
            # not carry UI descriptions, IDs, or other saved metadata across.
            clean_season: dict[str, Any] = {}
            for field in ("fromMonth", "toMonth", "fromDay", "toDay"):
                if field in season_data:
                    clean_season[field] = deepcopy(season_data[field])
            if isinstance(season_data.get("tou_periods"), dict):
                # Config-flow tariffs use legacy arrays; tariff_content_v2
                # requires a named object containing the periods array. Raw
                # validation above accepts both shapes. Build the same v2
                # shape for each, preserving explicit bounds and filling only
                # the optional zero-minute defaults used by tariff_time.
                clean_season["tou_periods"] = {}
                for name, ranges in season_data["tou_periods"].items():
                    if isinstance(ranges, dict):
                        ranges = ranges["periods"]
                    periods = deepcopy(ranges)
                    for period in periods:
                        period.setdefault("fromMinute", 0)
                        period.setdefault("toMinute", 0)
                    clean_season["tou_periods"][name] = {"periods": periods}
            seasons[str(season)] = clean_season

    energy_charges = _normalise_tariff_charge_sections(
        custom_tariff.get("energy_charges", {})
    )
    sell_source = custom_tariff.get("sell_tariff", {})
    if not isinstance(sell_source, dict):
        sell_source = {}
    sell_energy_charges = _normalise_tariff_charge_sections(
        sell_source.get("energy_charges", {})
    )

    # A malformed/legacy tariff can omit season metadata while retaining the
    # rate maps. Keep those rate seasons rather than collapsing them into one.
    for season in (*energy_charges.keys(), *sell_energy_charges.keys()):
        seasons.setdefault(season, {})

    if not _has_usable_static_tariff_content(seasons, energy_charges):
        _LOGGER.warning("Saved custom tariff has no usable season/rate TOU content")
        return None

    name = _safe_tariff_string(custom_tariff.get("name"), "Custom Tariff")
    utility = _safe_tariff_string(custom_tariff.get("utility"), "Custom")
    currency = _safe_tariff_string(custom_tariff.get("currency"), DEFAULT_CURRENCY)
    sell_name = _safe_tariff_string(
        sell_source.get("name"), f"{name} (managed by PowerSync)"
    )
    sell_utility = _safe_tariff_string(sell_source.get("utility"), utility)

    daily_charge = {"name": "Charge"}
    daily_supply_charge = resolve_static_tariff_daily_supply_charge(custom_tariff)
    if daily_supply_charge is not None:
        daily_charge["amount"] = daily_supply_charge

    payload = {
        "version": 1,
        # Stable marker used to apply strict multi-season readback only to
        # normalized static payloads. Never forward an arbitrary saved code.
        "code": "POWER_SYNC:STATIC_TOU",
        "name": name,
        "utility": utility,
        "currency": currency,
        "daily_charges": [daily_charge],
        "demand_charges": _default_tariff_demand_charges(seasons),
        "energy_charges": energy_charges,
        "seasons": seasons,
        "sell_tariff": {
            "name": sell_name,
            "utility": sell_utility,
            "daily_charges": [{"name": "Charge"}],
            "demand_charges": _default_tariff_demand_charges(seasons),
            "energy_charges": sell_energy_charges,
            "seasons": deepcopy(seasons),
        },
    }
    return payload


def parse_spike_alert_datetime(
    spike_time: str,
    now: datetime | None = None,
) -> datetime | None:
    """Parse an Amber spike timestamp and align it to the local timezone."""
    if not spike_time:
        return None

    spike_time = str(spike_time).strip()
    if not spike_time:
        return None

    try:
        parsed = datetime.fromisoformat(spike_time.replace("Z", "+00:00"))
    except ValueError:
        return None

    if now is None:
        now = dt_util.now()

    if parsed.tzinfo is not None and now.tzinfo is not None:
        return parsed.astimezone(now.tzinfo)
    if parsed.tzinfo is not None and now.tzinfo is None:
        return parsed.replace(tzinfo=None)
    if parsed.tzinfo is None and now.tzinfo is not None:
        return parsed.replace(tzinfo=now.tzinfo)
    return parsed


def format_spike_alert_time(
    spike_time: str,
    now: datetime | None = None,
) -> str:
    """Format a spike timestamp with enough date context for push alerts."""
    parsed = parse_spike_alert_datetime(spike_time, now=now)
    if parsed is None:
        if "T" in str(spike_time):
            return str(spike_time).split("T", 1)[1][:5]
        return str(spike_time)

    if now is None:
        now = dt_util.now()
    if parsed.tzinfo is not None and now.tzinfo is not None:
        now = now.astimezone(parsed.tzinfo)
    elif parsed.tzinfo is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)

    if parsed.date() == now.date():
        date_label = "Today"
    elif parsed.date() == (now + timedelta(days=1)).date():
        date_label = "Tomorrow"
    elif parsed.year == now.year:
        date_label = f"{parsed.day} {parsed:%b}"
    else:
        date_label = f"{parsed.day} {parsed:%b} {parsed.year}"

    hour = parsed.strftime("%I").lstrip("0") or "0"
    time_label = f"{hour}:{parsed:%M} {parsed:%p}".lower()
    return f"{date_label} {time_label}"


def spike_alert_key_time(spike_time: str) -> str:
    """Return a stable key component that distinguishes same-time future days."""
    spike_time = str(spike_time).strip()
    try:
        return datetime.fromisoformat(spike_time.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return spike_time


def spike_is_imminent(spike_time: str, now: datetime | None = None) -> bool:
    """Return True when the spike is current or starts within 60 minutes."""
    parsed = parse_spike_alert_datetime(spike_time, now=now)
    if parsed is None:
        return False

    if now is None:
        now = dt_util.now()
    if parsed.tzinfo is not None and now.tzinfo is not None:
        now = now.astimezone(parsed.tzinfo)
    elif parsed.tzinfo is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    elif parsed.tzinfo is not None and now.tzinfo is None:
        parsed = parsed.replace(tzinfo=None)

    delta = (parsed - now).total_seconds()
    return -300 <= delta <= 3600


def _round_price(price: float) -> float:
    """
    Round price to 4 decimal places, removing trailing zeros.

    Examples:
    - 0.2014191 → 0.2014 (4 decimals)
    - 0.1990000 → 0.199 (3 decimals, trailing zeros removed)
    - 0.1234500 → 0.1235 (4 decimals, rounded)

    Args:
        price: Price in dollars per kWh

    Returns:
        Price rounded to max 4 decimal places with trailing zeros removed
    """
    # Round to 4 decimal places
    rounded = round(price, 4)
    # Python's float naturally drops trailing zeros in JSON serialization
    return rounded


def extract_most_recent_actual_interval(
    forecast_data: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """
    Extract the most recent live pricing from 5-minute forecast data.

    Priority order (most recent first):
    1. CurrentInterval - Real-time price for the current ongoing 5-minute period
    2. ActualInterval - Settled price from the last completed 5-minute period

    This ensures we always use the most up-to-date pricing to catch spikes.

    Args:
        forecast_data: List of price intervals from Amber API (with resolution=5)

    Returns:
        Dict with 'general' and 'feedIn' keys containing the interval data,
        or None if no suitable interval found.

    Example return:
        {
            'general': {'type': 'CurrentInterval', 'perKwh': 36.19, 'duration': 5, ...},
            'feedIn': {'type': 'CurrentInterval', 'perKwh': -10.44, 'duration': 5, ...}
        }
    """
    if not forecast_data:
        _LOGGER.warning("No forecast data provided to extract pricing interval")
        return None

    # PRIORITY 1: Check for CurrentInterval (ongoing period with real-time price)
    current_intervals = [
        interval
        for interval in forecast_data
        if interval.get("type") == "CurrentInterval" and interval.get("duration") == 5
    ]

    if current_intervals:
        # Extract prices by channel (general = buy, feedIn = sell)
        result: dict[str, Any] = {"general": None, "feedIn": None}

        for interval in current_intervals:
            channel = interval.get("channelType")
            if channel in ["general", "feedIn"] and result[channel] is None:
                result[channel] = interval

            # Stop when we have both channels
            if result["general"] and result["feedIn"]:
                break

        if result["general"] or result["feedIn"]:
            latest_time = current_intervals[0].get("nemTime", "unknown")
            general_price = result["general"].get("perKwh") if result["general"] else None
            feedin_price = result["feedIn"].get("perKwh") if result["feedIn"] else None

            _LOGGER.info("Using CurrentInterval (real-time price) at %s", latest_time)
            if general_price is not None:
                _LOGGER.info("  - General (buy): %.2f¢/kWh", general_price)
            if feedin_price is not None:
                _LOGGER.info("  - FeedIn (sell): %.2f¢/kWh", feedin_price)

            return result

    # PRIORITY 2: Fall back to ActualInterval (last completed period)
    actual_intervals = [
        interval
        for interval in forecast_data
        if interval.get("type") == "ActualInterval" and interval.get("duration") == 5
    ]

    if not actual_intervals:
        _LOGGER.warning(
            "No 5-minute CurrentInterval or ActualInterval found - may be too early in period"
        )
        return None

    # Sort by nemTime descending to get most recent
    try:
        actual_intervals.sort(
            key=lambda x: datetime.fromisoformat(
                x.get("nemTime", "").replace("Z", "+00:00")
            ),
            reverse=True,
        )
    except Exception as err:
        _LOGGER.error("Error sorting ActualIntervals by time: %s", err)
        return None

    # Extract prices by channel (general = buy, feedIn = sell)
    result: dict[str, Any] = {"general": None, "feedIn": None}

    for interval in actual_intervals:
        channel = interval.get("channelType")
        if channel in ["general", "feedIn"] and result[channel] is None:
            result[channel] = interval

        # Stop when we have both channels from the same timestamp
        if result["general"] and result["feedIn"]:
            break

    # Log what we found
    if result["general"] or result["feedIn"]:
        latest_time = actual_intervals[0].get("nemTime", "unknown")
        general_price = result["general"].get("perKwh") if result["general"] else None
        feedin_price = result["feedIn"].get("perKwh") if result["feedIn"] else None

        _LOGGER.info("Using ActualInterval (last completed period) at %s", latest_time)
        if general_price is not None:
            _LOGGER.info("  - General (buy): %.2f¢/kWh", general_price)
        if feedin_price is not None:
            _LOGGER.info("  - FeedIn (sell): %.2f¢/kWh", feedin_price)

        return result

    _LOGGER.warning("ActualIntervals found but no valid channel data")
    return None


def extract_current_price_interval(
    price_data: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return a currently covering Amber ``CurrentInterval`` by channel.

    Amber's current-price endpoint defaults to 30-minute intervals; the
    interval schema also supports 5 and 15 minutes. Only a currently covering
    CurrentInterval is authoritative for a refreshed TOU sync. An interval
    ending at or before ``now`` must not be promoted to the current period.
    """
    if not price_data:
        return None

    reference_now = now or dt_util.now()
    candidates: dict[tuple[datetime, float], dict[str, Any]] = {}

    for interval in price_data:
        if not isinstance(interval, dict):
            continue
        if interval.get("type") != "CurrentInterval":
            continue
        channel = interval.get("channelType")
        if channel not in ("general", "feedIn"):
            continue

        try:
            duration_minutes = float(interval.get("duration", 0))
            if duration_minutes not in (5, 15, 30):
                continue
            interval_end = datetime.fromisoformat(
                str(interval.get("nemTime", "")).replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            continue

        compare_now = reference_now
        if interval_end.tzinfo is None and compare_now.tzinfo is not None:
            interval_end = interval_end.replace(tzinfo=compare_now.tzinfo)
        elif interval_end.tzinfo is not None and compare_now.tzinfo is None:
            compare_now = compare_now.replace(tzinfo=interval_end.tzinfo)
        elif interval_end.tzinfo is not None and compare_now.tzinfo is not None:
            compare_now = compare_now.astimezone(interval_end.tzinfo)

        interval_start = interval_end - timedelta(minutes=duration_minutes)
        if not interval_start <= compare_now < interval_end:
            continue

        key = (interval_end, duration_minutes)
        candidates.setdefault(key, {})[channel] = interval

    if not candidates:
        _LOGGER.warning("No currently covering Amber CurrentInterval found")
        return None

    _, channels = max(candidates.items(), key=lambda item: item[0][0])
    result = {
        "general": channels.get("general"),
        "feedIn": channels.get("feedIn"),
    }
    _LOGGER.info(
        "Using refreshed Amber CurrentInterval at %s (channels: %s)",
        max(candidates)[0].isoformat(),
        ", ".join(channel for channel, value in result.items() if value),
    )
    return result if result["general"] or result["feedIn"] else None


def compare_forecast_types(
    forecast_data: list[dict[str, Any]],
    threshold: float = 10.0,
) -> dict[str, Any]:
    """
    Compare predicted vs conservative (high) forecast prices.

    Analyzes future forecast intervals to detect when the "predicted" forecast
    significantly differs from the "high" (conservative) forecast. Large differences
    may indicate the predicted forecast is unreliable/overly optimistic.

    Args:
        forecast_data: List of Amber price points (30-min or 5-min resolution)
        threshold: Average price difference threshold in c/kWh to flag as discrepancy

    Returns:
        Dict with:
            - has_discrepancy: bool - True if avg difference exceeds threshold
            - avg_difference: float - Average absolute difference (c/kWh)
            - max_difference: float - Maximum difference found (c/kWh)
            - samples: int - Number of forecast intervals compared
            - details: list - List of {time, predicted, conservative, diff} for top differences
    """
    differences = []
    details = []

    for point in forecast_data:
        interval_type = point.get("type", "")
        channel_type = point.get("channelType", "")
        advanced_price = point.get("advancedPrice")

        # Only compare ForecastInterval for general (import) channel
        if interval_type != "ForecastInterval" or channel_type != "general":
            continue

        if not advanced_price or not isinstance(advanced_price, dict):
            continue

        predicted = advanced_price.get("predicted")
        conservative = advanced_price.get("high")  # high = conservative estimate

        if predicted is None or conservative is None:
            continue

        diff = abs(predicted - conservative)
        differences.append(diff)

        nem_time = point.get("nemTime", "")
        details.append({
            "time": nem_time,
            "predicted": round(predicted, 2),
            "conservative": round(conservative, 2),
            "diff": round(diff, 2),
        })

    if not differences:
        _LOGGER.debug("Forecast discrepancy check: No comparable intervals found (missing predicted/conservative data)")
        return {
            "has_discrepancy": False,
            "avg_difference": 0.0,
            "max_difference": 0.0,
            "samples": 0,
            "details": [],
        }

    avg_diff = sum(differences) / len(differences)
    max_diff = max(differences)

    # Sort details by difference descending and take top 5
    details.sort(key=lambda x: x["diff"], reverse=True)
    top_details = details[:5]

    has_discrepancy = avg_diff > threshold

    if has_discrepancy:
        _LOGGER.warning(
            "⚠️ Forecast discrepancy detected: avg=%.1fc/kWh, max=%.1fc/kWh (threshold=%.1fc)",
            avg_diff, max_diff, threshold
        )
        for d in top_details:
            _LOGGER.warning(
                "   %s: predicted=%.1fc, conservative=%.1fc, diff=%.1fc",
                d["time"], d["predicted"], d["conservative"], d["diff"]
            )
    else:
        # Log the max prices seen even when no discrepancy
        max_predicted = max((d["predicted"] for d in details), default=0)
        max_conservative = max((d["conservative"] for d in details), default=0)
        _LOGGER.debug(
            "Forecast types aligned: avg_diff=%.1fc/kWh, max_diff=%.1fc/kWh "
            "(max_predicted=%.1fc, max_conservative=%.1fc, %d samples)",
            avg_diff, max_diff, max_predicted, max_conservative, len(differences)
        )

    return {
        "has_discrepancy": has_discrepancy,
        "avg_difference": round(avg_diff, 2),
        "max_difference": round(max_diff, 2),
        "samples": len(differences),
        "details": top_details,
    }


def detect_price_spikes(
    forecast_data: list[dict[str, Any]],
    import_threshold: float = 100.0,
    export_threshold: float = 50.0,
    forecast_type: str = "predicted",
) -> dict[str, Any]:
    """
    Detect extreme price spikes in forecast data for both import and export.

    Analyzes forecast intervals to detect when prices exceed thresholds,
    which may indicate unrealistic forecasts or actual grid events.

    Args:
        forecast_data: List of Amber/Octopus price points (30-min resolution)
        import_threshold: Import price threshold in c/kWh (default $1/kWh)
        export_threshold: Export price threshold in c/kWh (default $0.50/kWh)
        forecast_type: Which forecast to check ("predicted", "high", or "low")

    Returns:
        Dict with:
            - has_spike: bool - True if any interval exceeds threshold
            - import_spikes: dict - Import spike details
            - export_spikes: dict - Export spike details
    """
    import_spikes = []
    export_spikes = []
    max_import = 0.0
    max_export = 0.0

    for point in forecast_data:
        interval_type = point.get("type", "")
        channel_type = point.get("channelType", "")
        advanced_price = point.get("advancedPrice")

        # Only check ForecastInterval
        if interval_type != "ForecastInterval":
            continue

        # Get the price based on forecast type
        price = None
        if advanced_price and isinstance(advanced_price, dict):
            price = advanced_price.get(forecast_type)
        if price is None:
            price = point.get("perKwh")

        if price is None:
            continue

        nem_time = point.get("nemTime", "")

        # Check import (general) channel
        if channel_type == "general":
            max_import = max(max_import, price)
            if price > import_threshold:
                import_spikes.append({
                    "time": nem_time,
                    "price": round(price, 2),
                    "type": "import"
                })

        # Check export (feedIn) channel
        elif channel_type == "feedIn":
            # Export prices are typically negative (you get paid)
            # But high positive export prices are unusual
            actual_export = abs(price)  # Handle both positive and negative
            max_export = max(max_export, actual_export)
            if actual_export > export_threshold:
                export_spikes.append({
                    "time": nem_time,
                    "price": round(price, 2),
                    "type": "export"
                })

    has_import_spike = len(import_spikes) > 0
    has_export_spike = len(export_spikes) > 0
    has_spike = has_import_spike or has_export_spike

    if has_import_spike:
        _LOGGER.warning(
            "⚠️ Import price spike: %d intervals exceed %.0fc/kWh (max=%.0fc = $%.2f/kWh)",
            len(import_spikes), import_threshold, max_import, max_import / 100
        )
        for s in import_spikes[:5]:
            _LOGGER.warning("   %s: %.1fc/kWh", s["time"], s["price"])

    if has_export_spike:
        _LOGGER.warning(
            "⚠️ Export price spike: %d intervals exceed %.0fc/kWh (max=%.0fc = $%.2f/kWh)",
            len(export_spikes), export_threshold, max_export, max_export / 100
        )
        for s in export_spikes[:5]:
            _LOGGER.warning("   %s: %.1fc/kWh", s["time"], s["price"])

    if not has_spike:
        _LOGGER.debug(
            "No price spikes: max_import=%.1fc, max_export=%.1fc (thresholds: import=%.0fc, export=%.0fc)",
            max_import, max_export, import_threshold, export_threshold
        )

    return {
        "has_spike": has_spike,
        "import_spikes": {
            "has_spike": has_import_spike,
            "max_price": round(max_import, 2),
            "count": len(import_spikes),
            "details": import_spikes[:10],
        },
        "export_spikes": {
            "has_spike": has_export_spike,
            "max_price": round(max_export, 2),
            "count": len(export_spikes),
            "details": export_spikes[:10],
        },
    }


def _build_demand_charge_rates(
    start_time: str,
    end_time: str,
    rate: float,
) -> dict[str, float]:
    """
    Build demand charge rates for Tesla tariff format.

    Creates a dict mapping PERIOD_XX_XX keys to demand charge rates.
    Only periods within the peak time range get the demand charge rate,
    all other periods get 0.

    Args:
        start_time: Peak period start time in HH:MM format (e.g., "14:00")
        end_time: Peak period end time in HH:MM format (e.g., "20:00")
        rate: Demand charge rate in $/kW

    Returns:
        Dict mapping PERIOD_XX_XX to demand charge rate

    Example:
        _build_demand_charge_rates("14:00", "20:00", 10.5)
        Returns: {"PERIOD_14_00": 10.5, "PERIOD_14_30": 10.5, ..., "PERIOD_19_30": 10.5}
    """
    try:
        # Parse start and end times
        start_hour, start_minute = map(int, start_time.split(":"))
        end_hour, end_minute = map(int, end_time.split(":"))
    except (ValueError, AttributeError) as err:
        _LOGGER.error("Invalid time format for demand charges: %s", err)
        return {}

    demand_rates: dict[str, float] = {}

    # Build all 48 half-hour periods
    for hour in range(24):
        for minute in [0, 30]:
            period_key = f"PERIOD_{hour:02d}_{minute:02d}"

            # Check if this period falls within peak time range
            period_minutes = hour * 60 + minute
            start_minutes = start_hour * 60 + start_minute
            end_minutes = end_hour * 60 + end_minute

            # Handle overnight periods (e.g., 22:00 to 06:00)
            if end_minutes <= start_minutes:
                # Peak period wraps around midnight
                is_peak = period_minutes >= start_minutes or period_minutes < end_minutes
            else:
                # Normal daytime peak period
                is_peak = start_minutes <= period_minutes < end_minutes

            # Apply rate for peak periods, 0 for off-peak
            demand_rates[period_key] = rate if is_peak else 0

    _LOGGER.info(
        "Built demand charge rates: %s to %s at $%.2f/kW",
        start_time,
        end_time,
        rate,
    )

    return demand_rates


def convert_amber_to_tesla_tariff(
    forecast_data: list[dict[str, Any]],
    tesla_energy_site_id: str,
    forecast_type: str = "predicted",
    powerwall_timezone: str | None = None,
    current_actual_interval: dict[str, Any] | None = None,
    demand_charge_enabled: bool = False,
    demand_charge_rate: float = 0.0,
    demand_charge_start_time: str = "14:00",
    demand_charge_end_time: str = "20:00",
    demand_charge_apply_to: str = "Buy Only",
    demand_charge_days: str = "All Days",
    demand_artificial_price_enabled: bool = False,
    electricity_provider: str = "amber",
    spike_protection_enabled: bool = False,
    export_boost_enabled: bool = False,
    export_price_offset: float = 0.0,
    export_min_price: float = 0.0,
    currency: str | None = None,
    include_sell_prices: bool = True,
    rolling_metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Convert Amber price forecast to Tesla tariff format.

    Implements rolling 24-hour window: periods that have passed today get tomorrow's prices,
    future periods get today's prices. This gives Tesla a full 24-hour lookahead.

    NEW: Optionally uses ActualInterval (5-min actual price) for the current 30-min period
    to capture short-term price spikes that would otherwise be averaged out.

    NEW: Supports demand charges with configurable peak period and rate.

    Args:
        forecast_data: List of price forecast points from Amber API (5-min or 30-min resolution)
        tesla_energy_site_id: Tesla energy site ID
        forecast_type: Amber forecast type to use ('predicted', 'low', or 'high')
        powerwall_timezone: Powerwall timezone from site_info (optional)
                           If provided, uses this instead of auto-detecting from Amber data
        current_actual_interval: Dict with 'general' and 'feedIn' ActualInterval data (optional)
                                If provided, uses this for the current 30-min period instead of averaging
        demand_charge_enabled: Enable demand charge tracking (default: False)
        demand_charge_rate: Demand charge rate in $/kW (default: 0.0)
        demand_charge_start_time: Peak period start time in HH:MM format (default: "14:00")
        demand_charge_end_time: Peak period end time in HH:MM format (default: "20:00")
        currency: ISO 4217 currency code for the generated tariff payload

    Returns:
        Tesla-compatible tariff structure or None if conversion fails
    """
    if not forecast_data:
        _LOGGER.warning("No forecast data provided")
        return None

    if electricity_provider == "flow_power" and current_actual_interval:
        # Flow Power current intervals from KWatch are raw 5-minute wholesale values.
        # The canonical tariff schedule must use the same all-in 30-minute tariff
        # formula as Flow Power's actual price chart, not a raw spike substitute.
        _LOGGER.info(
            "Ignoring raw Flow Power current interval for canonical tariff schedule"
        )
        current_actual_interval = None

    _LOGGER.info("Converting %d forecast points to tariff schedule", len(forecast_data))

    # Timezone handling:
    # 1. Prefer Powerwall timezone from site_info (most accurate, Tesla only)
    # 2. Fall back to auto-detection from price data timestamps
    detected_tz = None
    if powerwall_timezone:
        from zoneinfo import ZoneInfo
        try:
            detected_tz = ZoneInfo(powerwall_timezone)
            _LOGGER.info("✓ Using Powerwall timezone from site_info: %s", powerwall_timezone)
        except Exception as err:
            _LOGGER.warning(
                "Invalid Powerwall timezone '%s': %s, falling back to auto-detection",
                powerwall_timezone,
                err,
            )

    if not detected_tz:
        # Auto-detect timezone from first Amber timestamp
        # Price timestamps include timezone info: "2025-11-11T16:05:00+10:00"
        for point in forecast_data:
            nem_time = point.get("nemTime", "")
            if nem_time:
                try:
                    timestamp = datetime.fromisoformat(nem_time.replace("Z", "+00:00"))
                    detected_tz = timestamp.tzinfo
                    _LOGGER.info("Auto-detected timezone from price data: %s", detected_tz)
                    break
                except Exception:
                    continue

    # Build timestamp-indexed price lookup: (date, hour, minute) -> price
    general_lookup: dict[tuple[str, int, int], list[float]] = {}
    feedin_lookup: dict[tuple[str, int, int], list[float]] = {}
    spike_lookup: dict[tuple[str, int, int], str] = {}  # spikeStatus for each period

    for point in forecast_data:
        try:
            nem_time = point.get("nemTime", "")
            timestamp = datetime.fromisoformat(nem_time.replace("Z", "+00:00"))
            channel_type = point.get("channelType", "")
            if channel_type == "feedIn" and not include_sell_prices:
                continue
            duration = point.get("duration", 30)  # Get actual interval duration (usually 5 or 30 minutes)

            # Price extraction logic:
            # - ActualInterval (past): Use perKwh (actual settled price)
            # - CurrentInterval (now): Use perKwh (current actual price)
            # - ForecastInterval (future): Use advancedPrice (forecast with user-selected type)
            #
            # advancedPrice includes complete forecast:
            # - Wholesale price forecast
            # - Network fees
            # - Market fees
            # - Renewable energy certificates
            #
            # User selects: 'predicted' (default), 'low' (lower prices expected),
            # or 'high' (higher prices expected, more conservative for import cost).
            advanced_price = point.get("advancedPrice")
            interval_type = point.get("type", "unknown")

            # For ForecastInterval: Prefer advancedPrice, fall back to perKwh (for AEMO data)
            if interval_type == "ForecastInterval":
                if advanced_price:
                    # Handle dict format (standard: {predicted, low, high})
                    if isinstance(advanced_price, dict):
                        if forecast_type not in advanced_price:
                            available = list(advanced_price.keys())
                            error_msg = f"Forecast type '{forecast_type}' not found in advancedPrice. Available: {available}"
                            _LOGGER.error("%s: %s", nem_time, error_msg)
                            raise ValueError(error_msg)

                        per_kwh_cents = advanced_price[forecast_type]
                        _LOGGER.debug("%s [ForecastInterval]: advancedPrice.%s=%.2fc/kWh", nem_time, forecast_type, per_kwh_cents)

                    # Handle simple number format (legacy)
                    elif isinstance(advanced_price, (int, float)):
                        per_kwh_cents = advanced_price
                        _LOGGER.debug("%s [ForecastInterval]: advancedPrice=%.2fc/kWh (numeric)", nem_time, per_kwh_cents)

                    else:
                        error_msg = f"Invalid advancedPrice format at {nem_time}: {type(advanced_price).__name__}"
                        _LOGGER.error(error_msg)
                        raise ValueError(error_msg)
                else:
                    # No advancedPrice available
                    if electricity_provider == "amber":
                        # For Amber users: Skip this interval - let forward-fill use last valid retail price
                        # Using perKwh (AEMO wholesale) would give incorrect low/negative values
                        _LOGGER.debug(
                            "%s [ForecastInterval]: No advancedPrice - skipping (forward-fill will use last retail price)",
                            nem_time
                        )
                        continue
                    else:
                        # For AEMO/other users: Use perKwh directly (wholesale is the correct price)
                        per_kwh_cents = point.get("perKwh", 0)
                        _LOGGER.debug("%s [ForecastInterval]: perKwh=%.2fc/kWh (AEMO/wholesale)", nem_time, per_kwh_cents)

            # For CurrentInterval: Prefer advancedPrice (Amber retail forecast) over perKwh (AEMO wholesale)
            # For ActualInterval: Use perKwh (actual settled retail price)
            else:
                if interval_type == "CurrentInterval" and advanced_price:
                    # CurrentInterval has advancedPrice during first 25 mins - use it for Amber retail forecast
                    if isinstance(advanced_price, dict):
                        per_kwh_cents = advanced_price.get(forecast_type, advanced_price.get("predicted", 0))
                        _LOGGER.debug("%s [CurrentInterval]: advancedPrice.%s=%.2fc/kWh (Amber retail forecast)", nem_time, forecast_type, per_kwh_cents)
                    else:
                        per_kwh_cents = advanced_price
                        _LOGGER.debug("%s [CurrentInterval]: advancedPrice=%.2fc/kWh (Amber retail forecast)", nem_time, per_kwh_cents)
                elif interval_type == "ActualInterval":
                    # ActualInterval: Use perKwh (actual settled retail price) - this IS the correct retail price
                    per_kwh_cents = point.get("perKwh", 0)
                    _LOGGER.debug("%s [ActualInterval]: perKwh=%.2fc/kWh (actual settled retail)", nem_time, per_kwh_cents)
                else:
                    # CurrentInterval without advancedPrice (last 5 mins of 30-min period)
                    if electricity_provider == "amber":
                        # For Amber users: Skip this interval - let forward-fill use last valid retail price
                        # Using perKwh (AEMO wholesale) would give incorrect low/negative values
                        _LOGGER.debug(
                            "%s [CurrentInterval]: No advancedPrice - skipping (forward-fill will use last retail price)",
                            nem_time
                        )
                        continue
                    else:
                        # For AEMO/other users: Use perKwh directly (wholesale is the correct price)
                        per_kwh_cents = point.get("perKwh", 0)
                        _LOGGER.debug("%s [CurrentInterval]: perKwh=%.2fc/kWh (AEMO/wholesale)", nem_time, per_kwh_cents)

            # Amber convention: feedIn prices are negative when you get paid
            # Tesla convention: sell prices are positive when you get paid
            # So we negate feedIn prices
            if channel_type == "feedIn":
                per_kwh_cents = -per_kwh_cents

            per_kwh_dollars = _round_price(per_kwh_cents / 100)

            # Use interval START time for bucketing
            # Amber's nemTime is the END of the interval, duration tells us the length
            # Calculate startTime = nemTime - duration
            # This gives us direct alignment with Tesla's PERIOD_XX_XX naming
            #
            # Example:
            #   nemTime=18:00, duration=30 → startTime=17:30 → bucket key (17, 30)
            #   Tesla PERIOD_17_30 → looks up key (17, 30) directly
            #   Result: Clean alignment with no shifting needed
            interval_start = timestamp - timedelta(minutes=duration)

            # CRITICAL: Convert to local Powerwall timezone to handle DST correctly
            # Amber may provide timestamps with fixed offsets (e.g., +10:00 during AEDT when it should be +11:00)
            # Converting to the Powerwall's timezone ensures we get the correct local time
            if detected_tz:
                interval_start_local = interval_start.astimezone(detected_tz)
            else:
                interval_start_local = interval_start

            # Round interval start time to nearest 30-minute bucket
            start_minute_bucket = 0 if interval_start_local.minute < 30 else 30

            date_str = interval_start_local.date().isoformat()
            lookup_key = (date_str, interval_start_local.hour, start_minute_bucket)

            if channel_type == "general":
                if lookup_key not in general_lookup:
                    general_lookup[lookup_key] = []
                general_lookup[lookup_key].append(per_kwh_dollars)

                # Track spike status for this period (from general channel)
                spike_status = point.get("spikeStatus", "none")
                if spike_status in ["potential", "spike"]:
                    spike_lookup[lookup_key] = spike_status

            elif channel_type == "feedIn":
                if lookup_key not in feedin_lookup:
                    feedin_lookup[lookup_key] = []
                feedin_lookup[lookup_key].append(per_kwh_dollars)

        except Exception as err:
            _LOGGER.error("Error processing price point: %s", err)
            continue

    # Log any spike periods detected
    if spike_lookup:
        _LOGGER.info("Amber spike status detected for %d periods: %s", len(spike_lookup), spike_lookup)

    minimum_complete_periods = 48 - _MAX_MISSING_PRICE_PERIODS
    if (
        electricity_provider == "amber"
        and include_sell_prices
        and not feedin_lookup
        and len(general_lookup) >= minimum_complete_periods
    ):
        # Import-only Amber plans legitimately omit the feedIn channel. Tesla
        # still requires a complete sell tariff, so use a conservative zero
        # export value for the same periods covered by the buy forecast.
        feedin_lookup = {key: [0.0] for key in general_lookup}
        _LOGGER.info(
            "Amber forecast has no feed-in channel; using zero sell prices for %d periods",
            len(feedin_lookup),
        )

    # Build the rolling 24-hour tariff
    general_prices, feedin_prices, rolling_anchor = _build_rolling_24h_tariff(
        general_lookup, feedin_lookup, detected_tz, current_actual_interval,
        spike_protection_enabled=spike_protection_enabled, spike_lookup=spike_lookup,
        export_boost_enabled=export_boost_enabled,
        export_price_offset=export_price_offset,
        export_min_price=export_min_price,
        include_sell_prices=include_sell_prices,
    )
    if rolling_metadata is not None:
        rolling_metadata.update(
            {
                "rolling_24h": True,
                "rolling_anchor": rolling_anchor.isoformat(),
            }
        )

    # If too many periods are missing, abort sync to preserve last good tariff
    if general_prices is None or feedin_prices is None:
        _LOGGER.error("Aborting tariff conversion - too many missing price periods")
        return None

    _LOGGER.info(
        "Built rolling 24h tariff with %d general and %d %s periods",
        len(general_prices),
        len(feedin_prices),
        "feed-in" if include_sell_prices else "mirrored sell",
    )

    # Build demand charge rates if enabled
    demand_charge_rates: dict[str, float] = {}
    if demand_charge_enabled and demand_charge_rate > 0:
        demand_charge_rates = _build_demand_charge_rates(
            demand_charge_start_time,
            demand_charge_end_time,
            demand_charge_rate,
        )
        _LOGGER.info("Demand charge schedule: %d peak periods in tariff",
                     sum(1 for rate in demand_charge_rates.values() if rate > 0))

    # Apply artificial price increase during demand periods if enabled (ALPHA feature)
    if demand_artificial_price_enabled and demand_charge_enabled:
        artificial_increase = 2.0  # $2/kWh increase during demand periods
        periods_modified = 0

        # Check if today is a valid day for demand charges (use detected tz, not system tz)
        weekday = (datetime.now(detected_tz) if detected_tz else dt_util.now()).weekday()

        day_is_valid = True
        if demand_charge_days == "Weekdays Only" and weekday >= 5:  # Saturday or Sunday
            day_is_valid = False
        elif demand_charge_days == "Weekends Only" and weekday < 5:  # Monday-Friday
            day_is_valid = False
        # "All Days" matches any day

        if day_is_valid:
            # Parse demand period times
            start_parts = demand_charge_start_time.split(":")
            start_hour, start_minute = int(start_parts[0]), int(start_parts[1]) if len(start_parts) > 1 else 0
            end_parts = demand_charge_end_time.split(":")
            end_hour, end_minute = int(end_parts[0]), int(end_parts[1]) if len(end_parts) > 1 else 0

            for period_key in general_prices.keys():
                # Extract hour/minute from PERIOD_HH_MM
                parts = period_key.split("_")
                hour = int(parts[1])
                minute = int(parts[2])

                # Check if this period is in the demand peak window
                time_minutes = hour * 60 + minute
                start_minutes = start_hour * 60 + start_minute
                end_minutes = end_hour * 60 + end_minute

                # Handle overnight periods
                if end_minutes <= start_minutes:
                    in_peak = time_minutes >= start_minutes or time_minutes < end_minutes
                else:
                    in_peak = start_minutes <= time_minutes < end_minutes

                if in_peak:
                    original_price = general_prices[period_key]
                    general_prices[period_key] = original_price + artificial_increase
                    periods_modified += 1
                    _LOGGER.debug(
                        "%s: Artificial price increase applied: $%.4f -> $%.4f (+$%.2f)",
                        period_key, original_price, general_prices[period_key], artificial_increase
                    )

            if periods_modified > 0:
                _LOGGER.info(
                    "🔺 ALPHA: Artificial price increase (+$%.2f/kWh) applied to %d demand periods",
                    artificial_increase, periods_modified
                )
        else:
            _LOGGER.debug(
                "Artificial price increase skipped - today (%d) not in demand_charge_days (%s)",
                weekday, demand_charge_days
            )

    # Create the Tesla tariff structure
    tariff = _build_tariff_structure(
        general_prices,
        feedin_prices,
        demand_charge_rates,
        demand_charge_apply_to,
        electricity_provider,
        currency=currency,
    )

    return tariff


def _build_rolling_24h_tariff(
    general_lookup: dict[tuple[str, int, int], list[float]],
    feedin_lookup: dict[tuple[str, int, int], list[float]],
    detected_tz: Any = None,
    current_actual_interval: dict[str, Any] | None = None,
    spike_protection_enabled: bool = False,
    spike_lookup: dict[tuple[str, int, int], str] | None = None,
    export_boost_enabled: bool = False,
    export_price_offset: float = 0.0,
    export_min_price: float = 0.0,
    include_sell_prices: bool = True,
) -> tuple[dict[str, float] | None, dict[str, float] | None, datetime]:
    """
    Build a rolling 24-hour tariff where past periods use tomorrow's prices.

    NEW: Optionally injects ActualInterval (5-min actual price) for the current 30-min period
    to capture short-term price spikes.

    Example (current time is 4:37 PM, ActualInterval shows $14 spike at 4:30-4:35):
    - PERIOD_04_30 (4:30-5:00) → uses $14 ActualInterval (instead of averaging 4:30-5:00 forecast)
    - All other periods → use normal 30-min averaged forecast

    Args:
        general_lookup: Dict of (date, hour, minute) -> [prices] for buy prices
        feedin_lookup: Dict of (date, hour, minute) -> [prices] for sell prices
        detected_tz: Timezone detected from Amber data timestamps
        current_actual_interval: Dict with 'general' and 'feedIn' ActualInterval data (optional)

    Returns:
        (general_prices, feedin_prices, rolling_anchor), where the price dicts
        map PERIOD_XX_XX to price and rolling_anchor is the exact aware
        datetime used to divide today's slots from tomorrow's.
    """
    from zoneinfo import ZoneInfo

    # IMPORTANT: Use the timezone from Amber data (auto-detected from nemTime timestamps)
    # This ensures correct "past vs future" period detection for all Australian locations
    # Falls back to Sydney timezone if detection failed
    if detected_tz:
        aus_tz = detected_tz
        _LOGGER.info("Using auto-detected timezone: %s", aus_tz)
    else:
        aus_tz = ZoneInfo("Australia/Sydney")
        _LOGGER.warning("Timezone detection failed, falling back to Australia/Sydney")

    now = datetime.now(aus_tz)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    current_hour = now.hour
    current_minute = 0 if now.minute < 30 else 30

    # Calculate current period key for ActualInterval injection
    current_period_key = f"PERIOD_{current_hour:02d}_{current_minute:02d}"
    _LOGGER.info("Current 30-min period: %s", current_period_key)

    general_prices: dict[str, float] = {}
    feedin_prices: dict[str, float] = {}

    # Track last valid prices for fallback when AEMO forecast doesn't extend far enough
    # AEMO pre-dispatch typically provides only ~20 hours of forecast (39-40 periods)
    # Early morning tomorrow (04:00-08:00) often won't have data
    # Using the last known price is better than failing the sync
    last_valid_buy_price: float | None = None
    last_valid_sell_price: float | None = None

    # Build all 48 half-hour periods in a day
    for hour in range(24):
        for minute in [0, 30]:
            period_key = f"PERIOD_{hour:02d}_{minute:02d}"

            # SPECIAL CASE: Use ActualInterval for current period if available
            # This captures short-term (5-min) price spikes that would otherwise be averaged out
            if period_key == current_period_key and current_actual_interval:
                # Use live 5-min ActualInterval price for current period
                if current_actual_interval.get("general"):
                    actual_price_cents = current_actual_interval["general"].get("perKwh", 0)
                    buy_price = _round_price(actual_price_cents / 100)
                    general_prices[period_key] = buy_price
                    _LOGGER.info(
                        "%s (CURRENT): Using ActualInterval buy price: $%.4f/kWh",
                        period_key,
                        buy_price,
                    )
                else:
                    _LOGGER.warning(
                        "%s: No general ActualInterval, falling back to forecast", period_key
                    )
                    # Will fall through to normal lookup below
                    current_actual_interval = None  # Disable for this iteration

                # Use live 5-min ActualInterval sell price for current period
                if (
                    include_sell_prices
                    and current_actual_interval
                    and current_actual_interval.get("feedIn")
                ):
                    actual_feedin_cents = current_actual_interval["feedIn"].get("perKwh", 0)
                    # Amber convention: feedIn is negative, Tesla convention: positive
                    sell_price = _round_price(-actual_feedin_cents / 100)

                    # Note: sell > buy is now allowed by Tesla API (restriction removed)

                    feedin_prices[period_key] = sell_price
                    _LOGGER.info(
                        "%s (CURRENT): Using ActualInterval sell price: $%.4f/kWh",
                        period_key,
                        sell_price,
                    )

                    # Skip normal lookup logic for this period since we've set both prices
                    continue
                elif include_sell_prices:
                    if current_actual_interval:
                        _LOGGER.warning(
                            "%s: No feedIn ActualInterval, falling back to forecast", period_key
                        )
                else:
                    feedin_prices[period_key] = general_prices[period_key]
                    continue

            # NORMAL CASE: Use forecast data for all other periods
            # Determine if this period has already passed
            if (hour < current_hour) or (hour == current_hour and minute < current_minute):
                # Past period - use tomorrow's price
                date_to_use = tomorrow
            else:
                # Future period - use today's price
                date_to_use = today

            # Direct lookup - no shifting needed with START time bucketing
            # Tesla PERIOD_17_30 (17:30-18:00) directly looks up bucket (17, 30)
            date_str = date_to_use.isoformat()
            lookup_key = (date_str, hour, minute)

            # Get general price (buy price)
            # Try primary lookup key first, then try both today and tomorrow as fallbacks
            # This handles AEMO data where all prices are keyed to forecast dates
            found_in_lookup = lookup_key in general_lookup
            if not found_in_lookup:
                # Try today's date first (for AEMO forecasts that start from now)
                today_key = (today.isoformat(), hour, minute)
                if today_key in general_lookup:
                    lookup_key = today_key
                    found_in_lookup = True
                else:
                    # Try tomorrow's date (for AEMO forecasts that extend past midnight)
                    tomorrow_key = (tomorrow.isoformat(), hour, minute)
                    if tomorrow_key in general_lookup:
                        lookup_key = tomorrow_key
                        found_in_lookup = True

            if found_in_lookup:
                prices = general_lookup[lookup_key]
                buy_price = _round_price(sum(prices) / len(prices))
                general_prices[period_key] = buy_price
                last_valid_buy_price = buy_price  # Track for fallback
            else:
                # No data found - use fallback price if available
                # This commonly happens with AEMO forecast which only provides ~20 hours ahead
                # Early morning tomorrow (04:00-08:00) typically won't have forecast data
                if last_valid_buy_price is not None:
                    general_prices[period_key] = last_valid_buy_price
                    _LOGGER.info(
                        "%s: Using fallback buy price $%.4f (AEMO forecast gap)",
                        period_key, last_valid_buy_price
                    )
                else:
                    # First period(s) of the horizon with no earlier price to
                    # carry forward (e.g. Flow Power's kwatch API publishes the
                    # 00:00-00:30 slot only around midnight). Leave as None for
                    # the leading-gap backfill below instead of flooding WARNINGs.
                    general_prices[period_key] = None
                    _LOGGER.debug("%s: No buy price data yet, will backfill", period_key)

            if not include_sell_prices:
                feedin_prices[period_key] = general_prices[period_key]
                continue

            # Get feedin price (sell price)
            # Use same flexible lookup approach for AEMO compatibility
            feedin_lookup_key = lookup_key  # Start with same key as general
            found_feedin = feedin_lookup_key in feedin_lookup
            if not found_feedin:
                today_key = (today.isoformat(), hour, minute)
                if today_key in feedin_lookup:
                    feedin_lookup_key = today_key
                    found_feedin = True
                else:
                    tomorrow_key = (tomorrow.isoformat(), hour, minute)
                    if tomorrow_key in feedin_lookup:
                        feedin_lookup_key = tomorrow_key
                        found_feedin = True

            if found_feedin:
                prices = feedin_lookup[feedin_lookup_key]
                sell_price = _round_price(sum(prices) / len(prices))

                # Note: sell > buy is now allowed by Tesla API (restriction removed)

                feedin_prices[period_key] = sell_price
                last_valid_sell_price = sell_price  # Track for fallback
            else:
                # No data found - use fallback price if available
                # This commonly happens with AEMO forecast which only provides ~20 hours ahead
                if last_valid_sell_price is not None:
                    feedin_prices[period_key] = last_valid_sell_price
                    _LOGGER.info(
                        "%s: Using fallback sell price $%.4f (AEMO forecast gap)",
                        period_key, last_valid_sell_price
                    )
                else:
                    # Leading-gap sell price (see buy-price note above): leave as
                    # None for the backfill pass rather than warning every poll.
                    feedin_prices[period_key] = None
                    _LOGGER.debug("%s: No sell price data yet, will backfill", period_key)

    # Backfill leading gaps from the first published price. The forward
    # carry-forward above can only fill a gap once an earlier valid price
    # exists, so the very first period(s) of the horizon stay empty when a
    # provider withholds them (e.g. Flow Power's kwatch API publishes the
    # 00:00-00:30 slot only around midnight). Fill those leading Nones with the
    # first available price so the midnight slot is no longer a gap.
    def _backfill_leading_gaps(prices: dict, label: str) -> None:
        first_valid = next((v for v in prices.values() if v is not None), None)
        if first_valid is None:
            return
        for period_key, value in prices.items():
            if value is not None:
                break
            prices[period_key] = first_valid
            _LOGGER.info(
                "%s: Backfilled missing %s price $%.4f from first published period",
                period_key, label, first_valid,
            )

    _backfill_leading_gaps(general_prices, "buy")
    if include_sell_prices:
        _backfill_leading_gaps(feedin_prices, "sell")

    # Count missing periods and abort if too many are missing
    # This prevents sending bad tariffs when API is unreachable
    missing_buy = sum(1 for v in general_prices.values() if v is None)
    missing_sell = sum(1 for v in feedin_prices.values() if v is None)
    total_missing = missing_buy + missing_sell

    if total_missing > 0:
        _LOGGER.warning(
            "Missing price data: %d buy periods, %d sell periods (total: %d/96)",
            missing_buy, missing_sell, total_missing
        )

    # If more than 10 periods are missing, abort - keep using last good tariff
    if total_missing > _MAX_MISSING_PRICE_PERIODS:
        _LOGGER.error(
            "❌ Too many missing price periods (%d > %d) - ABORTING sync to preserve last good tariff. "
            "This usually indicates Amber API is unreachable.",
            total_missing, _MAX_MISSING_PRICE_PERIODS
        )
        return None, None, now

    # Replace any remaining None values with 0 (shouldn't happen if we abort above)
    for key in general_prices:
        if general_prices[key] is None:
            general_prices[key] = 0
    for key in feedin_prices:
        if feedin_prices[key] is None:
            feedin_prices[key] = 0

    # SPIKE PROTECTION: Prevent grid charging during Amber price spikes
    # When Amber reports spikeStatus='potential' or 'spike' for specific periods,
    # the Powerwall may see an arbitrage opportunity and charge from grid.
    # This defeats the purpose of buying cheap and selling high during the spike.
    # Solution: Override buy prices to max(all_sell_prices) + $1.00 to eliminate arbitrage.
    #
    # Uses Amber's per-period spikeStatus from the API - only protects periods that
    # Amber identifies as having spike potential, not arbitrary time windows.
    # Note: spikeStatus only applies to HIGH price events. Low/negative prices use descriptor='extremelyLow'.
    if spike_protection_enabled and spike_lookup:
        # Find maximum sell price across all periods (for override calculation)
        max_sell_price = max(feedin_prices.values()) if feedin_prices else 0

        # Account for Export Boost: if enabled, the final sell prices will be higher
        # We must set buy price above the BOOSTED sell price, not original
        if export_boost_enabled:
            export_offset_dollars = export_price_offset / 100  # cents to dollars
            export_min_dollars = export_min_price / 100  # cents to dollars
            # Calculate what the max boosted sell price will be after export boost is applied
            max_boosted_sell = max(max_sell_price + export_offset_dollars, export_min_dollars)
            _LOGGER.info(
                "Export boost enabled - adjusting spike protection: "
                "max_sell $%.4f -> max_boosted $%.4f (offset=$%.4f, min=$%.4f)",
                max_sell_price, max_boosted_sell, export_offset_dollars, export_min_dollars
            )
            max_sell_price = max_boosted_sell

        # Override buy prices to max(sell) + $1.00
        override_buy = max_sell_price + 1.00
        periods_overridden = 0

        # Build set of period keys that have spike status
        # spike_lookup maps (date_str, hour, minute) -> spikeStatus
        spike_period_keys = set()
        for (date_str, hour, minute), status in spike_lookup.items():
            period_key = f"PERIOD_{hour:02d}_{minute:02d}"
            spike_period_keys.add(period_key)

        _LOGGER.info(
            "Spike protection active for %d periods (from Amber spikeStatus): %s",
            len(spike_period_keys), sorted(spike_period_keys)
        )

        for period_key, buy_price in list(general_prices.items()):
            # Only protect periods that Amber reports as having spike status
            if period_key not in spike_period_keys:
                continue

            if override_buy > buy_price:
                _LOGGER.info(
                    "%s: SPIKE OVERRIDE - BUY $%.4f -> $%.4f (max_sell=$%.4f)",
                    period_key, buy_price, override_buy, max_sell_price
                )
                general_prices[period_key] = override_buy
                periods_overridden += 1

        _LOGGER.warning(
            "SPIKE PROTECTION ACTIVE: Overriding %d buy prices to $%.4f/kWh "
            "(max_sell=$%.4f + $1.00 margin)",
            periods_overridden, override_buy, max_sell_price
        )

    return general_prices, feedin_prices, now


def _build_tariff_structure(
    general_prices: dict[str, float],
    feedin_prices: dict[str, float],
    demand_charge_rates: dict[str, float] | None = None,
    demand_charge_apply_to: str = "Buy Only",
    electricity_provider: str = "amber",
    currency: str | None = None,
) -> dict[str, Any]:
    """
    Build the complete Tesla tariff structure.

    Args:
        general_prices: Buy prices for all 48 periods
        feedin_prices: Sell prices for all 48 periods
        demand_charge_rates: Demand charge rates for all 48 periods (optional)
        demand_charge_apply_to: Where to apply demand charges ("Buy Only", "Sell Only", "Both")
        electricity_provider: Provider code ("amber", "flow_power", "globird")
        currency: ISO 4217 currency code for the tariff payload

    Returns:
        Complete Tesla tariff structure
    """
    tariff_currency = currency or currency_for_provider(electricity_provider, fallback=DEFAULT_CURRENCY)
    # Map provider codes to display names
    provider_names = {
        "amber": "Amber Electric",
        "flow_power": "Flow Power",
        "globird": "Globird",  # Added for safety, though TOU sync should be skipped for Globird
        "octopus": "Octopus Energy",
        "tesla_electric": "Tesla Electric",
    }
    provider_name = provider_names.get(electricity_provider, electricity_provider.title())
    # Build TOU periods
    tou_periods = _build_tou_periods(general_prices.keys())

    # Conditionally apply demand charges based on demand_charge_apply_to setting
    apply_to_buy = demand_charge_apply_to in ["Buy Only", "Both"]
    apply_to_sell = demand_charge_apply_to in ["Sell Only", "Both"]

    buy_demand_charges = (
        {"rates": demand_charge_rates}
        if demand_charge_rates and apply_to_buy
        else {}
    )

    sell_demand_charges = (
        {"rates": demand_charge_rates}
        if demand_charge_rates and apply_to_sell
        else {}
    )

    tariff = {
        "version": 1,
        "code": f"POWER_SYNC:{electricity_provider.upper()}",
        "name": f"{provider_name} (PowerSync)",
        "utility": provider_name,
        "currency": tariff_currency,
        "daily_charges": [{"name": "Charge"}],
        "demand_charges": {
            "ALL": {"rates": {"ALL": 0}},
            "Summer": buy_demand_charges,
            "Winter": {},
        },
        "energy_charges": {
            "ALL": {"rates": {"ALL": 0}},
            "Summer": {"rates": general_prices},
            "Winter": {},
        },
        "seasons": {
            "Summer": {
                "fromMonth": 1,
                "toMonth": 12,
                "fromDay": 1,
                "toDay": 31,
                "tou_periods": tou_periods,
            },
            "Winter": {
                "fromDay": 0,
                "toDay": 0,
                "fromMonth": 0,
                "toMonth": 0,
                "tou_periods": {},
            },
        },
        "sell_tariff": {
            "name": f"{provider_name} (managed by PowerSync)",
            "utility": provider_name,
            "daily_charges": [{"name": "Charge"}],
            "demand_charges": {
                "ALL": {"rates": {"ALL": 0}},
                "Summer": sell_demand_charges,
                "Winter": {},
            },
            "energy_charges": {
                "ALL": {"rates": {"ALL": 0}},
                "Summer": {"rates": feedin_prices},
                "Winter": {},
            },
            "seasons": {
                "Summer": {
                    "fromMonth": 1,
                    "toMonth": 12,
                    "fromDay": 1,
                    "toDay": 31,
                    "tou_periods": tou_periods,
                },
                "Winter": {
                    "fromDay": 0,
                    "toDay": 0,
                    "fromMonth": 0,
                    "toMonth": 0,
                    "tou_periods": {},
                },
            },
        },
    }

    return tariff


def _build_tou_periods(period_keys: Any) -> dict[str, Any]:
    """Build TOU period definitions for all time slots."""
    tou_periods: dict[str, Any] = {}

    for period_key in period_keys:
        try:
            parts = period_key.split("_")
            from_hour = int(parts[1])
            from_minute = int(parts[2])

            # Calculate end time (30 minutes later)
            to_hour = from_hour
            to_minute = from_minute + 30

            if to_minute >= 60:
                to_minute = 0
                to_hour += 1

            # Build period definition
            period_def: dict[str, int] = {"toDayOfWeek": 6}

            if from_hour > 0:
                period_def["fromHour"] = from_hour
            if from_minute > 0:
                period_def["fromMinute"] = from_minute
            if to_hour != from_hour or to_hour > 0:
                period_def["toHour"] = to_hour
            if to_minute > 0:
                period_def["toMinute"] = to_minute

            tou_periods[period_key] = {"periods": [period_def]}

        except (IndexError, ValueError) as err:
            _LOGGER.error("Error parsing period key %s: %s", period_key, err)
            continue

    return tou_periods


def apply_flow_power_export(
    tariff: dict[str, Any],
    state: str,
    export_rate: float | None = None,
    happy_hour_end: str | None = None,
    plan_selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Apply Flow Power export rates to a tariff structure.

    Flow Power pricing:
    - Happy Hour (5:30pm to the selected plan end): Fixed export rate
      (45c NSW/QLD/SA, 35c VIC)
    - All other times: 0c export

    Args:
        tariff: Tesla tariff structure (from convert_amber_to_tesla_tariff)
        state: NEM region code (NSW1, VIC1, QLD1, SA1)
        export_rate: Optional Happy Hour export rate in $/kWh
        happy_hour_end: Optional plan end time (19:30 or 21:30)

    Returns:
        Modified tariff with Flow Power export rates applied
    """
    if not tariff:
        _LOGGER.warning("No tariff provided for Flow Power export adjustment")
        return tariff

    # Resolve custom contracts through the same adapter as the optimizer.
    if (plan_selection or {}).get("plan_id") == "account_specific":
        from .flow_power import has_custom_export_tiers, resolve_flow_power_plan

        snapshot = resolve_flow_power_plan(
            plan_selection, timezone_token=str(dt_util.now().tzinfo),
            legacy_export_rate_dollars=(export_rate if export_rate is not None
                                        else FLOW_POWER_EXPORT_RATES.get(state, 0.0)),
            legacy_happy_hour_end=happy_hour_end,
        )
        if (has_custom_export_tiers(snapshot.selection)
                and dt_util.now().date() >= date.fromisoformat(snapshot.selection.effective_from)):
            terms = snapshot.selection.overrides
            for season in tariff.get("sell_tariff", {}).get("energy_charges", {}).values():
                rates = season.get("rates", {})
                for period in rates:
                    if period.startswith("PERIOD_"):
                        clock = period.removeprefix("PERIOD_").replace("_", ":")
                        inside = terms["export_window_start"] <= clock < terms["export_window_end"]
                        rates[period] = terms[
                            "post_quota_rate_c_per_kwh" if inside else "outside_window_rate_c_per_kwh"
                        ] / 100.0
            return tariff

    plan_id = str((plan_selection or {}).get("plan_id") or "legacy_unclassified")
    region = str((plan_selection or {}).get("region") or "").upper()
    effective_from = str((plan_selection or {}).get("effective_from") or "2026-09-01")
    official_active = False
    if plan_id in {"happy_hour_2026", "happy_hour_plus_2026", "four_free_2026", "flow_home_2026"}:
        try:
            official_active = dt_util.now().date() >= date.fromisoformat(effective_from)
        except ValueError:
            official_active = False

    # Static tariffs publish billable/post-quota base prices. Quota premiums
    # are supplied separately to the optimizer and must never be flattened
    # across an entire capped window.
    all_day_rate = None
    if official_active and plan_id in {"happy_hour_2026", "happy_hour_plus_2026"}:
        export_rate = 0.10
        happy_hour_end = "21:30"
    elif official_active and plan_id == "four_free_2026":
        export_rate = 0.02 if region == "VIC" else 0.05
        happy_hour_end = "21:30"
    elif official_active and plan_id == "flow_home_2026":
        all_day_rate = 0.02

    # Get the legacy Happy Hour export rate for this state.
    if export_rate is None:
        export_rate = FLOW_POWER_EXPORT_RATES.get(state, 0.0)  # Default to 0c for unknown regions

    resolved_end = resolve_flow_power_happy_hour_end(happy_hour_end)
    happy_hour_periods = flow_power_happy_hour_periods(resolved_end)
    _LOGGER.info(
        "Applying Flow Power export rates for %s: %.0fc during Happy Hour (%s), 0c otherwise",
        state,
        export_rate * 100,
        resolved_end,
    )

    # Apply to both Summer and Winter seasons in sell_tariff
    for season in ["Summer", "Winter"]:
        if season not in tariff.get("sell_tariff", {}).get("energy_charges", {}):
            continue

        rates = tariff["sell_tariff"]["energy_charges"][season].get("rates", {})

        # Set ALL periods to 0c first
        for period in list(rates.keys()):
            rates[period] = 0.0

        if all_day_rate is not None:
            for period in list(rates.keys()):
                rates[period] = all_day_rate
        else:
            # Then set Happy Hour periods to the fixed rate
            for period in happy_hour_periods:
                if period in rates or len(rates) > 0:
                    rates[period] = export_rate

    # Log summary of changes
    happy_hour_periods_count = len(happy_hour_periods)
    _LOGGER.info(
        "Flow Power export applied: %d periods at $%.2f/kWh, remaining periods at $0.00/kWh",
        happy_hour_periods_count,
        export_rate,
    )

    return tariff


def apply_network_tariff(
    tariff: dict[str, Any],
    distributor: str | None = None,
    tariff_code: str | None = None,
    use_manual_rates: bool = False,
    tariff_type: str = "flat",
    flat_rate: float = 8.0,
    peak_rate: float = 15.0,
    shoulder_rate: float = 5.0,
    offpeak_rate: float = 2.0,
    peak_start: str = "16:00",
    peak_end: str = "21:00",
    offpeak_start: str = "10:00",
    offpeak_end: str = "15:00",
    other_fees: float = 1.5,
    include_gst: bool = True,
) -> dict[str, Any]:
    """
    Apply network tariff (DNSP) charges to wholesale prices.

    AEMO wholesale prices only include energy costs. This function adds:
    - Network (DNSP) charges (via aemo_to_tariff library or manual rates)
    - Other fees (environmental, market fees) - only for manual rates
    - GST (optional) - only for manual rates

    Primary: Uses aemo_to_tariff library with distributor + tariff code
    Fallback: Manual rate entry when library unavailable or use_manual_rates=True

    Args:
        tariff: Tesla tariff structure with wholesale prices
        distributor: Network distributor code (e.g., "energex", "ausgrid")
        tariff_code: Tariff code from electricity bill (e.g., "NTC6900")
        use_manual_rates: Force use of manual rates instead of library
        tariff_type: "flat" or "tou" (for manual rates only)
        flat_rate: Flat network rate in c/kWh (used when tariff_type="flat")
        peak_rate: Peak network rate in c/kWh
        shoulder_rate: Shoulder network rate in c/kWh
        offpeak_rate: Off-peak network rate in c/kWh
        peak_start: Peak period start time (HH:MM)
        peak_end: Peak period end time (HH:MM)
        offpeak_start: Off-peak period start time (HH:MM)
        offpeak_end: Off-peak period end time (HH:MM)
        other_fees: Other fees in c/kWh (environmental, market)
        include_gst: Whether to add 10% GST

    Returns:
        Modified tariff with network charges applied to buy prices
    """
    if not tariff:
        _LOGGER.warning("No tariff provided for network tariff adjustment")
        return tariff

    # Determine whether to use library or manual rates
    if AEMO_TARIFF_AVAILABLE and not use_manual_rates and distributor and tariff_code:
        _LOGGER.info(
            "Using aemo_to_tariff library: distributor=%s, tariff=%s",
            distributor, tariff_code
        )
        return _apply_network_tariff_library(tariff, distributor, tariff_code)
    else:
        if use_manual_rates:
            _LOGGER.info("Using manual network rates (user preference)")
        elif not AEMO_TARIFF_AVAILABLE:
            _LOGGER.warning("aemo_to_tariff library not available, using manual rates")
        else:
            _LOGGER.info("Using manual network rates (no distributor/tariff configured)")
        return _apply_network_tariff_manual(
            tariff, tariff_type, flat_rate, peak_rate, shoulder_rate, offpeak_rate,
            peak_start, peak_end, offpeak_start, offpeak_end, other_fees, include_gst
        )


def _apply_network_tariff_library(
    tariff: dict[str, Any],
    distributor: str,
    tariff_code: str,
) -> dict[str, Any]:
    """
    Apply network tariff using the aemo_to_tariff library.

    The library calculates complete retail prices from AEMO wholesale:
    - Network (DNSP) charges based on distributor and tariff code
    - Market fees, environmental certificates, etc.
    - GST included

    Args:
        tariff: Tesla tariff structure with wholesale prices (in $/kWh)
        distributor: Network distributor code (e.g., "energex", "ausgrid")
        tariff_code: Tariff code from electricity bill (e.g., "NTC6900")

    Returns:
        Modified tariff with retail prices from library
    """
    from datetime import datetime, timezone, timedelta

    # Map distributors to library module names
    # CitiPower and United Energy use the generic Victoria module
    library_distributor_map = {
        "citipower": "victoria",
        "united": "victoria",
    }
    library_distributor = library_distributor_map.get(distributor, distributor)

    # Apply to Summer season buy rates (energy_charges)
    for season in ["Summer"]:
        if season not in tariff.get("energy_charges", {}):
            continue

        rates = tariff["energy_charges"][season].get("rates", {})
        modified_count = 0

        anchor_now = dt_util.now()  # Anchor once to avoid midnight crossing inconsistency
        for period, price in list(rates.items()):
            # Extract hour and minute from PERIOD_HH_MM
            try:
                parts = period.split("_")
                hour = int(parts[1])
                minute = int(parts[2])
            except (IndexError, ValueError):
                continue

            # Build a datetime for this period (use today's date)
            # The library uses interval_time for TOU period detection
            interval_time = anchor_now.replace(
                hour=hour, minute=minute, second=0, microsecond=0,
            )

            # Convert wholesale $/kWh to $/MWh for the library
            # Our tariff stores prices in $/kWh, library expects $/MWh
            wholesale_mwh = price * 1000

            try:
                # spot_to_tariff returns price in c/kWh including all fees + GST
                retail_cents = spot_to_tariff(
                    interval_time=interval_time,
                    network=library_distributor,
                    tariff=tariff_code,
                    rrp=wholesale_mwh  # RRP in $/MWh
                )

                # Convert c/kWh back to $/kWh
                new_price = round(retail_cents / 100, 4)

                if rates[period] != new_price:
                    modified_count += 1
                    _LOGGER.debug(
                        "%s: wholesale $%.4f -> retail $%.4f (%.2fc/kWh)",
                        period, price, new_price, retail_cents
                    )
                    rates[period] = new_price

            except Exception as err:
                _LOGGER.warning(
                    "%s: Library calculation failed, keeping wholesale: %s",
                    period, err
                )

        _LOGGER.info(
            "Network tariff (library) applied to %d periods in %s",
            modified_count, season
        )

    return tariff


def _apply_network_tariff_manual(
    tariff: dict[str, Any],
    tariff_type: str = "flat",
    flat_rate: float = 8.0,
    peak_rate: float = 15.0,
    shoulder_rate: float = 5.0,
    offpeak_rate: float = 2.0,
    peak_start: str = "16:00",
    peak_end: str = "21:00",
    offpeak_start: str = "10:00",
    offpeak_end: str = "15:00",
    other_fees: float = 1.5,
    include_gst: bool = True,
) -> dict[str, Any]:
    """
    Apply network tariff using manual rate entry.

    This is the fallback when aemo_to_tariff library is not available
    or when the user prefers manual rate entry.

    Args:
        tariff: Tesla tariff structure with wholesale prices
        tariff_type: "flat" or "tou"
        flat_rate: Flat network rate in c/kWh (used when tariff_type="flat")
        peak_rate: Peak network rate in c/kWh
        shoulder_rate: Shoulder network rate in c/kWh
        offpeak_rate: Off-peak network rate in c/kWh
        peak_start: Peak period start time (HH:MM)
        peak_end: Peak period end time (HH:MM)
        offpeak_start: Off-peak period start time (HH:MM)
        offpeak_end: Off-peak period end time (HH:MM)
        other_fees: Other fees in c/kWh (environmental, market)
        include_gst: Whether to add 10% GST

    Returns:
        Modified tariff with network charges applied to buy prices
    """
    _LOGGER.info(
        "Applying manual network tariff: type=%s, other_fees=%.1fc/kWh, gst=%s",
        tariff_type, other_fees, include_gst
    )

    # Parse TOU time periods
    if tariff_type == "tou":
        try:
            peak_start_hour, peak_start_min = map(int, peak_start.split(":"))
            peak_end_hour, peak_end_min = map(int, peak_end.split(":"))
            offpeak_start_hour, offpeak_start_min = map(int, offpeak_start.split(":"))
            offpeak_end_hour, offpeak_end_min = map(int, offpeak_end.split(":"))

            _LOGGER.info(
                "Network TOU: peak=%.1fc (%s-%s), shoulder=%.1fc, offpeak=%.1fc (%s-%s)",
                peak_rate, peak_start, peak_end,
                shoulder_rate,
                offpeak_rate, offpeak_start, offpeak_end
            )
        except (ValueError, AttributeError) as err:
            _LOGGER.error("Invalid time format for network tariff: %s", err)
            return tariff
    else:
        _LOGGER.info("Network flat rate: %.1fc/kWh", flat_rate)

    # Apply to Summer season buy rates (energy_charges)
    for season in ["Summer"]:
        if season not in tariff.get("energy_charges", {}):
            continue

        rates = tariff["energy_charges"][season].get("rates", {})
        modified_count = 0

        for period, price in list(rates.items()):
            # Extract hour and minute from PERIOD_HH_MM
            try:
                parts = period.split("_")
                hour = int(parts[1])
                minute = int(parts[2])
            except (IndexError, ValueError):
                continue

            # Calculate network charge based on tariff type
            if tariff_type == "flat":
                network_charge_cents = flat_rate
            else:
                # TOU - determine which rate applies
                time_minutes = hour * 60 + minute

                # Check peak period
                peak_start_mins = peak_start_hour * 60 + peak_start_min
                peak_end_mins = peak_end_hour * 60 + peak_end_min

                # Check off-peak period
                offpeak_start_mins = offpeak_start_hour * 60 + offpeak_start_min
                offpeak_end_mins = offpeak_end_hour * 60 + offpeak_end_min

                if peak_start_mins <= time_minutes < peak_end_mins:
                    network_charge_cents = peak_rate
                elif offpeak_start_mins <= time_minutes < offpeak_end_mins:
                    network_charge_cents = offpeak_rate
                else:
                    network_charge_cents = shoulder_rate

            # Add other fees
            total_charge_cents = network_charge_cents + other_fees

            # Apply GST (10%)
            if include_gst:
                total_charge_cents = total_charge_cents * 1.10

            # Convert wholesale price ($/kWh) to cents, add network charges, convert back
            wholesale_cents = price * 100
            total_cents = wholesale_cents + total_charge_cents
            new_price = round(total_cents / 100, 4)

            if rates[period] != new_price:
                modified_count += 1
                _LOGGER.debug(
                    "%s: $%.4f + %.2fc network = $%.4f",
                    period, price, total_charge_cents, new_price
                )
                rates[period] = new_price

        _LOGGER.info("Manual network tariff applied to %d periods in %s", modified_count, season)

    return tariff


# Flow Power PEA (Price Efficiency Adjustment) Constants
# These are also defined in const.py but duplicated here for tariff_converter independence
FLOW_POWER_MARKET_AVG = 8.0       # Fallback market TWAP average (c/kWh)
FLOW_POWER_BENCHMARK = 1.7        # BPEA - benchmark customer performance (c/kWh)
FLOW_POWER_DEFAULT_BASE_RATE = 34.0  # Default Flow Power base rate (c/kWh)


def apply_flow_power_pea(
    tariff: dict[str, Any],
    wholesale_prices: dict[str, float],
    base_rate: float = FLOW_POWER_DEFAULT_BASE_RATE,
    custom_pea: float | None = None,
    twap: float | None = None,
    tariff_rate_lookup: dict[str, float] | None = None,
    avg_daily_tariff: float | None = None,
    bpea: float = FLOW_POWER_BENCHMARK,
    gst_multiplier: float = 1.1,
    twap_source: str | None = None,
    bpea_source: str | None = None,
) -> dict[str, Any]:
    """
    Apply Flow Power base rate + PEA (Price Efficiency Adjustment) pricing model.

    V2 formula (when tariff_rate_lookup and avg_daily_tariff provided):
        PEA = GST*Spot + Tariff - GST*TWAP - AvgDailyTariff - BPEA
        Final = Base + PEA

    Legacy formula (no tariff data):
        PEA = Spot - TWAP - BPEA
        Final = Base + PEA

    Args:
        tariff: Tesla tariff structure with wholesale prices in energy_charges
        wholesale_prices: Dict mapping PERIOD_HH_MM to wholesale price in $/kWh
        base_rate: Flow Power base rate in c/kWh (from your plan, default 34c)
        custom_pea: Optional fixed PEA override in c/kWh (from bills)
        twap: Dynamic 30-day rolling TWAP in c/kWh, or None for 8.0c fallback
        tariff_rate_lookup: Dict mapping PERIOD_HH_MM to network tariff rate in c/kWh (v2)
        avg_daily_tariff: 24h average of network tariff rates in c/kWh (v2)
        bpea: Benchmark PEA in c/kWh
        gst_multiplier: GST multiplier used by the v2 formula
        twap_source: Optional label for the TWAP source (dynamic/fallback/override)
        bpea_source: Optional label for the BPEA source (portal/default)

    Returns:
        Modified tariff with Flow Power pricing applied to buy prices
    """
    if not tariff:
        _LOGGER.warning("No tariff provided for Flow Power PEA adjustment")
        return tariff

    market_avg = twap if twap is not None else FLOW_POWER_MARKET_AVG
    has_tariff = tariff_rate_lookup is not None and avg_daily_tariff is not None
    formula = "v2" if has_tariff else "v1"
    twap_source = twap_source or ("dynamic" if twap is not None else "fallback")
    bpea_source = bpea_source or "default"

    _LOGGER.info(
        "Applying Flow Power PEA (%s): base_rate=%.1fc/kWh, custom_pea=%s, "
        "twap=%.2fc (%s), bpea=%.2fc (%s), gst=%.3g%s",
        formula,
        base_rate,
        f"{custom_pea:.1f}c" if custom_pea is not None else "auto",
        market_avg,
        twap_source,
        bpea,
        bpea_source,
        gst_multiplier,
        f", avg_daily_tariff=%.2fc" % avg_daily_tariff if avg_daily_tariff is not None else "",
    )

    # Track statistics for logging
    pea_values = []
    final_prices = []

    # Apply to Summer season buy rates (energy_charges)
    for season in ["Summer"]:
        if season not in tariff.get("energy_charges", {}):
            continue

        rates = tariff["energy_charges"][season].get("rates", {})
        modified_count = 0

        for period in list(rates.keys()):
            if custom_pea is not None:
                # User override - apply fixed PEA from bills
                pea = custom_pea
            else:
                # Get wholesale price for this period ($/kWh -> c/kWh)
                wholesale_dollars = wholesale_prices.get(period, 0.08)  # Default 8c if missing
                wholesale_cents = wholesale_dollars * 100

                if has_tariff:
                    # V2 formula: GST*Spot + Tariff - GST*TWAP - AvgDailyTariff - BPEA
                    period_tariff = tariff_rate_lookup.get(period, avg_daily_tariff)
                    pea = (
                        gst_multiplier * wholesale_cents
                        + period_tariff
                        - gst_multiplier * market_avg
                        - avg_daily_tariff
                        - bpea
                    )
                else:
                    # Legacy formula: Spot - TWAP - BPEA
                    pea = wholesale_cents - market_avg - bpea

            pea_values.append(pea)

            # Final rate = base_rate + PEA (in c/kWh)
            final_cents = base_rate + pea

            # Keep signed retail rates so Tesla receives negative import prices.
            final_dollars = round(final_cents / 100, 4)

            final_prices.append(final_cents)

            if rates[period] != final_dollars:
                modified_count += 1
                _LOGGER.debug(
                    "%s: base=%.1fc + PEA=%.1fc = %.1fc ($%.4f/kWh)",
                    period, base_rate, pea, final_cents, final_dollars
                )

            rates[period] = final_dollars

        _LOGGER.info("Flow Power PEA applied to %d periods in %s", modified_count, season)

    # Log summary statistics
    if pea_values:
        avg_pea = sum(pea_values) / len(pea_values)
        min_pea = min(pea_values)
        max_pea = max(pea_values)
        avg_final = sum(final_prices) / len(final_prices)

        _LOGGER.info(
            "Flow Power PEA summary (%s): avg_pea=%.1fc, range=[%.1fc to %.1fc], avg_final=%.1fc/kWh",
            formula, avg_pea, min_pea, max_pea, avg_final
        )

    return tariff


def _period_key_from_price_interval(point: dict[str, Any]) -> str | None:
    """Return the 30-minute PERIOD key covered by an Amber-compatible interval."""
    nem_time = point.get("nemTime", "")
    if not nem_time:
        return None

    try:
        timestamp = datetime.fromisoformat(nem_time.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None

    try:
        duration = int(point.get("duration", 30) or 30)
    except (TypeError, ValueError):
        duration = 30

    interval_start = timestamp - timedelta(minutes=duration)
    start_minute_bucket = 0 if interval_start.minute < 30 else 30
    return f"PERIOD_{interval_start.hour:02d}_{start_minute_bucket:02d}"


def get_wholesale_lookup(
    forecast_data: list[dict[str, Any]],
    current_actual_interval: dict[str, Any] | None = None,
) -> dict[str, float]:
    """
    Extract wholesale prices from forecast data into a period lookup.

    Used by apply_flow_power_pea() to calculate PEA from wholesale prices.

    Args:
        forecast_data: List of price forecast points (5-min or 30-min resolution)
        current_actual_interval: Optional current/actual interval from a live price source.
            When provided, its general-channel wholesale value overrides the active
            30-minute period so Flow Power PEA uses the same spot input as the
            current price sensor without treating that wholesale value as the final
            retail tariff.

    Returns:
        Dict mapping PERIOD_HH_MM to wholesale price in $/kWh
    """
    wholesale_lookup: dict[str, list[float]] = {}

    for point in forecast_data:
        try:
            channel_type = point.get("channelType", "")

            # Only use general (import) prices
            if channel_type != "general":
                continue

            # Get wholesale component - prefer wholesaleKWHPrice for raw wholesale
            # Fall back to perKwh for AEMO data (which is already wholesale)
            wholesale_cents = point.get("wholesaleKWHPrice")
            if wholesale_cents is None:
                # AEMO data - perKwh is the wholesale price
                wholesale_cents = point.get("perKwh", 0)

            wholesale_dollars = wholesale_cents / 100

            period_key = _period_key_from_price_interval(point)
            if period_key is None:
                continue

            # Store in lookup (average if multiple intervals in same 30-min period)
            if period_key not in wholesale_lookup:
                wholesale_lookup[period_key] = []
            wholesale_lookup[period_key].append(wholesale_dollars)

        except Exception as err:
            _LOGGER.debug("Error extracting wholesale price: %s", err)
            continue

    # Average multiple values per period
    result: dict[str, float] = {}
    for period, prices in wholesale_lookup.items():
        result[period] = sum(prices) / len(prices)

    if current_actual_interval and current_actual_interval.get("general"):
        current_general = current_actual_interval["general"]
        period_key = _period_key_from_price_interval(current_general)
        if period_key:
            wholesale_cents = current_general.get("wholesaleKWHPrice")
            if wholesale_cents is None:
                wholesale_cents = current_general.get("perKwh")
            try:
                result[period_key] = float(wholesale_cents) / 100
                _LOGGER.info(
                    "Using current wholesale interval for Flow Power PEA %s: %.2fc/kWh",
                    period_key,
                    float(wholesale_cents),
                )
            except (TypeError, ValueError):
                _LOGGER.debug(
                    "Skipping current wholesale interval with invalid price: %s",
                    wholesale_cents,
                )

    _LOGGER.debug("Built wholesale lookup with %d periods", len(result))
    return result


def apply_export_boost(
    tariff: dict[str, Any],
    offset_cents: float = 0.0,
    min_price_cents: float = 0.0,
    boost_start: str = "17:00",
    boost_end: str = "21:00",
    activation_threshold_cents: float = 0.0,
) -> dict[str, Any]:
    """
    Apply export price boost to trigger Powerwall exports at lower price points.

    This artificially increases sell prices so the Powerwall sees higher export
    value and is more willing to discharge. Useful when actual export prices are
    in the 20-25c range where Tesla's algorithm may not trigger exports.

    The boost is only applied during the configured time window, and only if the
    actual price is at or above the activation threshold.

    Args:
        tariff: Tesla tariff structure with energy_charges containing sell_prices
        offset_cents: Fixed offset to add to all export prices (c/kWh)
        min_price_cents: Minimum export price floor (c/kWh)
        boost_start: Time to start applying boost (HH:MM format)
        boost_end: Time to stop applying boost (HH:MM format)
        activation_threshold_cents: Minimum actual price to activate boost (c/kWh)
                                   If actual price is below this, boost is skipped

    Returns:
        Modified tariff with boosted export prices

    Example:
        Amber says export = 18c
        With offset_cents=5, min_price_cents=20, activation_threshold_cents=10:
        → Tesla sees 23c (18 + 5 = 23, above min)

        Amber says export = 12c
        With offset_cents=5, min_price_cents=20, activation_threshold_cents=10:
        → Tesla sees 20c (12 + 5 = 17, below min, so use min)

        Amber says export = 5c
        With offset_cents=5, min_price_cents=20, activation_threshold_cents=10:
        → Tesla sees 5c (below threshold, boost skipped)
    """
    if offset_cents == 0 and min_price_cents == 0:
        _LOGGER.debug("Export boost disabled (offset=0, min=0)")
        return tariff

    # Parse time window
    try:
        start_parts = boost_start.split(":")
        start_hour, start_minute = int(start_parts[0]), int(start_parts[1])
        end_parts = boost_end.split(":")
        end_hour, end_minute = int(end_parts[0]), int(end_parts[1])
    except (ValueError, IndexError) as err:
        _LOGGER.error("Invalid export boost time format: %s", err)
        return tariff

    # Build list of periods within the time window
    boost_periods: set[str] = set()
    for hour in range(24):
        for minute in [0, 30]:
            period_minutes = hour * 60 + minute
            start_minutes = start_hour * 60 + start_minute
            end_minutes = end_hour * 60 + end_minute

            # Handle overnight windows (e.g., 22:00 to 06:00)
            if end_minutes <= start_minutes:
                in_window = period_minutes >= start_minutes or period_minutes < end_minutes
            else:
                in_window = start_minutes <= period_minutes < end_minutes

            if in_window:
                boost_periods.add(f"PERIOD_{hour:02d}_{minute:02d}")

    _LOGGER.debug(
        "Export boost active for %d periods (%s to %s): offset=%.1fc, min=%.1fc, threshold=%.1fc",
        len(boost_periods), boost_start, boost_end, offset_cents, min_price_cents, activation_threshold_cents
    )

    modified_count = 0
    skipped_count = 0
    boosted_prices: list[float] = []

    # Process sell prices in the sell_tariff structure
    # Tesla tariff structure: sell prices are in sell_tariff.energy_charges.{season}.rates
    sell_tariff = tariff.get("sell_tariff", {})
    for season, season_data in sell_tariff.get("energy_charges", {}).items():
        sell_prices = season_data.get("rates", {})

        for period in boost_periods:
            if period not in sell_prices:
                continue

            original_dollars = sell_prices[period]
            original_cents = original_dollars * 100

            # Skip boost if actual price is below activation threshold
            if activation_threshold_cents > 0 and original_cents < activation_threshold_cents:
                skipped_count += 1
                _LOGGER.debug(
                    "%s: Boost skipped - actual price %.2fc below threshold %.1fc",
                    period, original_cents, activation_threshold_cents
                )
                continue

            # Apply offset
            boosted_cents = original_cents + offset_cents

            # Apply minimum floor
            boosted_cents = max(boosted_cents, min_price_cents)

            # Convert back to dollars
            boosted_dollars = round(boosted_cents / 100, 4)

            # Note: sell > buy is now allowed by Tesla API (restriction removed)

            if boosted_dollars != original_dollars:
                modified_count += 1
                boosted_prices.append(boosted_cents)
                _LOGGER.debug(
                    "%s: Export boost %.2fc → %.2fc (offset=%.1fc, min=%.1fc)",
                    period, original_cents, boosted_dollars * 100, offset_cents, min_price_cents
                )

            sell_prices[period] = boosted_dollars

    # Log summary
    if boosted_prices:
        avg_boost = sum(boosted_prices) / len(boosted_prices)
        skip_msg = f", {skipped_count} skipped (below threshold)" if skipped_count > 0 else ""
        _LOGGER.info(
            "Export boost applied to %d periods%s: avg=%.1fc/kWh, range=[%.1fc to %.1fc]",
            modified_count, skip_msg, avg_boost, min(boosted_prices), max(boosted_prices)
        )
    elif skipped_count > 0:
        _LOGGER.info(
            "Export boost: %d periods skipped (below threshold %.1fc)",
            skipped_count, activation_threshold_cents
        )
    else:
        _LOGGER.info("Export boost: no periods modified (prices already meet criteria)")

    return tariff


def apply_chip_mode(
    tariff: Dict[str, Any],
    chip_start: str = "22:00",
    chip_end: str = "06:00",
    threshold_cents: float = 30.0,
    reference_tariff: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """
    Apply Chip Mode - prevent Powerwall from exporting unless price exceeds threshold.

    During the configured time window, this sets export prices to 0 (or very low)
    so Tesla's algorithm won't export. However, if the actual price is at or above
    the threshold, the original price is preserved to capture price spikes.
    When reference_tariff is provided, that unadjusted tariff is used for the
    threshold check so Export Boost cannot make a below-threshold slot pass Chip
    Mode.

    This is the inverse of Export Boost:
    - Export Boost: Artificially increases prices to encourage export
    - Chip Mode: Sets prices to 0 to suppress export, except on spikes

    Args:
        tariff: Tesla tariff structure with energy_charges containing sell_prices
        chip_start: Time to start suppressing exports (HH:MM format)
        chip_end: Time to stop suppressing exports (HH:MM format)
        threshold_cents: Price threshold (c/kWh) - only allow export above this

    Returns:
        Modified tariff with suppressed export prices (except spikes)
    """
    # Parse time window
    try:
        start_parts = chip_start.split(":")
        start_hour, start_minute = int(start_parts[0]), int(start_parts[1])
        end_parts = chip_end.split(":")
        end_hour, end_minute = int(end_parts[0]), int(end_parts[1])
    except (ValueError, IndexError) as err:
        _LOGGER.error("Invalid Chip Mode time format: %s", err)
        return tariff

    # Build list of periods within the time window
    chip_periods = set()
    for hour in range(24):
        for minute in [0, 30]:
            period_minutes = hour * 60 + minute
            start_minutes = start_hour * 60 + start_minute
            end_minutes = end_hour * 60 + end_minute

            # Handle overnight windows (e.g., 22:00 to 06:00)
            if end_minutes <= start_minutes:
                in_window = period_minutes >= start_minutes or period_minutes < end_minutes
            else:
                in_window = start_minutes <= period_minutes < end_minutes

            if in_window:
                chip_periods.add(f"PERIOD_{hour:02d}_{minute:02d}")

    _LOGGER.debug(
        "Chip Mode active for %d periods (%s to %s): threshold=%.1fc",
        len(chip_periods), chip_start, chip_end, threshold_cents
    )

    suppressed_count = 0
    allowed_count = 0

    # Process sell prices in the sell_tariff structure
    sell_tariff = tariff.get("sell_tariff", {})
    reference_sell_tariff = (
        reference_tariff.get("sell_tariff", {})
        if isinstance(reference_tariff, dict)
        else {}
    )
    for season, season_data in sell_tariff.get("energy_charges", {}).items():
        sell_prices = season_data.get("rates", {})
        reference_sell_prices = (
            reference_sell_tariff.get("energy_charges", {})
            .get(season, {})
            .get("rates", {})
        )

        for period in chip_periods:
            if period not in sell_prices:
                continue

            original_dollars = sell_prices[period]
            threshold_dollars = reference_sell_prices.get(period, original_dollars)
            threshold_cents_actual = threshold_dollars * 100

            # If price is at or above threshold, allow export (keep original price)
            if threshold_cents_actual >= threshold_cents:
                allowed_count += 1
                _LOGGER.debug(
                    "%s: Chip Mode ALLOW - price %.2fc >= threshold %.1fc",
                    period, threshold_cents_actual, threshold_cents
                )
                continue

            # Price is below threshold - suppress export by setting price to 0
            suppressed_count += 1
            _LOGGER.debug(
                "%s: Chip Mode SUPPRESS - price %.2fc < threshold %.1fc → 0c",
                period, threshold_cents_actual, threshold_cents
            )
            sell_prices[period] = 0.0

    # Log summary
    if suppressed_count > 0 or allowed_count > 0:
        _LOGGER.info(
            "Chip Mode: %d periods suppressed (export blocked), %d periods allowed (above %.1fc threshold)",
            suppressed_count, allowed_count, threshold_cents
        )
    else:
        _LOGGER.info("Chip Mode: no periods in configured window")

    return tariff


def convert_octopus_to_tesla_tariff(
    octopus_data: Dict[str, Any],
    tesla_energy_site_id: str = "",
) -> Dict[str, Any] | None:
    """
    Convert Octopus Energy UK price data to Tesla tariff format.

    Octopus price data is already converted to Amber-compatible format by
    OctopusPriceCoordinator, so we can delegate to convert_amber_to_tesla_tariff.

    Args:
        octopus_data: Data from OctopusPriceCoordinator with 'forecast' key containing
                      Amber-compatible price entries
        tesla_energy_site_id: Tesla energy site ID (optional)

    Returns:
        Tesla-compatible tariff structure, or None if conversion fails

    Key differences from Amber handled by OctopusPriceCoordinator:
    - Prices in pence/kWh (treated as cents for Tesla)
    - Currency: GBP (not AUD) - Tesla is currency-agnostic
    - Timezone: Europe/London (not Australia/*)
    - 30-minute intervals (same as Amber)
    """
    if not octopus_data:
        _LOGGER.error("No Octopus data provided for tariff conversion")
        return None

    forecast_data = octopus_data.get("forecast", [])
    if not forecast_data:
        _LOGGER.error("No forecast data in Octopus response")
        return None

    # Use the existing Amber conversion with Octopus branding
    # OctopusPriceCoordinator already converts to Amber-compatible format
    result = convert_amber_to_tesla_tariff(
        forecast_data,
        tesla_energy_site_id=tesla_energy_site_id,
        electricity_provider="octopus",
    )

    if result:
        # Log conversion summary
        product_code = octopus_data.get("product_code", "unknown")
        tariff_code = octopus_data.get("tariff_code", "unknown")
        gsp_region = octopus_data.get("gsp_region", "unknown")

        _LOGGER.info(
            "Converted Octopus tariff to Tesla format: product=%s, tariff=%s, region=%s",
            product_code,
            tariff_code,
            gsp_region,
        )

    return result
