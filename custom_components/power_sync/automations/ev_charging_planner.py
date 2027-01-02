"""
EV Charging Planner - Smart scheduling with forecasting.

Plans optimal charging windows based on:
- Solar forecast (Solcast integration)
- Electricity prices (Amber/Flow Power)
- Vehicle departure times
- Current SoC and target SoC
- Historical load patterns
"""

import asyncio
import copy
import logging
import math
import statistics
import time
from bisect import bisect_left, bisect_right
from calendar import day_abbr
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, time as dt_time, timezone
from types import SimpleNamespace
from typing import Optional, List, Dict, Any, Tuple, Iterator, Mapping, Sequence
from enum import Enum

import aiohttp
import re

from homeassistant.util import dt as dt_util

from ..sensitive_logging import obfuscate_log_arg, obfuscate_vin_tokens
from ..registry_compat import is_vehicle_location_tracker, iter_device_entries
from ..ev_load import is_current_ev_power_observation
from .live_status import known_home_battery_soc
from .stale_data import missing_data_grace_expired, missing_data_grace_minutes_left
from ..ev_mode_settings import LEGACY_DAY_POLICY_FIELDS, charging_mode_settings, finite_price_cents
from ..const import (
    CONF_SOLAR_FORECAST_PROVIDER,
    CONF_SOLCAST_ESTIMATE_TYPE,
    DEFAULT_SOLAR_FORECAST_PROVIDER,
    DEFAULT_SOLCAST_ESTIMATE_TYPE,
    DOMAIN,
    SOLAR_FORECAST_PROVIDER_OPEN_METEO,
    SOLAR_FORECAST_PROVIDERS,
    TESLA_INTEGRATIONS,
)
from ..optimization.load_estimator import SolcastForecaster as SharedSolarForecaster
from ..optimization.price_level_projection import (
    PriceLevelPolicyDecision,
    PriceLevelVehicleSnapshot,
    classify_price_level_policy,
    manual_force_block_reason,
)
from ..solar_surplus_config import (
    get_solar_surplus_max_export_price_cents,
    get_stored_solar_surplus_config,
    get_solar_surplus_min_battery_soc,
    normalize_solar_surplus_config,
    solar_surplus_price_allows_charging,
)
from ..tesla_ble_mapping import (
    ble_only_mapped_prefix,
    ble_only_profile_prefix,
    canonical_tesla_vehicle_id,
    coalesce_paired_vehicle_configs,
    configured_ble_prefixes,
    resolve_ble_prefixes,
    vehicle_ble_prefix,
)
from ..tesla_ble import (
    get_tesla_ble_battery_state,
    get_tesla_ble_charge_power_state,
    get_tesla_ble_observed_at,
    get_tesla_ble_charging_state,
    get_tesla_ble_plug_state,
)
from .ev_grid_outage import (
    GRID_OUTAGE_REASON,
    ev_grid_outage_active,
    ev_outage_stops_all_charging,
    failed_outage_stops,
    forget_outage_charge,
    is_own_outage_charge,
    note_outage_stop_accepted,
    note_unconfirmed_outage_stop,
    outage_charger_stop_exhausted,
    outage_stop_due,
)
from .ev_shared_circuit_planning import resolve_circuit_planning_limit
from .ev_vehicle_capacity import (
    CAPACITY_SOURCE_CHARGER_FALLBACK,
    CAPACITY_SOURCE_DEFAULT_ESTIMATE,
    ResolvedEVBatteryCapacity,
    resolve_ev_battery_capacity,
    validate_ev_battery_capacity,
    vehicle_ids_match,
)


class SensitiveDataFilter(logging.Filter):
    """Logging filter that obfuscates VINs in EV planner logs."""

    @staticmethod
    def _obfuscate(value: str, show_chars: int = 4) -> str:
        if len(value) <= show_chars * 2:
            return "*" * len(value)
        return f"{value[:show_chars]}{'*' * (len(value) - show_chars * 2)}{value[-show_chars:]}"

    def _obfuscate_string(self, text: str) -> str:
        if not text:
            return text

        text = re.sub(
            r"(\bvin[\s:=]+)([A-HJ-NPR-Z0-9]{17})\b",
            lambda m: m.group(1) + self._obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE,
        )
        return obfuscate_vin_tokens(text, self._obfuscate)

    def _obfuscate_arg(self, arg: Any) -> Any:
        return obfuscate_log_arg(arg, self._obfuscate_string)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg:
            record.msg = self._obfuscate_string(str(record.msg))

        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._obfuscate_arg(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._obfuscate_arg(a) for a in record.args)

        return True


_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SensitiveDataFilter())

# A Tesla stays "Complete" until it drops this far below its charge limit.
TESLA_COMPLETE_SOC_TOLERANCE = 2


async def _tesla_reports_charge_complete(hass, vehicle_vin: str) -> bool:
    """Whether the car itself reports a finished charge (refusal-free read)."""
    try:
        from .actions import DEFAULT_VEHICLE_ID, _is_vehicle_charge_complete

        if not vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
            return False
        return bool(await _is_vehicle_charge_complete(hass, vehicle_vin))
    except Exception as err:  # noqa: BLE001 - unknown means keep planning
        _LOGGER.debug("Charge-complete read failed for %s: %s", vehicle_vin, err)
        return False


def _publish_ev_preserve_state(
    entry_data: dict, *, active: bool, source: str, reason: str
) -> None:
    """Wake guarded battery execution only when effective EV preservation changes."""
    state = entry_data.setdefault("scheduled_ev_preserve_state", {})
    was_active = bool(state.get("active"))
    if not active and source != "smart_schedule":
        smart = entry_data.get("auto_schedule_executor")
        smart_reason = smart.active_preserve_reason if smart is not None else None
        if smart_reason is not None:
            # Smart Schedule yields the displayed reason while another EV mode
            # holds the battery. Hand it back without releasing between modes.
            active = True
            source = "smart_schedule"
            reason = smart_reason
    state.update({
        "active": active,
        "mode": "no_discharge_charge_allowed",
        "source": source,
        "reason": reason,
    })
    if was_active != active:
        optimizer = entry_data.get("optimization_coordinator")
        request_refresh = getattr(optimizer, "request_ev_preservation_refresh", None)
        if callable(request_refresh):
            request_refresh()

# Minimum power (kW) required to start/continue EV charging.
# Default 1.4 kW ≈ 6A @ 230V single-phase. Override per-vehicle
# via charger settings if your charger has a different minimum.
MIN_CHARGING_POWER_KW = 1.4
FULL_EV_SOC = 100
EXTERNAL_SCHEDULED_STOP_SUPPRESS_SECONDS = 15 * 60
EXTERNAL_SMART_SCHEDULE_STOP_SUPPRESS_SECONDS = 15 * 60
# A running grid charge keeps going when the next planned grid window starts
# within this gap at no higher price. Each replan can move a window start by a
# few minutes; stopping for that gap and restarting a Tesla can fail and lose
# the whole window (live 2026-12-14: stopped at 04:19 for a 04:20 window).
PLANNED_WINDOW_BRIDGE_SECONDS = 15 * 60
AUTO_SCHEDULE_START_RETRY_BASE_SECONDS = 30
# Smart Schedule evaluates every 30 s; a should-charge decision older than
# this no longer stops standalone Solar Surplus from claiming the car.
SMART_SCHEDULE_CLAIM_MAX_AGE_SECONDS = 120.0
# An unconfirmed Scheduled Stop blocks restarts at most this long without a draw.
SCHEDULED_PENDING_STOP_MAX_SECONDS = 15 * 60
# How soon a failed Stop is sent again while the car drains an off-grid battery.
OUTAGE_STOP_RETRY_SECONDS = 60
# Price-Level waits this long for a Zaptec poll to show its Stop took effect.
# Afterwards it re-evaluates instead of waiting for ever: a charger still
# charging is stopped again (or kept, if the price now allows it), and missing
# telemetry becomes an ordinary wait that clears when telemetry returns.
ZAPTEC_STOP_READBACK_MAX_SECONDS = 15 * 60
# Same INFO-pinned logger as ev_ownership.EV_DECISION_LOGGER.
_EV_DECISION_LOGGER = logging.getLogger(
    "custom_components.power_sync.automations.ev_decisions"
)
if _EV_DECISION_LOGGER.level == logging.NOTSET or _EV_DECISION_LOGGER.level > logging.INFO:
    _EV_DECISION_LOGGER.setLevel(logging.INFO)
from ..sensitive_logging import install_vin_log_filter  # noqa: E402

install_vin_log_filter(_EV_DECISION_LOGGER)
AUTO_SCHEDULE_START_RETRY_MAX_SECONDS = 15 * 60
PRICE_LEVEL_START_RETRY_BASE_SECONDS = 30
PRICE_LEVEL_START_RETRY_MAX_SECONDS = 15 * 60
FREE_GRID_PRICE_EPSILON_CENTS = 0.001
# Tariffs arrive in dollars and are scaled to cents, so a 0.066 $/kWh rate
# becomes 6.6000000000000005c.  Compare against a user's price limit with a
# tolerance far below any displayed precision so an equal tariff still counts.
PRICE_LIMIT_TOLERANCE_CENTS = 1e-6
DEFAULT_MAX_GRID_PRICE_CENTS = 25.0
# The optimizer's fixed schedule interval is five minutes.  EPEX schedules
# normally carry the next timestamp explicitly, but the final returned slot
# needs this fallback to keep its duration bounded as well.
EPEX_FORECAST_INTERVAL = timedelta(minutes=5)

# Executor decisions that mean no vehicle is physically on this loadpoint.
# Their plans are retained to protect future demand, so any consumer that
# models *present* demand must exclude them.
AWAY_EV_DECISIONS = frozenset({"away", "unplugged"})


def is_smart_schedule_grid_price_allowed(
    *,
    source: str,
    price_cents: Optional[float],
    max_grid_price_cents: Optional[float],
    priority: Any,
) -> bool:
    """Return whether a planned grid window is executable by price policy."""
    if not str(source or "").startswith("grid"):
        return True

    priority_value = getattr(priority, "value", priority)
    if str(priority_value or "").lower() == "time_critical":
        return True
    if max_grid_price_cents is None:
        return True

    try:
        return price_within_limit_cents(
            finite_price_cents(price_cents, "price_cents", legacy=True),
            finite_price_cents(max_grid_price_cents, "max_grid_price_cents", legacy=True),
        )
    except ValueError:
        return False


def price_within_limit_cents(price_cents: float, limit_cents: float) -> bool:
    """Return whether a price is at or below an inclusive limit, ignoring float noise."""
    return float(price_cents) <= float(limit_cents) + PRICE_LIMIT_TOLERANCE_CENTS


def _format_price_log_value(price_cents: Optional[float]) -> str:
    if price_cents is None:
        return "unknown"
    return f"{price_cents:.1f}c"


def _is_free_grid_window(window: Any) -> bool:
    """Return whether a planned window is guaranteed free grid energy."""
    return bool(
        window
        and str(getattr(window, "source", "")).startswith("grid")
        and float(getattr(window, "price_cents_kwh", float("inf")))
        <= FREE_GRID_PRICE_EPSILON_CENTS
    )


def _should_force_deadline_max_rate(
    *,
    is_time_critical: bool,
    source: str,
    limit_grid_import: bool,
    current_window: Any,
) -> bool:
    """Use full EV rate only for paid/urgent deadline windows.

    A feasible free-grid deadline window should retain battery-target control:
    the home battery receives its configured maximum first and the EV consumes
    only residual site headroom. Paid deadline recovery remains full-rate.
    """
    return bool(
        is_time_critical
        and source != "solar_surplus"
        and source != "grid_free"
        and not limit_grid_import
        and not _is_free_grid_window(current_window)
    )


def _should_control_battery_target(source: str, force_max_rate: bool) -> bool:
    """Return whether this session shares the import envelope with the battery.

    Every non-solar source draws against the same grid import limit as an
    optimizer-planned battery charge, so the battery-target controller must be
    armed for all of them. Scoping this to ``grid_*`` sources previously left
    other sessions reading the battery's own grid-charge draw as spare surplus.
    ``force_max_rate`` deadline sessions do not reserve a battery-charge target,
    but still use dynamic balancing to respect the site import capacity.
    """
    return bool(source != "solar_surplus" and not force_max_rate)



def _solar_controller_pause_reason(hass, config_entry, vehicle_id, owner_mode) -> str | None:
    """Return why an owned Smart Schedule session holds the car at 0 A.

    Covers the solar controller and the grid (battery_target) controller:
    both keep the lease while they hold the car at 0 A, so the executor would
    otherwise report "charging" (live 2026-12-21 W3RT1E sat Stopped from
    10:04 while the home battery's force charge used all import headroom).
    """
    if owner_mode not in {"smart_schedule_solar_surplus", "smart_schedule"}:
        return None
    try:
        from . import actions as actions_module

        state = actions_module._dynamic_ev_state.get(
            config_entry.entry_id, {}
        ).get(str(vehicle_id))
        if not isinstance(state, dict) or not state.get("active", True):
            return None
        if int(state.get("current_amps", 0) or 0) > 0 or state.get("transport_recovery_pending"):
            return None
        if int(state.get("target_amps", 0) or 0) > 0:
            # A start toward a positive target is in flight, not a hold.
            return None
        fallback = (
            "waiting for surplus"
            if owner_mode == "smart_schedule_solar_surplus"
            else "no grid import headroom left for the car"
        )
        return str(state.get("paused_reason") or state.get("reason") or fallback)
    except Exception:
        return None

def _should_block_smart_schedule_solar_start(
    current_surplus_kw: float,
    min_surplus_kw: float,
    owner_mode: Optional[str],
) -> bool:
    """Keep the minimum gate for starts while delegating active-session stops."""
    return (
        current_surplus_kw < min_surplus_kw
        and owner_mode != "smart_schedule_solar_surplus"
    )


def _ha_local_now_naive() -> datetime:
    """Return Home Assistant local time without tzinfo for schedule comparisons."""
    try:
        now = dt_util.now()
        if now is not None:
            return now.replace(tzinfo=None) if now.tzinfo is not None else now
    except Exception:
        pass
    return datetime.now()


def _as_ha_local_naive(value: datetime) -> datetime:
    """Normalize a datetime to Home Assistant local time without tzinfo."""
    if value.tzinfo is None:
        return value
    try:
        return dt_util.as_local(value).replace(tzinfo=None)
    except Exception:
        try:
            ha_now = dt_util.now()
            if ha_now is not None and ha_now.tzinfo is not None:
                return value.astimezone(ha_now.tzinfo).replace(tzinfo=None)
        except Exception:
            pass
    return value.replace(tzinfo=None)


_DEFAULT_BATTERY_SLOT = timedelta(minutes=5)


class _HourlyBatteryCharge(float):
    """An hour's average battery charge kW that keeps its slot profile.

    The float value is the time-weighted average, for callers that only need
    a figure. ``slots`` holds (start, end, kW) per planned slot so the EV
    planner can apply the site and charger limits slot by slot: a battery
    that owns the whole site limit until 1:15 leaves the car 1:15-2:00, not
    an hour at the charger's rate.
    """

    slots: tuple[tuple[datetime, datetime, float], ...]

    def __new__(cls, slots: Sequence[tuple[datetime, datetime, float]]):
        total_h = sum((end - start).total_seconds() for start, end, _ in slots) / 3600
        energy = sum((end - start).total_seconds() / 3600 * kw for start, end, kw in slots)
        obj = super().__new__(cls, energy / total_h if total_h > 0 else 0.0)
        obj.slots = tuple(sorted(slots, key=lambda slot: slot[0]))
        return obj


class _EVIntervalPower(float):
    """EV power the planner may use from ``start`` to the interval's end."""

    start: datetime

    def __new__(cls, power_kw: float, start: datetime):
        obj = super().__new__(cls, power_kw)
        obj.start = start
        return obj


def _outage_charge_ids(hass, config_entry, loadpoint_id) -> tuple[str, ...]:
    """Return the ids one physical car's charge may be remembered under."""
    from .actions import _canonical_dynamic_tesla_vehicle_id

    canonical = _canonical_dynamic_tesla_vehicle_id(hass, config_entry, loadpoint_id)
    return tuple(dict.fromkeys(vid for vid in (loadpoint_id, canonical) if vid))


def _hourly_battery_charge_kw(
    slots: Sequence[tuple[datetime, float]],
) -> Dict[str, float]:
    """Return the battery's charge power for each local hour, slot by slot.

    ``slots`` are (local naive start, battery charge kW) pairs; each slot
    lasts until the next one starts. The EV planner works in whole hours, so
    an hour where the battery charges at 14.5 kW until it fills at 1:15 and
    then takes nothing must not count as 14.5 kW for the whole hour: that
    discarded the free 1:15-2:00 PM grid for the car. Each hour keeps its
    covered slots, see ``_HourlyBatteryCharge``.
    """
    ordered = sorted(slots, key=lambda slot: slot[0])
    pieces: Dict[datetime, list[tuple[datetime, datetime, float]]] = {}
    for index, (start, power_kw) in enumerate(ordered):
        if index + 1 < len(ordered):
            end = ordered[index + 1][0]
        elif index > 0:
            end = start + (start - ordered[index - 1][0])
        else:
            end = start + _DEFAULT_BATTERY_SLOT
        if end <= start:
            continue
        cursor = start
        while cursor < end:
            hour = cursor.replace(minute=0, second=0, microsecond=0)
            piece_end = min(end, hour + timedelta(hours=1))
            pieces.setdefault(hour, []).append((cursor, piece_end, power_kw))
            cursor = piece_end
    return {
        hour.isoformat(): _HourlyBatteryCharge(profile)
        for hour, profile in sorted(pieces.items())
        if any(kw > 1e-9 for _, _, kw in profile)
    }






def _ev_refusal_sequence_or_none(hass, config_entry):
    """The EV refusal counter, or None where no runtime data exists."""
    try:
        from .ev_ownership import ev_refusal_sequence

        return ev_refusal_sequence(hass, config_entry)
    except Exception:  # noqa: BLE001 - diagnostics only
        return None


def _planned_grid_window_bridge(windows, now, current_price_cents):
    """Return the next planned grid window a running charge can run into.

    Only a grid window starting within PLANNED_WINDOW_BRIDGE_SECONDS whose
    price is not below the live price qualifies, so bridging never buys
    dearer energy than the plan was about to buy anyway.
    """
    best = None
    for window in windows or ():
        if not str(getattr(window, "source", "")).startswith("grid"):
            continue
        try:
            window_start, _window_end, comparison_now = (
                _schedule_window_for_comparison(
                    window.start_time,
                    window.end_time,
                    now,
                )
            )
        except (TypeError, ValueError):
            continue
        gap = (window_start - comparison_now).total_seconds()
        if not 0 < gap <= PLANNED_WINDOW_BRIDGE_SECONDS:
            continue
        if current_price_cents > float(window.price_cents_kwh) + 0.5:
            continue
        # Compare gaps, not start times: around a DST change one window
        # can be offset-aware and another naive.
        if best is None or gap < best[2]:
            best = (window, window_start, gap)
    return best[:2] if best is not None else None


def _schedule_window_for_comparison(
    start_value: str,
    end_value: str,
    now_naive: Optional[datetime] = None,
) -> tuple[datetime, datetime, datetime]:
    """Parse a schedule window and return a comparable HA-local current time.

    Most schedule windows are deliberately stored as naive HA-local timestamps.
    Repeated DST hours retain their UTC offsets so the two occurrences remain
    distinct.  This helper keeps the normal naive path unchanged while ensuring
    an offset-bearing repeated-hour window is compared with an aware timestamp.
    """
    window_start = datetime.fromisoformat(start_value)
    window_end = datetime.fromisoformat(end_value)
    comparison_tz = window_start.tzinfo or window_end.tzinfo

    if comparison_tz is None:
        return (
            window_start,
            window_end,
            now_naive if now_naive is not None else _ha_local_now_naive(),
        )

    try:
        comparison_now = dt_util.now()
    except Exception:
        comparison_now = None
    if comparison_now is None:
        comparison_now = now_naive or _ha_local_now_naive()
    if comparison_now.tzinfo is None:
        comparison_now = comparison_now.replace(tzinfo=comparison_tz)
    else:
        comparison_now = comparison_now.astimezone(comparison_tz)

    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=comparison_tz)
    if window_end.tzinfo is None:
        window_end = window_end.replace(tzinfo=comparison_tz)
    return window_start, window_end, comparison_now


def _parse_forecast_hour_local_naive(value: str) -> Optional[datetime]:
    """Parse a forecast timestamp as Home Assistant local time without tzinfo."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return _as_ha_local_naive(parsed)


def _forecast_instant(value: str) -> datetime:
    """Compare both native offset timestamps and legacy HA-local schedule times."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        local_zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
        parsed = parsed.replace(tzinfo=local_zone)
    return parsed.astimezone(timezone.utc)


def _forecast_hour_key(value: str) -> Optional[str]:
    """Join local hourly solar to prices while keeping repeated DST hours distinct."""
    try:
        parsed = datetime.fromisoformat(value)
        zone = getattr(dt_util.now(), "tzinfo", None) or parsed.tzinfo or timezone.utc
        local = parsed.astimezone(zone) if parsed.tzinfo else parsed.replace(tzinfo=zone)
        hour = local.replace(minute=0, second=0, microsecond=0)
        return hour.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _repeated_forecast_local_hours(values: List[str]) -> set[str]:
    """Return local hours represented by multiple absolute intervals."""
    identities_by_local: dict[str, set[str]] = {}
    for value in values:
        local_dt = _parse_forecast_hour_local_naive(value)
        identity = _forecast_hour_key(value)
        if local_dt is None or identity is None:
            continue
        local_key = local_dt.replace(
            minute=0,
            second=0,
            microsecond=0,
        ).isoformat()
        identities_by_local.setdefault(local_key, set()).add(identity)
    return {
        local_key
        for local_key, identities in identities_by_local.items()
        if len(identities) > 1
    }


def _forecast_interval_end(
    price_forecast: Sequence["PriceForecast"],
    index: int,
    start_dt: datetime,
) -> datetime:
    """Use the source duration, preserving elapsed time across a DST change."""
    price = price_forecast[index]
    explicit_end = getattr(price, "end_time", None)
    if explicit_end:
        start = datetime.fromisoformat(price.hour)
        end = datetime.fromisoformat(explicit_end)
        return start_dt + (end - start)
    if price.period == "epex":
        # Older optimizer rows only have a five-minute slot start.
        return start_dt + EPEX_FORECAST_INTERVAL
    return start_dt + timedelta(hours=1)


def _forecast_interval_identity(price: "PriceForecast") -> str:
    """Keep native price intervals distinct inside an hourly solar forecast."""
    if price.period == "epex" or getattr(price, "end_time", None):
        return _forecast_instant(price.hour).isoformat()
    return _forecast_hour_key(price.hour) or price.hour


def _bounded_price_interval(
    prices: Sequence["PriceForecast"], index: int, now: datetime, departure: Optional[datetime],
) -> Optional[tuple[datetime, datetime]]:
    """Clip a price interval in elapsed time, including a repeated local hour."""
    price = prices[index]
    try:
        start = datetime.fromisoformat(price.hour)
        if start.tzinfo is not None:
            local_zone = dt_util.now().tzinfo or start.tzinfo
            now = now.replace(tzinfo=local_zone).astimezone(timezone.utc)
            if departure is not None:
                departure = departure.replace(tzinfo=local_zone).astimezone(timezone.utc)
            start = start.astimezone(timezone.utc)
        end = _forecast_interval_end(prices, index, start)
    except (TypeError, ValueError):
        return None
    start = max(start, now)
    end = min(end, departure) if departure is not None else end
    return (start, end) if start < end else None


def _early_finish(now: datetime, deadline: datetime, lead: timedelta) -> datetime:
    """Return the later of now and ``lead`` before the deadline, in elapsed time."""
    local_zone = dt_util.now().tzinfo or timezone.utc
    early = deadline.replace(tzinfo=local_zone).astimezone(timezone.utc) - lead
    early = max(early, now.replace(tzinfo=local_zone).astimezone(timezone.utc))
    return early.astimezone(local_zone).replace(tzinfo=None)


def _price_window_times(start: datetime, end: datetime, keep_offset: bool) -> tuple[str, str]:
    """Format a selected elapsed-time interval in the site's local clock."""
    if start.tzinfo is None:
        return start.isoformat(), end.isoformat()
    if keep_offset:
        local_zone = dt_util.now().tzinfo or timezone.utc
        return start.astimezone(local_zone).isoformat(), end.astimezone(local_zone).isoformat()
    return _as_ha_local_naive(start).isoformat(), _as_ha_local_naive(end).isoformat()


def _configured_ble_prefixes(
    config_entry: Optional["ConfigEntry"],
    vehicle_vin: Optional[str] = None,
    *,
    hass: Optional["HomeAssistant"] = None,
) -> List[str]:
    """Return Tesla BLE prefixes relevant to an optional BLE vehicle id."""
    from ..const import (
        CONF_EV_PROVIDER,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        EV_PROVIDER_BOTH,
        EV_PROVIDER_TESLA_BLE,
    )

    if vehicle_vin and vehicle_vin.startswith("ble_"):
        return [vehicle_vin[4:]]

    opts = {**config_entry.data, **config_entry.options} if config_entry else {}
    prefixes = (
        resolve_ble_prefixes(hass, opts)
        if hass is not None
        else configured_ble_prefixes(opts)
    )

    if (
        hass is not None
        and vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
        and opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
    ):
        from homeassistant.helpers import device_registry as dr

        device_registry = dr.async_get(hass)
        fleet_vins: list[str] = []
        seen_vins: set[str] = set()
        for device in iter_device_entries(device_registry):
            for identifier in device.identifiers:
                if len(identifier) < 2 or identifier[0] not in TESLA_INTEGRATIONS:
                    continue
                candidate = str(identifier[1])
                candidate_key = candidate.strip().lower()
                if (
                    len(candidate) == 17
                    and not candidate.isdigit()
                    and candidate_key not in seen_vins
                ):
                    seen_vins.add(candidate_key)
                    fleet_vins.append(candidate)
                break
        prefix = vehicle_ble_prefix(
            opts,
            vehicle_vin,
            fleet_vins,
            prefixes,
        )
        return [prefix] if prefix else []

    if (
        vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
        and opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE
        and len(prefixes) > 1
    ):
        # One car's bridge must never answer for another car (#480).
        prefix = ble_only_mapped_prefix(opts, vehicle_vin)
        return [prefix] if prefix else []

    return prefixes


def _paired_ble_vehicle_soc(
    hass: Optional["HomeAssistant"],
    config_entry: Optional["ConfigEntry"],
    vehicle_vin: Optional[str],
) -> Optional[float]:
    """Return a current SoC from the BLE bridge paired with an exact VIN.

    In Both mode a mapped car is looked up by its VIN, so the ``ble_*``
    lookups never saw its bridge and its SoC read as missing whenever the
    native reading was unavailable. Callers check native VIN readings first.
    A paired-bridge reading is current when it is fresh or arrived during the
    bridge's present BLE link: Home Assistant drops repeated equal ESPHome
    values, so a steady level can only age while the link stays up.
    """
    from ..const import CONF_EV_PROVIDER, EV_PROVIDER_BOTH
    from ..tesla_ble import get_tesla_ble_connected_at
    from .generic_charger_soc import ev_soc_from_state

    if (
        hass is None
        or config_entry is None
        or not vehicle_vin
        or not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_vin).upper())
    ):
        return None
    opts = {**config_entry.data, **config_entry.options}
    if opts.get(CONF_EV_PROVIDER) != EV_PROVIDER_BOTH:
        return None
    for prefix in _configured_ble_prefixes(config_entry, vehicle_vin, hass=hass):
        state = get_tesla_ble_battery_state(hass, prefix)
        observed_at = get_tesla_ble_observed_at(hass, state)
        connected_at = get_tesla_ble_connected_at(hass, prefix)
        if not (
            is_current_ev_power_observation(observed_at)
            or (
                observed_at is not None
                and connected_at is not None
                and observed_at > connected_at
            )
        ):
            continue
        level = ev_soc_from_state(state)
        if level is not None:
            return level
    return None


def _valid_state(state: Any) -> bool:
    return bool(state and state.state not in ("unavailable", "unknown", "None", None))


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def _read_sigenergy_charger_plugged_state(
    config_entry: "ConfigEntry",
    hass: Optional["HomeAssistant"] = None,
) -> bool | None:
    """Read the configured Sigenergy EV charger connection state."""
    from ..const import (
        CONF_SIGENERGY_CHARGER_ENABLED,
        SIGENERGY_CHARGER_EVAC,
    )
    from ..sigenergy_charger_config import resolve_sigenergy_charger_connection
    from ..sigenergy_charger import SigenergyEVChargerController

    opts = {**config_entry.data, **config_entry.options} if config_entry else {}
    if not opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
        return None

    config = resolve_sigenergy_charger_connection(config_entry, hass=hass)
    host = str(config["host"]).strip()
    if not host:
        _LOGGER.debug("Sigenergy charger plug check skipped: no Modbus host configured")
        return None

    controller = SigenergyEVChargerController(
        host=host,
        port=config["port"],
        slave_id=config["slave_id"],
        charger_type=config["charger_type"] or SIGENERGY_CHARGER_EVAC,
    )
    try:
        state = await controller.read_state()
        if state is None:
            _LOGGER.debug("Sigenergy charger plug check: no state returned")
            return None
        _LOGGER.debug(
            "Sigenergy charger plugged_in check: state=%s connected=%s charging=%s",
            state.status,
            state.is_connected,
            state.is_charging,
        )
        return bool(state.is_connected or state.is_charging)
    except Exception as err:
        _LOGGER.debug("Sigenergy charger plug check failed: %s", err)
        return None
    finally:
        await controller.disconnect()


def _cached_ble_plug_state(hass: "HomeAssistant", prefix: str) -> bool | None:
    """Return a recent cached BLE charge-flap reading when one exists."""
    domain_data = hass.data.get(DOMAIN) if isinstance(getattr(hass, "data", None), dict) else None
    cached = (
        domain_data
        and domain_data.get("_ev_cache", {}).get(f"ev_ble_plug_cache_{prefix}")
    )
    if not cached or "is_plugged_in" not in cached:
        return None

    cached_at = cached.get("cached_at")
    try:
        now = dt_util.utcnow()
        if now is not None and cached_at is not None:
            if (now - cached_at).total_seconds() >= 7200:
                return None
    except Exception:
        return None

    return bool(cached.get("is_plugged_in"))


def _tesla_ble_charge_power_kw(hass: "HomeAssistant", prefix: str) -> float:
    power_state = get_tesla_ble_charge_power_state(hass, prefix)
    if not is_current_ev_power_observation(
        get_tesla_ble_observed_at(hass, power_state)
    ):
        return 0.0
    power_w = _state_power_w(power_state)
    return (power_w or 0.0) / 1000


def _tesla_ble_plugged_in_status(
    hass: "HomeAssistant",
    prefix: str,
) -> bool | None:
    """Return definitive BLE plug state, avoiding stale charger-switch existence."""
    from ..const import (
        TESLA_BLE_SWITCH_CHARGER,
    )
    from .loadpoint_status import charging_state_plugged_status
    from ..tesla_ble import tesla_ble_vehicle_out_of_reach

    if tesla_ble_vehicle_out_of_reach(hass, prefix):
        return None

    if _tesla_ble_charge_power_kw(hass, prefix) > 0.05:
        _LOGGER.debug("Tesla BLE %s: charge power present -> plugged in", prefix)
        return True

    charging_state = get_tesla_ble_charging_state(hass, prefix)
    if _valid_state(charging_state):
        plugged = charging_state_plugged_status(charging_state.state)
        if plugged is not None:
            _LOGGER.debug(
                "Tesla BLE %s: charging_state=%s -> plugged=%s",
                prefix,
                charging_state.state,
                plugged,
            )
            return plugged

    charge_flap = get_tesla_ble_plug_state(hass, prefix)
    if charge_flap:
        if charge_flap.state == "on":
            _LOGGER.debug(
                "Tesla BLE %s: no definitive charging state; charge flap "
                "open -> plugged in",
                prefix,
            )
            return True
        if charge_flap.state == "off":
            _LOGGER.debug(
                "Tesla BLE %s: no definitive charging state; charge flap "
                "closed -> not plugged in",
                prefix,
            )
            return False

    charger = hass.states.get(TESLA_BLE_SWITCH_CHARGER.format(prefix=prefix))
    if charger and charger.state == "on":
        _LOGGER.debug("Tesla BLE %s: charger switch is on -> plugged in", prefix)
        return True

    cached = _cached_ble_plug_state(hass, prefix)
    if cached is not None:
        _LOGGER.debug("Tesla BLE %s: cached plug state -> %s", prefix, cached)
        return cached

    return None


def _tesla_ble_presence_says_home(hass: "HomeAssistant", prefix: str) -> bool:
    """Return True only for current BLE signals that imply the vehicle is nearby."""
    from ..tesla_ble import get_tesla_ble_status_state, tesla_ble_status_entity_ids
    status_state = get_tesla_ble_status_state(hass, prefix)
    if status_state is not None and status_state.state == "on":
        return True
    if hass.states.get(tesla_ble_status_entity_ids(prefix)[1]) is not None:
        return False
    return _tesla_ble_plugged_in_status(hass, prefix) is True


def _iter_tesla_vehicle_devices(device_registry) -> Iterator[Tuple[Any, str]]:
    """Yield ``(device, vin)`` tuples for every Tesla vehicle in the HA device registry.

    Scans every device, looking for identifiers from one of the
    ``TESLA_INTEGRATIONS`` domains whose ID value is a 17-character non-digit
    VIN. Yields at most once per device — subsequent identifiers are ignored.

    Replaces seven near-identical open-coded scan loops that repeated the
    same ``for device → for identifier → is_tesla_vehicle`` boilerplate.
    Future BLE-style extensions or new Tesla integrations only need to
    change this helper rather than edit every call site.
    """
    for device in iter_device_entries(device_registry):
        for identifier in device.identifiers:
            if len(identifier) >= 2 and identifier[0] in TESLA_INTEGRATIONS:
                id_str = str(identifier[1])
                if len(id_str) == 17 and not id_str.isdigit():
                    yield device, id_str
                    break


def _state_power_w(state: Any) -> Optional[float]:
    """Return a Home Assistant power sensor state as watts."""
    if not state or state.state in ("unavailable", "unknown", "None", None):
        return None

    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None

    unit = str(state.attributes.get("unit_of_measurement", "W")).lower()
    if unit == "kw":
        value *= 1000

    return value


class ChargingPriority(Enum):
    """Priority for charging source selection."""
    SOLAR_ONLY = "solar_only"  # Only charge from solar surplus
    SOLAR_PREFERRED = "solar_preferred"  # Prefer solar, allow offpeak grid
    COST_OPTIMIZED = "cost_optimized"  # Minimize cost (solar > cheap grid > expensive grid)
    TIME_CRITICAL = "time_critical"  # Must reach target by deadline, any source


@dataclass
class SurplusForecast:
    """Hourly solar surplus forecast."""
    hour: str  # ISO format
    solar_kw: float
    load_kw: float
    surplus_kw: float
    confidence: float  # 0-1


@dataclass
class PriceForecast:
    """Hourly electricity price forecast."""
    hour: str  # ISO format
    import_cents: float
    export_cents: float | None
    period: str  # 'offpeak', 'shoulder', 'peak' or provider interval
    end_time: str | None = None


_SHARED_CIRCUIT_FALLBACK_KW_PER_AMP = 0.23


@dataclass(frozen=True)
class _EVPowerReservations:
    """Piecewise-constant simultaneous EV draw indexed by UTC instants."""
    times: tuple[datetime, ...]
    powers_kw: tuple[float, ...]
    # With a shared charger circuit: every other car's planned current in
    # amps, from any source (home battery included), converted with that
    # car's own charger wiring so mixed single and three phase chargers add.
    circuit: Optional["_EVPowerReservations"] = None

    def __bool__(self) -> bool:
        return bool(self.times) or bool(self.circuit)

    def power_at(self, instant: datetime) -> float:
        if instant.tzinfo is None:
            instant = _forecast_instant(instant.isoformat())
        index = bisect_right(self.times, instant) - 1
        return self.powers_kw[index] if index >= 0 else 0.0

@dataclass
class PlannedChargingWindow:
    """A planned charging window."""
    start_time: str  # ISO format
    end_time: str
    source: str  # 'solar_surplus', 'grid_offpeak', 'grid_peak'
    estimated_power_kw: float
    estimated_energy_kwh: float
    price_cents_kwh: float
    reason: str  # 'solar_forecast', 'offpeak_rate', 'target_deadline'


@dataclass
class ChargingPlan:
    """Complete charging plan for a vehicle."""
    vehicle_id: str
    current_soc: int
    target_soc: int
    target_time: Optional[str]  # ISO format
    energy_needed_kwh: float
    battery_capacity_kwh: Optional[float] = None
    effective_battery_capacity_kwh: float = 60.0
    battery_capacity_source: str = CAPACITY_SOURCE_DEFAULT_ESTIMATE

    # Planned windows
    windows: List[PlannedChargingWindow] = field(default_factory=list)

    # Estimates
    estimated_solar_kwh: float = 0.0
    estimated_grid_kwh: float = 0.0
    estimated_cost_cents: float = 0.0
    confidence: float = 0.0  # 0-1, based on forecast reliability

    # Status
    can_meet_target: bool = True
    warning: Optional[str] = None
    priority: Optional[str] = None
    max_grid_price_cents: Optional[float] = None
    # Resolved physical EVSE limits, before sharing supply with the battery.
    charger_power_kw: Optional[float] = None
    charging_power_step_kw: Optional[float] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for API response."""
        return {
            "vehicle_id": self.vehicle_id,
            "current_soc": self.current_soc,
            "target_soc": self.target_soc,
            "target_time": self.target_time,
            "energy_needed_kwh": round(self.energy_needed_kwh, 2),
            "battery_capacity_kwh": self.battery_capacity_kwh,
            "effective_battery_capacity_kwh": round(
                self.effective_battery_capacity_kwh, 2
            ),
            "battery_capacity_source": self.battery_capacity_source,
            "planned_windows": [
                {
                    "start_time": w.start_time,
                    "end_time": w.end_time,
                    "source": w.source,
                    "estimated_power_kw": round(w.estimated_power_kw, 2),
                    "estimated_energy_kwh": round(w.estimated_energy_kwh, 2),
                    "price_cents_kwh": round(w.price_cents_kwh, 1),
                    "reason": w.reason,
                }
                for w in self.windows
            ],
            "estimated_solar_kwh": round(self.estimated_solar_kwh, 2),
            "estimated_grid_kwh": round(self.estimated_grid_kwh, 2),
            "estimated_cost_cents": round(self.estimated_cost_cents, 0),
            "confidence": round(self.confidence, 2),
            "can_meet_target": self.can_meet_target,
            "warning": self.warning,
            "priority": self.priority,
            "max_grid_price_cents": self.max_grid_price_cents,
        }


# ============================================================================
# Module-level helper functions for EV state detection
# ============================================================================

async def get_ev_location(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None,
    *,
    allow_cached: bool = True,
    max_report_age_seconds: Optional[float] = None,
) -> str:
    """
    Get EV location from Home Assistant entities.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_vin: Optional VIN to check specific vehicle. If None, prefers
                     any home vehicle before falling back to the first known
                     vehicle location.

    Returns:
        Location string: "home", "work", "not_home", "unknown", or
        "unavailable" when a VIN-matched tracker exists but has no usable
        state and no cached/local presence can safely resolve it.

    ``allow_cached=False`` never substitutes the remembered last location
    for a missing reading. ``max_report_age_seconds`` treats a VIN-matched
    report older than that (or without a timestamp) as unavailable. Together
    they return only current location evidence, for callers that must not
    act on where the car used to be.
    """
    from ..const import (
        DOMAIN,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
        CONF_OCPP_ENABLED,
    )
    from homeassistant.helpers import entity_registry as er, device_registry as dr

    location = "unknown"
    specific_location_entity_unavailable = False
    exact_location_reports: list[tuple[datetime | None, str]] = []
    exact_home_presence = False

    # Zaptec standalone — charger is at home by definition
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
            _LOGGER.debug("Zaptec standalone configured, assuming location=home")
            return "home"

    # OCPP — charger is at home by definition
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_OCPP_ENABLED):
            _LOGGER.debug("OCPP charger configured, assuming location=home")
            return "home"

    def record_exact_location(state: Any, candidate: str) -> None:
        nonlocal specific_location_entity_unavailable
        reported_at = (
            getattr(state, "last_reported", None)
            or getattr(state, "last_updated", None)
            or getattr(state, "last_changed", None)
        )
        if isinstance(reported_at, datetime):
            if reported_at.tzinfo is None:
                reported_at = reported_at.replace(tzinfo=timezone.utc)
            if reported_at > datetime.now(timezone.utc):
                if candidate == "home":
                    specific_location_entity_unavailable = True
                    return
                reported_at = None
        else:
            reported_at = None
        if max_report_age_seconds is not None and (
            reported_at is None
            or (datetime.now(timezone.utc) - reported_at).total_seconds()
            > max_report_age_seconds
        ):
            specific_location_entity_unavailable = True
            return
        exact_location_reports.append((reported_at, candidate))

    # Method 0: Teslemetry Bluetooth - has real device_tracker with location
    import re
    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if match:
            candidate = match.group(1)
            if len(candidate) == 17 and candidate.isalnum():
                if hass.states.get(f"switch.{candidate}_charge") is not None:
                    # Found Teslemetry BT prefix — check location
                    if vehicle_vin is not None and candidate.upper() != vehicle_vin.upper():
                        continue
                    loc_entity = f"device_tracker.{candidate}_location"
                    loc_state = hass.states.get(loc_entity)
                    if loc_state and loc_state.state not in ("unavailable", "unknown", "None", None):
                        candidate_location = loc_state.state.lower()
                        _LOGGER.debug(f"Teslemetry BT location from {loc_entity}: {candidate_location}")
                        if vehicle_vin is not None:
                            record_exact_location(loc_state, candidate_location)
                        elif candidate_location == "home":
                            return candidate_location
                        elif location == "unknown":
                            location = candidate_location
                    elif vehicle_vin is not None:
                        specific_location_entity_unavailable = True

    # Method 1: Check Tesla Fleet/Teslemetry device_tracker entities
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        # If specific VIN requested, skip other vehicles
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue

        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue

            entity_id = entity.entity_id
            entity_id_lower = entity_id.lower()

            if is_vehicle_location_tracker(entity):
                state = hass.states.get(entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    candidate_location = state.state.lower()
                    _LOGGER.debug(f"Found EV location from {entity_id} (VIN: {device_vin}): {candidate_location}")
                    if vehicle_vin is not None:
                        record_exact_location(state, candidate_location)
                        continue
                    if candidate_location == "home":
                        location = candidate_location
                    elif location == "unknown":
                        location = candidate_location
                    break
                if vehicle_vin is not None:
                    specific_location_entity_unavailable = True

            elif entity_id.startswith("binary_sensor.") and "located_at_home" in entity_id_lower:
                state = hass.states.get(entity_id)
                if state and state.state == "on":
                    if vehicle_vin is not None:
                        exact_home_presence = True
                        continue
                    location = "home"
                    _LOGGER.debug(f"Found EV at home from {entity_id} (VIN: {device_vin})")
                    break

        if vehicle_vin is None and location == "home":
            break

    if exact_location_reports:
        # Registry order does not indicate freshness. When an away report has
        # no timestamp, there is no evidence a competing home report supersedes it.
        untimed_away = next(
            (zone for reported_at, zone in exact_location_reports
             if reported_at is None and zone != "home"),
            None,
        )
        if untimed_away is not None:
            location = untimed_away
        else:
            earliest = datetime.min.replace(tzinfo=timezone.utc)
            _, location = max(
                exact_location_reports,
                key=lambda report: (report[0] or earliest, report[1] != "home"),
            )
    elif exact_home_presence:
        # The positive binary flag is a fallback for missing trackers. A
        # republished flag alone does not supersede explicit geographic away.
        location = "home"

    # Method 2 (fallback): Tesla BLE - only current presence/plug signals imply home.
    # Do not treat the charger switch entity merely existing as presence; HA keeps
    # entities around even when the BLE bridge cannot currently see the car.
    if location == "unknown":
        for prefix in _configured_ble_prefixes(
            config_entry,
            vehicle_vin,
            hass=hass,
        ):
            if _tesla_ble_presence_says_home(hass, prefix):
                location = "home"
                _LOGGER.debug("Tesla BLE %s has current presence/plug signal, assuming location=home", prefix)
                break
    if location == "unknown" and config_entry:
        from ..ha_tesla_ble import at_home, configured_vins, entry_config

        # In Bluetooth range means home. Out of range stays unknown, not away.
        if any(
            at_home(hass, config_entry, vin)
            for vin in ([vehicle_vin] if vehicle_vin
                        else configured_vins(hass, entry_config(config_entry)))
        ):
            location = "home"
            _LOGGER.debug("ha-tesla-ble has the car in Bluetooth range, assuming location=home")

    if location == "unknown":
        from ..sigenergy_backup_stop import unreachable_car_charging

        # Charging at the home charger proves the car is home.
        if await unreachable_car_charging(hass, config_entry, vehicle_vin):
            location = "home"

    # A sleeping car has no location after a restart, but the home's Wall
    # Connector still names the car plugged into it. Never remembered below:
    # once the car unplugs, this must not keep saying it is home.
    connector_presence = False
    if location == "unknown":
        from ..wall_connector_presence import home_wall_connector_reports_vehicle

        if home_wall_connector_reports_vehicle(hass, config_entry, vehicle_vin):
            location = "home"
            connector_presence = True
            _LOGGER.debug("EV is connected to the home Wall Connector, location=home")

    # Location caching: remember last known location per vehicle.
    # When car is asleep, all sensors are unavailable — cache lets us remember where it was.
    # This prevents falsely assuming a car asleep at a shopping centre is plugged in at home.
    domain_data = hass.data.get(DOMAIN)
    if isinstance(domain_data, dict):
        cache = domain_data.setdefault("_ev_location_cache", {})
        cache_key = vehicle_vin or "_default"
        if location == "unknown" and cache_key in cache and allow_cached:
            location = cache[cache_key]
            _LOGGER.debug(f"Using cached last known EV location for {cache_key}: {location}")
        elif location != "unknown" and not connector_presence:
            cache[cache_key] = location

    # A VIN-matched tracker that exists but currently has no usable state is
    # materially different from a setup with no location provider.  After an
    # integration/HA reload the in-memory cache can be empty while the tracker
    # is briefly unavailable; treating that as permissive ``unknown`` lets an
    # automated Tesla path wake and start a car whose last provider location
    # was away.  Preserve compatibility for installations with no tracker, but
    # fail closed at the existing non-home command gates until this known
    # tracker reports again (or a paired BLE source proves local presence).
    if (
        location == "unknown"
        and vehicle_vin is not None
        and specific_location_entity_unavailable
    ):
        location = "unavailable"
        _LOGGER.debug(
            "VIN-matched EV location entity is unavailable for %s; "
            "keeping automated charging outside command scope",
            vehicle_vin,
        )

    return location


async def discover_all_tesla_vehicles(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry"
) -> List[Dict[str, Any]]:
    """
    Discover all Tesla vehicles registered in Home Assistant.

    Searches the device registry for devices from known Tesla integrations
    and returns a list of all discovered vehicles with their VINs.

    For users whose cars are only reachable via ESPHome Tesla BLE (no Fleet
    API / Teslemetry / Tessie integration present), this also discovers
    vehicles from the configured ``tesla_ble_entity_prefix`` setting. A BLE
    vehicle is reported whenever either its optional ESPHome node ``Status``
    entity or its Tesla ``BLE Status`` entity exists in Home Assistant — the
    same compatibility rule that ``EVVehiclesView`` uses for the mobile app.
    The returned ``vin`` for a BLE vehicle is ``ble_{prefix}``, which
    downstream helpers (``_resolve_vehicle_vin``, ``is_ev_plugged_in``,
    ``get_ev_battery_level``, ``get_ev_location``) already handle via their
    existing ``startswith("ble_")`` branches. In ``Both`` mode, an explicitly
    or unambiguously paired BLE bridge is represented by its Fleet vehicle
    instead of a duplicate BLE row.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry

    Returns:
        List of dicts with these keys (extra keys are safe to add in future —
        callers read by key and ignore unknown fields):
            - ``vin`` (str): 17-char VIN for Fleet API vehicles, or
              ``"ble_{prefix}"`` for BLE-only vehicles
            - ``name`` (str): display name
            - ``device_id`` (str): HA device registry ID, or ``"ble_{prefix}"``
              for BLE vehicles (no device registry entry exists for those)
            - ``device`` (DeviceEntry | None): HA device registry entry when
              available; ``None`` for BLE vehicles. Used by ``EVVehiclesView``
              to scan entities belonging to the device without a second lookup.
            - ``source`` (str): ``"fleet_api"``, ``"ha_tesla_ble"`` or
              ``"tesla_ble"``
            - ``ble_prefix`` (str | None): BLE entity prefix for BLE vehicles,
              ``None`` for Fleet API vehicles
    """
    from homeassistant.helpers import device_registry as dr
    from ..const import (
        CONF_EV_PROVIDER,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        EV_PROVIDER_BOTH,
        EV_PROVIDER_FLEET_API,
        EV_PROVIDER_TESLA_BLE,
    )
    from ..tesla_ble import get_tesla_ble_status_state, tesla_ble_status_entity_ids

    device_registry = dr.async_get(hass)
    vehicles: List[Dict[str, Any]] = []
    opts = {**config_entry.data, **config_entry.options} if config_entry else {}
    ev_provider = opts.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)

    # Method 1 — HA device registry scan for Fleet API / Teslemetry / Tessie /
    # Tesla Custom / legacy Tesla integration devices. Each such device
    # publishes an identifier tuple ``(<integration>, <VIN>)``.
    # Ignore lingering Fleet registry rows in BLE-only mode. Those rows are not
    # controllable by the configured provider and must not become phantom
    # Smart Schedule loadpoints.
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # A car registered by two Tesla integrations at once -- Fleet API and
        # Teslemetry side by side, say -- has one device row per integration
        # but only one VIN. The VIN is the car, so collapse the rows: yielding
        # both made a two-car household report three vehicles, and the
        # duplicate became a phantom Smart Schedule loadpoint. Every row's
        # device id is kept in ``device_ids`` so entity scans still see what
        # each integration contributes.
        by_vin: Dict[str, Dict[str, Any]] = {}
        for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
            merged = by_vin.get(device_vin)
            if merged is not None:
                merged["device_ids"].append(device.id)
                _LOGGER.debug(
                    f"Tesla vehicle {device_vin} is also registered as device "
                    f"{device.id}; merged into the existing vehicle"
                )
                continue
            by_vin[device_vin] = {
                "vin": device_vin,
                "name": device.name or device.name_by_user or device_vin,
                "device_id": device.id,
                "device": device,
                "device_ids": [device.id],
                "source": "fleet_api",
                "ble_prefix": None,
            }
            _LOGGER.debug(
                f"Discovered Tesla vehicle: {device.name} (VIN: {device_vin})"
            )
        from ..tesla_vehicle_capacity import detected_identity

        for vehicle in by_vin.values():
            found = detected_identity(hass, vehicle["vin"])
            if found.get("vehicle_trim"):
                vehicle["model"] = found["vehicle_model"]
                vehicle["trim"] = found["vehicle_trim"]
            if found.get("provider_battery_capacity_kwh") is not None:
                vehicle["provider_battery_capacity_kwh"] = found[
                    "provider_battery_capacity_kwh"
                ]
        vehicles.extend(by_vin.values())

    # Method 1b: cars in the ha-tesla-ble integration, which knows the VIN.
    # A car another integration already listed keeps that row.
    from ..ha_tesla_ble import configured_vins, read_vehicle, resolve_vehicle

    listed_vins = {str(vehicle["vin"]).upper() for vehicle in vehicles}
    for ble_vin in configured_vins(hass, opts):
        ble_vehicle = resolve_vehicle(hass, ble_vin)
        if ble_vin in listed_vins or ble_vehicle is None:
            continue
        ble_device = device_registry.async_get(ble_vehicle.device_id)
        ble_reading = read_vehicle(hass, ble_vehicle)
        vehicles.append({
            "vin": ble_vin,
            "name": (
                getattr(ble_device, "name_by_user", None)
                or getattr(ble_device, "name", None)
                or (ble_reading.name if ble_reading is not None else ble_vin)
            ),
            "device_id": ble_vehicle.device_id,
            "device": ble_device,
            "device_ids": [ble_vehicle.device_id],
            "source": "ha_tesla_ble",
            "ble_prefix": None,
        })

    # Method 2 — ESPHome Tesla BLE fallback. BLE-only setups don't register a
    # Tesla-domain device in the HA registry (the ESPHome bridge registers under
    # the "esphome" domain with no VIN identifier), so Method 1 never surfaces
    # them. Discover each configured prefix with either the optional ESPHome
    # node-status entity or the Tesla component's BLE connection-status entity.
    # Gated on ``ev_provider`` so fleet_api-only users never see spurious BLE
    # vehicles from unrelated ESPHome devices that happen to match the default
    # prefix.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        ble_prefixes = resolve_ble_prefixes(hass, opts)
        fleet_vins = [vehicle["vin"] for vehicle in vehicles]
        paired_prefixes = (
            {
                prefix
                for fleet_vin in fleet_vins
                if (
                    prefix := vehicle_ble_prefix(
                        opts,
                        fleet_vin,
                        fleet_vins,
                        ble_prefixes,
                    )
                )
            }
            if ev_provider == EV_PROVIDER_BOTH
            else set()
        )
        existing_vins = {v["vin"] for v in vehicles}
        for prefix in ble_prefixes:
            if prefix in paired_prefixes:
                continue
            ble_vin = f"ble_{prefix}"
            if ble_vin in existing_vins:
                continue  # already reported (shouldn't happen, but defensive)
            if get_tesla_ble_status_state(hass, prefix) is None:
                node_status, connection_status = tesla_ble_status_entity_ids(prefix)
                _LOGGER.debug(
                    f"Tesla BLE discovery: skipping prefix '{prefix}' — "
                    f"none of {node_status}, {connection_status} or "
                    f"binary_sensor.{prefix}_present found"
                )
                continue
            display_name = f"Tesla BLE ({prefix})"
            vehicles.append({
                "vin": ble_vin,
                "name": display_name,
                "device_id": ble_vin,
                "device": None,
                "source": "tesla_ble",
                "ble_prefix": prefix,
            })
            _LOGGER.debug(f"Discovered Tesla BLE vehicle: {display_name}")

    _LOGGER.debug(f"Discovered {len(vehicles)} Tesla vehicle(s)")
    return vehicles


def _ha_tesla_ble_plugged_in(hass, config_entry, vehicle_vin: str) -> Optional[bool]:
    """Return the plug state from ha-tesla-ble, or None when it cannot say.

    A car in range that has not reported charging since Home Assistant started
    is most likely asleep. With no other source it counts as plugged in, like a
    sleeping cloud car: missing a charge window is worse than one refused start.
    """
    from ..ha_tesla_ble import at_home, entry_reading, plugged_in
    from .ha_tesla_ble_commands import is_sole_route

    if not config_entry:
        return None
    plugged = plugged_in(hass, config_entry, vehicle_vin)
    if (plugged is None and is_sole_route(config_entry)
            and at_home(hass, config_entry, vehicle_vin)):
        reading = entry_reading(hass, config_entry, vehicle_vin)
        if reading is None or not reading.state_key:
            return True
    return plugged


async def is_ev_plugged_in(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None
) -> bool:
    """
    Check if EV is plugged in from Home Assistant entities.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_vin: Optional VIN to check specific vehicle. If None, returns
                     True if any vehicle is plugged in (backward compatible).

    Returns:
        True if plugged in, False otherwise
    """
    from ..const import (
        DOMAIN,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
        CONF_OCPP_ENABLED,
        CONF_GENERIC_CHARGER_ENABLED,
        CONF_GENERIC_CHARGER_STATUS_ENTITY,
        CONF_SIGENERGY_CHARGER_ENABLED,
    )
    from homeassistant.helpers import entity_registry as er, device_registry as dr

    # Sigenergy EVAC/EVDC exposes its own Modbus connection state. Check it
    # before OCPP/generic paths, because those can return False early when both
    # charger integrations are configured during migration/testing.
    if config_entry and vehicle_vin in (None, "sigenergy_charger"):
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
            plugged = await _read_sigenergy_charger_plugged_state(config_entry, hass)
            if plugged is True or (vehicle_vin == "sigenergy_charger" and plugged is not None):
                return plugged

    # Zaptec standalone — check cached state first
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
            entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
            zaptec_cached = entry_data.get("zaptec_cached_state")
            if zaptec_cached:
                mode = zaptec_cached.get("charger_operation_mode", "")
                power_w = zaptec_cached.get("total_charge_power_w", 0)
                cable_locked = zaptec_cached.get("cable_locked", False)
                plugged = mode in (
                    "charging", "connected_waiting", "charging_paused", "connected_finished",
                ) or power_w > 50 or cable_locked
                _LOGGER.debug("Zaptec plugged_in check: mode=%s, power=%sW, cable_locked=%s → %s",
                              mode, power_w, cable_locked, plugged)
                return plugged

    # OCPP — check charge point status
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_OCPP_ENABLED):
            entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
            ocpp_server = entry_data.get("ocpp_server")
            if ocpp_server and hasattr(ocpp_server, 'charge_points'):
                for cp_id, cp in ocpp_server.charge_points.items():
                    # A charge point with an active transaction means vehicle is plugged in
                    if hasattr(cp, 'active_transaction') and cp.active_transaction:
                        _LOGGER.debug(f"OCPP charge point {cp_id} has active transaction → plugged in")
                        return True
                    # Also check connector status if available
                    status = getattr(cp, 'status', '').lower()
                    if status in ('preparing', 'charging', 'suspendedev', 'suspendedevse', 'finishing'):
                        _LOGGER.debug(f"OCPP charge point {cp_id} status={status} → plugged in")
                        return True
                _LOGGER.debug("OCPP server found but no charge point has vehicle connected")
                return False

            # No built-in OCPP server — fall back to HACS lbbrhzn/ocpp entities.
            # The connector-level status sensor is the most reliable indicator.
            OCPP_CAR_PRESENT = {'preparing', 'charging', 'suspendedev', 'suspendedevse', 'finishing'}
            for state in hass.states.async_all():
                eid = state.entity_id
                if not (eid.startswith("sensor.") and eid.endswith("_status_connector")):
                    continue
                if state.state in ("unavailable", "unknown"):
                    continue
                # Only consider entities from the ocpp platform
                try:
                    from homeassistant.helpers.entity_registry import async_get as _er_get
                    _er = _er_get(hass)
                    _entry = _er.async_get(eid)
                    if _entry and _entry.platform != "ocpp":
                        continue
                except Exception:
                    pass
                if state.state.lower() in OCPP_CAR_PRESENT:
                    _LOGGER.debug("HACS OCPP: %s=%s → car plugged in", eid, state.state)
                    return True
            _LOGGER.debug("HACS OCPP: no connector shows car present")
            return False

    # Generic charger — check connector status sensor
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_GENERIC_CHARGER_ENABLED):
            status_entity = opts.get(CONF_GENERIC_CHARGER_STATUS_ENTITY, "")
            if not status_entity:
                _LOGGER.debug("Generic charger has no status entity configured, skipping plug detection")
                return True

            if status_entity:
                state = hass.states.get(status_entity)
                if state:
                    status = state.state.lower()
                    if status_entity.startswith("binary_sensor."):
                        # Binary sensors: "on" = vehicle connected
                        plugged = status == "on"
                    else:
                        # OCPP/charger status sensors
                        plugged = status in (
                            "charging", "preparing", "suspended_evse",
                            "suspended_ev", "finishing",
                        )
                        # Charger-level entities can show "available" even when a car is
                        # connected — fall back to connector-level entities before declaring unplugged.
                        if not plugged and status in (
                            "available",
                            "disconnected",
                            "not_plugged_in",
                            "unplugged",
                        ):
                            _OCPP_CAR_PRESENT = {"preparing", "charging", "suspendedev", "suspendedevse", "finishing"}
                            for s in hass.states.async_all():
                                if (s.entity_id.startswith("sensor.") and s.entity_id.endswith("_status_connector")
                                        and s.state not in ("unavailable", "unknown")
                                        and s.state.lower() in _OCPP_CAR_PRESENT):
                                    _LOGGER.debug(
                                        "Generic charger: %s=%s but %s=%s → car present",
                                        status_entity, state.state, s.entity_id, s.state,
                                    )
                                    plugged = True
                                    break
                        elif not plugged:
                            _LOGGER.debug(
                                "Generic charger status %s=%s is not a known unplugged state, treating as ready",
                                status_entity,
                                state.state,
                            )
                            plugged = True
                    _LOGGER.debug(
                        "Generic charger plugged_in check: %s state=%s → %s",
                        status_entity, state.state, plugged,
                    )
                    return plugged
                else:
                    _LOGGER.debug(
                        "Generic charger status entity %s not found, skipping plug detection",
                        status_entity,
                    )
                    return True

    # A physical Tesla VIN can have a specifically paired ESPHome BLE bridge
    # in BOTH mode. Prefer that direct local cable signal for this exact VIN
    # before consulting a stale/asleep Fleet row. If BLE cannot determine the
    # state (for example the bridge is unavailable), continue to Fleet/
    # Teslemetry below. Identity-safe mapping returns no prefix for ambiguous
    # multi-vehicle configurations, so another car's BLE state is never used.
    if vehicle_vin and not vehicle_vin.startswith("ble_"):
        from .actions import _fresh_wall_connector_unplugged_at

        if _fresh_wall_connector_unplugged_at(hass, config_entry, vehicle_vin) is not None:
            return False
        for prefix in _configured_ble_prefixes(
            config_entry,
            vehicle_vin,
            hass=hass,
        ):
            plugged = _tesla_ble_plugged_in_status(hass, prefix)
            if plugged is not None:
                _LOGGER.debug(
                    "Tesla %s plug state from paired BLE %s: %s",
                    vehicle_vin[:8],
                    prefix,
                    plugged,
                )
                return plugged
        plugged = _ha_tesla_ble_plugged_in(hass, config_entry, vehicle_vin)
        if plugged is not None:
            return plugged

    # Method 0: Teslemetry Bluetooth — check sensor.*_charging_state
    import re as _re
    for state in hass.states.async_all():
        match = _re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if match:
            candidate = match.group(1)
            if len(candidate) == 17 and candidate.isalnum():
                if hass.states.get(f"switch.{candidate}_charge") is not None:
                    if vehicle_vin is not None and candidate.upper() != vehicle_vin.upper():
                        continue
                    cs = hass.states.get(f"sensor.{candidate}_charging_state")
                    if cs and cs.state not in ("unavailable", "unknown", "Disconnected", "None", None):
                        _LOGGER.debug(f"Teslemetry BT: vehicle plugged in (state={cs.state})")
                        return True

    # Method 1: Check Tesla Fleet/Teslemetry entities
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        # If specific VIN requested, skip other vehicles
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue

        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue

            entity_id = entity.entity_id
            entity_id_lower = entity_id.lower()

            if entity_id.startswith("binary_sensor.") and "charge_cable" in entity_id_lower:
                state = hass.states.get(entity_id)
                if state:
                    if state.state in ("unavailable", "unknown"):
                        # Car likely asleep — check location to determine if still plugged in
                        location = await get_ev_location(hass, config_entry, device_vin)
                        if location == "home":
                            _LOGGER.debug(f"Charge cable {entity_id} is {state.state} but car is home, treating as plugged in")
                            return True
                        elif location == "unknown":
                            # Both cable AND location unknown, no cached location either.
                            # Car fully asleep with no prior location data (e.g. first boot).
                            # Assume plugged in — missing a charge window is worse than a no-op.
                            _LOGGER.debug(
                                f"Charge cable {entity_id} is {state.state} and location unknown "
                                f"(car asleep, no cached location), assuming still plugged in"
                            )
                            return True
                        else:
                            # Cached or live location says car is away from home
                            _LOGGER.debug(
                                f"Charge cable {entity_id} is {state.state} and car at {location}, "
                                f"treating as unplugged"
                            )
                            if vehicle_vin is not None:
                                return False
                            continue
                    is_plugged = state.state == "on"
                    _LOGGER.debug(f"Found plugged in state from {entity_id} (VIN: {device_vin}): {is_plugged}")
                    if is_plugged or vehicle_vin is not None:
                        return is_plugged
                    continue

            elif entity_id.startswith("sensor.") and "_charging" in entity_id_lower and "charging_" not in entity_id_lower:
                state = hass.states.get(entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    if state.state.lower() in ("charging", "complete", "stopped"):
                        _LOGGER.debug(f"EV plugged in (charging state: {state.state}, VIN: {device_vin})")
                        return True

    # Method 2 (fallback): Tesla BLE
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        ble_prefix = vehicle_vin[4:]
        plugged = _tesla_ble_plugged_in_status(hass, ble_prefix)
        if plugged is not None:
            return plugged
        _LOGGER.debug("Tesla BLE %s: could not determine plug status", ble_prefix)
        from ..sigenergy_backup_stop import unreachable_car_charging

        return await unreachable_car_charging(hass, config_entry, vehicle_vin)

    if vehicle_vin is None:
        # No specific vehicle — check ALL configured BLE prefixes.  In a
        # dual-car BLE setup (ble_car1,ble_car2) the old code silently used
        # only the first prefix, so if car1 was away and car2 plugged in at
        # home, this returned False incorrectly. Treat any-prefix-plugged-in
        # as "some vehicle is plugged in" for the no-VIN backward-compat path.
        for prefix in _configured_ble_prefixes(config_entry, None, hass=hass):
            if _tesla_ble_plugged_in_status(hass, prefix) is True:
                return True
        if config_entry:
            from ..ha_tesla_ble import configured_vins, entry_config

            if any(
                _ha_tesla_ble_plugged_in(hass, config_entry, vin) is True
                for vin in configured_vins(hass, entry_config(config_entry))
            ):
                return True

    from ..sigenergy_backup_stop import unreachable_car_charging

    return await unreachable_car_charging(hass, config_entry, vehicle_vin)


# A charging reading older than this cannot overrule an unplugged/away one.
CONTRADICTING_CHARGE_MAX_AGE_SECONDS = 5 * 60

# Last time each (vehicle, reading) contradiction was logged, so a stuck
# reading is reported every 30 min instead of every evaluation.
_CONTRADICTED_READING_LOGGED: dict[tuple[str, str], float] = {}


async def _unknown_reading_contradicted(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str],
    is_charging: bool,
    *,
    location: Optional[str] = None,
) -> bool:
    """Phase 2: whether a charge already running overrules a plug/away reading.

    "Not plugged in" is often an offline bridge or unavailable entity, and an
    unavailable tracker is not "away". While this mode is charging the car, a
    car seen actively charging overrules those readings. A definite away
    location (e.g. not_home) is never overruled, and starts are unaffected.
    """
    if not is_charging:
        return False
    if location is not None and location != "unavailable":
        return False
    try:
        from .actions import _fresh_wall_connector_unplugged_at

        if location is None and _fresh_wall_connector_unplugged_at(
            hass, config_entry, vehicle_vin,
        ) is not None:
            # A fresh Wall Connector disconnect is a confirmed unplug.
            return False
        charging = await is_ev_actively_charging(
            hass, config_entry, vehicle_vin=vehicle_vin,
            max_age_s=CONTRADICTING_CHARGE_MAX_AGE_SECONDS,
        ) is True
    except Exception as err:  # evidence only; never blocks the normal path
        _LOGGER.debug("Charging probe failed for %s: %s", vehicle_vin, err)
        return False
    if charging:
        what = "location unavailable" if location else "not plugged in"
        key = (vehicle_vin or "", what)
        now = time.monotonic()
        if now - _CONTRADICTED_READING_LOGGED.get(key, -1e9) >= 1800:
            _CONTRADICTED_READING_LOGGED[key] = now
            _LOGGER.info(
                "%s reads as %s but is charging; keeping the running charge",
                vehicle_vin or "EV",
                what,
            )
    return charging


async def is_ev_actively_charging(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None,
    *,
    max_age_s: Optional[float] = None,
) -> bool:
    """Probe upstream charger/vehicle state to detect actual charge draw.

    Tesla starts charging on plug-in by default — when that happens without
    PowerSync issuing a start, the planner's per-vehicle `is_charging` flag
    stays False and the stop branch never fires. The same gap appears after
    an integration reload, which wipes the in-memory flag while the vehicle
    keeps charging. This helper queries Teslemetry BT, Tesla Fleet, and BLE
    entities directly so the stop branch can act on physical reality rather
    than PowerSync's bookkeeping.
    """
    from ..const import (
        CONF_EV_PROVIDER,
        EV_PROVIDER_BOTH,
    )
    from homeassistant.helpers import entity_registry as er, device_registry as dr
    from .loadpoint_status import charging_state_plugged_status
    import re as _re

    def _fresh(state_obj) -> bool:
        """With ``max_age_s``, only states HA heard about recently count."""
        if state_obj is None:
            return False
        if max_age_s is None:
            return True
        stamp = getattr(state_obj, "last_reported", None) or getattr(state_obj, "last_updated", None)
        if not isinstance(stamp, datetime):
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (dt_util.utcnow() - stamp).total_seconds() <= max_age_s

    # Method 0: Teslemetry Bluetooth — sensor.{prefix}_charging_state
    for state in hass.states.async_all():
        match = _re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if not match:
            continue
        candidate = match.group(1)
        if len(candidate) != 17 or not candidate.isalnum():
            continue
        if hass.states.get(f"switch.{candidate}_charge") is None:
            continue
        if vehicle_vin is not None and candidate.upper() != vehicle_vin.upper():
            continue
        if not _fresh(state):
            continue
        if state.state and state.state.lower() == "charging":
            return True
        charge_state_known = charging_state_plugged_status(state.state) is not None
        for suffix in ("_charger_power", "_charge_power"):
            power_state = hass.states.get(f"sensor.{candidate}{suffix}")
            power_w = _state_power_w(power_state) if _fresh(power_state) else None
            if power_w is not None and power_w > 100 and (
                not charge_state_known
                or power_w >= MIN_CHARGING_POWER_KW * 1000
            ):
                _LOGGER.debug(
                    "EV active charging inferred from %s=%sW",
                    power_state.entity_id,
                    power_w,
                )
                return True

    # Method 1: Tesla Fleet/Teslemetry — sensor.{vehicle}_charging == "Charging"
    # (binary_sensor.*_charger is plug-state, not charge-state, so we ignore it)
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue
        charge_state_known = False
        charging_state_active = False
        maximum_power_w = 0.0
        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue
            eid = entity.entity_id
            eid_lower = eid.lower()
            if (
                eid.startswith("sensor.")
                and "_charging" in eid_lower
                and "charging_" not in eid_lower
            ):
                s = hass.states.get(eid)
                if s and _fresh(s) and charging_state_plugged_status(s.state) is not None:
                    charge_state_known = True
                    if s.state.lower() == "charging":
                        charging_state_active = True
            if (
                eid.startswith("sensor.")
                and (
                    "charger_power" in eid_lower
                    or "charge_power" in eid_lower
                    or "charging_power" in eid_lower
                )
            ):
                s = hass.states.get(eid)
                power_w = _state_power_w(s) if _fresh(s) else None
                if power_w is not None and power_w > 100:
                    maximum_power_w = max(maximum_power_w, power_w)
        if charging_state_active:
            return True
        if maximum_power_w > 100 and (
            not charge_state_known
            or maximum_power_w >= MIN_CHARGING_POWER_KW * 1000
        ):
            _LOGGER.debug(
                "EV active charging inferred from Tesla device power=%sW",
                maximum_power_w,
            )
            return True

    # Method 2: Tesla BLE — switch.{prefix}_charger state
    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        # An explicit BLE loadpoint must probe that exact bridge only.
        ble_prefixes = [vehicle_vin[4:]]
    elif vehicle_vin:
        # A real Fleet VIN can use a BLE fallback only when the configured
        # provider is BOTH, or BLE-only with an explicit VIN mapping, and then
        # only through an identity-safe VIN/prefix association. Fleet-only (or an unknown VIN) must not probe stale
        # BLE switches belonging to another vehicle.
        ble_prefixes = (
            _configured_ble_prefixes(config_entry, vehicle_vin, hass=hass)
            if (
                config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
                and len(vehicle_vin) == 17
                and vehicle_vin.isalnum()
            )
            or ble_only_mapped_prefix(config, vehicle_vin)
            else []
        )
    else:
        # Preserve anonymous backward compatibility: any configured BLE
        # vehicle may satisfy the aggregate probe.
        ble_prefixes = _configured_ble_prefixes(config_entry, None, hass=hass)
    for prefix in ble_prefixes:
        s = hass.states.get(f"switch.{prefix}_charger")
        if s and _fresh(s) and s.state == "on":
            return True
        for suffix in ("_charge_power", "_charger_power"):
            power_state = hass.states.get(f"sensor.{prefix}{suffix}")
            power_w = _state_power_w(power_state) if _fresh(power_state) else None
            if power_w is not None and power_w > 100:
                _LOGGER.debug(
                    "EV active charging inferred from %s=%sW",
                    power_state.entity_id,
                    power_w,
                )
                return True

    from ..ha_tesla_ble import charging_now

    if charging_now(hass, config_entry, vehicle_vin, max_age=max_age_s):
        return True

    from ..sigenergy_backup_stop import unreachable_car_charging

    return await unreachable_car_charging(hass, config_entry, vehicle_vin)


async def get_ev_battery_level(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None
) -> Optional[float]:
    """
    Get EV battery level (SOC) from Home Assistant entities.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_vin: Optional VIN to check specific vehicle

    Returns:
        Battery level as percentage (0-100), or None if not found
    """
    from ..const import (
        DOMAIN,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        CONF_GENERIC_CHARGER_ENABLED,
    )
    from .generic_charger_soc import ev_soc_from_state, resolve_generic_charger_soc
    from homeassistant.helpers import entity_registry as er, device_registry as dr

    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if str(vehicle_vin or "").startswith("ocpp_") or (
            vehicle_vin in (None, "_default", "ev")
            and _configured_charger_type(opts) == "ocpp"
        ):
            from .generic_charger_soc import resolve_ocpp_charger_soc
            return resolve_ocpp_charger_soc(hass, config_entry, vehicle_vin)
        level = _sigenergy_charger_soc(hass, config_entry, vehicle_vin)
        if level is not None:
            return level

    # Generic charger — check configured SoC sensor
    if config_entry and vehicle_vin in (None, "_default", "generic_ev", "ev"):
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_GENERIC_CHARGER_ENABLED):
            level = resolve_generic_charger_soc(hass, opts)
            from .shared_generic_charger import context_for_options
            if context_for_options(hass, opts) is not None:
                return level
            if level is not None:
                _LOGGER.debug("Generic charger SoC resolved: %.1f%%", level)
                return level

    # Method 1: Tesla BLE
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        # Vehicle-specific BLE — extract prefix from BLE identifier. ESPHome
        # bridges publish ``_battery`` (or legacy ``_charge_level``); keep the
        # older ``_battery_level`` name as a fallback.
        ble_prefix = vehicle_vin[4:]
        level = ev_soc_from_state(get_tesla_ble_battery_state(hass, ble_prefix))
        if level is not None:
            return level
        ble_battery_entity = f"sensor.{ble_prefix}_battery_level"
        ble_state = hass.states.get(ble_battery_entity)
        return ev_soc_from_state(ble_state)

    if vehicle_vin is None:
        config = dict(config_entry.options) if config_entry else {}
        raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
        # Scan ALL configured BLE prefixes rather than only the first. Return
        # the first prefix that has a valid reading. In a dual-car BLE setup
        # with no explicit vehicle_vin, this no longer silently reports only
        # the first car's SOC.
        for prefix in (p.strip() for p in raw_prefix.split(",") if p.strip()):
            ble_battery_entity = f"sensor.{prefix}_battery_level"
            ble_state = hass.states.get(ble_battery_entity)
            level = ev_soc_from_state(ble_state)
            if level is not None:
                return level

    from ..ha_tesla_ble import REPORT_MAX_AGE_SECONDS, battery_level

    level = battery_level(hass, config_entry, vehicle_vin, max_age=REPORT_MAX_AGE_SECONDS)
    if level is not None:
        return level

    # Method 2: Check Tesla Fleet/Teslemetry entities
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        # If specific VIN requested, skip other vehicles
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue

        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue

            entity_id = entity.entity_id
            entity_id_lower = entity_id.lower()

            # Look for battery level sensor
            if entity_id.startswith("sensor.") and (
                "battery_level" in entity_id_lower or
                "battery" in entity_id_lower and "level" in entity_id_lower or
                "state_of_charge" in entity_id_lower or
                "_soc" in entity_id_lower
            ):
                state = hass.states.get(entity_id)
                level = ev_soc_from_state(state)
                if level is not None:
                    _LOGGER.debug("Found EV battery level from %s (VIN: %s): %s%%", entity_id, device_vin, level)
                    return level

    try:
        level = _paired_ble_vehicle_soc(hass, config_entry, vehicle_vin)
    except Exception as err:
        _LOGGER.debug("Error reading paired Tesla BLE battery level: %s", err)
        level = None
    # A sleeping car keeps its last level, so an old reading is still useful.
    return level if level is not None else battery_level(hass, config_entry, vehicle_vin)


class LoadProfileEstimator:
    """Estimates household load based on historical patterns."""

    # Default load profile (kW) by hour for weekday
    DEFAULT_WEEKDAY_PROFILE = [
        0.4, 0.3, 0.3, 0.3, 0.3, 0.4,  # 00:00-05:59 (night, low)
        0.8, 1.2, 1.0, 0.6, 0.5, 0.5,  # 06:00-11:59 (morning peak, then low)
        0.5, 0.5, 0.6, 0.7, 0.8, 1.5,  # 12:00-17:59 (afternoon, evening peak starts)
        2.0, 1.8, 1.2, 0.8, 0.6, 0.5,  # 18:00-23:59 (evening peak, then declining)
    ]

    # Weekend profile (slightly different pattern)
    DEFAULT_WEEKEND_PROFILE = [
        0.4, 0.3, 0.3, 0.3, 0.3, 0.3,  # 00:00-05:59 (night)
        0.5, 0.7, 1.0, 1.2, 1.0, 0.8,  # 06:00-11:59 (later wake, higher morning)
        0.7, 0.6, 0.6, 0.7, 0.8, 1.2,  # 12:00-17:59 (more activity)
        1.5, 1.4, 1.0, 0.8, 0.6, 0.5,  # 18:00-23:59 (earlier evening decline)
    ]

    def __init__(self, hass, config_entry=None):
        """Initialize the estimator.

        Args:
            hass: Home Assistant instance
        """
        self.hass = hass
        self.config_entry = config_entry
        self._load_history: Dict[str, List[float]] = {}
        self._last_history_update: Optional[datetime] = None

    async def get_typical_load_profile(self, day_type: str = "weekday") -> List[float]:
        """
        Get 24-hour load profile in kW based on historical data.

        Args:
            day_type: "weekday" or "weekend"

        Returns:
            List of 24 hourly load values in kW
        """
        # Try to get from history first
        if self._load_history.get(day_type):
            return self._load_history[day_type]

        # Fall back to defaults
        if day_type == "weekend":
            return self.DEFAULT_WEEKEND_PROFILE.copy()
        return self.DEFAULT_WEEKDAY_PROFILE.copy()

    async def update_from_history(self, days: int = 14) -> None:
        """
        Update load profiles from Home Assistant history.

        Args:
            days: Number of days of history to analyze
        """
        try:
            # Check if we've updated recently
            if self._last_history_update:
                if (datetime.now() - self._last_history_update).total_seconds() < 3600:
                    return  # Updated within last hour

            sensor_ids = self.hass.states.async_entity_ids("sensor")
            home_id = "sensor.power_sync_home_load"
            if self.config_entry is not None:
                from homeassistant.helpers import entity_registry as er

                registry = er.async_get(self.hass)
                lookup = getattr(registry, "async_get_entity_id", None)
                if callable(lookup):
                    home_id = lookup("sensor", DOMAIN, f"{self.config_entry.entry_id}_home_load")
            candidates = [home_id] if home_id in sensor_ids else []
            fallback = next(
                (entity_id for entity_id in sensor_ids
                 if "load_power" in entity_id.lower() or "home_power" in entity_id.lower()),
                None,
            )
            if fallback and fallback not in candidates:
                candidates.append(fallback)
            if not candidates:
                _LOGGER.debug("No load power entity found for profile estimation")
                return

            # Query history
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.history import get_significant_states

            start_time = datetime.now() - timedelta(days=days)
            end_time = datetime.now()

            recorder = get_instance(self.hass)
            if not recorder:
                return

            # Get historical states
            history = await recorder.async_add_executor_job(
                get_significant_states,
                self.hass,
                start_time,
                end_time,
                candidates,
            )

            # Prefer this entry's EV-exclusive Home Load, including renamed
            # entities. Retain the legacy raw source if Recorder has no usable
            # observations for the preferred sensor.
            load_entity = next(
                (entity_id for entity_id in candidates
                 if any(_state_power_w(row) is not None for row in (history or {}).get(entity_id, ()))),
                None,
            )
            if load_entity is None:
                return

            # Group by hour and day type
            weekday_hours: Dict[int, List[float]] = {h: [] for h in range(24)}
            weekend_hours: Dict[int, List[float]] = {h: [] for h in range(24)}

            for state in history[load_entity]:
                if state.state in ("unknown", "unavailable"):
                    continue
                try:
                    power_w = _state_power_w(state)
                    if power_w is None:
                        continue
                    power_kw = power_w / 1000
                    local_last_updated = dt_util.as_local(state.last_updated)
                    hour = local_last_updated.hour
                    is_weekend = local_last_updated.weekday() >= 5

                    if is_weekend:
                        weekend_hours[hour].append(power_kw)
                    else:
                        weekday_hours[hour].append(power_kw)
                except (ValueError, TypeError):
                    continue

            # Calculate median for each hour
            weekday_profile = []
            weekend_profile = []

            for hour in range(24):
                if weekday_hours[hour]:
                    weekday_profile.append(statistics.median(weekday_hours[hour]))
                else:
                    weekday_profile.append(self.DEFAULT_WEEKDAY_PROFILE[hour])

                if weekend_hours[hour]:
                    weekend_profile.append(statistics.median(weekend_hours[hour]))
                else:
                    weekend_profile.append(self.DEFAULT_WEEKEND_PROFILE[hour])

            self._load_history["weekday"] = weekday_profile
            self._load_history["weekend"] = weekend_profile
            self._last_history_update = datetime.now()

            _LOGGER.info(f"Updated load profiles from {days} days of history")

        except Exception as e:
            _LOGGER.debug(f"Could not update load profiles from history: {e}")

    def estimate_load_at_hour(self, target_hour: datetime) -> Tuple[float, float]:
        """
        Estimate load at a specific hour.

        Args:
            target_hour: The datetime to estimate for

        Returns:
            Tuple of (estimated_load_kw, confidence)
        """
        is_weekend = target_hour.weekday() >= 5
        day_type = "weekend" if is_weekend else "weekday"
        hour = target_hour.hour

        if day_type in self._load_history:
            profile = self._load_history[day_type]
            confidence = 0.8  # Higher confidence with historical data
        else:
            profile = self.DEFAULT_WEEKEND_PROFILE if is_weekend else self.DEFAULT_WEEKDAY_PROFILE
            confidence = 0.5  # Lower confidence with defaults

        return profile[hour], confidence


class SolarForecaster:
    """Gets solar production forecast from Solcast or estimates."""

    def __init__(self, hass, config_entry=None):
        """Initialize the forecaster.

        Args:
            hass: Home Assistant instance
            config_entry: Optional PowerSync config entry with provider settings
        """
        self.hass = hass
        self.config_entry = config_entry

    def _option(self, key: str, default: Any) -> Any:
        if not self.config_entry:
            return default
        return self.config_entry.options.get(
            key,
            self.config_entry.data.get(key, default),
        )

    async def get_solar_forecast(self, hours: int = 24) -> List[Dict[str, Any]]:
        """
        Get hourly solar forecast.

        Uses the configured provider preference, then falls back to simple estimation.

        Args:
            hours: Number of hours to forecast

        Returns:
            List of dicts with hour, pv_estimate_kw, confidence
        """
        provider = self._option(
            CONF_SOLAR_FORECAST_PROVIDER,
            DEFAULT_SOLAR_FORECAST_PROVIDER,
        )
        if provider not in SOLAR_FORECAST_PROVIDERS:
            provider = DEFAULT_SOLAR_FORECAST_PROVIDER
        shared_forecaster = SharedSolarForecaster(
            self.hass,
            interval_minutes=30,
            estimate_type=self._option(
                CONF_SOLCAST_ESTIMATE_TYPE,
                DEFAULT_SOLCAST_ESTIMATE_TYPE,
            ),
            provider_preference=provider,
        )
        start_time = dt_util.now()
        interval_forecast = await shared_forecaster.get_forecast(
            horizon_hours=hours,
            start_time=start_time,
        )
        if shared_forecaster.last_forecast_source:
            confidence = (
                0.7
                if shared_forecaster.last_forecast_source
                == SOLAR_FORECAST_PROVIDER_OPEN_METEO
                else 0.8
            )
            result = []
            intervals_per_hour = max(1, 60 // shared_forecaster.interval_minutes)
            for hour_idx in range(hours):
                start = hour_idx * intervals_per_hour
                values = interval_forecast[start:start + intervals_per_hour]
                avg_kw = sum(values) / len(values) / 1000 if values else 0.0
                result.append({
                    "hour": (start_time + timedelta(hours=hour_idx)).isoformat(),
                    "pv_estimate_kw": avg_kw,
                    "confidence": confidence,
                    "source": shared_forecaster.last_forecast_source,
                })
            return result

        # Fall back to simple estimation
        return await self._estimate_solar(hours)

    async def _get_solcast_forecast(self, hours: int) -> Optional[List[Dict[str, Any]]]:
        """Get forecast from Solcast integration if available."""
        try:
            # Look for Solcast sensors - try multiple patterns
            solcast_entity = None
            solcast_patterns = ["solcast_pv_forecast", "solcast_forecast", "solcast"]

            for entity_id in self.hass.states.async_entity_ids("sensor"):
                entity_lower = entity_id.lower()
                for pattern in solcast_patterns:
                    if pattern in entity_lower and "forecast" in entity_lower:
                        solcast_entity = entity_id
                        _LOGGER.debug(f"Found Solcast entity: {entity_id}")
                        break
                if solcast_entity:
                    break

            if not solcast_entity:
                _LOGGER.debug("No Solcast forecast entity found")
                return None

            state = self.hass.states.get(solcast_entity)
            if not state or not state.attributes:
                _LOGGER.debug(f"Solcast entity {solcast_entity} has no state or attributes")
                return None

            # Solcast stores forecast in attributes - try multiple attribute names
            forecasts = state.attributes.get("forecasts", [])
            if not forecasts:
                forecasts = state.attributes.get("detailedForecast", [])
            if not forecasts:
                forecasts = state.attributes.get("forecast_today", [])
            if not forecasts:
                forecasts = state.attributes.get("detailed_forecast", [])

            if not forecasts:
                return None

            result = []
            now = _ha_local_now_naive()

            # Solcast provides 30-minute intervals, so we need 2x entries for hourly data
            # Aggregate into hourly buckets
            hourly_data = {}

            for entry in forecasts[:hours * 2]:  # Get 2x entries for 30-min intervals
                # Solcast format varies by integration version
                period_end = entry.get("period_end") or entry.get("period")
                pv_estimate = entry.get("pv_estimate") or entry.get("pv_estimate10") or 0

                if isinstance(period_end, str):
                    try:
                        period_dt = datetime.fromisoformat(period_end.replace("Z", "+00:00"))
                    except ValueError:
                        continue
                else:
                    period_dt = period_end

                # Round down to hour for aggregation
                hour_key = period_dt.replace(minute=0, second=0, microsecond=0)

                if hour_key not in hourly_data:
                    hourly_data[hour_key] = {"total_kw": 0, "count": 0}

                # pv_estimate is average kW during 30-min period
                # Sum the averages, we'll divide by count later
                hourly_data[hour_key]["total_kw"] += float(pv_estimate)
                hourly_data[hour_key]["count"] += 1

            # Convert to hourly averages
            for hour_dt, data in sorted(hourly_data.items())[:hours]:
                avg_kw = data["total_kw"] / data["count"] if data["count"] > 0 else 0
                result.append({
                    "hour": hour_dt.isoformat(),
                    "pv_estimate_kw": avg_kw,
                    "confidence": 0.8,  # Solcast is generally reliable
                })

            _LOGGER.debug(f"Got {len(result)} hours of Solcast forecast (aggregated from 30-min intervals)")
            return result if result else None

        except Exception as e:
            _LOGGER.debug(f"Could not get Solcast forecast: {e}")
            return None

    async def _estimate_solar(self, hours: int) -> List[Dict[str, Any]]:
        """
        Simple solar estimation based on time of day.

        Uses a bell curve centered on solar noon with seasonal adjustment.
        """
        result = []
        now = _ha_local_now_naive()

        # Get system size from current peak or estimate
        system_size_kw = await self._estimate_system_size()

        for h in range(hours):
            hour_dt = now + timedelta(hours=h)
            hour_of_day = hour_dt.hour

            # Simple bell curve for solar production
            # Peak around 12:00-13:00
            if 6 <= hour_of_day <= 18:
                # Normalize hour to 0-1 (6am = 0, 12pm = 0.5, 6pm = 1)
                normalized = (hour_of_day - 6) / 12
                # Bell curve: sin for smooth rise and fall
                import math
                production_factor = math.sin(normalized * math.pi)

                # Seasonal adjustment (simplified)
                month = hour_dt.month
                if month in (12, 1, 2):  # Summer in Australia
                    seasonal_factor = 1.0
                elif month in (6, 7, 8):  # Winter
                    seasonal_factor = 0.5
                else:  # Spring/Autumn
                    seasonal_factor = 0.75

                pv_estimate = system_size_kw * production_factor * seasonal_factor
            else:
                pv_estimate = 0

            result.append({
                "hour": hour_dt.isoformat(),
                "pv_estimate_kw": round(pv_estimate, 2),
                "confidence": 0.4,  # Low confidence for estimates
            })

        return result

    async def _estimate_system_size(self) -> float:
        """Estimate solar system size from current or peak production."""
        try:
            # Look for solar power sensor
            for entity_id in self.hass.states.async_entity_ids("sensor"):
                if "solar" in entity_id.lower() and "power" in entity_id.lower():
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unknown", "unavailable"):
                        try:
                            current_power_w = float(state.state)
                            # Estimate system size as ~1.5x current production
                            # (assumes we're not at peak)
                            return max(5.0, current_power_w / 1000 * 1.5)
                        except (ValueError, TypeError):
                            pass

            # Default to 6.6kW (common Australian system size)
            return 6.6

        except Exception:
            return 6.6


class SurplusForecaster:
    """Combines solar forecast with load estimation for surplus prediction."""

    def __init__(self, hass, config_entry=None):
        """Initialize the forecaster."""
        self.hass = hass
        self.config_entry = config_entry
        self.solar_forecaster = SolarForecaster(hass, config_entry)
        self.load_estimator = LoadProfileEstimator(hass, config_entry)

    def _planned_battery_charge_by_hour(self) -> Optional[Dict[str, float]]:
        """Return the optimizer's mean planned battery charge (kW) per local hour.

        ``None`` when there is no current optimizer schedule, so the forecast
        falls back to withholding the full parallel-charge rate.
        """
        try:
            entry_id = getattr(self.config_entry, "entry_id", None)
            if not entry_id:
                return None
            coordinator = self.hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
                "optimization_coordinator"
            )
            schedule = getattr(coordinator, "current_schedule", None)
            actions = getattr(schedule, "actions", None) if schedule is not None else None
            if not actions:
                return None
            totals: Dict[str, List[float]] = {}
            for action in actions:
                if isinstance(action, dict):
                    ts = action.get("timestamp")
                    charge_w = action.get("battery_charge_w", 0.0)
                else:
                    ts = getattr(action, "timestamp", None)
                    charge_w = getattr(action, "battery_charge_w", 0.0)
                if not ts:
                    continue
                if isinstance(ts, str):
                    ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                try:
                    charge_kw = max(0.0, float(charge_w or 0.0)) / 1000.0
                except (TypeError, ValueError):
                    continue
                key = _as_ha_local_naive(ts).replace(
                    minute=0, second=0, microsecond=0,
                ).isoformat()
                bucket = totals.setdefault(key, [0.0, 0.0])
                bucket[0] += charge_kw
                bucket[1] += 1
            return {key: total / count for key, (total, count) in totals.items() if count}
        except Exception as err:  # the flat reserve remains the safe fallback
            _LOGGER.debug("Planned battery charge unavailable for surplus forecast: %s", err)
            return None

    async def forecast_surplus(
        self,
        hours: int = 24,
    ) -> List[SurplusForecast]:
        """
        Forecast available solar surplus for each hour.

        Withholds the same household buffer as live Solar Surplus control, and
        the battery's share of the solar only for the charge the optimizer
        plans for it in that hour (the full parallel-charge rate without a
        plan), from the stored Solar Surplus settings.

        Args:
            hours: Number of hours to forecast

        Returns:
            List of SurplusForecast objects
        """
        from ..solar_surplus_config import forecast_ev_surplus_kw

        entry_id = getattr(self.config_entry, "entry_id", None)
        surplus_config = get_stored_solar_surplus_config(
            self.hass.data.get(DOMAIN, {}).get(entry_id, {}) if entry_id else None
        )
        # Update load profiles if needed
        await self.load_estimator.update_from_history()

        # Get solar forecast
        solar_forecast = await self.solar_forecaster.get_solar_forecast(hours)

        # The optimizer's planned battery charge, per hour, if there is a plan.
        battery_charge = self._planned_battery_charge_by_hour()

        # Build surplus forecast
        forecasts = []
        now = _ha_local_now_naive()

        for i, solar_data in enumerate(solar_forecast):
            hour_dt = now + timedelta(hours=i)

            # Get solar estimate
            pv_kw = solar_data.get("pv_estimate_kw", 0)
            solar_confidence = solar_data.get("confidence", 0.5)

            # Get load estimate
            load_kw, load_confidence = self.load_estimator.estimate_load_at_hour(hour_dt)

            planned_battery_kw = None
            if battery_charge is not None:
                hour_key = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
                # An hour beyond the optimizer horizon has no battery plan:
                # keep the full-reserve fallback for it.
                planned_battery_kw = battery_charge.get(hour_key)
            surplus_kw = forecast_ev_surplus_kw(
                pv_kw, load_kw, surplus_config, planned_battery_kw,
            )

            # Combined confidence
            confidence = (solar_confidence + load_confidence) / 2

            forecasts.append(SurplusForecast(
                hour=hour_dt.isoformat(),
                solar_kw=pv_kw,
                load_kw=load_kw,
                surplus_kw=round(surplus_kw, 2),
                confidence=round(confidence, 2),
            ))

        return forecasts


class PriceForecaster:
    """Gets electricity price forecasts."""

    def __init__(self, hass, config_entry):
        """Initialize the forecaster."""
        self.hass = hass
        self.config_entry = config_entry

    async def get_price_forecast(self, hours: int = 24) -> List[PriceForecast]:
        """
        Get hourly price forecast (provider-aware).

        For Amber, Flow Power, and Localvolts: uses provider forecast data
        For Globird: uses Tesla tariff TOU schedule
        Falls back to generic TOU estimation.

        Args:
            hours: Number of hours to forecast

        Returns:
            List of PriceForecast objects
        """
        from ..const import CONF_ELECTRICITY_PROVIDER

        # Get electricity provider
        electricity_provider = self.config_entry.options.get(
            CONF_ELECTRICITY_PROVIDER,
            self.config_entry.data.get(CONF_ELECTRICITY_PROVIDER, "amber")
        )

        # Amber/Flow Power: Use Amber API for dynamic wholesale pricing (changes every 5 mins)
        if electricity_provider in ("amber", "flow_power"):
            amber_forecast = await self._get_amber_forecast(hours)
            if amber_forecast:
                return amber_forecast

        elif electricity_provider == "localvolts":
            return self._get_localvolts_forecast(hours)

        elif electricity_provider in ("epex", "octopus", "tesla_electric"):
            from .ev_pricing import provider_retail_intervals

            now = dt_util.now()
            imports = provider_retail_intervals(self.hass, self.config_entry, electricity_provider, now)
            if imports is not None:
                if not imports:
                    return []
                exports = provider_retail_intervals(
                    self.hass, self.config_entry, electricity_provider, now, "feedIn",
                ) or []
                horizon = now.astimezone(timezone.utc) + timedelta(hours=hours)
                forecasts = []
                export_index = 0
                for rate in imports:
                    if rate.end <= now or rate.start >= horizon:
                        continue
                    start = rate.start
                    while start < rate.end:
                        while export_index < len(exports) and exports[export_index].end <= start:
                            export_index += 1
                        end, export_cents = rate.end, None
                        if export_index < len(exports):
                            export = exports[export_index]
                            if export.start <= start:
                                end, export_cents = min(end, export.end), export.cents
                            else:
                                end = min(end, export.start)
                        if end > now and start < horizon:
                            forecasts.append(PriceForecast(
                                hour=start.isoformat(), end_time=end.isoformat(),
                                import_cents=rate.cents, export_cents=export_cents,
                                period=electricity_provider,
                            ))
                        start = end
                return forecasts
            # Older runtimes can have just an active normalized retail schedule.
            return self._get_optimizer_price_forecast(hours, electricity_provider) or []

        # Globird/AEMO VPP: use the user's tariff schedule for normal prices.
        # AEMO VPP adds spike detection on top; it is not an AEMO spot-price feed.
        elif electricity_provider in ("agl", "globird", "aemo_vpp"):
            tariff_forecast = await self._get_tariff_forecast(hours)
            if tariff_forecast:
                return tariff_forecast

        # Try Sigenergy tariff if available (for Sigenergy users with Amber)
        sigenergy_forecast = await self._get_sigenergy_tariff_forecast(hours)
        if sigenergy_forecast:
            return sigenergy_forecast

        # The site's own tariff schedule, whatever the provider. Gating this
        # on a five-provider list left every fixed/custom TOU site planning
        # against the generic curve below -- including every WA site, which
        # cannot select a NEM retailer at all and can only be configured as
        # "other". The EV was then scheduled against prices the site does not
        # pay, so a real cheap window looked expensive and vice versa.
        tariff_forecast = await self._get_tariff_forecast(hours)
        if tariff_forecast:
            return tariff_forecast

        # Fall back to TOU estimation. This is a generic guess, not the site's
        # tariff; log it, because falling through silently is what kept the
        # gate above invisible.
        _LOGGER.warning(
            "EV price forecast: no tariff schedule available for provider "
            "'%s'; planning against a generic time-of-use estimate, which may "
            "not match your actual rates",
            electricity_provider,
        )
        return await self._estimate_tou_prices(hours)

    def _get_optimizer_price_forecast(
        self, hours: int, provider: str = "epex"
    ) -> Optional[List[PriceForecast]]:
        """Return real, timestamp-aligned optimizer import prices.

        The optimizer owns the normalized retail EPEX schedule in dollars per
        kWh. Do not pad a short prefix or invent a replacement curve: an absent
        real interval must remain unavailable to Smart Schedule.
        """
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id, {}
        )
        coordinator = entry_data.get("optimization_coordinator")
        if (getattr(coordinator, "enabled", None) is False
                or getattr(coordinator, "last_update_success", None) is False):
            return None
        data = getattr(coordinator, "data", None)
        if not isinstance(data, dict) or data.get("optimization_status") == "stale":
            return None
        schedule = data.get("schedule")
        if not isinstance(schedule, dict):
            return None
        timestamps = schedule.get("timestamps")
        import_prices = schedule.get("import_price")
        export_prices = schedule.get("export_price")
        if (
            not isinstance(timestamps, (list, tuple))
            or not isinstance(import_prices, (list, tuple))
            or not timestamps
            or not import_prices
            or len(import_prices) > len(timestamps)
        ):
            return None

        forecasts: List[PriceForecast] = []
        previous: Optional[datetime] = None
        now = dt_util.now()
        if not isinstance(now, datetime):
            return None
        zone = now.tzinfo or timezone.utc
        now = now.replace(tzinfo=zone).astimezone(timezone.utc)
        horizon_end = now + timedelta(hours=hours)
        for index, raw_timestamp in enumerate(timestamps[: len(import_prices)]):
            try:
                source_timestamp = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
                if source_timestamp.tzinfo is None:
                    source_timestamp = source_timestamp.replace(tzinfo=zone)
                absolute = source_timestamp.astimezone(timezone.utc)
                import_cents = float(import_prices[index]) * 100.0
            except (TypeError, ValueError, OverflowError):
                return None
            if (
                not math.isfinite(import_cents)
                or previous is not None and absolute <= previous
            ):
                return None
            previous = absolute
            # Keep the active interval even when it began before ``now``: the
            # planner bounds it to the remaining fraction of the slot. Older
            # elapsed intervals are subsequently discarded by that same
            # bounded-window check.
            if absolute >= horizon_end:
                continue
            export_cents = 0.0
            if isinstance(export_prices, (list, tuple)) and index < len(export_prices):
                try:
                    export_cents = float(export_prices[index]) * 100.0
                except (TypeError, ValueError, OverflowError):
                    return None
                if not math.isfinite(export_cents):
                    return None
            forecasts.append(
                PriceForecast(
                    hour=source_timestamp.isoformat(),
                    end_time=(source_timestamp + EPEX_FORECAST_INTERVAL).isoformat(),
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=provider,
                )
            )
        return forecasts or None

    def _get_localvolts_forecast(self, hours: int) -> List[PriceForecast]:
        """Build hourly windows only where Localvolts covers every usable interval."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        coordinator = entry_data.get("localvolts_coordinator")
        data = getattr(coordinator, "data", None)
        if not data or not getattr(coordinator, "last_update_success", False):
            return []

        now = dt_util.now()
        interval = timedelta(minutes=5)
        updated_at = data.get("last_update")
        if (
            not isinstance(updated_at, datetime)
            or updated_at.tzinfo is None
            or not timedelta(0) <= now - updated_at <= 3 * interval
        ):
            return []

        # Keep timestamps absolute while collecting slots, and invert the
        # coordinator's Amber feed-in sign to get the value of exporting.
        prices: dict[tuple[datetime, str], float] = {}
        for row in (*data["current"], *data["forecast"]):
            channel = row.get("channelType")
            if channel not in ("general", "feedIn") or not row.get("price_available", True):
                continue
            try:
                start = datetime.fromisoformat(row["startTime"])
                price = float(row["perKwh"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if start.tzinfo is None or not math.isfinite(price):
                continue
            key = (start.astimezone(timezone.utc), channel)
            value = price if channel == "general" else -price
            prices[key] = max(prices.get(key, value), value)

        now_utc = now.astimezone(timezone.utc)
        horizon = now_utc + timedelta(hours=hours)
        hour = timedelta(hours=1)
        hour_start = now.replace(
            minute=0, second=0, microsecond=0
        ).astimezone(timezone.utc)
        hourly_prices: list[tuple[datetime, float, float]] = []

        while hour_start < horizon:
            # Charge at an hourly cadence. Use the highest rate in the
            # available part of the hour so one cheap slot cannot authorize
            # the rest of the hour under the max-price or free-grid rules.
            first_slot = max(0, (now_utc - hour_start) // interval)
            starts = [
                hour_start + slot * interval for slot in range(first_slot, hour // interval)
            ]
            try:
                import_cents = max(prices[start, "general"] for start in starts)
                export_cents = max(prices[start, "feedIn"] for start in starts)
            except KeyError:
                pass
            else:
                hourly_prices.append(
                    (hour_start.astimezone(now.tzinfo), import_cents, export_cents)
                )
            hour_start += hour

        local_hours = Counter(start.replace(tzinfo=None) for start, _, _ in hourly_prices)
        forecasts = []
        for start, import_cents, export_cents in hourly_prices:
            local_start = start.replace(tzinfo=None)
            display_start = start if local_hours[local_start] > 1 else local_start
            if import_cents < 15:
                period = "offpeak"
            elif import_cents > 35:
                period = "peak"
            else:
                period = "shoulder"
            forecasts.append(
                PriceForecast(display_start.isoformat(), import_cents, export_cents, period)
            )
        return forecasts

    async def _get_amber_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Get forecast from Amber coordinator data."""
        try:
            from ..const import DOMAIN, CONF_AMBER_API_TOKEN

            # Check if Amber is configured
            amber_token = self.config_entry.data.get(CONF_AMBER_API_TOKEN)
            if not amber_token:
                return None

            # Get forecast from amber_coordinator
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            amber_coordinator = entry_data.get("amber_coordinator")

            if not amber_coordinator or not amber_coordinator.data:
                _LOGGER.debug("No Amber coordinator data available")
                return None

            # Get forecast data from coordinator (Amber API format)
            forecast_data = amber_coordinator.data.get("forecast", [])
            if not forecast_data:
                _LOGGER.debug("No forecast data in Amber coordinator")
                return None

            # Parse Amber forecast into our format
            # Group by hour and separate import/export prices
            hourly_prices = {}
            now = _ha_local_now_naive()

            for price_item in forecast_data:
                # Parse the NEM time
                nem_time = price_item.get("nemTime") or price_item.get("startTime")
                if not nem_time:
                    continue

                try:
                    # Parse ISO format time. Keep an absolute grouping key for
                    # aware timestamps so the repeated local hour at the end of
                    # daylight saving is not collapsed.
                    if "T" not in nem_time:
                        continue

                    parsed_dt = datetime.fromisoformat(
                        nem_time.replace("Z", "+00:00")
                    )
                    local_aware = None
                    if parsed_dt.tzinfo is not None:
                        try:
                            local_aware = dt_util.as_local(parsed_dt)
                        except Exception:
                            local_aware = parsed_dt.astimezone()
                    hour_dt = _as_ha_local_naive(parsed_dt).replace(
                        minute=0,
                        second=0,
                        microsecond=0,
                    )
                    if parsed_dt.tzinfo is not None:
                        absolute_hour = parsed_dt.astimezone(timezone.utc).replace(
                            minute=0,
                            second=0,
                            microsecond=0,
                        )
                        hour_key = absolute_hour.isoformat()
                        sort_dt = absolute_hour.replace(tzinfo=None)
                    else:
                        hour_key = hour_dt.isoformat()
                        sort_dt = hour_dt

                    if hour_key not in hourly_prices:
                        hourly_prices[hour_key] = {
                            "import": None,
                            "export": None,
                            "hour_dt": hour_dt,
                            "sort_dt": sort_dt,
                            "aware_hour": (
                                local_aware.replace(
                                    minute=0,
                                    second=0,
                                    microsecond=0,
                                )
                                if local_aware is not None
                                and local_aware.tzinfo is not None
                                else None
                            ),
                        }

                    channel = price_item.get("channelType", "general")
                    per_kwh = price_item.get("perKwh", 0)

                    if channel == "general":
                        # Use first price of the hour (or average if multiple)
                        if hourly_prices[hour_key]["import"] is None:
                            hourly_prices[hour_key]["import"] = per_kwh
                    elif channel == "feedIn":
                        # Amber feedIn is negative when the site is paid to
                        # export. PriceForecast.export_cents is the earning,
                        # matching the other providers and the 8c fallback.
                        if hourly_prices[hour_key]["export"] is None:
                            hourly_prices[hour_key]["export"] = -per_kwh

                except Exception as e:
                    _LOGGER.debug(f"Error parsing forecast item: {e}")
                    continue

            # Convert to PriceForecast list, sorted by time
            forecasts = []
            sorted_hours = sorted(
                (
                    item
                    for item in hourly_prices.items()
                    if item[1]["hour_dt"] + timedelta(hours=1) > now
                ),
                key=lambda x: x[1]["sort_dt"],
            )

            local_hour_counts: dict[str, int] = {}
            for _, prices in sorted_hours:
                local_key = prices["hour_dt"].isoformat()
                local_hour_counts[local_key] = local_hour_counts.get(local_key, 0) + 1

            for hour_key, prices in sorted_hours[:hours]:
                import_cents = prices["import"] if prices["import"] is not None else 30
                export_cents = prices["export"] if prices["export"] is not None else 8
                hour_dt = prices["hour_dt"]

                # Determine period based on price
                if import_cents < 15:
                    period = "offpeak"
                elif import_cents > 35:
                    period = "peak"
                else:
                    period = "shoulder"

                local_key = hour_dt.isoformat()
                aware_hour = prices.get("aware_hour")
                display_hour = (
                    aware_hour.isoformat()
                    if local_hour_counts.get(local_key, 0) > 1
                    and aware_hour is not None
                    else local_key
                )

                forecasts.append(PriceForecast(
                    hour=display_hour,
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=period,
                ))

            if forecasts:
                _LOGGER.info(f"Got {len(forecasts)} hours of Amber price forecast")
                # Log a few sample prices for debugging
                if len(forecasts) >= 3:
                    _LOGGER.debug(
                        f"Sample prices: now={forecasts[0].import_cents:.1f}c, "
                        f"+1h={forecasts[1].import_cents:.1f}c, +2h={forecasts[2].import_cents:.1f}c"
                    )

            return forecasts if forecasts else None

        except Exception as e:
            _LOGGER.debug(f"Could not get Amber forecast: {e}")
            return None

    async def _get_tariff_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Get forecast from tariff schedule (Tesla tariff or custom tariff for Globird users)."""
        try:
            from ..const import DOMAIN

            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            tariff_schedule = entry_data.get("tariff_schedule", {})

            # If no tariff_schedule, try custom_tariff from automation_store
            if not tariff_schedule:
                automation_store = entry_data.get("automation_store")
                if automation_store:
                    custom_tariff = automation_store.get_custom_tariff()
                    if custom_tariff:
                        # Convert custom_tariff to tariff_schedule format
                        from .. import convert_custom_tariff_to_schedule
                        from ..currency import currency_for_entry
                        tariff_schedule = convert_custom_tariff_to_schedule(
                            custom_tariff,
                            currency=currency_for_entry(self.config_entry, self.hass),
                        )
                        _LOGGER.debug(f"Using custom tariff for forecast: {custom_tariff.get('name')}")

            if not tariff_schedule:
                return None

            # Get rates and TOU schedule
            buy_rates = tariff_schedule.get("buy_rates", {})
            sell_rates = tariff_schedule.get("sell_rates", {})
            tou_periods = tariff_schedule.get("tou_periods", {})
            current_season = tariff_schedule.get("current_season", "Summer")

            if not buy_rates:
                _LOGGER.debug("No buy_rates in tariff schedule")
                return None

            _LOGGER.debug(f"Tariff forecast using rates: {buy_rates}, TOU periods: {list(tou_periods.keys())}")

            forecasts = []
            # TOU rates change on wall-clock boundaries. Anchoring every row
            # to the current minute shifts a real 10:00-14:00 free period to
            # e.g. 10:47-14:47 in the EV plan.
            now = _ha_local_now_naive().replace(
                minute=0,
                second=0,
                microsecond=0,
            )

            for h in range(hours):
                hour_dt = now + timedelta(hours=h)
                hour = hour_dt.hour
                dow = hour_dt.weekday()
                tesla_dow = (dow + 1) % 7  # Convert Python dow to Tesla dow (0=Sunday)

                # Find the TOU period for this hour using the actual schedule
                period_type = self._find_tou_period(tou_periods, hour, tesla_dow)

                # Get rate for this period - try exact match, then common variations
                import_rate = None
                for rate_key in [period_type, period_type.replace("_", ""), "ALL"]:
                    if rate_key in buy_rates:
                        import_rate = buy_rates[rate_key]
                        break

                if import_rate is None:
                    # Still not found - use first available rate
                    import_rate = next(iter(buy_rates.values()), 0.30)

                export_rate = None
                for rate_key in [period_type, period_type.replace("_", ""), "ALL"]:
                    if rate_key in sell_rates:
                        export_rate = sell_rates[rate_key]
                        break

                if export_rate is None:
                    export_rate = next(iter(sell_rates.values()), 0)

                # Convert to cents if in dollars (rates < 1 are likely $/kWh)
                import_cents = import_rate * 100 if import_rate < 1 else import_rate
                export_cents = export_rate * 100 if export_rate < 1 else export_rate

                # Determine display period name
                period_lower = period_type.lower()
                if "off" in period_lower or "super" in period_lower:
                    period = "offpeak"
                elif "on" in period_lower or "peak" in period_lower:
                    period = "peak"
                else:
                    period = "shoulder"

                forecasts.append(PriceForecast(
                    hour=hour_dt.isoformat(),
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=period,
                ))

            if forecasts:
                # Log sample prices for debugging
                _LOGGER.info(
                    f"Tariff forecast: {len(forecasts)} hours, "
                    f"prices: {forecasts[0].import_cents:.1f}c now, "
                    f"{forecasts[min(3, len(forecasts)-1)].import_cents:.1f}c in 3h, "
                    f"{forecasts[min(12, len(forecasts)-1)].import_cents:.1f}c in 12h"
                )

                # Log any free/cheap periods found
                free_periods = [(f.hour, f.import_cents, f.period) for f in forecasts if f.import_cents <= 0]
                cheap_periods = [(f.hour, f.import_cents, f.period) for f in forecasts if 0 < f.import_cents <= 10]
                if free_periods:
                    _LOGGER.info(f"⚡ Found {len(free_periods)} FREE periods (0c): {[f[0][11:16] for f in free_periods[:5]]}")
                if cheap_periods:
                    _LOGGER.info(f"💰 Found {len(cheap_periods)} cheap periods (≤10c): {[(f[0][11:16], f'{f[1]:.0f}c') for f in cheap_periods[:5]]}")

            return forecasts

        except Exception as e:
            _LOGGER.warning(f"Could not get tariff forecast: {e}")
            return None

    async def _get_sigenergy_tariff_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Get forecast from Sigenergy tariff schedule (for Sigenergy users with Amber).

        Sigenergy tariff is stored as list of 30-min slots:
        {"buy_prices": [{"timeRange": "10:00-10:30", "price": 25.0}, ...]}
        """
        try:
            from ..const import DOMAIN

            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            sigenergy_tariff = entry_data.get("sigenergy_tariff", {})

            if not sigenergy_tariff:
                return None

            buy_prices = sigenergy_tariff.get("buy_prices", [])
            sell_prices = sigenergy_tariff.get("sell_prices", [])

            if not buy_prices:
                return None

            # Convert time slot prices to dict for fast lookup
            # Format: {("10", "00"): 25.0, ("10", "30"): 28.0, ...}
            buy_price_map = {}
            sell_price_map = {}

            for slot in buy_prices:
                time_range = slot.get("timeRange", "")
                if "-" in time_range:
                    start_time = time_range.split("-")[0]
                    if ":" in start_time:
                        h, m = start_time.split(":")
                        buy_price_map[(h, m)] = slot.get("price", 30.0)

            for slot in sell_prices:
                time_range = slot.get("timeRange", "")
                if "-" in time_range:
                    start_time = time_range.split("-")[0]
                    if ":" in start_time:
                        h, m = start_time.split(":")
                        sell_price_map[(h, m)] = slot.get("price", 8.0)

            # Generate hourly forecasts
            forecasts = []
            now = _ha_local_now_naive()

            for h in range(hours):
                hour_dt = now + timedelta(hours=h)
                hour_str = f"{hour_dt.hour:02d}"

                # Get price for :00 slot (use as representative for the hour)
                import_cents = buy_price_map.get((hour_str, "00"), 30.0)
                export_cents = sell_price_map.get((hour_str, "00"), 8.0)

                # Also check :30 slot and use average if both exist
                import_30 = buy_price_map.get((hour_str, "30"))
                export_30 = sell_price_map.get((hour_str, "30"))
                if import_30 is not None:
                    import_cents = (import_cents + import_30) / 2
                if export_30 is not None:
                    export_cents = (export_cents + export_30) / 2

                # Determine period based on price
                if import_cents <= 0:
                    period = "super_offpeak"
                elif import_cents < 15:
                    period = "offpeak"
                elif import_cents > 35:
                    period = "peak"
                else:
                    period = "shoulder"

                forecasts.append(PriceForecast(
                    hour=hour_dt.isoformat(),
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=period,
                ))

            if forecasts:
                _LOGGER.info(f"Got {len(forecasts)} hours of Sigenergy tariff forecast")

            return forecasts if forecasts else None

        except Exception as e:
            _LOGGER.warning(f"Could not get Sigenergy tariff forecast: {e}")
            return None

    def _find_tou_period(self, tou_periods: dict, hour: int, tesla_dow: int) -> str:
        """
        Find the TOU period for a given hour and day of week.

        Args:
            tou_periods: Dict of period_name -> list of time ranges
            hour: Hour of day (0-23)
            tesla_dow: Day of week in Tesla format (0=Sunday)

        Returns:
            Period name (e.g., 'ON_PEAK', 'OFF_PEAK', 'SUPER_OFF_PEAK')
        """
        # Check all defined periods — supports custom names like PEAK_1, PEAK_2.
        # SUPER_OFF_PEAK checked first, OFF_PEAK last as catch-all.
        sorted_priority = sorted(
            tou_periods.keys(),
            key=lambda n: (
                2 if n.startswith("OFF_PEAK") else
                0 if n.startswith("SUPER_OFF_PEAK") else 1
            ),
        )
        for period_name in sorted_priority:
            period_data = tou_periods[period_name]
            if isinstance(period_data, list):
                periods_list = period_data
            elif isinstance(period_data, dict):
                periods_list = period_data.get("periods", [])
            else:
                periods_list = []
            for period in periods_list:
                from_dow = period.get("fromDayOfWeek", 0)
                to_dow = period.get("toDayOfWeek", 6)
                from_hour = period.get("fromHour", 0)
                to_hour = period.get("toHour", 24)

                # Check day of week
                if from_dow <= tesla_dow <= to_dow:
                    # Check time - handle overnight periods (e.g., 21:00 to 10:00)
                    if from_hour <= to_hour:
                        # Normal period (e.g., 10:00 to 14:00)
                        if from_hour <= hour < to_hour:
                            _LOGGER.debug(
                                f"TOU match: hour={hour}, dow={tesla_dow} -> {period_name} "
                                f"(from_hour={from_hour}, to_hour={to_hour})"
                            )
                            return period_name
                    else:
                        # Overnight period (e.g., 21:00 to 10:00)
                        if hour >= from_hour or hour < to_hour:
                            return period_name

        # Default fallback - log when we fall back to ALL
        _LOGGER.debug(f"TOU fallback: hour={hour}, dow={tesla_dow} -> ALL (no match found)")
        return "ALL"

    async def _estimate_tou_prices(self, hours: int) -> List[PriceForecast]:
        """
        Estimate prices based on typical TOU tariff structure.

        Uses common Australian TOU patterns.
        """
        forecasts = []
        now = _ha_local_now_naive()

        # Typical TOU rates (cents/kWh)
        OFFPEAK_RATE = 15
        SHOULDER_RATE = 25
        PEAK_RATE = 45
        EXPORT_RATE = 8

        for h in range(hours):
            hour_dt = now + timedelta(hours=h)
            hour = hour_dt.hour
            is_weekend = hour_dt.weekday() >= 5

            # Determine period and rate
            if is_weekend:
                # Weekend: shoulder all day
                period = "shoulder"
                import_cents = SHOULDER_RATE
            elif 7 <= hour < 9 or 17 <= hour < 21:
                # Weekday peak
                period = "peak"
                import_cents = PEAK_RATE
            elif 21 <= hour or hour < 7:
                # Offpeak (night)
                period = "offpeak"
                import_cents = OFFPEAK_RATE
            else:
                # Shoulder (daytime)
                period = "shoulder"
                import_cents = SHOULDER_RATE

            forecasts.append(PriceForecast(
                hour=hour_dt.isoformat(),
                import_cents=import_cents,
                export_cents=EXPORT_RATE,
                period=period,
            ))

        return forecasts


class ChargingPlanner:
    """
    Plans optimal EV charging windows based on forecasts.

    Considers:
    - Solar surplus forecast
    - Electricity prices
    - Vehicle departure time
    - Battery capacity and efficiency
    """

    # Charging efficiency (AC to DC)
    CHARGING_EFFICIENCY = 0.9

    def __init__(self, hass, config_entry, battery_schedule_getter=None, grid_capacity_kw: float = 7.4):
        """Initialize the planner.

        Args:
            hass: Home Assistant instance
            config_entry: Config entry for this integration
            battery_schedule_getter: Optional callback to get battery optimization schedule.
                                    Used to calculate available power for EV when battery
                                    is also charging (dynamic power sharing).
            grid_capacity_kw: Total grid import capacity in kW (default 7.4kW = 32A single phase)
        """
        self.hass = hass
        self.config_entry = config_entry
        self.surplus_forecaster = SurplusForecaster(hass, config_entry)
        self.price_forecaster = PriceForecaster(hass, config_entry)
        self._get_battery_schedule = battery_schedule_getter
        self._grid_capacity_kw = grid_capacity_kw

    async def _get_solar_surplus_config(self) -> dict:
        """Return the normalized Solar Surplus policy for this config entry."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        return get_stored_solar_surplus_config(entry_data)

    def _grid_demand_coordinator(self):
        """Return the active demand restriction shared by planning and execution."""
        from ..const import CONF_DEMAND_ALLOW_GRID_CHARGING

        entry = getattr(self, "config_entry", None)
        if entry is None:
            return None
        if entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING, entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False)
        ):
            return None
        entry_data = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        coordinator = entry_data.get("demand_charge_coordinator")
        return coordinator if coordinator and coordinator.enabled else None

    def _is_grid_charging_blocked_at(self, when: datetime) -> bool:
        """Check billable grid restriction at the site's local time."""
        coordinator = self._grid_demand_coordinator()
        try:
            return coordinator is not None and coordinator._is_in_peak_period(_as_ha_local_naive(when))
        except Exception:
            return False

    def _planning_price_intervals(self, prices, reservations):
        """Split a rate wherever hourly supply, demand policy or another car changes."""
        zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
        local_minutes = set(range(0, 1440, 60))
        demand = self._grid_demand_coordinator()
        if demand is not None:
            for name in ("start_time", "end_time"):
                try:
                    hour, minute = map(int, getattr(demand, name).split(":")[:2])
                    if 0 <= hour < 24 and 0 <= minute < 60:
                        local_minutes.add(hour * 60 + minute)
                except (AttributeError, TypeError, ValueError):
                    continue

        cuts = set(reservations.times if isinstance(reservations, _EVPowerReservations) else ())
        if isinstance(reservations, _EVPowerReservations) and reservations.circuit:
            cuts.update(reservations.circuit.times)
        days = set()
        source_intervals = []
        for index, price in enumerate(prices):
            try:
                start = _forecast_instant(price.hour)
                end = _forecast_interval_end(prices, index, start)
            except (TypeError, ValueError):
                continue
            if end <= start:
                continue
            source_intervals.append((price, start, end))
            local_start = start.astimezone(zone)
            local_end = (end - timedelta(microseconds=1)).astimezone(zone)
            day = local_start.date()
            while day <= local_end.date():
                if day not in days:
                    days.add(day)
                    for minute in local_minutes:
                        wall = datetime.combine(day, dt_time(minute // 60, minute % 60))
                        for fold in (0, 1):
                            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                            if instant.astimezone(zone).replace(tzinfo=None) == wall:
                                cuts.add(instant)
                day += timedelta(days=1)
            # Half-hour DST transitions can resume inside a local hour.
            if local_start.utcoffset() != local_end.utcoffset():
                instant = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
                while instant < end:
                    if instant.astimezone(zone).utcoffset() != local_start.utcoffset():
                        cuts.add(instant)
                        break
                    instant += timedelta(minutes=1)

        boundaries = sorted(cuts)
        result = []
        for price, start, end in source_intervals:
            first = bisect_right(boundaries, start)
            last = bisect_left(boundaries, end)
            if first == last:
                result.append(price)
                continue
            points = (start, *boundaries[first:last], end)
            for left, right in zip(points, points[1:]):
                result.append(replace(price, hour=left.isoformat(), end_time=right.isoformat()))
        return result

    async def _get_battery_power_schedule(self, hours: int = 24) -> Dict[str, float]:
        """Get battery power usage per hour from optimizer schedule.

        Returns dict of {hour_iso: power_kw} for battery charging periods.
        This allows EV to use remaining grid capacity during shared charging windows.
        """
        try:
            schedule_getter = self._get_battery_schedule
            if schedule_getter is None:
                entry_data = self.hass.data.get(DOMAIN, {}).get(
                    self.config_entry.entry_id,
                    {},
                )
                optimization_coordinator = entry_data.get(
                    "optimization_coordinator"
                )
                current_schedule = getattr(
                    optimization_coordinator,
                    "current_schedule",
                    None,
                )
                if current_schedule is None:
                    return {}
                schedule_getter = lambda: getattr(current_schedule, "actions", None) or current_schedule.to_executor_schedule()

            schedule = schedule_getter()
            if hasattr(schedule, '__await__'):
                schedule = await schedule

            if not schedule:
                return {}

            # Parse every slot, charge or not, so each slot's length comes
            # from the next slot's start. Only charge slots carry power.
            slots: list[tuple[datetime, float]] = []
            for action in schedule:
                if isinstance(action, dict):
                    ts_str = action.get("timestamp")
                    action_type = action.get("action")
                    power_w = action.get("power_w", 0)
                    if "battery_charge_w" in action:
                        power_w = action["battery_charge_w"] / 1000
                else:
                    # power_w is the command power for the whole charge block;
                    # battery_charge_w is what the battery actually takes, which
                    # drops to 0 once it is full.
                    ts_str = getattr(action, "timestamp", None)
                    action_type = getattr(action, "action", None)
                    power_w = getattr(action, "power_w", 0)
                    if hasattr(action, "battery_charge_w"):
                        power_w = action.battery_charge_w / 1000

                if not ts_str:
                    continue
                if isinstance(ts_str, str):
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                else:
                    ts = ts_str
                power_kw = power_w / 1000 if power_w > 100 else power_w  # Handle W vs kW
                if action_type != "charge" or not math.isfinite(power_kw):
                    power_kw = 0.0
                slots.append((_as_ha_local_naive(ts), max(0.0, power_kw)))

            return _hourly_battery_charge_kw(slots)

        except Exception as e:
            _LOGGER.debug(f"Error getting battery schedule: {e}")
            return {}

    def _get_grid_capacity_kw(self) -> float:
        """Return the configured site import limit used by EV power sharing."""
        entry_data: dict[str, Any] = {}
        # Home Power is the runtime EV controller's configured site capacity,
        # so it is authoritative for Smart Schedule too. Otherwise a stale or
        # absent optimizer-only value can make concurrent battery charging
        # falsely remove a feasible free-grid EV slot from the displayed plan.
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id,
                {},
            )
            automation_store = entry_data.get("automation_store")
            stored_data = getattr(automation_store, "_data", {}) or {}
            settings = stored_data.get("home_power_settings", {}) or {}
            max_grid_import_amps = float(
                settings.get("max_grid_import_amps") or 0
            )
            if math.isfinite(max_grid_import_amps) and max_grid_import_amps > 0:
                # Phase-aware load management limits live EV current to the
                # mains limit minus its safety margin. Plan with the same
                # per-phase budget so overlapping battery charging cannot make
                # the plan count energy the runtime will never allow.
                if settings.get("phase_load_management_enabled"):
                    margin_amps = float(
                        settings.get("phase_current_safety_margin_amps") or 0
                    )
                    if (
                        math.isfinite(margin_amps)
                        and 0 < margin_amps < max_grid_import_amps
                    ):
                        max_grid_import_amps -= margin_amps
                phases = 3 if settings.get("phase_type") == "three" else 1
                voltage = float(settings.get("default_voltage") or 240)
                if math.isfinite(voltage) and voltage > 0:
                    return max_grid_import_amps * voltage * phases / 1000.0
        except (AttributeError, TypeError, ValueError):
            pass

        try:
            optimization_coordinator = entry_data.get("optimization_coordinator")
            optimization_config = getattr(
                optimization_coordinator,
                "_config",
                None,
            )
            max_grid_import_w = float(
                getattr(optimization_config, "max_grid_import_w", 0) or 0
            )
            if math.isfinite(max_grid_import_w) and max_grid_import_w > 0:
                return max_grid_import_w / 1000.0
        except (AttributeError, TypeError, ValueError):
            pass
        return self._grid_capacity_kw

    def _home_battery_supply(self, soc: Optional[float], floor_pct: float) -> tuple[float, float]:
        """Return the home battery kWh above the floor and its discharge limit in kW.

        An unknown capacity or discharge limit is no bound (inf): the live
        controller enforces the floor and the no-grid ceiling anyway.
        """
        from ..const import CONF_OPTIMIZATION_BATTERY_CAPACITY_WH, CONF_OPTIMIZATION_MAX_DISCHARGE_W
        from ..home_battery_floor import valid_home_battery_soc

        entry = self.config_entry
        entry_data = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        config = getattr(entry_data.get("optimization_coordinator"), "_config", None)
        # The optimizer is optional; the battery spec is also saved on the entry.
        saved = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}

        def spec_kilo(attr: str, key: str) -> float:
            try:
                value = float(getattr(config, attr, None) or saved.get(key) or 0) / 1000.0
            except (TypeError, ValueError):
                return math.inf
            return value if math.isfinite(value) and value > 0 else math.inf

        soc = valid_home_battery_soc(soc)
        if soc is None:
            return 0.0, 0.0
        # The battery cannot discharge below its backup reserve either.
        floor = max(float(floor_pct or 0), float(getattr(config, "backup_reserve", 0) or 0) * 100)
        capacity_kwh = spec_kilo("battery_capacity_wh", CONF_OPTIMIZATION_BATTERY_CAPACITY_WH)
        energy_kwh = (soc - floor) / 100.0 * capacity_kwh if soc > floor else 0.0
        return energy_kwh, spec_kilo("max_discharge_w", CONF_OPTIMIZATION_MAX_DISCHARGE_W)

    def _shared_circuit_charger_max_kw(
        self,
        charger_max_kw: float,
        hour: str,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations],
        charging_power_step_kw: Optional[float],
        interval_start: Optional[datetime],
    ) -> float:
        """Cap one car's planned power by what the shared charger circuit leaves.

        With the Home Power shared circuit setting on, every charger is on
        one circuit. Power already reserved for other cars in this slot comes
        out of the circuit's limit, so two cars are never both planned at
        full rate.
        """
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id, {}
            )
            store = entry_data.get("automation_store")
            settings = (getattr(store, "_data", {}) or {}).get(
                "home_power_settings", {}
            ) or {}
        except (AttributeError, TypeError):
            return charger_max_kw
        from .ev_shared_circuit import shared_circuit_limit_amps

        limit_amps = shared_circuit_limit_amps(settings)
        if limit_amps is None:
            return charger_max_kw
        step_kw = charging_power_step_kw
        if not step_kw or step_kw <= 0:
            try:
                voltage = float(settings.get("default_voltage") or 240)
            except (TypeError, ValueError):
                voltage = 240.0
            step_kw = (voltage if math.isfinite(voltage) and voltage > 0 else 240.0) / 1000.0
        if (
            isinstance(reserved_ev_power_schedule, _EVPowerReservations)
            and reserved_ev_power_schedule.circuit is not None
        ):
            # Amps are what the circuit shares: take the other cars' current
            # out of the limit, then convert what is left with this charger's
            # own wiring.
            reserved_amps = reserved_ev_power_schedule.circuit.power_at(
                interval_start if interval_start is not None else datetime.fromisoformat(hour)
            )
            return max(
                0.0,
                min(charger_max_kw, (limit_amps - max(0.0, reserved_amps or 0.0)) * step_kw),
            )
        if isinstance(reserved_ev_power_schedule, _EVPowerReservations):
            reserved_kw = reserved_ev_power_schedule.power_at(
                interval_start if interval_start is not None else datetime.fromisoformat(hour)
            )
        else:
            reserved_kw = (reserved_ev_power_schedule or {}).get(hour, 0)
        circuit_kw = limit_amps * step_kw
        return max(0.0, min(charger_max_kw, circuit_kw - max(0.0, reserved_kw or 0.0)))

    def _get_available_ev_power(
        self,
        hour: str,
        charger_max_kw: float,
        battery_power_schedule: Dict[str, float],
        solar_surplus_kw: float = 0,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        allow_grid_import: bool = True,
        interval_start: Optional[datetime] = None,
        interval_end: Optional[datetime] = None,
    ) -> float:
        """Calculate available power for EV charging at a given hour.

        Dynamic power sharing: EV gets remaining capacity after battery.
        During solar surplus, both can charge at full rate.

        Args:
            hour: Hour in ISO format
            charger_max_kw: Maximum EV charger power
            battery_power_schedule: Dict of hour -> battery charging power
            solar_surplus_kw: Available solar surplus (can exceed grid capacity)
            allow_grid_import: Whether unused site grid capacity may supplement
                the solar surplus for this strategy.
            interval_start, interval_end: The window being planned. When the
                battery owns part of it, the result is an ``_EVIntervalPower``
                whose ``start`` is when the car's share begins.

        Returns:
            Available power for EV in kW
        """
        charger_max_kw = self._shared_circuit_charger_max_kw(
            charger_max_kw,
            hour,
            reserved_ev_power_schedule,
            charging_power_step_kw,
            interval_start,
        )
        battery_power = battery_power_schedule.get(hour, 0)
        if isinstance(reserved_ev_power_schedule, _EVPowerReservations):
            reserved_ev_power = reserved_ev_power_schedule.power_at(
                interval_start if interval_start is not None else datetime.fromisoformat(hour)
            )
        else:
            reserved_ev_power = (reserved_ev_power_schedule or {}).get(hour, 0)
        grid_capacity_kw = self._get_grid_capacity_kw()

        def slot_available(battery_power: float) -> float:
            if not allow_grid_import:
                # Solar Only must not turn unused grid headroom into forecast solar.
                # Keep the shared battery and other-EV reservations in the same
                # budget, then let the common charger-limit/quantization path below
                # enforce the physical minimum and current step.
                total_available = max(
                    0,
                    solar_surplus_kw - max(0, battery_power) - reserved_ev_power,
                )
            elif solar_surplus_kw > 0:
                # Solar surplus available - EV can use surplus + remaining grid
                # Solar powers both battery and EV, only grid import is limited
                grid_needed_by_battery = max(0, battery_power - solar_surplus_kw)
                available_grid = (
                    grid_capacity_kw - grid_needed_by_battery - reserved_ev_power
                )
                available_solar = max(0, solar_surplus_kw - battery_power)
                total_available = available_grid + available_solar
            else:
                # No solar - share grid capacity with battery
                total_available = (
                    grid_capacity_kw - battery_power - reserved_ev_power
                )
            # Clamp to the charger limit within each slot.
            return min(charger_max_kw, max(0, total_available))

        # An hour the battery charges only part of is assessed slot by slot.
        # The car gets the free tail of the interval at the lowest power that
        # tail allows, so a window never claims minutes the battery owns and
        # an energy-limited window ending early still delivers its energy.
        slots = getattr(battery_power, "slots", None)
        effective_start: Optional[datetime] = None
        if slots:
            hour_start = slots[0][0].replace(minute=0, second=0, microsecond=0)
            lower = hour_start
            if interval_start is not None:
                lower = max(lower, _as_ha_local_naive(interval_start))
            upper = hour_start + timedelta(hours=1)
            if interval_end is not None:
                upper = min(upper, _as_ha_local_naive(interval_end))
            covered = [
                (max(start, lower), min(end, upper), kw)
                for start, end, kw in slots
                if min(end, upper) > max(start, lower)
            ]
            # Minutes the schedule does not cover carry no battery charge.
            cursor = lower
            gaps = []
            for start, end, _ in covered:
                if start > cursor:
                    gaps.append((cursor, start, 0.0))
                cursor = max(cursor, end)
            if cursor < upper:
                gaps.append((cursor, upper, 0.0))
            tail_power = None
            for start, end, kw in sorted(covered + gaps, key=lambda slot: slot[0], reverse=True):
                power = slot_available(kw)
                if power + 1e-9 < minimum_charging_power_kw or power <= 0:
                    break
                tail_power = power if tail_power is None else min(tail_power, power)
                effective_start = start
            available = tail_power or 0.0
        else:
            available = slot_available(battery_power)

        # Runtime charge-current controls use whole amps. Quantize the plan to
        # the same physical step so a fractional residual is not published as
        # executable power that the charger cannot actually request.
        if charging_power_step_kw and charging_power_step_kw > 0:
            available = (
                math.floor((available + 1e-9) / charging_power_step_kw)
                * charging_power_step_kw
            )

        # Use the vehicle's configured physical minimum when supplied. The
        # historical 1.4 kW fallback remains for compatibility callers.
        if available + 1e-9 < minimum_charging_power_kw:
            return 0

        if effective_start is not None:
            if interval_start is not None:
                # Express the start the way the caller's interval is (it may be
                # timezone-aware): an offset from the interval's own start.
                local_start = _as_ha_local_naive(interval_start)
                if effective_start <= local_start:
                    effective_start = interval_start
                else:
                    effective_start = interval_start + (effective_start - local_start)
            return _EVIntervalPower(available, effective_start)
        return available

    async def plan_charging(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        resolved_capacity: ResolvedEVBatteryCapacity,
        charger_power_kw: float = 7.0,
        priority: ChargingPriority = ChargingPriority.SOLAR_PREFERRED,
        max_grid_price_cents: Optional[float] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations] = None,
        no_grid: bool = False,
        grid_after_floor: bool = False,
        home_battery_floor_pct: float = 0.0,
        preserve_home_battery: bool = False,
        home_battery_soc: Optional[float] = None,
        deadline_lead: timedelta = timedelta(0),
    ) -> ChargingPlan:
        """
        Create optimal charging plan.

        Args:
            vehicle_id: Vehicle identifier
            current_soc: Current state of charge (%)
            target_soc: Target state of charge (%)
            target_time: Optional deadline (must be charged by this time)
            resolved_capacity: Explicit shared capacity-resolution result
            charger_power_kw: Maximum charger power
            priority: Charging priority strategy
            no_grid: The car never draws grid for its own charging; it may use
                solar and the home battery energy above the floor
            grid_after_floor: With no_grid, grid is allowed under the normal
                priority/price rules once that battery energy is used
            home_battery_floor_pct: Home battery floor for EV use (%)
            preserve_home_battery: The car may not use the home battery
            home_battery_soc: Current home battery level (%), None if unknown
            deadline_lead: Spare time a must-reach plan keeps before its
                deadline when the hours allow it

        Returns:
            ChargingPlan with optimal windows
        """
        if not isinstance(resolved_capacity, ResolvedEVBatteryCapacity):
            raise TypeError("resolved_capacity must be a ResolvedEVBatteryCapacity")
        battery_capacity_kwh = resolved_capacity.effective_battery_capacity_kwh

        # Calculate energy needed
        soc_delta = target_soc - current_soc
        if soc_delta <= 0:
            return ChargingPlan(
                vehicle_id=vehicle_id,
                current_soc=current_soc,
                target_soc=target_soc,
                target_time=target_time.isoformat() if target_time else None,
                energy_needed_kwh=0,
                **resolved_capacity.to_dict(),
                can_meet_target=True,
                priority=priority.value,
                max_grid_price_cents=max_grid_price_cents,
            )

        energy_needed_kwh = (soc_delta / 100) * battery_capacity_kwh / self.CHARGING_EFFICIENCY

        # Calculate hours until deadline
        if target_time:
            now = _ha_local_now_naive()
            # Convert target_time to naive local time for comparison
            target_time_local = target_time
            if target_time.tzinfo is not None:
                try:
                    target_time_local = _as_ha_local_naive(target_time)
                except Exception:
                    target_time_local = target_time.replace(tzinfo=None)
            # Exact hours available until departure — ceil to include the partial final hour
            import math
            hours_available = max(1, math.ceil((target_time_local - now).total_seconds() / 3600))
        else:
            hours_available = 24

        # Get forecasts
        surplus_forecast = await self.surplus_forecaster.forecast_surplus(hours_available)
        price_forecast = await self.price_forecaster.get_price_forecast(hours_available)

        # Get battery power schedule for dynamic power sharing
        # EV uses remaining grid capacity when battery is also charging
        # Both charge during cheap/solar periods - we just share the available power
        battery_power_schedule = await self._get_battery_power_schedule(hours_available)
        if battery_power_schedule:
            _LOGGER.debug(
                f"Battery charging in {len(battery_power_schedule)} hours - "
                f"EV will share grid capacity "
                f"(max {self._get_grid_capacity_kw():.1f}kW)"
            )

        common = {
            "battery_power_schedule": battery_power_schedule,
            "reserved_ev_power_schedule": reserved_ev_power_schedule,
            "minimum_charging_power_kw": minimum_charging_power_kw,
            "charging_power_step_kw": charging_power_step_kw,
        }

        async def plan_by_priority(energy_kwh: float, start: Optional[datetime]) -> ChargingPlan:
            args = (
                vehicle_id, current_soc, target_soc, target_time,
                energy_kwh, charger_power_kw, surplus_forecast,
            )
            if priority == ChargingPriority.SOLAR_ONLY:
                return await self._plan_solar_only(
                    *args, price_forecast=price_forecast, available_from=start, **common,
                )
            if priority == ChargingPriority.SOLAR_PREFERRED and target_time is not None:
                return await self._plan_solar_preferred(
                    *args, price_forecast, max_grid_price_cents=max_grid_price_cents,
                    available_from=start, **common,
                )
            if priority in (ChargingPriority.COST_OPTIMIZED, ChargingPriority.SOLAR_PREFERRED):
                return await self._plan_cost_optimized(
                    *args, price_forecast, max_grid_price_cents=max_grid_price_cents,
                    available_from=start, **common,
                )
            return await self._plan_time_critical(
                *args, price_forecast, available_from=start,
                deadline_lead=deadline_lead, **common,
            )

        if not no_grid or priority == ChargingPriority.SOLAR_ONLY:
            plan = await plan_by_priority(energy_needed_kwh, available_from)
        else:
            # Solar + home battery: spare solar first, then the battery energy
            # above the floor in the other intervals. Battery windows cost
            # nothing and are not subject to the grid price cap. Grid follows
            # the normal rules only once that energy is used, if allowed.
            solar = await self._plan_solar_only(
                vehicle_id, current_soc, target_soc, target_time,
                energy_needed_kwh, charger_power_kw, surplus_forecast,
                price_forecast=price_forecast, available_from=available_from, **common,
            )
            windows = list(solar.windows)
            remaining = energy_needed_kwh - solar.estimated_solar_kwh
            battery_left, battery_kw = (
                (0.0, 0.0) if preserve_home_battery
                else self._home_battery_supply(home_battery_soc, home_battery_floor_pct)
            )
            # Same charger cap, amp step and minimum as the other sources.
            battery_power = self._get_available_ev_power(
                "", charger_power_kw, {}, solar_surplus_kw=battery_kw,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
                allow_grid_import=False,
            )
            solar_spans = [
                (_forecast_instant(w.start_time), _forecast_instant(w.end_time)) for w in windows
            ]
            now = _ha_local_now_naive()
            if available_from is not None:
                now = max(now, _as_ha_local_naive(available_from))
            deadline = _as_ha_local_naive(target_time) if target_time is not None else None
            prices = self._planning_price_intervals(price_forecast, reserved_ev_power_schedule)
            repeated_hours = _repeated_forecast_local_hours([price.hour for price in prices])
            grid_allowed = grid_after_floor and not preserve_home_battery
            solar_windows = windows
            solar_remaining = remaining
            solar_battery_left = battery_left
            # Battery-supplied charging still flows through a shared charger
            # circuit, so each battery window leaves room for other cars.
            circuit_reservations = (
                _EVPowerReservations((), (), circuit=reserved_ev_power_schedule.circuit)
                if isinstance(reserved_ev_power_schedule, _EVPowerReservations)
                and reserved_ev_power_schedule.circuit
                else None
            )

            async def battery_then_grid(latest_first, battery_deadline):
                """Battery windows (latest or earliest first), then grid after the floor."""
                windows = list(solar_windows)
                remaining, battery_left, floor_at = solar_remaining, solar_battery_left, None
                order = reversed(range(len(prices))) if latest_first else range(len(prices))
                for index in order:
                    price = prices[index]
                    if battery_power <= 0 or remaining <= 1e-9 or battery_left <= 1e-9:
                        break
                    bounds = _bounded_price_interval(prices, index, now, battery_deadline)
                    if bounds is None:
                        continue
                    start, end = bounds
                    hours = (end - start).total_seconds() / 3600
                    native = bool(price.end_time) or price.period == "epex"
                    if not native and hours < 0.1:
                        continue
                    start_utc = _forecast_instant(start.isoformat())
                    end_utc = _forecast_instant(end.isoformat())
                    if any(start_utc < s_end and s_start < end_utc for s_start, s_end in solar_spans):
                        continue
                    window_power = battery_power
                    if circuit_reservations is not None:
                        window_power = self._get_available_ev_power(
                            price.hour, charger_power_kw, {}, solar_surplus_kw=battery_kw,
                            reserved_ev_power_schedule=circuit_reservations,
                            minimum_charging_power_kw=minimum_charging_power_kw,
                            charging_power_step_kw=charging_power_step_kw,
                            allow_grid_import=False,
                            interval_start=start_utc,
                        )
                        if window_power <= 0:
                            continue
                    energy = min(window_power * hours, remaining, battery_left)
                    if latest_first:
                        start = end - timedelta(hours=energy / window_power)
                    else:
                        end = start + timedelta(hours=energy / window_power)
                    local_hour = _parse_forecast_hour_local_naive(price.hour).replace(
                        minute=0, second=0, microsecond=0,
                    ).isoformat()
                    display_start, window_end = _price_window_times(
                        start, end, native or local_hour in repeated_hours,
                    )
                    windows.append(PlannedChargingWindow(
                        start_time=display_start, end_time=window_end, source="home_battery",
                        estimated_power_kw=window_power, estimated_energy_kwh=energy,
                        price_cents_kwh=0.0, reason="home_battery",
                    ))
                    if floor_at is None or _forecast_instant(window_end) > _forecast_instant(floor_at):
                        floor_at = window_end
                    remaining -= energy
                    battery_left -= energy

                if remaining > 1e-9 and grid_allowed and battery_left <= 1e-9:
                    # The floor is reached: normal priority/price rules from then on.
                    floor_instant = _forecast_instant(floor_at) if floor_at else None
                    windows = [
                        w for w in windows
                        if floor_instant is not None and _forecast_instant(w.start_time) < floor_instant
                    ]
                    after_floor = await plan_by_priority(
                        energy_needed_kwh - sum(w.estimated_energy_kwh for w in windows),
                        floor_instant or available_from,
                    )
                    windows += after_floor.windows
                return windows

            # With a departure, use the battery as late as possible so the car
            # is ready just before it leaves and the battery stays available
            # until then. Grid only follows the floor, so when the battery
            # cannot cover the car, leave time after it for the grid remainder
            # (plus an hour), and keep the battery-first plan if the later one
            # would fit less energy (cheap grid periods already passed). With
            # no departure the car charges now. Live 2026-12-01: TESSY (05:00
            # departure) drained the Powerwall into the car from 15:37 because
            # grid-after-floor was on.
            battery_deadline = deadline
            needs_grid = grid_allowed and remaining > battery_left + 1e-9
            if deadline is not None and needs_grid:
                grid_hours = (remaining - battery_left) / max(charger_power_kw, 0.1) + 1.0
                battery_deadline = deadline - timedelta(hours=grid_hours)
            if battery_deadline is not None and battery_deadline > now:
                windows = await battery_then_grid(True, battery_deadline)
                if needs_grid:
                    earliest = await battery_then_grid(False, deadline)
                    if (sum(w.estimated_energy_kwh for w in earliest)
                            > sum(w.estimated_energy_kwh for w in windows) + 1e-6):
                        windows = earliest
            else:
                windows = await battery_then_grid(False, deadline)
            windows.sort(key=lambda w: _forecast_instant(w.start_time))

            planned_kwh = sum(w.estimated_energy_kwh for w in windows)
            grid_windows = [w for w in windows if w.source.startswith("grid")]
            can_meet = planned_kwh >= energy_needed_kwh * 0.9
            warning = None
            if not can_meet and grid_allowed:
                warning = f"Planned {planned_kwh:.1f}kWh but need {energy_needed_kwh:.1f}kWh"
            elif not can_meet:
                sources = "Spare solar" if preserve_home_battery else "Solar and home battery"
                warning = (
                    f"{sources} can provide {planned_kwh:.1f} of "
                    f"{energy_needed_kwh:.1f} kWh needed without grid"
                )
            plan = ChargingPlan(
                vehicle_id=vehicle_id,
                current_soc=current_soc,
                target_soc=target_soc,
                target_time=target_time.isoformat() if target_time else None,
                energy_needed_kwh=energy_needed_kwh,
                windows=windows,
                estimated_solar_kwh=sum(
                    w.estimated_energy_kwh for w in windows if w.source == "solar_surplus"
                ),
                estimated_grid_kwh=sum(w.estimated_energy_kwh for w in grid_windows),
                estimated_cost_cents=sum(
                    w.estimated_energy_kwh * w.price_cents_kwh for w in grid_windows
                ),
                confidence=0.8 if can_meet else 0.5,
                can_meet_target=can_meet,
                warning=warning,
            )

        plan.battery_capacity_kwh = resolved_capacity.battery_capacity_kwh
        plan.effective_battery_capacity_kwh = (
            resolved_capacity.effective_battery_capacity_kwh
        )
        plan.battery_capacity_source = resolved_capacity.battery_capacity_source
        plan.priority = priority.value
        plan.max_grid_price_cents = max_grid_price_cents
        return plan

    async def _plan_solar_only(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: Optional[List[PriceForecast]] = None,
        battery_power_schedule: Dict[str, float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """Plan charging using only solar surplus with dynamic power sharing."""
        windows = []
        energy_allocated = 0
        total_confidence = 0
        battery_power_schedule = battery_power_schedule or {}
        now = _ha_local_now_naive()
        if available_from is not None:
            now = max(now, _as_ha_local_naive(available_from))
        target_time_local = (
            _as_ha_local_naive(target_time)
            if target_time is not None and target_time.tzinfo is not None
            else target_time
        )
        policy = await self._get_solar_surplus_config()
        surplus_by_hour = {_forecast_hour_key(row.hour): row for row in surplus_forecast}
        prices = price_forecast
        if prices is None:
            # Direct callers without a price policy still supply hourly solar.
            prices = [PriceForecast(row.hour, 0.0, 0.0, "solar") for row in surplus_forecast]
        prices = self._planning_price_intervals(prices, reserved_ev_power_schedule)
        repeated_hours = _repeated_forecast_local_hours([price.hour for price in prices])
        for index, price in enumerate(prices):
            if energy_allocated >= energy_needed_kwh:
                break
            forecast = surplus_by_hour.get(_forecast_hour_key(price.hour))
            if forecast is None or forecast.surplus_kw < 1.0:
                continue
            if price_forecast is not None and not solar_surplus_price_allows_charging(
                price.export_cents, policy,
            ):
                continue
            bounds = _bounded_price_interval(prices, index, now, target_time_local)
            if bounds is None:
                continue
            start, end = bounds
            available_hours = (end - start).total_seconds() / 3600
            native = bool(price.end_time) or price.period == "epex"
            if not native and available_hours < 0.1:
                continue
            local = _parse_forecast_hour_local_naive(price.hour)
            hour_key = local.replace(minute=0, second=0, microsecond=0).isoformat()
            power = self._get_available_ev_power(
                hour_key, charger_power_kw, battery_power_schedule,
                solar_surplus_kw=forecast.surplus_kw,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
                allow_grid_import=False,
                interval_start=start,
                interval_end=end,
            )
            if power <= 0:
                continue
            start = getattr(power, "start", start)
            available_hours = (end - start).total_seconds() / 3600
            energy = min(power * available_hours, energy_needed_kwh - energy_allocated)
            end = min(end, start + timedelta(hours=energy / power))
            display_start, display_end = _price_window_times(start, end, native or hour_key in repeated_hours)
            windows.append(PlannedChargingWindow(
                start_time=display_start, end_time=display_end, source="solar_surplus",
                estimated_power_kw=power, estimated_energy_kwh=energy,
                price_cents_kwh=float(price.export_cents or 0), reason="solar_forecast",
            ))
            energy_allocated += energy
            total_confidence += forecast.confidence

        # Calculate averages
        avg_confidence = total_confidence / len(windows) if windows else 0
        can_meet = energy_allocated >= energy_needed_kwh * 0.9  # 90% is acceptable

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat() if target_time else None,
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=energy_allocated,
            estimated_grid_kwh=0,
            estimated_cost_cents=0,
            confidence=avg_confidence,
            can_meet_target=can_meet,
            warning=None if can_meet else f"Solar only can provide {energy_allocated:.1f} of {energy_needed_kwh:.1f} kWh needed",
        )

        return plan

    async def _plan_solar_preferred(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: List[PriceForecast],
        battery_power_schedule: Dict[str, float] = None,
        max_grid_price_cents: Optional[float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """Plan charging preferring solar, falling back to offpeak grid with dynamic power sharing."""
        grid_energy = 0
        total_cost = 0
        battery_power_schedule = battery_power_schedule or {}
        now = _ha_local_now_naive()
        if available_from is not None:
            now = max(now, _as_ha_local_naive(available_from))
        target_time_local = (
            _as_ha_local_naive(target_time)
            if target_time is not None and target_time.tzinfo is not None
            else target_time
        )
        price_forecast = self._planning_price_intervals(price_forecast, reserved_ev_power_schedule)
        repeated_price_hours = _repeated_forecast_local_hours(
            [price.hour for price in price_forecast]
        )
        solar = await self._plan_solar_only(
            vehicle_id, current_soc, target_soc, target_time, energy_needed_kwh,
            charger_power_kw, surplus_forecast, price_forecast=price_forecast,
            battery_power_schedule=battery_power_schedule,
            reserved_ev_power_schedule=reserved_ev_power_schedule,
            minimum_charging_power_kw=minimum_charging_power_kw,
            charging_power_step_kw=charging_power_step_kw,
            available_from=available_from,
        )
        windows = list(solar.windows)
        solar_energy = solar.estimated_solar_kwh
        total_confidence = solar.confidence * len(windows)
        solar_intervals = {(_forecast_instant(w.start_time), _forecast_instant(w.end_time)) for w in windows}
        used_grid_intervals = set()

        # Second pass: fill with cheapest grid hours if needed
        # Sort by price (cheapest first) to prefer offpeak/cheap hours
        # Cheap hours are when battery also charges - use dynamic power sharing
        remaining_energy = energy_needed_kwh - solar_energy
        if remaining_energy > 0 and price_forecast:
            # Sort all hours by price (cheapest first)
            sorted_by_price = sorted(enumerate(price_forecast), key=lambda item: item[1].import_cents)

            for index, price_data in sorted_by_price:
                if grid_energy >= remaining_energy:
                    break

                hour_dt = _parse_forecast_hour_local_naive(price_data.hour)
                if hour_dt is None:
                    continue
                interval_key = _forecast_interval_identity(price_data)
                if interval_key in used_grid_intervals:
                    continue
                bounds = _bounded_price_interval(price_forecast, index, now, target_time_local)
                if bounds is None:
                    continue
                planned_start, end_dt = bounds
                if solar_intervals:
                    start_utc = _forecast_instant(planned_start.isoformat())
                    end_utc = _forecast_instant(end_dt.isoformat())
                    if any(start_utc < solar_end and solar_start < end_utc
                           for solar_start, solar_end in solar_intervals):
                        continue
                usable_fraction = (end_dt - planned_start).total_seconds() / 3600
                native_interval = bool(getattr(price_data, "end_time", None)) or price_data.period == "epex"
                if not native_interval and usable_fraction < 0.1:
                    continue
                hour_key = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()

                # Skip hours that fall inside a demand window (unless override set)
                if self._is_grid_charging_blocked_at(hour_dt):
                    continue

                source = (
                    f"grid_{price_data.period}"
                    if price_data.period
                    else "grid_cheap"
                )
                if not is_smart_schedule_grid_price_allowed(
                    source=source,
                    price_cents=price_data.import_cents,
                    max_grid_price_cents=max_grid_price_cents,
                    priority=ChargingPriority.SOLAR_PREFERRED,
                ):
                    continue

                # Dynamic power sharing: cheap hours = battery charging too
                available_power = self._get_available_ev_power(
                    hour_key,
                    charger_power_kw,
                    battery_power_schedule,
                    interval_start=planned_start,
                    interval_end=end_dt,
                    solar_surplus_kw=0,  # No solar during grid-only hours
                    reserved_ev_power_schedule=reserved_ev_power_schedule,
                    minimum_charging_power_kw=minimum_charging_power_kw,
                    charging_power_step_kw=charging_power_step_kw,
                )

                if available_power < minimum_charging_power_kw:
                    continue  # Not enough capacity, try next hour
                if getattr(available_power, "start", planned_start) > planned_start:
                    planned_start = available_power.start
                    usable_fraction = (end_dt - planned_start).total_seconds() / 3600

                energy_this_hour = min(
                    available_power * usable_fraction,
                    remaining_energy - grid_energy,
                )
                planned_end = end_dt
                if energy_this_hour + 1e-9 < available_power * usable_fraction:
                    planned_end = planned_start + timedelta(
                        hours=energy_this_hour / available_power
                    )
                local_hour = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
                display_start, display_end = _price_window_times(
                    planned_start, planned_end, native_interval or local_hour in repeated_price_hours,
                )

                # Label source based on period type
                reason = "offpeak_rate" if price_data.period == "offpeak" else "cheap_rate"

                windows.append(PlannedChargingWindow(
                    start_time=display_start,
                    end_time=display_end,
                    source=source,
                    estimated_power_kw=available_power,
                    estimated_energy_kwh=energy_this_hour,
                    price_cents_kwh=price_data.import_cents,
                    reason=reason,
                ))

                used_grid_intervals.add(interval_key)
                grid_energy += energy_this_hour
                total_cost += energy_this_hour * price_data.import_cents
                total_confidence += 0.9  # Grid is reliable

        # Sort windows by time
        windows.sort(key=lambda w: _forecast_instant(w.start_time))

        # Check if we can meet target
        total_energy = solar_energy + grid_energy
        can_meet = total_energy >= energy_needed_kwh * 0.9

        # Generate warning if target can't be met
        warning = None
        if not can_meet:
            if not windows:
                warning = "No charging windows available - check price/solar forecast"
            elif solar_energy == 0 and grid_energy == 0:
                warning = "No solar or grid windows could be planned"
            else:
                warning = f"Planned {total_energy:.1f}kWh but need {energy_needed_kwh:.1f}kWh"

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat() if target_time else None,
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=solar_energy,
            estimated_grid_kwh=grid_energy,
            estimated_cost_cents=total_cost,
            confidence=total_confidence / len(windows) if windows else 0,
            can_meet_target=can_meet,
            warning=warning,
        )

        return plan

    async def _plan_cost_optimized(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: List[PriceForecast],
        battery_power_schedule: Dict[str, float] = None,
        max_grid_price_cents: Optional[float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """
        Plan charging to minimize cost while meeting departure deadline.

        Strategy:
        1. Get all available charging windows before departure time
        2. Sort by price (cheapest first), with solar surplus as free (0 cost)
        3. Select cheapest windows until energy requirement is met
        4. If deadline is tight, prioritize meeting deadline over cost
        5. Dynamic power sharing: adjust EV amps based on battery charge rate

        Example scenarios:
        - Plugged in at 11am with 1c/kWh price -> charge immediately
        - Arrive home 6pm at 58c/kWh, depart 6am with 15-20c overnight -> wait for cheap overnight
        - Battery charging at 5kW during cheap period -> EV charges at reduced rate
        """
        now = _ha_local_now_naive()
        if available_from is not None:
            now = max(now, _as_ha_local_naive(available_from))
        battery_power_schedule = battery_power_schedule or {}

        # Convert target_time to naive local time for comparison
        # Price forecast hours are stored as naive local time strings
        target_time_local = None
        if target_time:
            if target_time.tzinfo is not None:
                target_time_local = _as_ha_local_naive(target_time)
            else:
                target_time_local = target_time

        _LOGGER.info(
            f"Planning cost-optimized charging: need {energy_needed_kwh:.1f}kWh, "
            f"charger={charger_power_kw}kW, target_time={target_time} (local: {target_time_local})"
        )

        # Build charging options from price forecast (within deadline)
        charging_options = []
        price_forecast = self._planning_price_intervals(price_forecast, reserved_ev_power_schedule)
        repeated_price_hours = _repeated_forecast_local_hours(
            [price.hour for price in price_forecast]
        )
        surplus_by_hour = {
            key: forecast
            for forecast in surplus_forecast
            if (key := _forecast_hour_key(forecast.hour)) is not None
        }
        solar_policy = await self._get_solar_surplus_config()

        for i, price in enumerate(price_forecast):
            try:
                hour_dt = _parse_forecast_hour_local_naive(price.hour)
                if hour_dt is None:
                    continue
            except Exception:
                continue

            bounds = _bounded_price_interval(price_forecast, i, now, target_time_local)
            if bounds is None:
                continue
            bounded_start, hour_end = bounds
            usable_fraction = (hour_end - bounded_start).total_seconds() / 3600
            native_interval = bool(getattr(price, "end_time", None)) or price.period == "epex"
            if not native_interval and usable_fraction <= 0.1:
                continue

            # Check for solar surplus at this hour
            surplus = surplus_by_hour.get(_forecast_hour_key(price.hour))
            solar_available = surplus.surplus_kw if surplus is not None else 0
            local_hour = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
            keep_offset = native_interval or local_hour in repeated_price_hours
            display_start, display_end = _price_window_times(bounded_start, hour_end, keep_offset)
            option_identity = _forecast_interval_identity(price)

            solar_power = self._get_available_ev_power(
                local_hour, charger_power_kw, battery_power_schedule,
                solar_surplus_kw=solar_available,
                interval_start=bounded_start,
                interval_end=hour_end,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
                allow_grid_import=False,
            )

            def option_span(power: float) -> dict[str, Any]:
                # The battery may own the start of the interval: the option
                # begins where the car's share does.
                start = max(bounded_start, getattr(power, "start", bounded_start))
                if start == bounded_start:
                    shown_start, shown_end = display_start, display_end
                else:
                    shown_start, shown_end = _price_window_times(start, hour_end, keep_offset)
                return {
                    "hour": shown_start,
                    "bounded_start": start,
                    "end_time": shown_end,
                    "usable_fraction": (hour_end - start).total_seconds() / 3600,
                }

            solar_option = None
            if solar_power > 0 and solar_surplus_price_allows_charging(price.export_cents, solar_policy):
                solar_option = {
                    "hour": display_start,
                    "hour_dt": hour_dt,
                    "bounded_start": bounded_start,
                    "preserve_offset": keep_offset,
                    "end_time": display_end,
                    "identity": option_identity,
                    "source": "solar_surplus",
                    "power_kw": solar_power,
                    "cost_cents": price.export_cents,
                    "actual_price": price.import_cents,  # Store actual price for reference
                    "confidence": surplus.confidence if surplus is not None else 0.5,
                    "usable_fraction": usable_fraction,
                    **option_span(solar_power),
                }
                charging_options.append(solar_option)

            # Grid option. Respect the home battery's optimizer allocation and
            # use only remaining site capacity. Free/negative grid can use all
            # remaining headroom; paid grid still yields forecast solar first.
            available_power = self._get_available_ev_power(
                local_hour,
                charger_power_kw,
                battery_power_schedule,
                solar_surplus_kw=solar_available,
                interval_start=bounded_start,
                interval_end=hour_end,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
            )
            if solar_option is not None:
                solar_option["budget_kw"] = max(available_power, solar_power)

            # When grid is free (0c) or negative, use full charger power - don't reduce for solar
            # Solar forecast is uncertain, but free grid is guaranteed
            if price.import_cents <= FREE_GRID_PRICE_EPSILON_CENTS:
                grid_power = available_power
            else:
                grid_power = min(
                    available_power,
                    charger_power_kw - max(0, solar_available),
                )

            # Skip grid hours that fall inside a demand-charge peak window unless
            # the user has opted into grid charging during demand windows.
            grid_blocked = self._is_grid_charging_blocked_at(hour_dt)
            grid_source = f"grid_{price.period}"
            price_allowed = is_smart_schedule_grid_price_allowed(
                source=grid_source,
                price_cents=price.import_cents,
                max_grid_price_cents=max_grid_price_cents,
                priority=ChargingPriority.COST_OPTIMIZED,
            )

            if (
                grid_power > 0.5
                and not grid_blocked
                and price_allowed
            ):  # At least 0.5kW from grid
                charging_options.append({
                    "hour": display_start,
                    "hour_dt": hour_dt,
                    "bounded_start": bounded_start,
                    "preserve_offset": keep_offset,
                    "end_time": display_end,
                    "identity": option_identity,
                    "source": grid_source,
                    "power_kw": grid_power,
                    "budget_kw": available_power,
                    "cost_cents": price.import_cents,
                    "actual_price": price.import_cents,
                    "confidence": 0.95,
                    "usable_fraction": usable_fraction,
                    **option_span(available_power),
                })

        # Log available options
        if charging_options:
            prices = [opt["cost_cents"] for opt in charging_options]
            grid_options = [opt for opt in charging_options if opt["source"].startswith("grid")]
            negative_price_windows = [opt for opt in grid_options if opt["cost_cents"] < 0]
            free_grid_windows = [
                opt
                for opt in grid_options
                if opt["cost_cents"] <= FREE_GRID_PRICE_EPSILON_CENTS
            ]

            _LOGGER.info(
                f"Found {len(charging_options)} charging options, "
                f"prices range: {min(prices):.1f}c - {max(prices):.1f}c"
            )

            # Log special pricing conditions
            if negative_price_windows:
                _LOGGER.info(
                    f"💰 {len(negative_price_windows)} negative price windows available "
                    f"(get PAID to charge!) - cheapest: {min(opt['cost_cents'] for opt in negative_price_windows):.1f}c/kWh"
                )
            if free_grid_windows:
                _LOGGER.info(
                    f"⚡ {len(free_grid_windows)} free grid windows available (0c/kWh) - "
                    f"preferring over solar forecast"
                )

        # Sort by cost (cheapest first)
        # Secondary sort by time to prefer earlier slots at same price
        # Third: when grid is free/negative, prefer it over solar (grid is guaranteed, solar is forecast)
        #
        # Paid grid before a departure is the exception: at equal prices it
        # takes the latest slots. A paid top-up exists only because the
        # cheaper windows look short of the target, and that shortfall moves
        # with every replan (a power-shared Wall Connector pilot halves while
        # the other car charges). Taking the earliest 31c hour started the car
        # at once, two days before departure, from a Powerwall at 17%, and the
        # next replan dropped the window again: three start/stop cycles in 45
        # minutes (TESSY, 2026-12-19). Placed just before the departure, the
        # top-up waits until the cheaper windows have run and is only bought
        # if they really fell short. Without a departure the horizon slides,
        # so latest-first would postpone forever: keep earliest there.
        paid_grid_latest_first = target_time_local is not None

        def sort_key(x):
            cost = x["cost_cents"]
            time = x["hour_dt"]
            # Treat tariff rounding noise at or below the shared free-price
            # threshold as zero. When grid is free/negative, prefer it over
            # forecast solar because grid availability is guaranteed.
            effective_cost = (
                0
                if x["source"].startswith("grid")
                and cost <= FREE_GRID_PRICE_EPSILON_CENTS
                else cost
            )
            # 0 = grid (preferred), 1 = solar
            source_pref = (
                0
                if x["source"].startswith("grid")
                and cost <= FREE_GRID_PRICE_EPSILON_CENTS
                else 1
            )
            paid_grid_late = (
                paid_grid_latest_first
                and x["source"].startswith("grid")
                and cost > FREE_GRID_PRICE_EPSILON_CENTS
            )
            seconds = (time - datetime.min).total_seconds()
            return (
                effective_cost,
                source_pref,
                1 if paid_grid_late else 0,
                -seconds if paid_grid_late else seconds,
            )

        charging_options.sort(key=sort_key)

        # Log top 5 cheapest options
        for i, opt in enumerate(charging_options[:5]):
            price_note = ""
            if opt["cost_cents"] < 0:
                price_note = " 💰 GET PAID"
            elif (
                opt["cost_cents"] <= FREE_GRID_PRICE_EPSILON_CENTS
                and opt["source"].startswith("grid")
            ):
                price_note = " ⚡ FREE"
            _LOGGER.debug(
                f"  Option {i+1}: {opt['hour_dt'].strftime('%H:%M')} - "
                f"{opt['cost_cents']:.1f}c/kWh ({opt['source']}){price_note}"
            )

        # Allocate energy to cheapest windows
        windows = []
        energy_allocated = 0
        solar_energy = 0
        grid_energy = 0
        total_cost = 0
        used_intervals: Dict[Any, set] = {}
        interval_power_kw: Dict[Any, float] = {}

        for option in charging_options:
            if energy_allocated >= energy_needed_kwh:
                break

            # Skip duplicate source intervals, but allow distinct EPEX slots
            # within the same clock hour to contribute independently. A paid
            # grid option is sized as the top-up above forecast solar, so it
            # shares its interval with the solar option ("spare solar first,
            # then grid at or below your price limit"). Free grid already uses
            # all headroom and claims the whole interval.
            interval_key = option["identity"]
            family = "solar" if "solar" in option["source"] else "grid"
            claimed = used_intervals.setdefault(interval_key, set())
            if family in claimed:
                continue

            usable = option.get("usable_fraction", 1.0)
            if claimed:
                # The other family already uses part of this interval. Keep
                # the pair within the charger and the interval's EV budget
                # (site import headroom plus spare solar).
                other_kw = interval_power_kw.get(interval_key, 0.0)
                option = {
                    **option,
                    "power_kw": min(
                        option["power_kw"],
                        option["budget_kw"] - other_kw,
                        charger_power_kw - other_kw,
                    ),
                }
                if option["power_kw"] <= 0.5:
                    continue
            energy_this_hour = min(option["power_kw"] * usable, energy_needed_kwh - energy_allocated)
            hour_dt = option["hour_dt"]
            start_time = option["hour"]
            end_time = option["end_time"]
            if energy_this_hour + 1e-9 < option["power_kw"] * usable:
                bounded_start = option["bounded_start"]
                bounded_end = bounded_start + timedelta(hours=energy_this_hour / option["power_kw"])
                start_time, end_time = _price_window_times(
                    bounded_start, bounded_end, option["preserve_offset"],
                )

            windows.append(PlannedChargingWindow(
                start_time=start_time,
                end_time=end_time,
                source=option["source"],
                estimated_power_kw=option["power_kw"],
                estimated_energy_kwh=energy_this_hour,
                price_cents_kwh=option["cost_cents"],
                reason="cost_optimized",
            ))

            energy_allocated += energy_this_hour
            if "solar" in option["source"]:
                solar_energy += energy_this_hour
            else:
                grid_energy += energy_this_hour
                total_cost += energy_this_hour * option["cost_cents"]

            if family == "grid" and option["cost_cents"] <= FREE_GRID_PRICE_EPSILON_CENTS:
                claimed.update(("solar", "grid"))
            else:
                claimed.add(family)
            interval_power_kw[interval_key] = (
                interval_power_kw.get(interval_key, 0.0) + option["power_kw"]
            )

        # Sort windows by time for display
        windows.sort(key=lambda w: _forecast_instant(w.start_time))

        # Calculate if we can meet target
        can_meet = energy_allocated >= energy_needed_kwh * 0.9
        warning = None
        if not can_meet:
            warning = (
                f"Planned {energy_allocated:.1f}kWh but need "
                f"{energy_needed_kwh:.1f}kWh within configured price and "
                "site limits"
            )

        # Log the plan
        _LOGGER.info(
            f"Cost-optimized plan: {len(windows)} windows, "
            f"{solar_energy:.1f}kWh solar + {grid_energy:.1f}kWh grid, "
            f"est cost ${total_cost/100:.2f}, can_meet={can_meet}"
        )

        # Log each window
        for w in windows:
            _LOGGER.debug(
                f"  Window: {w.start_time[:16]} - {w.price_cents_kwh:.1f}c/kWh "
                f"({w.source}, {w.estimated_energy_kwh:.1f}kWh)"
            )

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat() if target_time else None,
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=solar_energy,
            estimated_grid_kwh=grid_energy,
            estimated_cost_cents=total_cost,
            confidence=0.8 if can_meet else 0.5,
            can_meet_target=can_meet,
            warning=warning,
        )

        return plan

    async def _plan_time_critical(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: List[PriceForecast],
        battery_power_schedule: Dict[str, float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float] | _EVPowerReservations] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
        deadline_lead: timedelta = timedelta(0),
    ) -> ChargingPlan:
        """Plan charging to meet deadline, minimizing cost as secondary goal.

        With ``deadline_lead`` the plan finishes that much early, and uses the
        time held back only for energy that does not fit before it.
        """
        battery_power_schedule = battery_power_schedule or {}

        if not target_time:
            # No deadline, use cost-optimized
            return await self._plan_cost_optimized(
                vehicle_id, current_soc, target_soc, target_time,
                energy_needed_kwh, charger_power_kw,
                surplus_forecast, price_forecast,
                battery_power_schedule=battery_power_schedule,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
                available_from=available_from,
            )

        # If the target can be met entirely inside guaranteed free-grid
        # windows, use those windows instead of deferring a time-critical plan
        # to the last paid hours before departure. Execution keeps battery
        # target control for these free windows and falls back to full EV rate
        # only when later paid deadline recovery is actually required.
        cost_plan = await self._plan_cost_optimized(
            vehicle_id,
            current_soc,
            target_soc,
            target_time,
            energy_needed_kwh,
            charger_power_kw,
            surplus_forecast,
            price_forecast,
            battery_power_schedule=battery_power_schedule,
            reserved_ev_power_schedule=reserved_ev_power_schedule,
            minimum_charging_power_kw=minimum_charging_power_kw,
            charging_power_step_kw=charging_power_step_kw,
            available_from=available_from,
        )
        if (
            cost_plan.can_meet_target
            and cost_plan.windows
            and all(_is_free_grid_window(window) for window in cost_plan.windows)
        ):
            for window in cost_plan.windows:
                window.reason = "target_deadline_free_grid"
            return cost_plan

        # energy_needed_kwh already includes CHARGING_EFFICIENCY.
        hours_needed = energy_needed_kwh / charger_power_kw
        now = _ha_local_now_naive()
        if available_from is not None:
            now = max(now, _as_ha_local_naive(available_from))

        # Convert target_time to naive local time for comparison
        # Price forecast hours are stored as naive local time strings
        target_time_local = target_time
        if target_time.tzinfo is not None:
            target_time_local = _as_ha_local_naive(target_time)

        # Exact hours available until departure — no padding
        import math
        hours_available = max(1, math.ceil((target_time_local - now).total_seconds() / 3600))

        if hours_needed > hours_available:
            # Can't meet target even charging continuously
            warning = f"Need {hours_needed:.1f}h but only {hours_available}h available"
        else:
            warning = None

        # Work backwards from deadline
        windows = []
        energy_allocated = 0
        solar_energy = 0
        grid_energy = 0
        total_cost = 0

        # Reverse matched forecast hours to work backwards. Amber price data can
        # contain historical rows, so positional zipping can attach the wrong
        # price to a future solar interval.
        surplus_by_hour = {
            key: surplus
            for surplus in surplus_forecast
            if (key := _forecast_hour_key(surplus.hour)) is not None
        }
        price_forecast = self._planning_price_intervals(price_forecast, reserved_ev_power_schedule)
        repeated_price_hours = _repeated_forecast_local_hours(
            [price.hour for price in price_forecast]
        )
        # Latest slots first up to the early finish, then the time held back
        # from its start, so a late car keeps charging without a gap.
        early_finish = target_time_local
        if deadline_lead:
            early_finish = _early_finish(now, target_time_local, deadline_lead)
        # Within each part, grid tops up the solar hours only when every hour
        # together still falls short of the target.
        indexes = range(len(price_forecast))
        slots = [
            (index, now, early_finish, True, top_up)
            for top_up in (False, True)
            for index in reversed(indexes)
        ]
        if deadline_lead:
            slots += [
                (index, early_finish, target_time_local, False, top_up)
                for top_up in (False, True)
                for index in indexes
            ]
        for index, slot_from, slot_until, latest_first, top_up in slots:
            price = price_forecast[index]
            surplus = surplus_by_hour.get(_forecast_hour_key(price.hour))
            if energy_allocated >= energy_needed_kwh:
                break

            hour_dt = _parse_forecast_hour_local_naive(price.hour)
            if hour_dt is None:
                continue

            bounds = _bounded_price_interval(price_forecast, index, slot_from, slot_until)
            if bounds is None:
                continue
            bounded_start, bounded_end = bounds
            usable_hours = (bounded_end - bounded_start).total_seconds() / 3600

            # Deadlines can take priority over a battery charge, while other
            # EVs still occupy supply. Price paid for grid import is secondary.
            hour_key = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
            surplus_kw = surplus.surplus_kw if surplus is not None else 0.0
            power_args = {
                "reserved_ev_power_schedule": reserved_ev_power_schedule,
                "minimum_charging_power_kw": minimum_charging_power_kw,
                "charging_power_step_kw": charging_power_step_kw,
                "interval_start": bounded_start,
            }
            solar_kw = self._get_available_ev_power(
                hour_key, charger_power_kw, {}, solar_surplus_kw=surplus_kw,
                allow_grid_import=False, **power_args,
            )
            if top_up and solar_kw <= 0:
                continue
            if solar_kw > 0 and not top_up:
                window_power_kw = solar_kw
                source = "solar_surplus"
                cost = 0
            else:
                if self._is_grid_charging_blocked_at(hour_dt):
                    continue
                # A top-up shares its hour with the solar window.
                window_power_kw = self._get_available_ev_power(
                    hour_key, charger_power_kw, {}, solar_surplus_kw=surplus_kw,
                    **power_args,
                ) - solar_kw
                source = f"grid_{price.period}"
                cost = price.import_cents

            available_kwh = window_power_kw * usable_hours
            remaining_kwh = energy_needed_kwh - energy_allocated
            energy_this_hour = min(available_kwh, remaining_kwh)
            if energy_this_hour <= 0:
                continue

            planned_start, planned_end = bounded_start, bounded_end
            if energy_this_hour + 1e-9 < available_kwh:
                duration = timedelta(hours=energy_this_hour / window_power_kw)
                if latest_first:
                    planned_start = max(bounded_end - duration, bounded_start)
                else:
                    planned_end = min(bounded_start + duration, bounded_end)

            local_hour = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
            display_start, display_end = _price_window_times(
                planned_start, planned_end,
                bool(getattr(price, "end_time", None)) or price.period == "epex" or local_hour in repeated_price_hours,
            )

            windows.append(PlannedChargingWindow(
                start_time=display_start,
                end_time=display_end,
                source=source,
                estimated_power_kw=window_power_kw,
                estimated_energy_kwh=energy_this_hour,
                price_cents_kwh=cost,
                reason="target_deadline",
            ))

            energy_allocated += energy_this_hour
            if source == "solar_surplus":
                solar_energy += energy_this_hour
            else:
                grid_energy += energy_this_hour
            total_cost += energy_this_hour * cost

        # Sort by instant, not ISO string, which misorders the two
        # offset-bearing occurrences of a repeated DST hour. Solar goes ahead
        # of the grid that tops it up.
        windows.sort(key=lambda window: (
            _forecast_instant(window.start_time),
            window.source != "solar_surplus",
        ))

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat(),
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=solar_energy,
            estimated_grid_kwh=grid_energy,
            estimated_cost_cents=total_cost,
            confidence=0.8,
            can_meet_target=energy_allocated >= energy_needed_kwh * 0.9,
            warning=warning,
        )

        return plan

    async def should_charge_now(
        self,
        vehicle_id: str,
        plan: ChargingPlan,
        current_surplus_kw: float,
        current_price_cents: Optional[float],
        battery_soc: float,
        current_export_price_cents: Optional[float] = None,
        is_time_critical: bool = False,
        solar_session_active: bool = False,
        no_grid: bool = False,
        charging_now: bool = False,
    ) -> Tuple[bool, str, str]:
        """
        Real-time decision: should we charge right now?

        ``charging_now`` (the car is already charging under this schedule)
        lets a running grid charge continue across a short gap before the
        next planned grid window instead of stopping and restarting.

        ``no_grid`` (the car may not import grid now) disables every
        unplanned grid start: free, cheap, better-than-planned and negative.

        Strategy:
        1. If grid energy is currently free, charge under site/battery control
        2. For time_critical mode: prioritize meeting deadline over paid charging
        3. For other modes: respect home battery priority (min SoC)
        4. If in a planned window from cost-optimized plan, charge
        5. For solar-first modes, opportunistically charge on solar surplus
        6. Opportunistic: charge if current price is very cheap (< plan avg or < 10c)
        7. Otherwise wait for planned windows or better prices

        Args:
            vehicle_id: Vehicle identifier
            plan: Current charging plan
            current_surplus_kw: Current solar surplus
            current_price_cents: Current import price
            battery_soc: Current home battery SoC
            is_time_critical: If True, meeting deadline takes priority over battery/price

        Returns:
            Tuple of (should_charge, reason, source)
        """
        now = _ha_local_now_naive()
        policy = await self._get_solar_surplus_config()

        def _solar_export_gate() -> tuple[bool, str]:
            allowed = solar_surplus_price_allows_charging(
                current_export_price_cents,
                policy,
                deadline_override=is_time_critical,
            )
            if allowed:
                return True, ""
            if current_export_price_cents is None:
                return False, "Export price unavailable; automatic solar charging paused"
            limit = get_solar_surplus_max_export_price_cents(policy)
            return (
                False,
                f"Export value {current_export_price_cents:.1f}c/kWh exceeds "
                f"Solar Surplus limit {limit:.1f}c/kWh",
            )

        # Check if we're in a planned window
        active_windows = []
        for window in plan.windows:
            try:
                window_start, window_end, comparison_now = (
                    _schedule_window_for_comparison(
                        window.start_time,
                        window.end_time,
                        now,
                    )
                )
            except Exception as e:
                _LOGGER.debug(f"Error parsing window time: {e}")
                continue
            if window_start <= comparison_now < window_end:
                active_windows.append((window, window_start, window_end))
        # A Cheapest plan can top up a solar interval from grid at or below
        # the price limit. Run that grid window (the car still takes spare
        # solar first) while the live price remains within the limit;
        # otherwise follow the solar window as before. A must-reach plan tops
        # up at any price, as in its other grid hours.
        if len(active_windows) > 1 and active_windows[0][0].source == "solar_surplus":
            plan_limit = getattr(plan, "max_grid_price_cents", None)
            grid_price_ok = (
                not no_grid
                and (
                    is_time_critical
                    or (
                        current_price_cents is not None
                        and (
                            plan_limit is None
                            or price_within_limit_cents(
                                current_price_cents, plan_limit
                            )
                        )
                    )
                )
            )
            if grid_price_ok:
                active_windows.sort(
                    key=lambda item: 0 if str(item[0].source).startswith("grid") else 1
                )
        if active_windows:
            window, window_start, window_end = active_windows[0]
            if window.source == "solar_surplus":
                solar_allowed, solar_reason = _solar_export_gate()
                if not solar_allowed:
                    return False, solar_reason, "waiting"
            _LOGGER.debug(
                f"In planned window: {window_start.strftime('%H:%M')}-{window_end.strftime('%H:%M')} "
                f"({window.source}, {window.price_cents_kwh:.1f}c/kWh)"
            )
            return True, f"In planned {window.source} window ({window.price_cents_kwh:.0f}c)", window.source

        if (
            charging_now
            and not no_grid
            and current_price_cents is not None
            # Free grid keeps its own grid_free decision below.
            and current_price_cents > FREE_GRID_PRICE_EPSILON_CENTS
        ):
            bridge = _planned_grid_window_bridge(plan.windows, now, current_price_cents)
            if bridge is not None:
                window, window_start = bridge
                return (
                    True,
                    f"Continuing into planned {window.source} window at "
                    f"{window_start.strftime('%H:%M')} ({window.price_cents_kwh:.0f}c)",
                    window.source,
                )

        # A partially usable free period may not appear in a time-critical
        # plan when it cannot supply all energy required before departure.
        # Still consume that guaranteed free energy now and leave the planner
        # to recover any remainder in its later deadline windows.  Use a
        # distinct source so execution retains battery-target/site-headroom
        # control rather than forcing the EV to its maximum deadline rate.
        free_grid_deadline_pending = True
        if is_time_critical and plan.target_time:
            target_time_local = _parse_forecast_hour_local_naive(
                plan.target_time
            )
            free_grid_deadline_pending = bool(
                target_time_local is not None and now < target_time_local
            )
        if (
            not no_grid
            and current_price_cents is not None
            and current_price_cents <= FREE_GRID_PRICE_EPSILON_CENTS
            and free_grid_deadline_pending
        ):
            return (
                True,
                f"Free grid power ({current_price_cents:.1f}c/kWh)",
                "grid_free",
            )

        # Spare solar beats exporting it, whatever Charge from says: start on
        # live surplus even outside the planned windows. 1.5 kW gates a
        # *start*; a running Solar Surplus session keeps going here and its
        # own controller stops it after stop_delay_minutes, so a passing cloud
        # does not stop the car immediately.
        if current_surplus_kw >= 1.5 or solar_session_active:
            solar_allowed, solar_reason = _solar_export_gate()
            if not solar_allowed:
                return False, solar_reason, "waiting"
            return True, f"Solar surplus ({current_surplus_kw:.1f}kW)", "solar_surplus"

        # A fresh time-critical plan already exhausts every permitted interval
        # when the deadline is infeasible. Do not bypass its timestamps,
        # demand-window exclusions, or configured power with a second duration
        # calculation or opportunistic start.
        if is_time_critical and plan.target_time:
            for window in plan.windows:
                try:
                    window_start, _window_end, comparison_now = (
                        _schedule_window_for_comparison(
                            window.start_time,
                            window.end_time,
                            now,
                        )
                    )
                except (TypeError, ValueError):
                    continue
                if window_start > comparison_now:
                    hours_until = (
                        window_start - comparison_now
                    ).total_seconds() / 3600
                    return (
                        False,
                        f"Waiting for planned deadline window at "
                        f"{window_start.strftime('%H:%M')} "
                        f"({hours_until:.1f}h)",
                        "waiting",
                    )

            if not plan.can_meet_target:
                return (
                    False,
                    "Behind schedule; no permitted planned charging window now",
                    "waiting",
                )
            return False, "No current deadline charging window", "waiting"

        # Keep free planned windows in the comparison.  Dropping zero prices
        # makes an all-free plan look like a default 30c plan, which can start
        # opportunistic paid charging before the planned free period.
        if current_price_cents is None:
            return False, "Current retail price unavailable", "waiting"

        if plan.windows:
            planned_prices = [w.price_cents_kwh for w in plan.windows]
            min_planned_price = min(planned_prices)
        else:
            min_planned_price = 30

        # Opportunistic: if current price is better than our best planned window, charge now
        # This handles the case where prices dropped since we made the plan
        if not no_grid and current_price_cents <= min_planned_price and current_price_cents < 20:
            if plan.windows:
                _LOGGER.info(
                    f"Opportunistic charging: current {current_price_cents:.1f}c <= "
                    f"cheapest scheduled window {min_planned_price:.1f}c"
                )
            else:
                _LOGGER.info(
                    f"Opportunistic charging: current {current_price_cents:.1f}c <= "
                    f"default threshold {min_planned_price:.1f}c (no schedule set)"
                )
            return True, f"Better than planned ({current_price_cents:.0f}c ≤ {min_planned_price:.0f}c)", "grid_opportunistic"

        # Opportunistic: very cheap power (< 10c) - always charge
        if not no_grid and current_price_cents < 10:
            return True, f"Very cheap power ({current_price_cents:.0f}c/kWh)", "grid_offpeak"

        # Opportunistic: negative pricing (getting paid to use power)
        if not no_grid and current_price_cents < 0:
            return True, f"Negative pricing ({current_price_cents:.0f}c/kWh) - getting paid!", "grid_negative"

        # Check how far away the next planned window is
        next_window_start = None
        next_window_price = None
        for window in sorted(plan.windows, key=lambda w: w.start_time):
            try:
                window_start, _window_end, comparison_now = (
                    _schedule_window_for_comparison(
                        window.start_time,
                        window.end_time,
                        now,
                    )
                )
                if window_start > comparison_now:
                    next_window_start = window_start
                    next_window_now = comparison_now
                    next_window_price = window.price_cents_kwh
                    break
            except:
                continue

        if next_window_start:
            hours_until = (next_window_start - next_window_now).total_seconds() / 3600
            return False, f"Waiting for {next_window_start.strftime('%H:%M')} ({hours_until:.1f}h, {next_window_price:.0f}c)", "waiting"

        return False, f"Waiting for better rates (current: {current_price_cents:.0f}c)", "waiting"


# Global planner instance (initialized by __init__.py)
_charging_planner: Optional[ChargingPlanner] = None


def get_charging_planner() -> Optional[ChargingPlanner]:
    """Get the global charging planner instance."""
    return _charging_planner


def set_charging_planner(planner: ChargingPlanner) -> None:
    """Set the global charging planner instance."""
    global _charging_planner
    _charging_planner = planner


# =============================================================================
# Smart Schedule "Charge from"
# =============================================================================
#
# Each car stores one "Charge from" choice and its options. The planner,
# executor and optimizer read the detailed policy that
# AutoScheduleSettings.policy() derives from them, in that one place.

CHARGE_FROM_CHEAPEST = "cheapest"
CHARGE_FROM_SOLAR_BATTERY = "solar_battery"
CHARGE_FROM_SOLAR_ONLY = "solar_only"
CHARGE_FROM_OPTIONS = (
    CHARGE_FROM_CHEAPEST,
    CHARGE_FROM_SOLAR_BATTERY,
    CHARGE_FROM_SOLAR_ONLY,
)
LEGACY_POLICY_UNSUPPORTED = (
    "Per-day battery and grid rules are no longer supported. Update the PowerSync app."
)
# Policy keys older clients (mobile 1.0.11 and older) still read and send.
_LEGACY_POLICY_KEYS = (
    "charge_source", "priority", "limit_grid_import", "consume_battery_level",
    "stop_at_battery_floor", "preserve_home_battery",
)
_WEEKDAYS = dict(zip("0123456", day_abbr))


def _whole_percent(value: Any, name: str, minimum: int = 0) -> int:
    if type(value) in (int, float) and minimum <= value <= 100 and value == int(value):
        return int(value)
    raise ValueError(f"{name} must be a whole percentage from {minimum} to 100")


def _charge_from_legacy(values: Mapping[str, Any]) -> dict:
    """Map the older detailed policy keys onto "Charge from" and its options."""
    priority = values.get("priority")
    no_grid = bool(values.get("limit_grid_import", values.get("no_grid_import", False)))
    # A Solar Only strategy never used the home battery, even with no grid.
    if priority == ChargingPriority.SOLAR_ONLY.value or (
        no_grid and values.get("preserve_home_battery")
    ):
        charge_from = CHARGE_FROM_SOLAR_ONLY
    elif no_grid:
        charge_from = CHARGE_FROM_SOLAR_BATTERY
    else:
        charge_from = CHARGE_FROM_CHEAPEST
    result = {
        "charge_from": charge_from,
        "must_reach_by_departure": priority == ChargingPriority.TIME_CRITICAL.value,
    }
    if charge_from == CHARGE_FROM_SOLAR_BATTERY:
        result["home_battery_floor"] = values.get(
            "consume_battery_level", values.get("home_battery_floor", 0)
        )
        result["grid_after_floor"] = not values.get("stop_at_battery_floor", True)
    return result


def _warn_dropped_legacy_settings(data: Mapping[str, Any], settings: "AutoScheduleSettings") -> None:
    """Name what the one-time move onto "Charge from" changes for this car."""
    now = settings.to_dict()
    dropped = []
    for name, (vehicle_key, label) in LEGACY_DAY_POLICY_FIELDS.items():
        days_by_value: dict[str, list[str]] = {}
        values = data.get(name)
        for day, value in sorted(values.items()) if isinstance(values, dict) else ():
            if value == now[vehicle_key]:
                continue  # the day already runs this way
            if isinstance(value, bool):
                text = "on" if value else "off"
            elif isinstance(value, (int, float)):
                text = f"{value:g}{'c' if 'price' in name else '%'}"
            else:
                text = str(value)
            days_by_value.setdefault(text, []).append(_WEEKDAYS.get(str(day), str(day)))
        if days_by_value:
            days_text = ", ".join(f"{'/'.join(days)} {text}" for text, days in days_by_value.items())
            dropped.append(f"per-day {label} ({days_text})")
    min_to_start = data.get("min_battery_to_start", data.get("home_battery_minimum", 0))
    if _safe_int(min_to_start) > 0:
        dropped.append(f"min battery to start {min_to_start}%")
    if data.get("priority") == ChargingPriority.SOLAR_PREFERRED.value:
        dropped.append("solar-preferred strategy")
    if settings.charge_from == CHARGE_FROM_CHEAPEST:
        if data.get("preserve_home_battery"):
            dropped.append("keep the home battery for the house")
        elif _safe_int(data.get("consume_battery_level")) > 0:
            dropped.append(f"car use of the home battery down to {data['consume_battery_level']}%")
    if dropped:
        _LOGGER.warning(
            "Smart Schedule for %s: dropped %s",
            settings.display_name or settings.vehicle_id,
            " and ".join(filter(None, (", ".join(dropped[:-1]), dropped[-1]))),
        )


def _canonical_settings_update(settings: "AutoScheduleSettings", updates: Mapping[str, Any]) -> dict:
    """Validate a settings patch, mapping the keys older clients send onto the stored fields."""
    updates = dict(updates)
    # The canonical key passed to the save owns identity, including BLE aliases.
    updates.pop("vehicle_id", None)
    updates.pop("shared_charger_profile_id", None)
    if any(updates.get(name) for name in LEGACY_DAY_POLICY_FIELDS) or any(
        updates.get(name) not in (None, 0) for name in ("min_battery_to_start", "home_battery_minimum")
    ):
        raise ValueError(LEGACY_POLICY_UNSUPPORTED)

    current = settings.to_dict()
    legacy = {key: updates.pop(key) for key in _LEGACY_POLICY_KEYS if key in updates}
    no_grid = updates.pop("no_grid_import", current["no_grid_import"])
    if no_grid != current["no_grid_import"]:  # the oldest name for limit_grid_import
        legacy["limit_grid_import"] = no_grid
    # Older clients echo every key back: only a changed value is an edit.
    edits = {key: value for key, value in legacy.items() if value != current[key]}
    source = edits.pop("charge_source", None)
    mapped = {}
    if edits:
        # Keys left as they were keep the stored options the derived view hides.
        mapped = _charge_from_legacy({
            **current,
            # Waiting for the floor hides must-reach from the derived priority.
            "priority": (
                ChargingPriority.TIME_CRITICAL.value
                if settings.must_reach_by_departure and settings.charge_from == CHARGE_FROM_SOLAR_BATTERY
                else current["priority"]
            ),
            "consume_battery_level": settings.home_battery_floor,
            "stop_at_battery_floor": not settings.grid_after_floor,
            **edits,
        })
    if source not in (None, "custom"):
        mapped["charge_from"] = source
    if "departure_times" not in updates and updates.keys() & {"departure_time", "departure_days"}:
        # Older clients edit one clock for a set of weekdays.
        clock = updates.get("departure_time", current["departure_time"])
        days = updates.get("departure_days", current["departure_days"])
        updates["departure_times"] = dict.fromkeys(days or (), clock) if clock else {}
    updates = {**mapped, **updates}  # stored keys sent alongside win

    if "charge_from" in updates and updates["charge_from"] not in CHARGE_FROM_OPTIONS:
        raise ValueError(f"charge_from must be one of {', '.join(CHARGE_FROM_OPTIONS)}")
    if "home_battery_floor" in updates:
        updates["home_battery_floor"] = _whole_percent(updates["home_battery_floor"], "home_battery_floor")
    if "target_soc" in updates:
        updates["target_soc"] = _whole_percent(updates["target_soc"], "target_soc", 1)
    if "max_grid_price_cents" in updates:
        updates["max_grid_price_cents"] = finite_price_cents(updates["max_grid_price_cents"], "max_grid_price_cents")
    for key in ("grid_after_floor", "must_reach_by_departure"):
        if key in updates and type(updates[key]) is not bool:
            raise ValueError(f"{key} must be true or false")
    return updates


# =============================================================================
# Auto-Schedule Executor
# =============================================================================

@dataclass
class AutoScheduleSettings:
    """Smart Schedule settings for one vehicle."""
    enabled: bool = False
    vehicle_id: str = "_default"
    display_name: str = "EV"

    # Usable EV battery capacity. The manual value is authoritative when set;
    # effective/source are refreshed by the shared resolver before planning.
    battery_capacity_kwh: Optional[float] = None
    effective_battery_capacity_kwh: float = 60.0
    battery_capacity_source: str = CAPACITY_SOURCE_DEFAULT_ESTIMATE
    charger_fallback_battery_capacity_kwh: Optional[float] = None
    provider_battery_capacity_kwh: Optional[float] = None
    vehicle_model: Optional[str] = None
    vehicle_trim: Optional[str] = None

    shared_charger_profile_id: Optional[str] = None  # Runtime selection, resolved from the shared charger

    target_soc: int = 80
    # Departure per weekday (0 = Monday), e.g. {0: "07:30"}: the only per-day setting.
    departure_times: Dict[int, str] = field(default_factory=dict)

    charge_from: str = CHARGE_FROM_CHEAPEST
    # Used wherever grid may be used: cheapest, or solar_battery after the floor.
    max_grid_price_cents: float = DEFAULT_MAX_GRID_PRICE_CENTS
    # solar_battery: keep the home battery above this %; 0 = its own backup reserve.
    home_battery_floor: int = 0
    # solar_battery: at the floor, the car may use grid under the price limit.
    grid_after_floor: bool = False
    # Reach the target by departure even above the price limit, where grid may be used.
    must_reach_by_departure: bool = False
    # "Learn from my trips": apply history-derived departure/target daily.
    # On for cars new to Smart Schedule; saved settings without the key load
    # as off so an upgrade never changes an existing car. Battery/grid policy
    # conflicts are never applied automatically.
    auto_apply_suggestions: bool = True

    # Charger settings
    charger_type: str = "tesla"  # tesla, ocpp, generic
    min_charge_amps: int = 5  # Tesla minimum is 5A
    max_charge_amps: int = 32
    voltage: int = 230  # Australia standard voltage
    phases: int = 1  # 1 for single phase, 3 for three phase

    _tesla_target_link: dict = field(default_factory=dict, repr=False)

    def policy(self) -> dict:
        """The detailed policy "Charge from" means for the planner, executor and optimizer."""
        solar_battery = self.charge_from == CHARGE_FROM_SOLAR_BATTERY
        grid_after_floor = solar_battery and self.grid_after_floor
        if self.charge_from == CHARGE_FROM_SOLAR_ONLY:
            priority = ChargingPriority.SOLAR_ONLY
        elif self.must_reach_by_departure and (grid_after_floor or not solar_battery):
            priority = ChargingPriority.TIME_CRITICAL
        else:
            priority = ChargingPriority.COST_OPTIMIZED
        return {
            "priority": priority,
            "limit_grid_import": self.charge_from != CHARGE_FROM_CHEAPEST,
            "consume_battery_level": self.home_battery_floor if solar_battery else 0,
            "stop_at_battery_floor": not grid_after_floor,
            "preserve_home_battery": self.charge_from == CHARGE_FROM_SOLAR_ONLY,
        }

    # Read-only views of policy() for the engine; never stored.
    priority = property(lambda self: self.policy()["priority"])
    limit_grid_import = property(lambda self: self.policy()["limit_grid_import"])
    consume_battery_level = property(lambda self: self.policy()["consume_battery_level"])
    stop_at_battery_floor = property(lambda self: self.policy()["stop_at_battery_floor"])
    preserve_home_battery = property(lambda self: self.policy()["preserve_home_battery"])

    def get_min_surplus_kw(self) -> float:
        """Calculate minimum surplus based on charger electrical requirements.

        Tesla requires minimum 5A to charge:
        - Single phase: 5A × 230V = 1.15kW
        - Three phase: 5A × 230V × 3 = 3.45kW
        """
        return (self.min_charge_amps * self.voltage * self.phases) / 1000

    def get_max_charge_power_kw(self) -> float:
        """Return the configured AC charge ceiling in kW."""
        return (self.max_charge_amps * self.voltage * self.phases) / 1000

    # Optional entity overrides for generic chargers
    charger_switch_entity: Optional[str] = None
    charger_amps_entity: Optional[str] = None
    charger_status_entity: Optional[str] = None
    charger_power_entity: Optional[str] = None
    ocpp_charger_id: Optional[int] = None
    pre_charge_wake_entity: Optional[str] = None
    pre_charge_wake_duration_seconds: Optional[int] = None
    pre_charge_wake_on_service: Optional[str] = None
    pre_charge_wake_off_service: Optional[str] = None
    pre_charge_wake_on_service_data: Optional[dict] = None
    pre_charge_wake_off_service_data: Optional[dict] = None

    def apply_charger_config(self, config: Mapping[str, Any]) -> None:
        """Apply app-managed physical charger settings to these settings."""
        field_map = {
            "display_name": "display_name",
            "max_amps": "max_charge_amps",
            "max_charge_amps": "max_charge_amps",
            "min_amps": "min_charge_amps",
            "min_charge_amps": "min_charge_amps",
            "voltage": "voltage",
            "phases": "phases",
            "charger_type": "charger_type",
            "charger_switch_entity": "charger_switch_entity",
            "charger_amps_entity": "charger_amps_entity",
            "charger_status_entity": "charger_status_entity",
            "charger_power_entity": "charger_power_entity",
            "ocpp_charger_id": "ocpp_charger_id",
            "pre_charge_wake_entity": "pre_charge_wake_entity",
            "pre_charge_wake_duration_seconds": "pre_charge_wake_duration_seconds",
            "pre_charge_wake_on_service": "pre_charge_wake_on_service",
            "pre_charge_wake_off_service": "pre_charge_wake_off_service",
            "pre_charge_wake_on_service_data": "pre_charge_wake_on_service_data",
            "pre_charge_wake_off_service_data": "pre_charge_wake_off_service_data",
            "battery_capacity_kwh": "battery_capacity_kwh",
            "charger_fallback_battery_capacity_kwh": "charger_fallback_battery_capacity_kwh",
            "provider_battery_capacity_kwh": "provider_battery_capacity_kwh",
            "vehicle_model": "vehicle_model",
            "model": "vehicle_model",
            "vehicle_trim": "vehicle_trim",
            "trim": "vehicle_trim",
        }
        for source_key, attr_name in field_map.items():
            if source_key in config:
                value = config[source_key]
                if source_key == "display_name" and not str(value or "").strip():
                    continue
                setattr(self, attr_name, value)

    def to_storage_dict(self) -> dict:
        """The stored form: the dataclass fields, nothing derived."""
        data = {name: getattr(self, name) for name in self.__dataclass_fields__ if name != "_tesla_target_link"}
        data["departure_times"] = {str(day): clock for day, clock in self.departure_times.items()}
        if self._tesla_target_link:
            data["_tesla_target_link"] = self._tesla_target_link
        return data

    def to_dict(self) -> dict:
        """The API form: stored fields plus derived values; never stored."""
        data = self.to_storage_dict()
        data.pop("_tesla_target_link", None)
        policy = self.policy()
        return {
            **data,
            "min_surplus_kw": self.get_min_surplus_kw(),
            # Older clients (mobile 1.0.11 and older) read these back.
            **policy,
            "priority": policy["priority"].value,
            "no_grid_import": policy["limit_grid_import"],
            "charge_source": self.charge_from,
            "min_battery_to_start": 0,
            "departure_time": next(iter(self.departure_times.values()), None),
            "departure_days": sorted(self.departure_times),
            **{name: {} for name in LEGACY_DAY_POLICY_FIELDS},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AutoScheduleSettings":
        """Create from a stored dict; settings saved before "Charge from" migrate."""
        legacy = "charge_from" not in data
        if legacy:
            data = {**data, **_charge_from_legacy(data)}
        try:
            max_grid_price = finite_price_cents(
                data.get("max_grid_price_cents", DEFAULT_MAX_GRID_PRICE_CENTS), "max_grid_price_cents", legacy=True,
            )
        except ValueError:
            max_grid_price = 0.0
        raw_departure_times = data.get("departure_times")
        if isinstance(raw_departure_times, dict):
            departure_times = {int(k): v for k, v in raw_departure_times.items()}
        elif data.get("departure_time"):
            # Oldest form: one departure clock for a set of weekdays.
            departure_times = dict.fromkeys(data.get("departure_days", [0, 1, 2, 3, 4]), data["departure_time"])
        else:
            departure_times = {}
        charge_from = data.get("charge_from")

        settings = cls(
            enabled=data.get("enabled", False),
            vehicle_id=data.get("vehicle_id", "_default"),
            display_name=data.get("display_name", "EV"),
            battery_capacity_kwh=data.get("battery_capacity_kwh"),
            effective_battery_capacity_kwh=data.get(
                "effective_battery_capacity_kwh", 60.0
            ),
            battery_capacity_source=data.get(
                "battery_capacity_source", CAPACITY_SOURCE_DEFAULT_ESTIMATE
            ),
            charger_fallback_battery_capacity_kwh=data.get(
                "charger_fallback_battery_capacity_kwh"
            ),
            provider_battery_capacity_kwh=data.get(
                "provider_battery_capacity_kwh"
            ),
            vehicle_model=data.get("vehicle_model", data.get("model")),
            vehicle_trim=data.get("vehicle_trim", data.get("trim")),
            target_soc=data.get("target_soc", 80),
            _tesla_target_link=dict(data["_tesla_target_link"]) if isinstance(data.get("_tesla_target_link"), dict) else {},
            departure_times=departure_times,
            charge_from=charge_from if charge_from in CHARGE_FROM_OPTIONS else CHARGE_FROM_CHEAPEST,
            max_grid_price_cents=max_grid_price,
            home_battery_floor=min(100, max(0, _safe_int(data.get("home_battery_floor"), 0))),
            grid_after_floor=data.get("grid_after_floor") is True,
            must_reach_by_departure=data.get("must_reach_by_departure") is True,
            auto_apply_suggestions=data.get("auto_apply_suggestions") is True,
            charger_type=data.get("charger_type", "tesla"),
            min_charge_amps=data.get("min_charge_amps", 5),
            max_charge_amps=data.get("max_charge_amps", 32),
            voltage=data.get("voltage", 230),
            phases=data.get("phases", 1),
            charger_switch_entity=data.get("charger_switch_entity"),
            charger_amps_entity=data.get("charger_amps_entity"),
            charger_status_entity=data.get("charger_status_entity"),
            charger_power_entity=data.get("charger_power_entity"),
            ocpp_charger_id=data.get("ocpp_charger_id"),
            pre_charge_wake_entity=data.get("pre_charge_wake_entity"),
            pre_charge_wake_duration_seconds=data.get("pre_charge_wake_duration_seconds"),
            pre_charge_wake_on_service=data.get("pre_charge_wake_on_service"),
            pre_charge_wake_off_service=data.get("pre_charge_wake_off_service"),
            pre_charge_wake_on_service_data=data.get("pre_charge_wake_on_service_data"),
            pre_charge_wake_off_service_data=data.get("pre_charge_wake_off_service_data"),
        )
        if legacy:
            _warn_dropped_legacy_settings(data, settings)
        return settings


def _ev_curtailment_battery_owner_present(runtime: Mapping[str, Any]) -> bool:
    """EV export permission cannot take over an active battery control episode."""
    for key in ("force_charge_state", "force_discharge_state", "hold_soc_state", "self_consumption_state"):
        state = runtime.get(key)
        if state is not None and (not isinstance(state, Mapping) or state.get("active") or state.get("pending")):
            return True
    if any(runtime.get(key) for key in (
        "native_max_startup_pending", "native_max_recovery_unavailable",
        "powerwall_local_recovery_pending", "optimizer_force_restart_restore_pending",
        "pending_tesla_restore", "powerwall_settings_pending", "tesla_settings_pending",
        "powerwall_settings_recovering", "powerwall_dispatch_fallback_pending",
        "tesla_control_method_changing", "max_backup_end_ts", "max_backup_schedule",
    )):
        return True
    if any(getattr(runtime.get(key), "pending", False) for key in (
        "powerwall_native_max_charge", "powerwall_battery_dispatch",
    )):
        return True
    return (bool(getattr(runtime.get("aemo_spike_manager"), "_in_spike_mode", False))
            or bool(getattr(runtime.get("saving_session_tariff_manager"), "_in_session_mode", False)))


@dataclass
class AutoScheduleState:
    """Current state of auto-schedule execution for a vehicle."""
    vehicle_id: str
    is_charging: bool = False
    current_window: Optional[PlannedChargingWindow] = None
    current_plan: Optional[ChargingPlan] = None
    last_plan_update: Optional[datetime] = None
    last_decision: str = "idle"
    last_decision_reason: str = ""
    started_at: Optional[datetime] = None

    # Curtailment override management - track original export rule to restore after charging
    original_export_rule: Optional[str] = None
    curtailment_override_active: bool = False
    curtailment_restore_blocked: Optional[str] = None

    # Cached SoC - used when vehicle is asleep and can't report live SoC
    last_known_soc: Optional[int] = None
    last_soc_update: Optional[datetime] = None

    # The latest live should-charge decision (monotonic time), so standalone
    # Solar Surplus does not claim a car Smart Schedule is trying to charge.
    wants_charge: bool = False
    wants_charge_source: str = ""
    wants_charge_at: Optional[float] = None

    # Phase 2 grace clocks for data that went missing mid-charge.
    missing_data: dict = field(default_factory=dict)
    # Source of the latest positive decision, kept across evaluations so a
    # price gap can hold the charge on the source that was running.
    charging_source: str = ""

    def plan_presentation_snapshot(self, now: Optional[datetime] = None) -> dict:
        """Return a read-only, offset-safe summary for schedule consumers.

        This deliberately describes the plan rather than an EV command.  The
        executor and measured charger state remain the authority for charging.
        """
        now = now or dt_util.now() or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(
                tzinfo=getattr(dt_util, "DEFAULT_TIME_ZONE", timezone.utc)
            )

        def _window_data(window: PlannedChargingWindow) -> dict:
            return {
                "start_time": window.start_time,
                "end_time": window.end_time,
                "source": window.source,
            }

        def _bounds(window: PlannedChargingWindow) -> tuple[datetime, datetime] | None:
            try:
                start = datetime.fromisoformat(window.start_time)
                end = datetime.fromisoformat(window.end_time)
            except (AttributeError, TypeError, ValueError):
                return None
            if start.tzinfo is None:
                start = start.replace(tzinfo=now.tzinfo)
            if end.tzinfo is None:
                end = end.replace(tzinfo=now.tzinfo)
            return start, end

        last_update = (
            self.last_plan_update.isoformat() if self.last_plan_update else None
        )

        def _charging_now() -> dict:
            # Charging outside every planned window (spare solar, free grid):
            # say so rather than pointing at a later window as "next". Live
            # 2026-12-02: a car charging on free grid showed "Next 12:00".
            return {
                "status": "charging",
                "window": None,
                "reason": self.last_decision_reason or None,
                "last_plan_update": last_update,
            }

        windows = list(getattr(self.current_plan, "windows", ()) or ())
        if not windows and self.is_charging:
            return _charging_now()
        if not windows:
            # A freshly computed plan can be empty because no window fits the
            # deadline within the price/site limits. That is a current result,
            # not a stale one; ticket 231 waited on "stale" for a plan that was
            # regenerated every five minutes.
            if (
                self.current_plan is not None
                and getattr(self.current_plan, "can_meet_target", True) is False
            ):
                return {
                    "status": "unmet",
                    "window": None,
                    "reason": getattr(self.current_plan, "warning", None) or None,
                    "target_time": getattr(self.current_plan, "target_time", None),
                    "last_plan_update": last_update,
                }
            return {
                "status": "no_plan",
                "window": None,
                "last_plan_update": self.last_plan_update.isoformat()
                if self.last_plan_update else None,
            }

        future: list[tuple[datetime, PlannedChargingWindow]] = []
        for window in windows:
            bounds = _bounds(window)
            if bounds is None:
                continue
            start, end = bounds
            if start <= now < end:
                return {
                    "status": "active",
                    "window": _window_data(window),
                    "last_plan_update": self.last_plan_update.isoformat()
                    if self.last_plan_update else None,
                }
            if start > now:
                future.append((start, window))
        if self.is_charging:
            return _charging_now()
        if future:
            _start, window = min(future, key=lambda item: item[0])
            return {
                "status": "next",
                "window": _window_data(window),
                "last_plan_update": self.last_plan_update.isoformat()
                if self.last_plan_update else None,
            }
        return {
            "status": "stale",
            "window": None,
            "last_plan_update": self.last_plan_update.isoformat()
            if self.last_plan_update else None,
        }

    def to_dict(self) -> dict:
        """Convert to dictionary for API."""
        return {
            "vehicle_id": self.vehicle_id,
            "is_charging": self.is_charging,
            "current_window": {
                "start_time": self.current_window.start_time,
                "end_time": self.current_window.end_time,
                "source": self.current_window.source,
                "price_cents_kwh": self.current_window.price_cents_kwh,
            } if self.current_window else None,
            "last_decision": self.last_decision,
            "last_decision_reason": self.last_decision_reason,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "original_export_rule": self.original_export_rule,
            "curtailment_override_active": self.curtailment_override_active,
            "curtailment_restore_blocked": self.curtailment_restore_blocked,
            "last_known_soc": self.last_known_soc,
            "last_soc_update": self.last_soc_update.isoformat() if self.last_soc_update else None,
            "plan_presentation": self.plan_presentation_snapshot(),
            "plan_summary": {
                "windows": len(self.current_plan.windows) if self.current_plan else 0,
                "estimated_solar_kwh": self.current_plan.estimated_solar_kwh if self.current_plan else 0,
                "estimated_grid_kwh": self.current_plan.estimated_grid_kwh if self.current_plan else 0,
                "estimated_cost_cents": self.current_plan.estimated_cost_cents if self.current_plan else 0,
                "battery_capacity_kwh": self.current_plan.battery_capacity_kwh if self.current_plan else None,
                "effective_battery_capacity_kwh": self.current_plan.effective_battery_capacity_kwh if self.current_plan else 60.0,
                "battery_capacity_source": self.current_plan.battery_capacity_source if self.current_plan else CAPACITY_SOURCE_DEFAULT_ESTIMATE,
            } if self.current_plan else None,
        }


def _vehicle_config_matches(vehicle_id: str | None, config_vehicle_id: str | None) -> bool:
    """Return True when a stored charger config belongs to this runtime vehicle."""
    return vehicle_ids_match(vehicle_id, config_vehicle_id)


def _vehicle_config_value(
    config: Mapping[str, Any],
    key: str,
    legacy_key: str,
    default: Any,
) -> Any:
    """Read a vehicle charger setting across app and legacy storage keys."""
    value = config.get(key)
    if value is not None:
        return value
    legacy_value = config.get(legacy_key)
    if legacy_value is not None:
        return legacy_value
    return default


class AutoScheduleExecutor:
    """
    Automatically executes charging plans based on optimal windows.

    Integrates with:
    - ChargingPlanner for optimal window generation
    - PriceForecaster for Amber/Globird/FlowPower pricing
    - SolarForecaster for Solcast surplus predictions
    - Dynamic EV charging actions for actual control
    """

    def __init__(self, hass, config_entry, planner: ChargingPlanner):
        self.hass = hass
        self.config_entry = config_entry
        self.planner = planner
        self._curtailment_runtime = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            self.config_entry.entry_id, {}
        )

        # Settings per vehicle (loaded from storage)
        self._settings: Dict[str, AutoScheduleSettings] = {}
        self._settings_write_lock = asyncio.Lock()
        # Fleet VINs discovered during settings load.  Runtime API/state
        # calls use this same identity set so a paired BLE alias cannot create
        # a second in-memory loadpoint.
        self._fleet_vins: tuple[str, ...] = ()
        self._resolved_ble_prefixes: tuple[str, ...] = ()

        # Runtime state per vehicle
        self._state: Dict[str, AutoScheduleState] = {}

        # Cached SoC values per vehicle (persisted to storage)
        # Used when vehicle is asleep and can't report live SoC
        self._cached_soc: Dict[str, dict] = {}  # {vehicle_id: {"soc": int, "updated": isoformat}}

        # Store reference for saving cached SoC
        self._store = None
        self._last_cache_save: Optional[datetime] = None
        self._cache_save_interval = timedelta(minutes=5)  # Save cache every 5 minutes max

        # Plan regeneration interval (regenerate every 5 minutes to match Amber/AEMO pricing)
        self._plan_update_interval = timedelta(minutes=5)

        # Variable charge rate tracking (per vehicle)
        self._current_charge_amps: Dict[str, int] = {}  # {vehicle_id: current_amps}
        self._charge_rate_change_threshold = 2  # Only change rate if diff >= 2 amps
        self._charger_capability_signatures: Dict[
            str, Tuple[bool, bool, int, int, int, str]
        ] = {}

        # Home-battery preservation is owned only by vehicles that Smart
        # Schedule is actively charging.  A future plan for an unavailable EV
        # must not hold the home battery at the vehicle's current SOC.
        self._active_charging_preserve_vehicles: set[str] = set()
        self._active_charging_preserve_reasons: Dict[str, str] = {}
        self._last_external_smart_schedule_stops: Dict[
            str, Tuple[str, float]
        ] = {}
        self._start_failure_state: Dict[str, Tuple[int, float]] = {}
        self._start_in_flight: set[str] = set()
        self._capability_refresh_coordinator = None

    def _settings_for_vehicle_vin(
        self,
        vehicle_vin: str,
    ) -> Optional[tuple[str, AutoScheduleSettings]]:
        """Return the enabled Smart Schedule loadpoint for one exact VIN."""
        normalized_vin = str(vehicle_vin or "").upper()
        for vehicle_id, settings in self._settings.items():
            if not settings.enabled:
                continue
            try:
                resolved_vin = self._resolve_vehicle_vin(vehicle_id)
            except (AttributeError, KeyError, TypeError):
                continue
            if str(resolved_vin or "").upper() == normalized_vin:
                return vehicle_id, settings
        return None

    async def _resolve_capability_refresh_vin(
        self,
        vehicle_vin: str,
    ) -> Optional[dict]:
        """Resolve capability for the Smart Schedule loadpoint owning a VIN."""
        match = self._settings_for_vehicle_vin(vehicle_vin)
        if match is None:
            return None
        vehicle_id, settings = match
        return await self._resolve_effective_charger_capability(
            vehicle_id,
            settings,
        )

    async def _capability_refresh_still_eligible(
        self,
        vehicle_vin: str,
        connector_serial: str,
    ) -> bool:
        """Fail closed when a probe's exact loadpoint or policy changes."""
        if ev_grid_outage_active(self.hass, self.config_entry):
            return False
        from ..const import CONF_MONITORING_MODE
        from .actions import _tesla_physical_charging_snapshot
        from .ev_ownership import get_ev_ownership, manual_stop_hold_reason

        if self.config_entry.options.get(
            CONF_MONITORING_MODE,
            self.config_entry.data.get(CONF_MONITORING_MODE, False),
        ):
            return False
        match = self._settings_for_vehicle_vin(vehicle_vin)
        if match is None:
            return False
        vehicle_id, _settings = match
        state = self.get_state(vehicle_id)
        if state.is_charging or vehicle_id in getattr(self, "_start_in_flight", set()):
            return False
        if manual_stop_hold_reason(
            self.hass, self.config_entry, vehicle_vin
        ):
            return False
        _lease_id, lease = get_ev_ownership(
            self.hass, self.config_entry, vehicle_vin
        )
        if lease is not None:
            return False
        recovered = (
            self.hass.data.get(DOMAIN, {})
            .get(self.config_entry.entry_id, {})
            .get("ev_recovered_ownership", {})
        )
        if isinstance(recovered, Mapping) and vehicle_vin in recovered:
            return False
        capability = await self._resolve_capability_refresh_vin(vehicle_vin)
        if not capability or str(
            capability.get("active_wall_connector_serial") or ""
        ).upper() != str(connector_serial or "").upper():
            return False
        if not capability.get("capability_refresh_required"):
            return False
        snapshot = _tesla_physical_charging_snapshot(
            self.hass,
            self.config_entry,
            vehicle_vin,
            {"charger_type": "tesla", "vehicle_vin": vehicle_vin},
        )
        return not bool(snapshot.get("charging") or snapshot.get("measurements"))

    def _invalidate_capability_refresh_plan(self, vehicle_id: str) -> None:
        """Force the next evaluation to rebuild a newly measured plan."""
        state = self.get_state(vehicle_id)
        state.current_plan = None
        state.current_window = None
        self._charger_capability_signatures.pop(vehicle_id, None)
        _LOGGER.info(
            "Auto-schedule: refreshed active charger capability for %s; "
            "regenerating the plan",
            vehicle_id,
        )

    def _get_capability_refresh_coordinator(self):
        """Create the refresh coordinator lazily for lightweight test adapters."""
        coordinator = getattr(self, "_capability_refresh_coordinator", None)
        if coordinator is None:
            from .ev_capability_refresh import TeslaCapabilityRefreshCoordinator

            coordinator = TeslaCapabilityRefreshCoordinator(
                self.hass,
                self.config_entry,
                resolve_capability=self._resolve_capability_refresh_vin,
                is_eligible=self._capability_refresh_still_eligible,
                invalidate_plan=self._invalidate_capability_refresh_plan,
            )
            self._capability_refresh_coordinator = coordinator
        return coordinator

    def _resolve_vehicle_vin(self, vehicle_id: str) -> Optional[str]:
        """Resolve sequential vehicle_id to actual VIN or BLE identifier.

        The auto-schedule stores vehicle IDs as sequential numbers (e.g. "1", "3").
        This maps them to the actual VIN or BLE identifier needed by
        is_ev_plugged_in() and get_ev_location().
        """
        from ..const import (
            CONF_EV_PROVIDER,
            EV_PROVIDER_FLEET_API,
            EV_PROVIDER_BOTH,
            EV_PROVIDER_TESLA_BLE,
        )

        # Already a BLE identifier or VIN — return as-is
        if vehicle_id and vehicle_id.startswith("ble_"):
            return vehicle_id
        if vehicle_id and len(vehicle_id) == 17 and vehicle_id.isalnum():
            return vehicle_id

        # Resolve sequential number to BLE prefix
        config = dict(self.config_entry.options) if self.config_entry else {}
        ev_provider = config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)

        vehicle_num = 0
        fleet_vins: list[str] = []

        # Fleet API vehicles numbered first (same order as EVVehiclesView)
        if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
            from homeassistant.helpers import device_registry as dr
            device_registry = dr.async_get(self.hass)
            seen_vins: set[str] = set()
            for device in iter_device_entries(device_registry):
                for identifier in device.identifiers:
                    if len(identifier) < 2:
                        continue
                    domain = identifier[0]
                    id_str = str(identifier[1])
                    vin_key = id_str.strip().lower()
                    if (
                        domain in TESLA_INTEGRATIONS
                        and len(id_str) == 17
                        and not id_str.isdigit()
                        and vin_key not in seen_vins
                    ):
                        seen_vins.add(vin_key)
                        fleet_vins.append(id_str)
                        vehicle_num += 1
                        if str(vehicle_num) == str(vehicle_id):
                            return id_str
                        break

        # Then ha-tesla-ble cars no other integration listed, in the same
        # order as discover_all_tesla_vehicles.
        from ..ha_tesla_ble import configured_vins

        listed = {vin.upper() for vin in fleet_vins}
        for ble_vin in configured_vins(self.hass, config):
            if ble_vin in listed:
                continue
            fleet_vins.append(ble_vin)
            vehicle_num += 1
            if str(vehicle_num) == str(vehicle_id):
                return ble_vin

        # BLE vehicles follow fleet vehicles
        if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
            ble_prefixes = resolve_ble_prefixes(self.hass, config)
            paired_prefixes = (
                {
                    prefix
                    for fleet_vin in fleet_vins
                    if (
                        prefix := vehicle_ble_prefix(
                            config,
                            fleet_vin,
                            fleet_vins,
                            ble_prefixes,
                        )
                    )
                }
                if ev_provider == EV_PROVIDER_BOTH
                else set()
            )
            for prefix in ble_prefixes:
                if prefix in paired_prefixes:
                    continue
                vehicle_num += 1
                if str(vehicle_num) == str(vehicle_id):
                    return f"ble_{prefix}"

        _LOGGER.debug(f"Could not resolve vehicle_id {vehicle_id} to VIN/BLE identifier")
        return None

    def _power_to_amps(
        self,
        power_w: float,
        voltage: int = 230,
        phases: int = 1,
        max_amps: int = 32,
        min_amps: int = 5,
    ) -> int:
        """
        Convert power in watts to charging amps.

        Args:
            power_w: Power in watts
            voltage: Voltage (default 230V for Australia)
            phases: Number of phases (1 or 3)
            max_amps: Maximum charge amps for this vehicle's charger

        Returns:
            Charging amps (clamped to the configured min/max range)
        """
        if power_w <= 0:
            return 0

        # P = V * I * phases (for AC charging)
        amps = power_w / (voltage * phases)

        # Clamp to the configured per-vehicle current range. Different charger
        # backends can have a minimum above Tesla's usual 5A floor.
        # Apply the ceiling last so even malformed legacy data with min > max
        # can never command above the configured maximum.
        amps = min(max_amps, max(min_amps, int(amps)))

        return amps

    def _power_to_amps_for_settings(
        self,
        power_w: float,
        settings: "AutoScheduleSettings",
    ) -> int:
        """Convert watts to amps using the vehicle's charger configuration."""
        return self._power_to_amps(
            power_w,
            settings.voltage,
            settings.phases,
            settings.max_charge_amps,
            settings.min_charge_amps,
        )

    async def _set_vehicle_charge_rate(
        self,
        vehicle_id: str,
        power_w: float,
        settings: "AutoScheduleSettings",
    ) -> bool:
        """
        Set the charging rate for a vehicle based on target power.

        Supports:
        - Tesla Fleet API
        - Tesla BLE
        - Teslemetry

        Args:
            vehicle_id: Vehicle identifier (VIN)
            power_w: Target charging power in watts
            settings: Vehicle's auto-schedule settings

        Returns:
            True if charge rate was set successfully
        """
        from .actions import _set_vehicle_amps

        active_charger = await self._resolve_effective_charger_capability(
            vehicle_id,
            settings,
        )
        effective_max_amps = (
            active_charger["max_charge_amps"]
            if active_charger is not None
            else settings.max_charge_amps
        )
        effective_voltage = (
            active_charger["voltage"]
            if active_charger is not None
            else settings.voltage
        )
        effective_phases = (
            active_charger["phases"]
            if active_charger is not None
            else settings.phases
        )
        target_amps = self._power_to_amps(
            power_w,
            effective_voltage,
            effective_phases,
            effective_max_amps,
            settings.min_charge_amps,
        )

        if target_amps == 0:
            return False

        # Check if rate change is significant enough
        current_amps = self._current_charge_amps.get(vehicle_id, 0)
        if abs(target_amps - current_amps) < self._charge_rate_change_threshold:
            _LOGGER.debug(
                f"Charge rate change too small ({current_amps}A → {target_amps}A), skipping"
            )
            return True  # Not an error, just no change needed

        # Set the charge rate — resolve to actual VIN/BLE identifier
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id) if vehicle_id != "_default" else None
        opts = {**self.config_entry.data, **self.config_entry.options}
        charger_type = _effective_auto_schedule_charger_type(settings, opts)
        params = {
            "owner_mode": "smart_schedule",
            "_shared_generic_profile_id": getattr(settings, "shared_charger_profile_id", None),
            "current_charge_amps": current_amps,
            "vehicle_vin": vehicle_vin,
            "amps": target_amps,
            "min_charge_amps": settings.min_charge_amps,
            "configured_max_charge_amps": settings.max_charge_amps,
            "max_charge_amps": effective_max_amps,
            "max_charge_amps_source": (
                active_charger["max_charge_amps_source"]
                if active_charger is not None
                else "configured_charger"
            ),
            "voltage": effective_voltage,
            "phases": effective_phases,
            "allow_stale_entity_max_override": bool(
                active_charger
                and active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger
                and active_charger.get("prefer_vin_scoped_current_control")
            ),
            "charger_type": charger_type,
            "charger_switch_entity": settings.charger_switch_entity,
            "charger_amps_entity": settings.charger_amps_entity,
            "charger_status_entity": settings.charger_status_entity,
            "ocpp_charger_id": settings.ocpp_charger_id,
            "pre_charge_wake_entity": settings.pre_charge_wake_entity,
            "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
            "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
            "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
            "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
            "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
        }
        params = _with_configured_charger_entities(self.hass, params, opts, charger_type)
        if charger_type == "sigenergy" and not params.get("supports_rate_control", True):
            _LOGGER.debug(
                "Auto-schedule: Sigenergy EVDC rate update skipped; charger uses one-shot control"
            )
            return True

        if charger_type == "tesla":
            location = await get_ev_location(
                self.hass,
                self.config_entry,
                vehicle_vin,
            )
            if location not in ("home", "unknown"):
                _LOGGER.info(
                    "Auto-schedule leaving %s outside automation scope while away (%s); "
                    "skipping charge-rate update",
                    vehicle_id,
                    location,
                )
                return False

        try:
            success = await _set_vehicle_amps(
                self.hass, self.config_entry, vehicle_vin or vehicle_id, target_amps, params
            )

            if success:
                self._current_charge_amps[vehicle_id] = target_amps
                _LOGGER.info(
                    f"⚡ Variable charge rate: Set {vehicle_id} to {target_amps}A "
                    f"({power_w/1000:.1f}kW @ {settings.voltage}V/{settings.phases}ph)"
                )
                return True
            else:
                _LOGGER.warning(f"Failed to set charge rate for {vehicle_id}")
                return False

        except Exception as e:
            _LOGGER.error(f"Error setting charge rate for {vehicle_id}: {e}")
            return False

    async def load_settings(self, store) -> None:
        """Load settings from storage."""
        self._store = store  # Store reference for saving cached SoC later

        try:
            stored_data = await store.async_load() if hasattr(store, 'async_load') else {}
            if not stored_data:
                stored_data = {}

            fleet_vins: list[str] = []
            try:
                discovered_vehicles = await discover_all_tesla_vehicles(
                    self.hass,
                    self.config_entry,
                )
                fleet_vins = list(dict.fromkeys(
                    str(vehicle.get("vin") or "").strip()
                    for vehicle in discovered_vehicles or []
                    if str(vehicle.get("vin") or "").strip()
                    and not str(vehicle.get("vin") or "").strip().startswith("ble_")
                ))
            except Exception as err:
                _LOGGER.debug(
                    "Auto-schedule Fleet VIN discovery unavailable during load: %s",
                    err,
                )
            self._fleet_vins = tuple(fleet_vins)
            resolved_prefixes = _configured_ble_prefixes(
                self.config_entry,
                None,
                hass=self.hass,
            )
            self._resolved_ble_prefixes = tuple(resolved_prefixes)

            storage_changed = _normalize_stored_auto_schedule_ids(
                self.hass,
                self.config_entry,
                stored_data,
                fleet_vins=self._fleet_vins,
                resolved_prefixes=resolved_prefixes,
            )
            auto_schedule_data = stored_data.get("auto_schedule_settings", {})
            # Settings saved before "Charge from" migrate once, then persist.
            migrated = any("charge_from" not in values for values in auto_schedule_data.values())

            for vehicle_id, settings_dict in auto_schedule_data.items():
                normalized_settings = {
                    **settings_dict,
                    "vehicle_id": vehicle_id,
                }
                self._settings[vehicle_id] = AutoScheduleSettings.from_dict(
                    normalized_settings
                )
                self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)

            # A configured Generic Charger is a supported Smart Schedule
            # loadpoint even before it has saved schedule settings.  Expose a
            # disabled runtime candidate so the UI can create its first
            # departure schedule; do not persist it or evaluate a command.
            opts = {
                **getattr(self.config_entry, "data", {}),
                **getattr(self.config_entry, "options", {}),
            }
            if (
                _configured_charger_type(opts) == "generic"
                and "generic_ev" not in self._settings
            ):
                self._settings["generic_ev"] = AutoScheduleSettings(
                    vehicle_id="generic_ev",
                    charger_type="generic",
                    enabled=False,
                )
                self._state["generic_ev"] = AutoScheduleState(
                    vehicle_id="generic_ev"
                )

            # Physical charger settings are stored in AutomationStore by the app,
            # while auto_schedule_settings live in the HA Store passed here.
            # Sync them immediately so restored plans do not fall back to 32A.
            for vehicle_id, settings in self._settings.items():
                self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
                self.resolve_vehicle_capacity(vehicle_id, settings)

            # Load cached SoC values
            self._cached_soc = stored_data.get("cached_vehicle_soc", {})

            # Restore last known SoC to state from cache
            # Create state entries for vehicles with cached SOC even if no settings exist
            for vehicle_id, soc_data in self._cached_soc.items():
                if vehicle_id not in self._state:
                    self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)

                self._state[vehicle_id].last_known_soc = soc_data.get("soc")
                if soc_data.get("updated"):
                    try:
                        self._state[vehicle_id].last_soc_update = datetime.fromisoformat(soc_data["updated"])
                    except (ValueError, TypeError):
                        pass

            if self._cached_soc:
                soc_summary = ', '.join(f"{v}={d.get('soc')}%" for v, d in self._cached_soc.items())
                _LOGGER.info(f"Restored cached SoC for {len(self._cached_soc)} vehicles: {soc_summary}")

            from .shared_generic_charger import restore_schedule
            restore_schedule(self)

            if storage_changed or migrated:
                await self.save_settings(store)

            self._load_curtailment_recovery()
            _LOGGER.debug(f"Loaded auto-schedule settings for {len(self._settings)} vehicles")
        except Exception as e:
            _LOGGER.error(f"Failed to load auto-schedule settings: {e}")

    async def save_settings(self, store, *, raise_errors: bool = False) -> None:
        """Save settings to storage."""
        try:
            from .. import _update_powerwall_store

            if "generic_ev" in self._settings and getattr(self, "hass", None) is not None:
                from .shared_generic_charger import save_selected_schedule
                await save_selected_schedule(self)

            auto_schedule_data = {}
            for vehicle_id, settings in self._settings.items():
                auto_schedule_data[vehicle_id] = settings.to_storage_dict()

            if hasattr(store, 'async_save'):
                await _update_powerwall_store(store, {
                    "auto_schedule_settings": auto_schedule_data,
                    "cached_vehicle_soc": self._cached_soc,
                })

            _LOGGER.debug(f"Saved auto-schedule settings for {len(self._settings)} vehicles")
        except Exception as e:
            _LOGGER.error(f"Failed to save auto-schedule settings: {e}")
            if raise_errors:
                raise
            if "generic_ev" in getattr(self, "_settings", {}) and getattr(self, "hass", None) is not None:
                from .shared_generic_charger import shared_data
                if shared_data(self.hass, getattr(self, "config_entry", None)) is not None:
                    raise

    def _settings_vehicle_id(self, vehicle_id: str) -> str:
        return _canonical_auto_schedule_vehicle_id(
            getattr(self, "hass", None), getattr(self, "config_entry", None),
            vehicle_id, getattr(self, "_fleet_vins", ()), getattr(self, "_resolved_ble_prefixes", ()),
        )

    def smart_schedule_wants_charge(self, vehicle_id: str) -> bool:
        """Return whether Smart Schedule's fresh live decision is to charge this car.

        Standalone Solar Surplus must not claim the loadpoint then: each
        takeover needs a Stop, which a sleeping Tesla cannot confirm, and the
        retained uncertainty blocks Smart Schedule's own Start. A decision
        older than SMART_SCHEDULE_CLAIM_MAX_AGE_SECONDS no longer counts.
        """
        key = self._settings_vehicle_id(vehicle_id)
        settings = self._settings.get(key)
        state = self._state.get(key)
        if settings is None or not settings.enabled or state is None or not state.wants_charge:
            return False
        decided_at = state.wants_charge_at
        return (
            isinstance(decided_at, (int, float))
            and 0 <= time.monotonic() - decided_at <= SMART_SCHEDULE_CLAIM_MAX_AGE_SECONDS
        )

    async def unsaved_tesla_schedule_candidates(self) -> dict[str, AutoScheduleSettings]:
        """Return disabled defaults for discovered Teslas without saved settings.

        A car added after the existing ones has no Smart Schedule entry until
        one is saved, so the dashboard had no row to create it from. Like the
        Generic Charger candidate, these are display-only: they are not added
        to ``_settings``, persisted or evaluated, and the first save creates
        the real entry under the same ID.
        """
        opts = {
            **getattr(self.config_entry, "data", {}),
            **getattr(self.config_entry, "options", {}),
        }
        if _configured_charger_type(opts) != "tesla":
            return {}
        try:
            discovered = await discover_all_tesla_vehicles(self.hass, self.config_entry)
        except Exception as err:
            _LOGGER.debug("Smart Schedule vehicle discovery unavailable: %s", err)
            return {}
        fleet_vins = [
            str(vehicle.get("vin") or "").strip()
            for vehicle in discovered or []
            if str(vehicle.get("vin") or "").strip()
            and not str(vehicle.get("vin") or "").strip().startswith("ble_")
        ]
        prefixes = getattr(self, "_resolved_ble_prefixes", ()) or ()

        def physical(vehicle_id: str) -> str:
            return canonical_tesla_vehicle_id(
                opts, vehicle_id, fleet_vins, prefixes,
            ).strip().lower()

        known = {physical(str(key)) for key in self._settings}
        candidates: dict[str, AutoScheduleSettings] = {}
        for vehicle in discovered or []:
            vehicle_id = str(vehicle.get("vin") or "").strip()
            if not vehicle_id:
                continue
            settings_id = self._settings_vehicle_id(vehicle_id)
            key = physical(settings_id)
            if key in known or physical(vehicle_id) in known:
                continue
            known.add(key)
            candidate = AutoScheduleSettings(
                vehicle_id=settings_id,
                display_name=str(vehicle.get("name") or settings_id),
                enabled=False,
            )
            self.resolve_vehicle_capacity(settings_id, candidate)
            candidates[settings_id] = candidate
        return candidates

    def enabled_target_soc(self, vehicle_id: str) -> int | None:
        """Return the existing target for this vehicle without creating settings."""
        settings = self._settings.get(self._settings_vehicle_id(vehicle_id))
        return settings.target_soc if settings is not None and settings.enabled else None

    def get_settings(self, vehicle_id: str) -> AutoScheduleSettings:
        """Get settings for a vehicle, creating defaults if needed."""
        vehicle_id = self._settings_vehicle_id(vehicle_id)
        if vehicle_id not in self._settings:
            self._settings[vehicle_id] = AutoScheduleSettings(vehicle_id=vehicle_id)
            self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)
        settings = self._settings[vehicle_id]
        self.resolve_vehicle_capacity(vehicle_id, settings)
        return settings

    def update_settings(self, vehicle_id: str, updates: dict) -> AutoScheduleSettings:
        """Update settings for a vehicle."""
        vehicle_id = self._settings_vehicle_id(vehicle_id)
        settings = self.get_settings(vehicle_id)
        candidate = self._apply_settings_update(vehicle_id, copy.deepcopy(settings), updates)
        vars(settings).update(vars(candidate))
        return settings

    async def async_save_settings_update(
        self, store, vehicle_id: str, updates: dict, *, toggle: bool = False,
    ) -> AutoScheduleSettings:
        """Serialize app/action patches and expose them only after the owning store saves."""
        from .. import _update_powerwall_store
        from ..ev_mode_settings import check_smart_settings_precondition
        from .shared_generic_charger import (
            SharedChargerSelectionChanged, save_selected_schedule, selected_profile, shared_data,
        )

        vehicle_id = self._settings_vehicle_id(vehicle_id)
        async with self._settings_write_lock:
            existing = self._settings.get(vehicle_id)
            candidate = copy.deepcopy(existing) if existing else AutoScheduleSettings(vehicle_id=vehicle_id)
            shared = shared_data(self.hass, self.config_entry) if vehicle_id == "generic_ev" else None
            if "shared_charger_profile_id" in updates:
                profile = selected_profile(shared)
                selected_id = profile.get("id") if profile else None
                if updates["shared_charger_profile_id"] != selected_id:
                    raise SharedChargerSelectionChanged("Shared charger selection changed. Reload the vehicle settings.")
            guarded = "expected_settings" in updates
            if guarded:
                if toggle:
                    raise ValueError("A guarded toggle requires an explicit enabled value")
                before = candidate.to_dict()
                check_smart_settings_precondition(before, updates)
                updates = {key: value for key, value in updates.items() if key != "expected_settings"}
            if toggle:
                updates = {"enabled": not candidate.enabled}
            self._apply_settings_update(vehicle_id, candidate, updates)
            if guarded and existing is not None and candidate.to_dict() == before:
                # A retry still belongs to the selected shared profile. Let the
                # normal shared-store guard refuse a missing or superseded one.
                profile = selected_profile(shared) if shared is not None else None
                if shared is None or (profile and profile["id"] == existing.shared_charger_profile_id):
                    return existing
            target_sync = getattr(self, "target_sync", None)
            target_changed = existing is None or (existing.enabled, existing.target_soc) != (candidate.enabled, candidate.target_soc)
            if target_sync and target_changed:
                target_sync.prepare_edit(vehicle_id, existing, candidate, updates)
            if shared is not None:
                # Shared vehicles restore from their selected profile. Write that single
                # source of truth and retain the selection guard through persistence.
                await save_selected_schedule(self, settings=candidate)
            else:
                def update_vehicle(data):
                    profiles = dict(data.get("auto_schedule_settings") or {})
                    profiles[vehicle_id] = candidate.to_storage_dict()
                    return {"auto_schedule_settings": profiles}

                await _update_powerwall_store(store, update_vehicle)

            if existing is None:
                self._settings[vehicle_id] = candidate
                self.get_state(vehicle_id)
            else:
                vars(existing).update(vars(candidate))
            if target_sync and target_changed:
                target_sync.request(vehicle_id)
            return self._settings[vehicle_id]

    def _apply_settings_update(
        self, vehicle_id: str, settings: AutoScheduleSettings, updates: dict,
    ) -> AutoScheduleSettings:
        from .shared_generic_charger import SharedChargerSelectionChanged, entry_runtime, shared_data
        if vehicle_id == "generic_ev" and shared_data(getattr(self, "hass", None), getattr(self, "config_entry", None)) is not None:
            if entry_runtime(self.hass, self.config_entry).get("_shared_generic_switching"):
                raise SharedChargerSelectionChanged("Shared charger selection is changing.")
        for key, value in _canonical_settings_update(settings, updates).items():
            if key.startswith("_") or key not in AutoScheduleSettings.__dataclass_fields__:
                continue
            if key in (
                "battery_capacity_kwh",
                "charger_fallback_battery_capacity_kwh",
            ):
                value = validate_ev_battery_capacity(value)
            if key == "departure_times" and isinstance(value, dict):
                # Convert string keys from JSON to int day indices
                value = {int(k): v for k, v in value.items()}
            setattr(settings, key, value)
        self.resolve_vehicle_capacity(vehicle_id, settings)
        return settings

    def get_state(self, vehicle_id: str) -> AutoScheduleState:
        """Get current state for a vehicle."""
        vehicle_id = _canonical_auto_schedule_vehicle_id(
            getattr(self, "hass", None),
            getattr(self, "config_entry", None),
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )
        if vehicle_id not in self._state:
            self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)
        return self._state[vehicle_id]

    def get_all_states(self, *, enabled_only: bool = False) -> Dict[str, dict]:
        """Get API-safe vehicle states, optionally limited to enabled schedules."""
        states: Dict[str, dict] = {}
        settings_by_vehicle = getattr(self, "_settings", {}) or {}

        for vehicle_id, state in self._state.items():
            settings = settings_by_vehicle.get(vehicle_id)
            enabled = bool(settings and settings.enabled)
            if enabled_only and not enabled:
                continue

            state_data = state.to_dict()
            state_data["enabled"] = enabled
            state_data["display_name"] = (
                settings.display_name
                if settings and str(settings.display_name or "").strip()
                else vehicle_id
            )

            # A cached plan is executor bookkeeping, not an active schedule.
            # Do not expose it as a current decision after the schedule is off.
            if not enabled:
                state_data.update({
                    "is_charging": False,
                    "current_window": None,
                    "last_decision": "disabled",
                    "last_decision_reason": "Smart Schedule is disabled",
                    "started_at": None,
                    "plan_summary": None,
                })

            states[vehicle_id] = state_data

        return states

    async def _cache_vehicle_soc(self, vehicle_id: str, soc: int) -> None:
        """Cache the vehicle SoC for use when vehicle is asleep.

        Saves immediately to ensure persistence across restarts.
        """
        vehicle_id = _canonical_auto_schedule_vehicle_id(
            self.hass,
            self.config_entry,
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )
        now = datetime.now()

        # Check if SOC actually changed to avoid unnecessary saves
        old_soc = self._cached_soc.get(vehicle_id, {}).get("soc")
        soc_changed = old_soc != soc

        self._cached_soc[vehicle_id] = {
            "soc": soc,
            "updated": now.isoformat(),
        }

        # Also update state if it exists
        if vehicle_id in self._state:
            self._state[vehicle_id].last_known_soc = soc
            self._state[vehicle_id].last_soc_update = now

        _LOGGER.debug(f"Cached SoC for vehicle {vehicle_id}: {soc}%")

        # Save immediately if SOC changed (ensures persistence across restarts)
        if soc_changed and self._store is not None:
            await self._force_save_cached_soc()

    def _get_cached_soc(self, vehicle_id: str) -> Optional[int]:
        """Get cached SoC for a vehicle, or None if not cached or stale."""
        vehicle_id = _canonical_auto_schedule_vehicle_id(
            self.hass,
            self.config_entry,
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )
        # Check state first (in-memory)
        if vehicle_id in self._state and self._state[vehicle_id].last_known_soc is not None:
            return self._state[vehicle_id].last_known_soc

        # Check persisted cache
        if vehicle_id in self._cached_soc:
            return self._cached_soc[vehicle_id].get("soc")

        # Check for _default vehicle
        if "_default" in self._cached_soc:
            return self._cached_soc["_default"].get("soc")

        return None

    async def _force_save_cached_soc(self) -> None:
        """Force save cached SoC to storage immediately."""
        if self._store is None:
            return

        try:
            from .. import _update_powerwall_store

            if hasattr(self._store, 'async_save'):
                await _update_powerwall_store(self._store, {"cached_vehicle_soc": self._cached_soc})

            self._last_cache_save = datetime.now()
            _LOGGER.debug(f"Force-saved cached SoC for {len(self._cached_soc)} vehicles")
        except Exception as e:
            _LOGGER.warning(f"Failed to force-save cached SoC: {e}")

    async def _save_cached_soc_if_needed(self) -> None:
        """Save cached SoC to storage if enough time has passed since last save."""
        if self._store is None:
            return

        now = datetime.now()
        if self._last_cache_save and (now - self._last_cache_save) < self._cache_save_interval:
            return  # Too soon since last save

        await self._force_save_cached_soc()

    async def _get_vehicle_soc(self, vehicle_id: str) -> Optional[float]:
        """Get current SoC for a vehicle from Home Assistant entities.

        Uses the same approach as EVVehiclesView to find Tesla vehicles.
        Caches the SoC so we can use it when the vehicle is asleep.

        Args:
            vehicle_id: Vehicle identifier

        Returns:
            Current battery level (0-100). Uses cached value if vehicle is asleep,
            or defaults to 50 if no cached value exists.
        """
        from ..const import (
            DOMAIN,
            CONF_EV_PROVIDER,
            CONF_GENERIC_CHARGER_ENABLED,
            CONF_TESLA_BLE_ENTITY_PREFIX,
            DEFAULT_TESLA_BLE_ENTITY_PREFIX,
            EV_PROVIDER_BOTH,
        )
        from .generic_charger_soc import resolve_generic_charger_soc
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        entry = getattr(self, "config_entry", None)
        opts = {**entry.data, **entry.options} if entry else {}
        if str(vehicle_id).startswith("ocpp_") or (
            vehicle_id in (None, "_default", "ev")
            and _configured_charger_type(opts) == "ocpp"
        ):
            from .generic_charger_soc import resolve_ocpp_charger_soc
            return resolve_ocpp_charger_soc(self.hass, entry, vehicle_id) if entry else None
        sigenergy_soc = _sigenergy_charger_soc(self.hass, entry, vehicle_id)
        if sigenergy_soc is not None:
            return sigenergy_soc

        live_soc = None
        entries = self.hass.config_entries.async_entries(DOMAIN)

        for charger_entry in entries:
            charger_opts = {**charger_entry.data, **charger_entry.options}
            if not charger_opts.get(CONF_GENERIC_CHARGER_ENABLED):
                continue
            if vehicle_id not in ("_default", "generic_ev", "ev"):
                continue
            generic_soc = resolve_generic_charger_soc(self.hass, charger_opts)
            if generic_soc is not None:
                live_soc = int(generic_soc)
                _LOGGER.debug("Found generic charger SoC: %s%%", live_soc)
                break

        from .shared_generic_charger import shared_data, profile_soc
        shared = shared_data(getattr(self, "hass", None), getattr(self, "config_entry", None))
        if vehicle_id in ("generic_ev", "_default", "ev") and shared is not None:
            return profile_soc(self.hass, shared)

        # Method 1: Check Tesla BLE sensor with configured prefix
        config = {}
        if entries:
            config = dict(entries[0].options)

        # Resolve vehicle-specific BLE prefix if available
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)
        if live_soc is None:
            if vehicle_vin and vehicle_vin.startswith("ble_"):
                ble_prefixes = [vehicle_vin[4:]]
            elif (
                vehicle_vin
                and len(vehicle_vin) == 17
                and vehicle_vin.isalnum()
            ):
                # Resolve an exact VIN only through its paired BLE fallback
                # after checking the vehicle's native integration sensors.
                ble_prefixes = []
            else:
                raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
                # Scan every configured BLE prefix — in dual-car setups the old
                # code silently used only the first prefix and returned its SoC
                # for any vehicle whose VIN couldn't be resolved.
                ble_prefixes = [p.strip() for p in raw_prefix.split(",") if p.strip()]
            for prefix in ble_prefixes:
                ble_state = get_tesla_ble_battery_state(self.hass, prefix)
                if ble_state and ble_state.state not in ("unavailable", "unknown", "None", None):
                    try:
                        level = float(ble_state.state)
                        if 0 <= level <= 100:
                            live_soc = int(level)
                            _LOGGER.debug("Found Tesla BLE SoC from compatibility entity: %s%%", live_soc)
                            break
                    except (ValueError, TypeError):
                        continue

        # Method 2: Check Tesla Fleet/Teslemetry entities via device registry
        if live_soc is None:
            entity_registry = er.async_get(self.hass)
            device_registry = dr.async_get(self.hass)

            for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
                if live_soc is not None:
                    break

                # If we have a resolved VIN, only match the correct vehicle
                if vehicle_vin and len(vehicle_vin) == 17 and vehicle_vin.isalnum():
                    if device_vin != vehicle_vin:
                        continue

                # Find battery/charge_level sensor for this Tesla device
                for entity in entity_registry.entities.values():
                    if entity.device_id != device.id:
                        continue

                    entity_id = entity.entity_id
                    entity_id_lower = entity_id.lower()

                    # Match battery level sensors (not power sensors, not powerwall)
                    if entity_id.startswith("sensor."):
                        # Skip powerwall entities entirely
                        if "powerwall" in entity_id_lower:
                            continue

                        # Skip power sensors (battery_power, etc)
                        if "battery_power" in entity_id_lower or entity_id_lower.endswith("_power"):
                            continue

                        # Only match explicit level sensors (battery_level, charge_level)
                        if any(x in entity_id_lower for x in ["battery_level", "charge_level", "_level"]):
                            state = self.hass.states.get(entity_id)
                            if state and state.state not in ("unavailable", "unknown", "None", None):
                                try:
                                    level = float(state.state)
                                    if 0 <= level <= 100:
                                        live_soc = int(level)
                                        _LOGGER.debug(f"Found Tesla Fleet/Teslemetry SoC from {entity_id}: {live_soc}%")
                                        break
                                except (ValueError, TypeError):
                                    continue

        # The exact VIN can also have a local bridge in Both mode. Keep native
        # VIN-scoped readings first and require fresh data from the paired BLE
        # producer before adopting it as this vehicle's current SoC.
        if (
            live_soc is None
            and vehicle_vin
            and re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vehicle_vin.upper())
            and opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
        ):
            for prefix in _configured_ble_prefixes(entry, vehicle_vin, hass=self.hass):
                state = get_tesla_ble_battery_state(self.hass, prefix)
                if not is_current_ev_power_observation(
                    get_tesla_ble_observed_at(self.hass, state)
                ):
                    continue
                try:
                    level = float(state.state)
                except (TypeError, ValueError):
                    continue
                if 0 <= level <= 100:
                    live_soc = int(level)
                    break

        if live_soc is None:
            from ..ha_tesla_ble import battery_level

            level = battery_level(self.hass, entry, vehicle_vin)
            if level is not None:
                live_soc = int(level)

        # Check cached Tesla vehicles from PowerSync
        if live_soc is None:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            tesla_vehicles = entry_data.get("tesla_vehicles", [])
            for vehicle in tesla_vehicles:
                vid = str(vehicle.get("id", ""))
                if vehicle_id == "_default" or vehicle_id == vid or vehicle_id in vid:
                    battery_level = vehicle.get("battery_level")
                    if battery_level is not None:
                        live_soc = int(battery_level)
                        _LOGGER.debug(f"Found vehicle SoC from cached data: {live_soc}%")
                        break

        # If we got a live SoC, cache it and return
        warned_default_soc = getattr(self, "_default_soc_warned", None)
        if warned_default_soc is None:
            warned_default_soc = set()
            self._default_soc_warned = warned_default_soc

        if live_soc is not None:
            warned_default_soc.discard(vehicle_id)
            await self._cache_vehicle_soc(vehicle_id, live_soc)
            return live_soc

        # Vehicle is likely asleep - use cached SoC
        cached_soc = self._get_cached_soc(vehicle_id)
        if cached_soc is not None:
            _LOGGER.info(f"Vehicle {vehicle_id} appears asleep, using cached SoC: {cached_soc}%")
            return cached_soc

        # No cached value available - use default. This is evaluated every
        # planner cycle; a charger without an SoC source (for example a generic
        # charger with no SoC sensor) would otherwise warn every 30 seconds.
        # Warn once until an SoC is found again, then keep repeats at debug.
        if vehicle_id in warned_default_soc:
            _LOGGER.debug(
                "Could not find SoC for vehicle %s and no cached value, using default 50%%",
                vehicle_id,
            )
        else:
            warned_default_soc.add(vehicle_id)
            _LOGGER.warning(
                "Could not find SoC for vehicle %s and no cached value, using default 50%%. "
                "Further repeats are logged at debug level until an SoC is available",
                vehicle_id,
            )
        return 50

    async def _get_vehicle_location(self, vehicle_id: str) -> str:
        """Get current location for a vehicle from Home Assistant entities.

        Caches the last known location per vehicle so that when the car goes to
        sleep (all entities unavailable), we can return where it was last seen
        rather than "unknown".

        Args:
            vehicle_id: Vehicle identifier

        Returns:
            Location string: "home", "work", "not_home", or "unknown"
        """
        from ..const import (
            DOMAIN,
            CONF_TESLA_BLE_ENTITY_PREFIX,
            DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        )
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        # Initialize location cache if needed
        if not hasattr(self, '_location_cache'):
            self._location_cache: Dict[str, str] = {}

        location = "unknown"

        # Resolve vehicle VIN for matching
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)

        # Method 1: Check Tesla Fleet/Teslemetry device_tracker entities
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)

        for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
            if location != "unknown":
                break

            # If we have a resolved VIN, only match the correct vehicle
            if vehicle_vin and len(vehicle_vin) == 17 and vehicle_vin.isalnum():
                if device_vin != vehicle_vin:
                    continue

            # Find location entities for this Tesla vehicle
            for entity in entity_registry.entities.values():
                if entity.device_id != device.id:
                    continue

                entity_id = entity.entity_id
                entity_id_lower = entity_id.lower()

                # Check device_tracker for location (Tesla Fleet/Teslemetry)
                if is_vehicle_location_tracker(entity):
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unavailable", "unknown", "None", None):
                        location = state.state.lower()
                        _LOGGER.debug(f"Found vehicle location from {entity_id}: {location}")
                        break

                # Check binary_sensor for located_at_home (Teslemetry)
                elif entity_id.startswith("binary_sensor.") and "located_at_home" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state == "on":
                        location = "home"
                        _LOGGER.debug(f"Found vehicle at home from {entity_id}")
                        break

                # Check binary_sensor for located_at_work (Teslemetry)
                elif entity_id.startswith("binary_sensor.") and "located_at_work" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state == "on" and location != "home":
                        location = "work"
                        _LOGGER.debug(f"Found vehicle at work from {entity_id}")
                        break

        # Method 2 (fallback): Tesla BLE - require a current presence/plug signal.
        # The charger switch entity can exist while the car is away, so existence
        # alone must not mark the vehicle as home.
        if location == "unknown":
            config = {}
            entries = self.hass.config_entries.async_entries(DOMAIN)
            if entries:
                config = {**entries[0].data, **entries[0].options}

            if vehicle_vin and vehicle_vin.startswith("ble_"):
                ble_prefixes = [vehicle_vin[4:]]
            else:
                raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
                ble_prefixes = [p.strip() for p in raw_prefix.split(",") if p.strip()]
            for ble_prefix in ble_prefixes:
                if not _tesla_ble_presence_says_home(self.hass, ble_prefix):
                    continue
                location = "home"
                _LOGGER.debug(
                    "Tesla BLE %s has current presence/plug signal, assuming location=home",
                    ble_prefix,
                )
                break
        if location == "unknown":
            from ..ha_tesla_ble import at_home

            if at_home(self.hass, getattr(self, "config_entry", None), vehicle_vin):
                location = "home"

        # A current Wall Connector record naming this car. Not remembered.
        if location == "unknown":
            from ..wall_connector_presence import home_wall_connector_reports_vehicle

            if home_wall_connector_reports_vehicle(
                self.hass, self.config_entry, vehicle_vin
            ):
                return "home"

        # Method 3 (fallback): Use last known location from cache
        # If car is asleep and all sensors are unavailable, use where it was last seen.
        if location == "unknown" and vehicle_id in self._location_cache:
            location = self._location_cache[vehicle_id]
            _LOGGER.debug(f"Using cached last known location for {vehicle_id}: {location}")

        # Cache valid locations for future use when car goes to sleep
        if location != "unknown":
            self._location_cache[vehicle_id] = location

        return location

    async def _is_vehicle_plugged_in(self, vehicle_id: str) -> bool:
        """Check if vehicle is plugged in from Home Assistant entities.

        Args:
            vehicle_id: Vehicle identifier

        Returns:
            True if plugged in, False otherwise
        """
        from ..const import (
            DOMAIN,
            CONF_TESLA_BLE_ENTITY_PREFIX,
            DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        )
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        plugged = _ha_tesla_ble_plugged_in(
            self.hass, getattr(self, "config_entry", None),
            self._resolve_vehicle_vin(vehicle_id))
        if plugged is not None:
            return plugged

        # Method 1: Check Tesla Fleet/Teslemetry entities
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)

        for device, _device_vin in _iter_tesla_vehicle_devices(device_registry):
            # Find plugged in sensor for this Tesla vehicle
            for entity in entity_registry.entities.values():
                if entity.device_id != device.id:
                    continue

                entity_id = entity.entity_id
                entity_id_lower = entity_id.lower()

                # Check binary_sensor for charge_cable (plugged in)
                if entity_id.startswith("binary_sensor.") and "charge_cable" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state:
                        if state.state in ("unavailable", "unknown"):
                            # Car likely asleep — check location to determine if still plugged in
                            location = await self._get_vehicle_location(vehicle_id)
                            if location == "home":
                                _LOGGER.debug(f"Charge cable {entity_id} is {state.state} but car is home, treating as plugged in")
                                return True
                            elif location == "unknown":
                                # Both cable AND location unknown, no cached location either.
                                # Car fully asleep with no prior location data (e.g. first boot).
                                # Assume plugged in — missing a charge window is worse than a no-op.
                                _LOGGER.debug(
                                    f"Charge cable {entity_id} is {state.state} and location unknown "
                                    f"(car asleep, no cached location), assuming still plugged in"
                                )
                                return True
                            else:
                                # Cached or live location says car is away from home
                                _LOGGER.debug(
                                    f"Charge cable {entity_id} is {state.state} and car at {location}, "
                                    f"treating as unplugged"
                                )
                                return False
                        is_plugged = state.state == "on"
                        _LOGGER.debug(f"Found plugged in state from {entity_id}: {is_plugged}")
                        return is_plugged

                # Also check charging state sensor
                elif entity_id.startswith("sensor.") and "_charging" in entity_id_lower and "charging_" not in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unavailable", "unknown", "None", None):
                        # If actively charging, must be plugged in
                        if state.state.lower() in ("charging", "complete", "stopped"):
                            _LOGGER.debug(f"Vehicle plugged in (charging state: {state.state})")
                            return True

        # Method 2 (fallback): Tesla BLE — only if no authoritative sensor found above.
        # Require charge-flap/charging/power evidence; charger-switch existence is stale.
        config = {}
        entries = self.hass.config_entries.async_entries(DOMAIN)
        if entries:
            config = {**entries[0].data, **entries[0].options}

        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)
        if vehicle_vin and vehicle_vin.startswith("ble_"):
            ble_prefixes = [vehicle_vin[4:]]
        else:
            raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
            ble_prefixes = [p.strip() for p in raw_prefix.split(",") if p.strip()]

        for ble_prefix in ble_prefixes:
            if _tesla_ble_plugged_in_status(self.hass, ble_prefix) is True:
                return True

        return False

    def setting_suggestions(self, vehicle_id: str) -> dict:
        """Return history-derived suggestions for one car's saved settings.

        Read-only: nothing here changes settings. Uses the trip history the
        optimizer already records for EV arrival forecasts.
        """
        from .ev_settings_advisor import suggest_settings

        settings = self._settings.get(vehicle_id)
        if settings is None:
            return {"status": "unknown_vehicle", "suggestions": [], "conflicts": []}
        empty = {
            "suggestions": [],
            "conflicts": [],
            "auto_apply": bool(settings.auto_apply_suggestions),
        }
        entry_data = (
            self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            if isinstance(getattr(self.hass, "data", None), dict)
            else {}
        )
        coordinator = (
            entry_data.get("optimization_coordinator")
            if isinstance(entry_data, dict)
            else None
        )
        recorder = getattr(coordinator, "_ev_history_recorder", None)
        history_points = getattr(recorder, "history_points", None)
        points = history_points(vehicle_id) if callable(history_points) else []
        if not points:
            return {
                **empty,
                "status": "learning",
                "reason": "No trip history recorded for this vehicle yet",
            }
        home_capacity_kwh = None
        config = getattr(coordinator, "_config", None)
        try:
            capacity_wh = float(getattr(config, "battery_capacity_wh", 0) or 0)
            if math.isfinite(capacity_wh) and capacity_wh > 0:
                home_capacity_kwh = capacity_wh / 1000.0
        except (TypeError, ValueError):
            home_capacity_kwh = None
        result = suggest_settings(
            points,
            settings.to_dict(),
            tz=dt_util.now().tzinfo,
            car_capacity_kwh=settings.effective_battery_capacity_kwh,
            home_battery_capacity_kwh=home_capacity_kwh,
            # Tesla charge limits are whole percentages from 50 to 100.
            **({"min_target_soc": 50} if settings.charger_type == "tesla" else {}),
        )
        return {**empty, **result, "status": "ready"}

    async def async_apply_setting_suggestions(
        self,
        store,
        vehicle_id: str,
        *,
        kinds: Optional[List[str]] = None,
        option: Optional[dict] = None,
    ) -> dict:
        """Apply accepted suggestions, or one explicitly chosen conflict option.

        Goes through the same guarded save path as the settings API. A
        conflict option is applied only when it matches one the advisor
        currently offers for this car.
        """
        from .ev_settings_advisor import apply_suggestions

        settings = self.get_settings(vehicle_id)
        result = self.setting_suggestions(vehicle_id)
        update: dict = {}
        if option is not None:
            offered = [
                candidate
                for conflict in result.get("conflicts") or ()
                for candidate in conflict.get("options") or ()
            ]
            if option not in offered:
                raise ValueError("That option is not currently suggested for this vehicle")
            # An offered option carries its own settings update.
            update = {key: value for key, value in option.items() if key != "action"}
        else:
            update = apply_suggestions(settings.to_dict(), result, kinds)
        if not update:
            return {"applied": {}}
        await self.async_save_settings_update(store, vehicle_id, update)
        return {"applied": update}

    async def _auto_apply_setting_suggestions(self) -> None:
        """Apply departure/target suggestions once a day for opted-in cars."""
        entry_data = (
            self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            if isinstance(getattr(self.hass, "data", None), dict)
            else {}
        )
        store = entry_data.get("store") if isinstance(entry_data, dict) else None
        if store is None:
            return
        today = dt_util.now().date().isoformat()
        applied_on = self.__dict__.setdefault("_suggestions_applied_on", {})
        for vehicle_id, settings in list(self._settings.items()):
            if not (settings.enabled and settings.auto_apply_suggestions):
                continue
            if applied_on.get(vehicle_id) == today:
                continue
            applied_on[vehicle_id] = today
            # A limit the owner set on the car beats a learned target; only an
            # explicit accept in the app may replace it.
            from .tesla_target_sync import target_set_on_car

            kinds = (
                ["departure_time", "remove_departure"]
                if target_set_on_car(settings)
                else None
            )
            try:
                outcome = await self.async_apply_setting_suggestions(
                    store, vehicle_id, kinds=kinds
                )
            except Exception as err:  # noqa: BLE001 - advisory only
                _LOGGER.warning(
                    "Smart Schedule: could not auto-apply suggestions for %s: %s",
                    vehicle_id,
                    err,
                )
                continue
            if outcome.get("applied"):
                _LOGGER.info(
                    "Smart Schedule: auto-applied learned settings for %s: %s",
                    vehicle_id,
                    outcome["applied"],
                )

    async def evaluate(self, live_status: dict, current_price_cents: Optional[float] = None) -> None:
        """
        Evaluate all vehicles and start/stop charging as needed.

        This should be called periodically (e.g., every 30-60 seconds).

        Args:
            live_status: Current Powerwall/system status with battery_soc, solar_power, etc.
            current_price_cents: Current import price (from Amber/tariff)
        """
        self._load_curtailment_recovery()
        # Plans bound home battery supply with the last known level.
        battery_soc = known_home_battery_soc(live_status)
        if battery_soc is not None:
            self._home_battery_soc = battery_soc
        for vehicle_id, settings in self._settings.items():
            if not self._is_effective_shared_loadpoint_profile(vehicle_id):
                # Do not call a stop path here: an unselected profile must
                # never command the shared hardware.  Existing state is left
                # for the selected profile/normal ownership lifecycle.
                self._clear_start_failure(vehicle_id)
                continue
            if not settings.enabled:
                self._clear_start_failure(vehicle_id)
                self._clear_active_charging_preserve_intent(
                    vehicle_id,
                    "Smart Schedule disabled",
                )
                # Restore curtailment if modified and auto-schedule is now disabled
                state = self._state.get(vehicle_id)
                if state:
                    if state.curtailment_override_active:
                        _LOGGER.info(
                            f"Auto-schedule disabled for {vehicle_id}, restoring curtailment"
                        )
                        await self._restore_curtailment(state)
                    # Also stop charging if still active
                    if state.is_charging:
                        await self._stop_charging(
                            vehicle_id,
                            settings,
                            state,
                            reason="Smart Schedule disabled",
                        )
                continue

            try:
                await self._evaluate_vehicle(vehicle_id, settings, live_status, current_price_cents)
                self._log_decision_change(vehicle_id)
            except Exception as e:
                _LOGGER.error(f"Auto-schedule evaluation failed for {vehicle_id}: {e}")

        # Advisory and opt-in: never let it block the charging loop.
        auto_apply = getattr(self, "_auto_apply_setting_suggestions", None)
        if callable(auto_apply):
            try:
                await auto_apply()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Smart Schedule suggestion auto-apply failed: %s", err)
        await self._retry_curtailment_restoration()
        self._sync_inactive_smart_schedule_preserve_intent()

        # Periodically save cached SoC values to storage
        await self._save_cached_soc_if_needed()

        # Clean up stale sessions (0 kWh for 30+ min = ghost session)
        try:
            from .ev_charging_session import get_session_manager

            sm = get_session_manager()
            if sm:
                await sm.cleanup_stale_sessions(timeout_minutes=30)
        except Exception as cleanup_err:
            _LOGGER.warning("Stale EV session cleanup failed: %s", cleanup_err)

    def _log_decision_change(self, vehicle_id: str, *, now: float | None = None) -> None:
        """Log Smart Schedule's per-vehicle decision when it changes.

        The reason (e.g. "Home Load unavailable", "No charging plan") otherwise
        lives only in memory, so a car that never starts left no trace. An
        unchanged decision is repeated at most every 15 minutes.
        """
        state = self._state.get(vehicle_id)
        if state is None:
            return
        log = self.__dict__.setdefault("_decision_log", {})
        key = (state.last_decision, bool(state.is_charging))
        now = time.monotonic() if now is None else now
        previous = log.get(vehicle_id)
        if previous is not None and previous[0] == key and now - previous[1] < 900:
            return
        log[vehicle_id] = (key, now)
        _EV_DECISION_LOGGER.info(
            "EV decision: Smart Schedule %s -> %s (charging=%s): %s",
            vehicle_id,
            state.last_decision,
            bool(state.is_charging),
            state.last_decision_reason,
        )

    def _is_effective_shared_loadpoint_profile(self, vehicle_id: str) -> bool:
        """Return whether this executor identity may automate its charger."""
        try:
            from .ev_loadpoint_profiles import profile_is_effective

            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id, {}
            )
            store = entry_data.get("automation_store")
            data = getattr(store, "_data", {}) or {}
            profiles = [
                item
                for item in data.get("vehicle_charging_configs", [])
                if isinstance(item, Mapping)
            ]
            return profile_is_effective(profiles, data, vehicle_id)
        except Exception:
            return True

    def _sync_charger_params_from_vehicle_configs(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
    ) -> None:
        """Sync charger params from vehicle_charging_configs into settings.

        vehicle_charging_configs is the source of truth for physical charger
        properties (max_amps, voltage, phases) set by the app. AutoScheduleSettings
        defaults to 32A which may not match the user's actual charger.
        """
        try:
            from ..const import DOMAIN

            entry_data = (
                self.hass.data.get(DOMAIN, {})
                .get(self.config_entry.entry_id, {})
                if self.config_entry
                else {}
            )
            automation_store = entry_data.get("automation_store")
            candidate_vehicle_ids = [vehicle_id]
            resolved_vehicle_id = (
                self._resolve_vehicle_vin(vehicle_id)
                if str(vehicle_id).isdigit()
                else None
            )
            if (
                resolved_vehicle_id
                and not any(
                    _vehicle_config_matches(resolved_vehicle_id, candidate)
                    for candidate in candidate_vehicle_ids
                )
            ):
                candidate_vehicle_ids.append(resolved_vehicle_id)

            stores = [automation_store, self._store]
            for store in stores:
                stored_data = getattr(store, '_data', {}) or {}
                vehicle_configs = _safe_vehicle_charging_configs(
                    self.config_entry,
                    stored_data.get("vehicle_charging_configs", []),
                    self.hass,
                )
                selected_config = _effective_vehicle_charging_config(
                    vehicle_configs,
                    stored_data,
                    vehicle_id,
                )
                if selected_config is not None:
                    settings.apply_charger_config(selected_config)
                    opts = {
                        **getattr(self.config_entry, "data", {}),
                        **getattr(self.config_entry, "options", {}),
                    }
                    settings.charger_type = _effective_auto_schedule_charger_type(
                        settings,
                        opts,
                    )
                    if settings.charger_type == "generic":
                        _with_configured_charger_entities(
                            self.hass, settings.__dict__, opts, "generic"
                        )
                    return
                if _ambiguous_vehicle_profile_selection(
                    vehicle_configs,
                    stored_data,
                    vehicle_id,
                ):
                    # No selected profile means no vehicle-specific charger
                    # settings may be copied onto a shared loadpoint.
                    continue
                for vc in vehicle_configs:
                    if any(
                        _vehicle_config_matches(candidate, vc.get("vehicle_id"))
                        for candidate in candidate_vehicle_ids
                    ):
                        from .ev_loadpoint_profiles import profile_is_effective

                        if not profile_is_effective(vehicle_configs, stored_data, vc.get("vehicle_id")):
                            return
                        settings.apply_charger_config(vc)
                        opts = {
                            **getattr(self.config_entry, "data", {}),
                            **getattr(self.config_entry, "options", {}),
                        }
                        settings.charger_type = (
                            _effective_auto_schedule_charger_type(
                                settings,
                                opts,
                            )
                        )
                        if settings.charger_type == "generic":
                            _with_configured_charger_entities(
                                self.hass, settings.__dict__, opts, "generic"
                            )
                        return
        except Exception:
            pass

    async def _resolve_effective_charger_capability(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
    ) -> Optional[dict]:
        """Return live Tesla EVSE limits; keep other charger models unchanged."""
        opts = {
            **getattr(self.config_entry, "data", {}),
            **getattr(self.config_entry, "options", {}),
        }
        if _effective_auto_schedule_charger_type(settings, opts) != "tesla":
            return None

        try:
            vehicle_vin = (
                self._resolve_vehicle_vin(vehicle_id)
                if vehicle_id != "_default"
                else None
            )
        except (AttributeError, KeyError, TypeError):
            # Minimal test/runtime adapters and non-Tesla synthetic loadpoints
            # may not expose device registries. Preserve their configured path.
            vehicle_vin = None
        if vehicle_vin is None and len(str(vehicle_id)) == 17 and str(vehicle_id).isalnum():
            vehicle_vin = str(vehicle_id)

        # BLE-only and synthetic loadpoint IDs retain their existing
        # entity/config-bound limits. The live charger resolver is intentionally
        # VIN-scoped so it cannot associate one car's pilot with another car.
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_vin or "").upper()):
            return None

        from . import actions as actions_module

        resolver = getattr(
            actions_module,
            "_resolve_tesla_active_charger_capability",
            None,
        )
        if resolver is None or not hasattr(self.hass, "states"):
            return None

        return await resolver(
            self.hass,
            self.config_entry,
            vehicle_vin,
            configured_max_amps=settings.max_charge_amps,
            configured_voltage=settings.voltage,
            configured_phases=settings.phases,
        )

    @staticmethod
    def _is_anonymous_loadpoint(
        vehicle_id: str,
        settings: AutoScheduleSettings,
    ) -> bool:
        """Return whether a generic/OCPP ID represents a shared charger only."""
        if settings.charger_type not in ("generic", "ocpp"):
            return False
        stable_id = str(vehicle_id or "").strip().lower()
        if stable_id.startswith("ble_"):
            return False
        if len(stable_id) == 17 and stable_id.isalnum():
            return False
        if stable_id.startswith(("byd_", "vehicle_", "provider_")):
            return False
        return True

    def resolve_vehicle_capacity(
        self,
        vehicle_id: str,
        settings: Optional[AutoScheduleSettings] = None,
    ) -> ResolvedEVBatteryCapacity:
        """Resolve and publish one vehicle's usable planning capacity."""
        settings = settings or self.get_settings(vehicle_id)
        self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
        from .shared_generic_charger import apply_profile
        apply_profile(self, vehicle_id, settings)

        from ..const import CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH

        config = {}
        config_entry = getattr(self, "config_entry", None)
        if config_entry:
            config = {
                **getattr(config_entry, "data", {}),
                **getattr(config_entry, "options", {}),
            }
        anonymous_loadpoint = self._is_anonymous_loadpoint(vehicle_id, settings)
        charger_fallback = settings.charger_fallback_battery_capacity_kwh
        if charger_fallback is None:
            charger_fallback = config.get(CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH)
        # A car whose charger settings were never opened has no stored profile.
        from ..tesla_vehicle_capacity import with_detected_identity

        known = with_detected_identity(
            getattr(self, "hass", None),
            vehicle_id,
            {
                "provider_battery_capacity_kwh": settings.provider_battery_capacity_kwh,
                "vehicle_model": settings.vehicle_model,
                "vehicle_trim": settings.vehicle_trim,
            },
        )
        resolved = resolve_ev_battery_capacity(
            manual_capacity_kwh=(
                None if anonymous_loadpoint else settings.battery_capacity_kwh
            ),
            charger_fallback_capacity_kwh=(
                settings.battery_capacity_kwh
                if anonymous_loadpoint and settings.battery_capacity_kwh is not None
                else charger_fallback
            ),
            provider_capacity_kwh=known["provider_battery_capacity_kwh"],
            model=known["vehicle_model"],
            trim=known["vehicle_trim"],
            anonymous_loadpoint=anonymous_loadpoint,
        )
        if anonymous_loadpoint:
            settings.charger_fallback_battery_capacity_kwh = (
                resolved.effective_battery_capacity_kwh
                if resolved.battery_capacity_source == CAPACITY_SOURCE_CHARGER_FALLBACK
                else None
            )
        settings.battery_capacity_kwh = resolved.battery_capacity_kwh
        settings.effective_battery_capacity_kwh = (
            resolved.effective_battery_capacity_kwh
        )
        settings.battery_capacity_source = resolved.battery_capacity_source
        return resolved

    async def _evaluate_vehicle(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        live_status: dict,
        current_price_cents: Optional[float],
    ) -> None:
        """Evaluate and control charging for a single vehicle."""
        from .shared_generic_charger import shared_data, profile_soc, apply_profile
        shared = shared_data(getattr(self, "hass", None), getattr(self, "config_entry", None))
        if vehicle_id == "generic_ev" and shared is not None:
            state = self.get_state(vehicle_id)
            if profile_soc(self.hass, shared) is None and not (
                state.is_charging
                and _hold_running_charge_through_gap(
                    state, "ev_soc", "Selected vehicle SOC unavailable",
                )
            ):
                state.current_plan = None
                state.current_window = None
                if state.is_charging:
                    await self._stop_charging(vehicle_id, settings, state, reason="Selected vehicle SOC unavailable")
                state.last_decision = "soc_unavailable"
                state.last_decision_reason = "Select a vehicle with an available SOC sensor"
                return
            apply_profile(self, vehicle_id, settings)

        # Sync charger params from vehicle_charging_configs (source of truth)
        self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
        apply_profile(self, vehicle_id, settings)

        state = self.get_state(vehicle_id)
        # Every early exit below (away, unplugged, complete...) is a decision
        # not to charge; only the final decision can set this again.
        state.wants_charge = False
        state.wants_charge_source = ""
        state.wants_charge_at = time.monotonic()
        ha_now = dt_util.now()
        effective_preserve_home_battery = settings.preserve_home_battery

        # Resolve sequential vehicle_id to actual VIN/BLE identifier
        # so per-vehicle checks work correctly for multi-vehicle setups
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)
        charger_capability = await self._resolve_effective_charger_capability(
            vehicle_id,
            settings,
        )
        if charger_capability is not None:
            signature = (
                bool(charger_capability["association_known"]),
                bool(charger_capability["capability_known"]),
                int(charger_capability["max_charge_amps"]),
                int(charger_capability["voltage"]),
                int(charger_capability["phases"]),
                str(charger_capability["max_charge_amps_source"]),
            )
            signatures = getattr(
                self,
                "_charger_capability_signatures",
                None,
            )
            if signatures is None:
                signatures = {}
                self._charger_capability_signatures = signatures
            previous_signature = signatures.get(vehicle_id)
            signatures[vehicle_id] = signature
            if previous_signature is not None and previous_signature != signature:
                state.current_plan = None
                state.current_window = None
                _LOGGER.info(
                    "Auto-schedule: active charger capability changed for %s; "
                    "regenerating the plan",
                    vehicle_id,
                )

        # Keep the plan fresh before checking availability.
        ev_soc = await self._get_vehicle_soc(vehicle_id)
        # Phase 2: during the grace, keep evaluating every rule whose data is
        # still available (consume floor, price, window) with the car level
        # unknown; only the level-based target check and replanning wait.
        soc_gap_held = ev_soc is None and state.is_charging and _hold_running_charge_through_gap(
            state, "ev_soc", "EV SOC unavailable",
        )
        if ev_soc is None and not soc_gap_held:
            state.current_plan = None
            state.current_window = None
            if state.is_charging:
                await self._stop_charging(vehicle_id, settings, state, reason="EV SOC unavailable")
            state.last_decision = "soc_unavailable"
            state.last_decision_reason = "EV SOC sensor unavailable or charger association ambiguous"
            return
        if ev_soc is not None:
            missing_data_grace_expired(state.missing_data, "ev_soc", missing=False)
        if ev_soc is not None and ev_soc >= settings.target_soc:
            # A previously generated plan is no longer needed. Clear it before
            # any availability gate returns, otherwise the optimiser may keep
            # reserving EV load from a stale plan.
            state.current_plan = None
            state.current_window = None

        # Regenerate the plan before availability checks. The optimiser consumes
        # this plan as forecast load, so an away/unplugged EV with a deadline can
        # still protect future charging demand without issuing charger commands.
        if (
            ev_soc is not None and
            ev_soc < settings.target_soc and
            (
                state.current_plan is None or
                state.last_plan_update is None or
                # last_plan_update is stamped with HA-local time in
                # _regenerate_plan(); read it back on the same clock (OB-31),
                # not the OS-local `now` used elsewhere in this method.
                _ha_local_now_naive() - state.last_plan_update > self._plan_update_interval
            )
        ):
            await self._regenerate_plan(
                vehicle_id,
                settings,
                state,
                current_soc=ev_soc,
                charger_capability=charger_capability,
            )

        location = await get_ev_location(self.hass, self.config_entry, vehicle_vin)
        if location not in ("home", "unknown") and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, vehicle_vin, state.is_charging, location=location,
        ):
            # Vehicle is away - don't try to charge
            if state.is_charging:
                # Stop any active charging session tracking
                state.is_charging = False
            # The car left: hand back this vehicle's export-rule override, as
            # _stop_charging would, instead of leaving it held while away.
            await self._restore_curtailment(state)
            state.last_decision = "away"
            state.last_decision_reason = f"Vehicle not at home (location: {location})"
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            _LOGGER.debug(f"Auto-schedule: Vehicle {vehicle_id} not at home ({location}), skipping")
            return

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry, vehicle_vin)
        if not plugged_in and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, vehicle_vin, state.is_charging,
        ):
            if state.is_charging:
                state.is_charging = False
            await self._restore_curtailment(state)
            state.last_decision = "unplugged"
            state.last_decision_reason = "Vehicle not plugged in"
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            _LOGGER.debug(f"Auto-schedule: Vehicle {vehicle_id} not plugged in, skipping")
            return

        # Check if EV has reached target SoC
        if ev_soc is not None and ev_soc >= settings.target_soc:
            # Stop charging if still charging
            if state.is_charging:
                await self._stop_charging(
                    vehicle_id,
                    settings,
                    state,
                    reason=f"EV reached target {settings.target_soc}%",
                )
                state.last_decision = "complete"
                state.last_decision_reason = f"EV reached target {settings.target_soc}%"
                self._sync_active_charging_preserve_intent(
                    vehicle_id,
                    effective_preserve_home_battery,
                    state,
                    state.last_decision_reason,
                )
                return
            else:
                state.last_decision = "complete"
                state.last_decision_reason = f"EV at {ev_soc}% (target: {settings.target_soc}%)"
                self._sync_active_charging_preserve_intent(
                    vehicle_id,
                    effective_preserve_home_battery,
                    state,
                    state.last_decision_reason,
                )
                return

        if (
            ev_soc is not None
            and not state.is_charging
            and ev_soc >= settings.target_soc - TESLA_COMPLETE_SOC_TOLERANCE
            and getattr(settings, "charger_type", "tesla") == "tesla"
            and await _tesla_reports_charge_complete(self.hass, vehicle_vin or vehicle_id)
        ):
            # A Tesla a percent or two below its limit stays Complete and does
            # not restart; every start is refused before it is sent. Treat it
            # as complete instead of retrying a start (live 2026-12-24: TESSY
            # at 69% of 70% retried 9 times in 17 minutes).
            state.last_decision = "complete"
            state.last_decision_reason = (
                f"Car reports charge complete at {ev_soc}% (target: {settings.target_soc}%)"
            )
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            return

        grid_outage = ev_grid_outage_active(self.hass, self.config_entry)
        if grid_outage and state.is_charging:
            # Before the telemetry checks: Home Load may be missing off-grid.
            stopped = await self._stop_charging(
                vehicle_id, settings, state, reason=GRID_OUTAGE_REASON,
            )
            if not stopped:
                # The failed stop already released ownership: keep it ours.
                note_unconfirmed_outage_stop(
                    self.hass, self.config_entry, vehicle_vin or vehicle_id,
                )
            state.last_decision = "stopped" if stopped else "stopping"
            state.last_decision_reason = (
                GRID_OUTAGE_REASON if stopped
                else f"{GRID_OUTAGE_REASON}; stop unconfirmed"
            )
            self._sync_active_charging_preserve_intent(
                vehicle_id, effective_preserve_home_battery, state,
                state.last_decision_reason,
            )
            return

        if grid_outage and await self._retry_own_outage_stop(
            vehicle_id, settings, state, vehicle_vin,
        ):
            self._sync_active_charging_preserve_intent(
                vehicle_id, effective_preserve_home_battery, state,
                state.last_decision_reason,
            )
            return

        # Every charging source shares the dynamic site-import ceiling. An
        # absent sample can still run lifecycle cleanup, but cannot authorize
        # a positive start or be synthesized into zero measured site load.
        solar_power = live_status.get("solar_power")
        load_power = live_status.get("load_power")
        if solar_power is None or load_power is None:
            state.last_decision = "waiting"
            state.last_decision_reason = "Home Load unavailable" if load_power is None else "Solar power unavailable"
            self._sync_active_charging_preserve_intent(
                vehicle_id, effective_preserve_home_battery, state, state.last_decision_reason,
            )
            return
        # Tesla integrations can retain the previous EVSE pilot limit while a
        # moved vehicle is idle.  The refresh coordinator first waits/polls,
        # then wakes the exact VIN, and only as a final fallback performs one
        # minimum-current probe for this exact Wall Connector connection
        # episode.  The task is backgrounded so the 30-second executor loop and
        # other vehicles remain independent.
        if (
            not grid_outage
            and charger_capability is not None
            and charger_capability.get("capability_refresh_required")
            and re.fullmatch(
                r"[A-HJ-NPR-Z0-9]{17}",
                str(vehicle_vin or "").upper(),
            )
        ):
            await self._get_capability_refresh_coordinator().request(
                vehicle_id=vehicle_id,
                vehicle_vin=str(vehicle_vin).upper(),
                capability=charger_capability,
                configured_max_amps=settings.max_charge_amps,
                min_charge_amps=settings.min_charge_amps,
                voltage=settings.voltage,
                phases=settings.phases,
            )

        # =====================================================================
        # STANDARD CHARGING PLANNER
        # =====================================================================

        if state.current_plan is None:
            state.last_decision = "no_plan"
            state.last_decision_reason = "No charging plan available"
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            return

        battery_soc = known_home_battery_soc(live_status)
        if battery_soc is None:
            # Phase 2: an unknown home-battery level is not 0%. A running
            # charge carries on without the battery-level rules; a start
            # waits for the level to return.
            if not state.is_charging:
                state.last_decision = "waiting"
                state.last_decision_reason = "Waiting for the home battery level (currently unknown)"
                self._sync_active_charging_preserve_intent(
                    vehicle_id, effective_preserve_home_battery, state,
                    state.last_decision_reason,
                )
                return
            # Above every home-battery floor, so those rules stay out of the way.
            battery_soc = 100.0
        from ..home_battery_floor import home_battery_floor_reached

        # Past the block above the level is known (or held at 100% while a
        # running charge carries on), so the shared floor rule can use it.
        known_battery_soc = battery_soc
        solar_power_kw = solar_power / 1000
        load_power_kw = load_power / 1000

        # Calculate current surplus
        current_surplus_kw = max(0, solar_power_kw - load_power_kw)

        # Use price from parameter or estimate
        if current_price_cents is None:
            current_price_cents = await self._get_current_price()
        if current_price_cents is not None:
            try:
                current_price_cents = finite_price_cents(current_price_cents, "price_cents")
            except ValueError:
                current_price_cents = None
        if current_price_cents is not None:
            # The price is back: any earlier gap is over, whatever the source.
            missing_data_grace_expired(state.missing_data, "grid_price", missing=False)

        policy = settings.policy()
        effective_priority = policy["priority"]
        effective_limit_grid = policy["limit_grid_import"]
        effective_max_price = settings.max_grid_price_cents
        effective_consume_level = policy["consume_battery_level"]
        effective_stop_at_floor = policy["stop_at_battery_floor"]
        is_time_critical = effective_priority == ChargingPriority.TIME_CRITICAL

        # Consume battery logic: if consume_battery_level > 0, allow charging while
        # battery is above the consume level. When battery hits the floor:
        # - stop_at_battery_floor=True: block charging entirely
        # - stop_at_battery_floor=False: allow grid charging (planner proceeds normally)
        # Only a real reading at or below the floor stops a session.
        if home_battery_floor_reached(known_battery_soc, effective_consume_level, True):
            if effective_stop_at_floor:
                reason = (
                    f"Battery {battery_soc:.0f}% at consume floor "
                    f"{effective_consume_level}% (stop at floor enabled)"
                )
                if state.is_charging:
                    stopped = await self._stop_charging(
                        vehicle_id,
                        settings,
                        state,
                        reason=reason,
                    )
                    state.last_decision = "stopped" if stopped else "stopping"
                    if not stopped:
                        reason = f"{reason}; stop unconfirmed"
                elif await self._stop_external_charging_if_needed(
                    vehicle_id,
                    settings,
                    state,
                    reason,
                ):
                    state.last_decision = "stopped"
                else:
                    state.last_decision = "waiting"
                state.last_decision_reason = reason
                self._sync_active_charging_preserve_intent(
                    vehicle_id,
                    effective_preserve_home_battery,
                    state,
                    reason,
                )
                return

        # Grid after the floor: at or below it (never below the battery's own
        # reserve, where it stops discharging) the car may use grid under the
        # normal rules; above it, no grid.
        grid_after_floor_now = bool(
            effective_limit_grid
            and not effective_stop_at_floor
            and not effective_preserve_home_battery
            and home_battery_floor_reached(
                known_battery_soc,
                max(effective_consume_level, self._home_battery_reserve_percent()),
                True,
            )
        )
        if grid_after_floor_now:
            effective_limit_grid = False

        # Use planner's should_charge_now logic
        from .ev_pricing import get_current_export_price

        current_export_price_cents = get_current_export_price(
            self.hass,
            self.config_entry.entry_id,
        )
        solar_session_active = False
        if state.is_charging:
            from .ev_ownership import get_ev_ownership

            _lease_id, _lease = get_ev_ownership(
                self.hass,
                self.config_entry,
                self._resolve_vehicle_vin(vehicle_id) or vehicle_id,
            )
            solar_session_active = bool(
                _lease and _lease.get("owner_mode") == "smart_schedule_solar_surplus"
            )
        should_charge, reason, source = await self.planner.should_charge_now(
            vehicle_id=vehicle_id,
            plan=state.current_plan,
            current_surplus_kw=current_surplus_kw,
            current_price_cents=current_price_cents,
            current_export_price_cents=current_export_price_cents,
            battery_soc=battery_soc,
            is_time_critical=is_time_critical,
            solar_session_active=solar_session_active,
            no_grid=effective_limit_grid,
            # Only a running grid charge that Smart Schedule still owns is
            # bridged: a Solar Surplus session paused at 0 A also reports
            # is_charging, and a released controller can leave the flag stale.
            charging_now=bool(
                state.is_charging
                and str(state.charging_source or "").startswith("grid")
                and self._smart_schedule_owns_running_charge(vehicle_id)
            ),
        )
        if state.is_charging:
            # Phase 2: the planner itself refuses on a missing retail or
            # export price. A running charge rides out that gap on the source
            # it was using; every later rule still applies.
            if current_export_price_cents is not None:
                missing_data_grace_expired(state.missing_data, "export_price", missing=False)
            missing_price_key = (
                None if should_charge else _PLANNER_MISSING_PRICE_REASONS.get(reason)
            )
            held_source = (
                "solar_surplus" if missing_price_key == "export_price"
                else state.charging_source
            )
            if (
                missing_price_key
                and held_source
                and _hold_running_charge_through_gap(state, missing_price_key, reason)
            ):
                should_charge, reason, source = True, state.last_decision_reason, held_source

        if grid_after_floor_now and should_charge and source == "home_battery":
            # The battery window's energy is used. Grid needs a planned grid
            # window under the normal price/demand rules: keep the no-grid
            # ceiling, wait, and replan on the next evaluation.
            effective_limit_grid = True
            should_charge = False
            reason = "Home battery at its floor; replanning grid under the normal rules"
            state.last_plan_update = None

        # An active free-grid period is used by every Smart Schedule strategy.
        # Solar-first plans can store that period as a forecast solar window;
        # following live surplus there would throttle the car to spare solar
        # while guaranteed free grid headroom goes unused. Keep solar tracking
        # only when grid import is limited or blocked for this interval.
        if (
            should_charge
            and source == "solar_surplus"
            and current_price_cents is not None
            and current_price_cents <= FREE_GRID_PRICE_EPSILON_CENTS
            and not effective_limit_grid
            and not self.planner._is_grid_charging_blocked_at(ha_now)
        ):
            from .actions import _calculate_solar_surplus

            solar_config = await self._get_solar_surplus_config()
            solar_config["min_battery_soc"] = 0
            available_surplus_kw = _calculate_solar_surplus(
                live_status,
                (live_status.get("ev_power") or 0) / 1000,
                solar_config,
                self.hass,
                reserve_key=(
                    self.config_entry.entry_id if self.config_entry is not None else None
                ),
            )
            source = "grid_free"
            reason = (
                f"Free grid power ({current_price_cents:.1f}c/kWh); "
                f"usable solar surplus is {available_surplus_kw:.1f} kW"
            )

        # Apply additional constraints based on priority mode
        if should_charge and source.startswith("grid"):
            # Check price constraint (but not for time_critical - deadline takes priority)
            price_allowed = is_smart_schedule_grid_price_allowed(
                source=source,
                price_cents=current_price_cents,
                max_grid_price_cents=effective_max_price,
                priority=effective_priority,
            )
            price_gap = not price_allowed and current_price_cents is None
            if price_gap and _hold_running_charge_through_gap(
                state, "grid_price", "Current grid price unavailable",
            ):
                # Phase 2: a running grid charge rides out a short price gap.
                price_allowed = True
                reason = state.last_decision_reason
            if not price_allowed:
                should_charge = False
                reason = (
                    "Current grid price unavailable"
                    if current_price_cents is None
                    else f"Grid price {current_price_cents:g}c exceeds max {effective_max_price:g}c"
                )

            # Solar-only blocks paid grid energy; the explicit free-grid
            # policy applies across every Smart Schedule strategy.
            elif (
                effective_priority == ChargingPriority.SOLAR_ONLY
                and source != "grid_free"
            ):
                should_charge = False
                reason = "Solar-only mode - no grid charging"

            # Block grid charging during demand-charge peak windows.
            # Mirrors the existing Tesla Powerwall block in __init__.py — when
            # demand_allow_grid_charging is False, grid imports during the peak
            # window would raise the billed peak. Manual/automation-initiated
            # charging (HA service calls, switch presses) bypasses this path.
            elif self.planner._is_grid_charging_blocked_at(dt_util.now()):
                should_charge = False
                reason = "In demand peak period - grid charging blocked (toggle 'Allow grid charging during demand windows' to override)"

        # For opportunistic grid charging, defer to price-level policy if configured.
        # The plan's cheapest window (e.g. 30c) can make even 12c look "opportunistic",
        # but the user may have a tighter threshold (e.g. 5c) in price-level settings.
        # Planned windows (source != "grid_opportunistic") are never blocked this way.
        if should_charge and source == "grid_opportunistic":
            executor = get_price_level_executor()
            if executor is not None:
                pl_settings = executor._get_settings()
                if pl_settings.get("enabled", False):
                    pl_should_charge, pl_reason, _ = await executor.get_charging_decision_for_vehicle(
                        vehicle_vin, current_price_cents
                    )
                    if not pl_should_charge:
                        should_charge = False
                        reason = f"Opportunistic blocked by price policy: {pl_reason}"
                        _LOGGER.debug(
                            f"Auto-schedule: opportunistic grid charging for {vehicle_id} "
                            f"blocked by price-level policy: {pl_reason}"
                        )

        # Check the live surplus constraint for solar charging. The minimum is
        # vehicle/path-specific: Tesla HA current entities commonly expose 0A
        # as stop and 1A as their lowest positive command, while missing or
        # invalid bounds retain the conservative 5A fallback.
        if should_charge and source == "solar_surplus":
            def _use_deadline_grid_fallback() -> bool:
                """Keep a permitted deadline from becoming solar-only at runtime."""
                nonlocal source, reason
                if (
                    not is_time_critical
                    or effective_limit_grid
                    or self.planner._is_grid_charging_blocked_at(dt_util.now())
                ):
                    return False
                source = "grid_deadline_fallback"
                reason = (
                    "Deadline solar forecast unavailable; using permitted grid "
                    "fallback"
                )
                _LOGGER.info(
                    "Auto-schedule: deadline solar window for %s lost live surplus; "
                    "using permitted grid fallback",
                    vehicle_id,
                )
                return True

            min_surplus = settings.get_min_surplus_kw()
            active_owner_mode = None
            if state.is_charging:
                from .ev_ownership import get_active_ev_owner_mode

                owner_vehicle_id = (
                    self._resolve_vehicle_vin(vehicle_id) or vehicle_id
                )
                active_owner_mode = get_active_ev_owner_mode(
                    self.hass,
                    self.config_entry,
                    owner_vehicle_id,
                )
            if _should_block_smart_schedule_solar_start(
                current_surplus_kw,
                min_surplus,
                active_owner_mode,
            ):
                if not _use_deadline_grid_fallback():
                    should_charge = False
                    reason = f"Surplus {current_surplus_kw:.1f}kW < min {min_surplus:.1f}kW"
                    _LOGGER.info(
                        f"Auto-schedule: In solar window but no surplus - "
                        f"solar={solar_power_kw:.1f}kW, load={load_power_kw:.1f}kW, "
                        f"surplus={current_surplus_kw:.1f}kW < {min_surplus:.1f}kW needed "
                        f"(phases={settings.phases})"
                    )
            elif current_surplus_kw < min_surplus:
                reason = (
                    f"Active Solar Surplus session controls low-surplus stop "
                    f"({current_surplus_kw:.1f}kW < {min_surplus:.1f}kW)"
                )
                _LOGGER.debug(
                    "Auto-schedule: %s for %s",
                    reason,
                    vehicle_id,
                )

        if grid_outage and (should_charge or GRID_OUTAGE_REASON in reason):
            should_charge, reason = False, GRID_OUTAGE_REASON

        state.wants_charge = bool(should_charge)
        state.wants_charge_source = str(source or "")
        state.wants_charge_at = time.monotonic()
        if should_charge and source:
            state.charging_source = str(source)

        # Publish the effective, post-policy decision separately from the
        # stored optimizer envelope. A bounded exact-VIN free-grid signal is
        # the only authority dynamic control may use to disregard an LP zero.
        from . import actions as actions_module

        record_authorization = getattr(
            actions_module,
            "record_smart_schedule_effective_authorization",
            None,
        )
        if callable(record_authorization):
            record_authorization(
                self.config_entry,
                vehicle_vin or vehicle_id,
                allowed=should_charge,
                source=source,
                must_reach=is_time_critical,
            )

        # Find current window (if in one)
        current_window = None
        for window in state.current_plan.windows:
            try:
                window_start, window_end, comparison_now = (
                    _schedule_window_for_comparison(
                        window.start_time,
                        window.end_time,
                        _ha_local_now_naive(),
                    )
                )
                if window_start <= comparison_now < window_end:
                    # A solar interval can carry a concurrent grid top-up;
                    # report the window whose source is actually running.
                    if current_window is None:
                        current_window = window
                    if window.source == source:
                        current_window = window
                        break
            except (TypeError, ValueError):
                continue

        state.current_window = current_window

        # Log the decision
        _LOGGER.debug(
            f"Auto-schedule decision for {vehicle_id}: should_charge={should_charge}, "
            f"reason={reason}, source={source}, is_charging={state.is_charging}"
        )

        # A running Smart Schedule controller must follow the newly selected
        # source family. Reusing a grid ``battery_target`` session after the
        # planner moves to live solar surplus can keep drawing against grid
        # headroom; the inverse transition leaves the solar-only controller in
        # charge. Re-enter the shared start path only when the active ownership
        # mode proves that one of those transitions occurred.
        desired_owner_mode = (
            "smart_schedule_solar_surplus"
            if source == "solar_surplus"
            else "smart_schedule"
        )
        active_owner_mode = None
        switch_active_controller = False
        if state.is_charging:
            from .ev_ownership import get_active_ev_owner_mode

            active_owner_mode = get_active_ev_owner_mode(
                self.hass,
                self.config_entry,
                vehicle_vin or vehicle_id,
            )
            switch_active_controller = (
                active_owner_mode
                in {"smart_schedule", "smart_schedule_solar_surplus"}
                and active_owner_mode != desired_owner_mode
            )

            if should_charge and active_owner_mode is None:
                # Dynamic cleanup can release the controller and ownership
                # lease independently of this executor. Reconcile the cached
                # flag before evaluating the start gate, otherwise an eligible
                # vehicle remains permanently marked as charging with no
                # controller to rearm it. This applies to every source: a
                # Boost that replaced a grid-window session and then ended
                # left W3RT1E unstarted in its free window (live 2026-12-01).
                _LOGGER.info(
                    "Auto-schedule: Reconciled stale %s charging state for %s "
                    "after its controller was released",
                    source or "planned",
                    vehicle_id,
                )
                await self._restore_curtailment(state)
                state.is_charging = False
                state.started_at = None

        # An explicit per-mode policy governs an externally started session
        # before an eligible plan can send a competing start command.
        if not state.is_charging:
            policy_loadpoint = vehicle_vin or vehicle_id
            external_action = _external_session_policy(
                self.hass,
                self.config_entry,
                policy_loadpoint,
                "smart_schedule",
            )
            if external_action:
                policy_charger_type = _effective_auto_schedule_charger_type(
                    settings,
                    {
                        **getattr(self.config_entry, "data", {}),
                        **getattr(self.config_entry, "options", {}),
                    },
                )
                externally_charging = (
                    _has_current_non_tesla_charge(
                        self.hass,
                        self.config_entry,
                        policy_loadpoint,
                    )
                    if policy_charger_type != "tesla"
                    else await is_ev_actively_charging(
                        self.hass,
                        self.config_entry,
                        vehicle_vin=vehicle_vin,
                    )
                )
                if externally_charging:
                    if external_action == "abort":
                        stopped = await self._stop_external_charging_if_needed(
                            vehicle_id,
                            settings,
                            state,
                            reason,
                        )
                        state.last_decision = "stopped" if stopped else "waiting"
                        state.last_decision_reason = (
                            reason
                            if stopped
                            else f"{reason}; external stop unconfirmed"
                        )
                    elif external_action == "leave_alone":
                        state.last_decision = "external"
                        state.last_decision_reason = (
                            f"{reason}; external session policy leaves this session alone"
                        )
                    self._sync_active_charging_preserve_intent(
                        vehicle_id,
                        effective_preserve_home_battery,
                        state,
                        state.last_decision_reason,
                    )
                    return

        # Take action
        if should_charge and (not state.is_charging or switch_active_controller):
            started = await self._start_charging(
                vehicle_id,
                settings,
                state,
                source,
                force_max_rate=_should_force_deadline_max_rate(
                    is_time_critical=is_time_critical,
                    source=source,
                    limit_grid_import=effective_limit_grid,
                    current_window=current_window,
                ),
            )
            if started is not False and state.is_charging:
                if (
                    switch_active_controller
                    and desired_owner_mode == "smart_schedule"
                ):
                    await self._restore_curtailment(state)
                state.last_decision = (
                    "switched" if switch_active_controller else "started"
                )
                state.last_decision_reason = reason
                if switch_active_controller:
                    _LOGGER.info(
                        "Auto-schedule: Switched %s controller from %s to %s",
                        vehicle_id,
                        active_owner_mode,
                        desired_owner_mode,
                    )
            else:
                if switch_active_controller:
                    # A replacement can fail either before or after the shared
                    # start path releases the previous controller. Reconcile
                    # the executor with ownership instead of assuming teardown
                    # happened.
                    remaining_owner_mode = get_active_ev_owner_mode(
                        self.hass,
                        self.config_entry,
                        vehicle_vin or vehicle_id,
                    )
                    state.is_charging = remaining_owner_mode in {
                        "smart_schedule",
                        "smart_schedule_solar_surplus",
                    }
                    if (
                        remaining_owner_mode
                        != "smart_schedule_solar_surplus"
                    ):
                        await self._restore_curtailment(state)
                if state.is_charging:
                    state.last_decision = "charging"
                    reason = f"{reason}; controller switch retry scheduled"
                else:
                    state.last_decision = "waiting"
                    reason = f"{reason}; start retry scheduled"
                state.last_decision_reason = reason
        elif not should_charge:
            self._clear_start_failure(vehicle_id)
            if state.is_charging:
                # Restore backup reserve when stopping - we'll set it again when next window starts
                stopped = await self._stop_charging(
                    vehicle_id,
                    settings,
                    state,
                    reason=reason,
                )
                if stopped:
                    state.last_decision = "stopped"
                else:
                    state.last_decision = "charging"
                    reason = f"{reason}; stop unconfirmed, retry scheduled"
            elif reason != GRID_OUTAGE_REASON and await self._stop_external_charging_if_needed(
                vehicle_id,
                settings,
                state,
                reason,
            ):
                state.last_decision = "stopped"
            else:
                state.last_decision = "waiting"
            state.last_decision_reason = reason
        elif active_owner_mode == "manual_solar_surplus":
            state.last_decision = "external"
            state.last_decision_reason = "A timed Solar Surplus session controls charging"
        else:
            state.last_decision = "charging"
            state.last_decision_reason = reason
            paused = _solar_controller_pause_reason(
                self.hass, self.config_entry, vehicle_vin or vehicle_id, active_owner_mode,
            )
            if paused:
                # The solar controller owns the session but is holding the car
                # at 0 A: report that, not "charging" (live 2026-12-02 the car
                # sat Stopped for 18 min while this read charging=True).
                state.last_decision = "waiting"
                state.last_decision_reason = (
                    f"Solar controller paused: {paused}"
                    if active_owner_mode == "smart_schedule_solar_surplus"
                    else f"Held at 0 A: {paused}"
                )
        if state.is_charging:
            self._apply_session_grid_rules(
                vehicle_vin or vehicle_id,
                effective_limit_grid,
                None if effective_preserve_home_battery else max(
                    effective_consume_level, self._home_battery_reserve_percent(),
                ),
                home_battery_window=should_charge and source == "home_battery",
            )
        self._sync_active_charging_preserve_intent(
            vehicle_id,
            effective_preserve_home_battery,
            state,
            reason,
        )

    async def _retry_own_outage_stop(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        vehicle_vin: Optional[str],
    ) -> bool:
        """Stop a charge PowerSync started that is still running off-grid."""
        loadpoint = vehicle_vin or vehicle_id
        opts = {**self.config_entry.data, **self.config_entry.options}
        if _effective_auto_schedule_charger_type(settings, opts) == "tesla":
            charging = await is_ev_actively_charging(
                self.hass, self.config_entry, vehicle_vin=vehicle_vin,
            )
        else:
            charging = _has_current_non_tesla_charge(
                self.hass, self.config_entry, loadpoint,
            )
        if not charging:
            return False
        ids = _outage_charge_ids(self.hass, self.config_entry, loadpoint)
        if not is_own_outage_charge(self.hass, self.config_entry, ids):
            return False
        stopped = await self._stop_external_charging_if_needed(
            vehicle_id, settings, state, GRID_OUTAGE_REASON,
        )
        if stopped:
            forget_outage_charge(self.hass, self.config_entry, ids)
        state.last_decision = "stopped" if stopped else "stopping"
        state.last_decision_reason = (
            GRID_OUTAGE_REASON if stopped else f"{GRID_OUTAGE_REASON}; stop unconfirmed"
        )
        return True

    def _home_battery_reserve_percent(self) -> float:
        """Return the battery's own backup reserve, or 0 when it is unknown."""
        from ..const import DOMAIN

        optimizer = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id, {},
        ).get("optimization_coordinator")
        reserve_ratio = getattr(optimizer, "_hardware_reserve_ratio", None)
        return reserve_ratio() * 100 if callable(reserve_ratio) else 0.0

    def _apply_session_grid_rules(
        self,
        vehicle_id: str,
        no_grid_import: bool,
        home_battery_floor: float | None,
        home_battery_window: bool = False,
    ) -> None:
        """Keep the running Smart Schedule controller on this interval's rules.

        ``home_battery_floor`` is the level the car may use the home battery
        down to, or None when it may not use the battery (preserve).
        ``home_battery_window`` is True while the plan charges the car from it.
        """
        from .actions import _dynamic_ev_state
        from .ev_ownership import get_ev_ownership

        loadpoint_id, _lease = get_ev_ownership(
            self.hass, self.config_entry, vehicle_id,
        )
        session = _dynamic_ev_state.get(self.config_entry.entry_id, {}).get(
            loadpoint_id,
        ) or {}
        params = session.get("params")
        if (
            session.get("active")
            and params
            and params.get("owner_mode") == "smart_schedule"
        ):
            params["no_grid_import"] = no_grid_import
            params["home_battery_floor"] = home_battery_floor
            params["home_battery_window"] = home_battery_window

    async def charger_sharing_inputs(self, vehicle_id: str) -> Dict[str, Any]:
        """Return a preview's planner inputs for cars sharing the supply.

        The other cars' reservations are in amps on a shared circuit, so they
        come with this charger's own power per amp.
        """
        settings = self.get_settings(vehicle_id)
        capability = await self._resolve_effective_charger_capability(
            vehicle_id, settings
        )
        max_amps = None
        deadline_lead = timedelta(0)
        wiring = (settings.voltage, settings.phases)
        if capability and capability.get("capability_known"):
            wiring = (capability["voltage"], capability["phases"])
            circuit_limit = await resolve_circuit_planning_limit(
                self, vehicle_id, settings, capability
            )
            max_amps = circuit_limit.others_max_amps
            deadline_lead = circuit_limit.deadline_lead
        return {
            "reserved_ev_power_schedule": self._other_planned_ev_power_schedule(
                vehicle_id, max_amps=max_amps
            ),
            "charging_power_step_kw": wiring[0] * wiring[1] / 1000.0,
            "deadline_lead": deadline_lead,
        }

    def _other_planned_ev_power_schedule(
        self,
        vehicle_id: str,
        *,
        max_amps: Optional[float] = None,
    ) -> _EVPowerReservations:
        """Sum other cars' simultaneous reservations over their actual windows.

        The result shares the site's import and solar budget, so it leaves out
        home battery windows. Its ``circuit`` counts every source, for the
        shared charger circuit limit. ``max_amps`` caps what the other cars
        can hold together, because live control gives this car its even split
        of a shared circuit whatever they planned.
        """
        grid = self._sum_other_ev_windows(vehicle_id, include_home_battery=False)
        circuit = self._sum_other_ev_windows(
            vehicle_id, include_home_battery=True, in_amps=True,
        )
        if max_amps is not None:
            circuit = _EVPowerReservations(
                circuit.times,
                tuple(min(amps, max_amps) for amps in circuit.powers_kw),
            )
            # Scale the power by the same cut in amps, so each car keeps its
            # own wiring (single or three phase).
            grid_amps = self._sum_other_ev_windows(
                vehicle_id, include_home_battery=False, in_amps=True,
            )
            times = tuple(sorted({*grid.times, *grid_amps.times}))
            grid = _EVPowerReservations(times, tuple(
                grid.power_at(at) * min(
                    1.0, max_amps / max(grid_amps.power_at(at), 1e-9)
                )
                for at in times
            ))
        return _EVPowerReservations(grid.times, grid.powers_kw, circuit=circuit)

    def _sum_other_ev_windows(
        self,
        vehicle_id: str,
        *,
        include_home_battery: bool,
        in_amps: bool = False,
    ) -> _EVPowerReservations:
        events: dict[datetime, list[tuple[str, float, int]]] = {}
        for other_id, other_state in self._state.items():
            if vehicle_ids_match(vehicle_id, other_id):
                continue
            other_settings = self._settings.get(other_id)
            if other_settings is None or not other_settings.enabled:
                continue
            # An absent vehicle keeps its plan so the optimiser can protect its
            # future demand, but it cannot compete for site import capacity
            # right now. Counting it here throttles the car that IS on the
            # charger -- symmetrically, so with two cars neither plans at the
            # charger's real rate even when only one is home.
            if other_state.last_decision in AWAY_EV_DECISIONS:
                continue
            other_plan = other_state.current_plan
            if other_plan is None:
                continue
            # kW per amp of that car's charger. Unknown wiring assumes 230 V
            # single phase, which counts the most amps for its power.
            try:
                kw_per_amp = float(getattr(other_plan, "charging_power_step_kw", None) or 0)
            except (TypeError, ValueError):
                kw_per_amp = 0.0
            if not math.isfinite(kw_per_amp) or kw_per_amp <= 0:
                kw_per_amp = _SHARED_CIRCUIT_FALLBACK_KW_PER_AMP

            for window in other_plan.windows:
                # Home battery draw uses neither the site import nor the
                # solar surplus this budget shares between cars.
                if window.source == "home_battery" and not include_home_battery:
                    continue
                try:
                    start = _forecast_instant(window.start_time)
                    end = _forecast_instant(window.end_time)
                    power_kw = float(window.estimated_power_kw)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(power_kw) or power_kw <= 0:
                    continue
                if end <= start:
                    continue
                if in_amps:
                    power_kw = power_kw / kw_per_amp
                # A Cheapest interval can pair a solar window with its grid
                # top-up; those draws add. Same-family overlaps stay one draw.
                family = (
                    "home_battery" if window.source == "home_battery"
                    else "solar" if "solar" in str(window.source) else "grid"
                )
                key = (other_id, family)
                events.setdefault(start, []).append((key, power_kw, 1))
                events.setdefault(end, []).append((key, power_kw, -1))

        active: dict[tuple[str, str], Counter[float]] = {}
        times = []
        powers = []
        for instant, changes in sorted(events.items()):
            for other_id, power_kw, delta in changes:
                counts = active.setdefault(other_id, Counter())
                counts[power_kw] += delta
                if counts[power_kw] == 0:
                    del counts[power_kw]
                if not counts:
                    del active[other_id]
            # Even overlapping legacy windows of one source family describe
            # one physical draw; a solar window and its grid top-up add.
            total = sum(max(counts) for counts in active.values())
            if not powers or abs(total - powers[-1]) > 1e-9:
                times.append(instant)
                powers.append(total)
        return _EVPowerReservations(tuple(times), tuple(powers))

    async def _regenerate_plan(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        current_soc: Optional[int] = None,
        charger_capability: Optional[dict] = None,
        available_from: Optional[datetime] = None,
    ) -> None:
        """Regenerate the charging plan based on current forecasts."""
        # HA-local, not OS-local: on UTC-container installs with a non-UTC HA
        # timezone, datetime.now() can disagree with the true local weekday
        # for the whole UTC-offset window each day, picking the wrong day's
        # departure_times entry (OB-15). last_plan_update is also
        # stamped from this same value below, so refresh_optimizer_forecast_plans()
        # and _evaluate_vehicle() must read staleness against this same
        # HA-local clock (OB-31) rather than a mismatched datetime.now().
        now = _ha_local_now_naive()
        departure_reference = max(now, _as_ha_local_naive(available_from)) if available_from is not None else now

        # Determine target time from per-day departure_times
        target_time = None
        departures = settings.departure_times
        for days_ahead in range(8):
            check_time = departure_reference + timedelta(days=days_ahead)
            weekday = check_time.weekday()
            if weekday not in departures:
                continue
            try:
                dep_hour, dep_min = map(int, departures[weekday].split(":"))
                candidate = check_time.replace(hour=dep_hour, minute=dep_min, second=0, microsecond=0)
            except (AttributeError, TypeError, ValueError):
                _LOGGER.warning("Invalid departure time for weekday %s", weekday)
                continue
            if candidate > departure_reference:
                target_time = candidate
                break

        # Get current SoC from vehicle sensors when the caller has not already
        # done so for availability/target checks.
        if current_soc is None:
            current_soc = await self._get_vehicle_soc(vehicle_id)
        if current_soc is None:
            state.current_plan = None
            state.current_window = None
            state.last_decision = "soc_unavailable"
            state.last_decision_reason = "Selected vehicle SOC unavailable"
            return

        try:
            resolved_capacity = self.resolve_vehicle_capacity(vehicle_id, settings)
            if charger_capability is None:
                charger_capability = (
                    await self._resolve_effective_charger_capability(
                        vehicle_id,
                        settings,
                    )
                )
            charger_power_kw = settings.get_max_charge_power_kw()
            charger_voltage = settings.voltage
            charger_phases = settings.phases
            # A live EVSE limit is a planning fact only once the resolver has
            # actually identified the charger. Its unknown-charger result is
            # the 5A command-path safety floor
            # (TESLA_UNKNOWN_CHARGER_SAFE_AMPS), which is what an away,
            # unplugged, or asleep vehicle reports -- and this plan is
            # deliberately regenerated *before* the availability gates so an
            # absent EV still protects its future demand in the optimiser.
            # Planning at that floor forecasts 1.15kW single-phase (3.45kW on
            # three phases) for a 32A loadpoint, under-reserving the real
            # demand and stretching the plan across hours it does not need.
            # The floor still governs the command path in _start_charging()
            # and _set_vehicle_charge_rate(), where the EVSE is present.
            others_max_amps = None
            deadline_lead = timedelta(0)
            if charger_capability is not None and charger_capability.get(
                "capability_known"
            ):
                charger_voltage = charger_capability["voltage"]
                charger_phases = charger_capability["phases"]
                # Cars power-sharing one circuit are each offered only a
                # split of it while idle; plan from the whole circuit less
                # the other cars' plans instead.
                circuit_limit = await resolve_circuit_planning_limit(
                    self, vehicle_id, settings, charger_capability
                )
                others_max_amps = circuit_limit.others_max_amps
                deadline_lead = circuit_limit.deadline_lead
                charger_power_kw = (
                    circuit_limit.amps
                    * charger_voltage
                    * charger_phases
                    / 1000.0
                )
            elif charger_capability is not None:
                _LOGGER.debug(
                    "Auto-schedule: planning %s at its configured %.1fkW; the "
                    "live charger capability is unavailable (%s)",
                    vehicle_id,
                    charger_power_kw,
                    charger_capability.get("max_charge_amps_source"),
                )
            policy = settings.policy()
            charging_power_step_kw = (
                charger_voltage * charger_phases / 1000.0
            )
            no_grid = policy["limit_grid_import"]
            plan = await self.planner.plan_charging(
                vehicle_id=vehicle_id,
                current_soc=current_soc,
                available_from=available_from,
                target_soc=settings.target_soc,
                target_time=target_time,
                resolved_capacity=resolved_capacity,
                priority=policy["priority"],
                charger_power_kw=charger_power_kw,
                max_grid_price_cents=settings.max_grid_price_cents,
                minimum_charging_power_kw=(
                    settings.min_charge_amps * charging_power_step_kw
                ),
                charging_power_step_kw=charging_power_step_kw,
                reserved_ev_power_schedule=(
                    self._other_planned_ev_power_schedule(
                        vehicle_id,
                        max_amps=others_max_amps,
                    )
                ),
                no_grid=no_grid,
                grid_after_floor=no_grid and not policy["stop_at_battery_floor"],
                home_battery_floor_pct=policy["consume_battery_level"],
                preserve_home_battery=policy["preserve_home_battery"],
                home_battery_soc=getattr(self, "_home_battery_soc", None),
                deadline_lead=deadline_lead,
            )

            plan.charger_power_kw = charger_power_kw
            plan.charging_power_step_kw = charging_power_step_kw
            state.current_plan = plan
            state.last_plan_update = now

            _LOGGER.info(
                f"Auto-schedule: Regenerated plan for {vehicle_id} - "
                f"{len(plan.windows)} windows, {plan.estimated_solar_kwh:.1f}kWh solar, "
                f"{plan.estimated_grid_kwh:.1f}kWh grid, ${plan.estimated_cost_cents/100:.2f} est cost"
            )
        except Exception as e:
            _LOGGER.error(f"Failed to regenerate plan for {vehicle_id}: {e}")

    def _sync_inactive_smart_schedule_preserve_intent(
        self,
        reason: str = "no active Smart Schedule charging",
    ) -> None:
        """Clear Smart Schedule preserve unless a vehicle is actively charging."""
        from ..const import DOMAIN

        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") != "smart_schedule":
            return

        if self._active_charging_preserve_vehicles:
            self._write_smart_schedule_preserve_state(
                self._smart_schedule_active_preserve_reason(reason)
            )
            return

        was_active = bool(state.get("active"))
        _publish_ev_preserve_state(
            entry_data, active=False,
            source="smart_schedule", reason=reason,
        )
        if was_active:
            _LOGGER.info(
                "Smart Schedule: cleared inactive home battery preserve request%s",
                f" ({reason})" if reason else "",
            )

    def _write_smart_schedule_preserve_state(self, reason: str) -> None:
        """Publish Smart Schedule preserve state without overwriting other EV modes."""
        from ..const import DOMAIN

        entry_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            self.config_entry.entry_id,
            {},
        )
        existing = entry_data.get("scheduled_ev_preserve_state", {})
        if existing.get("active") and existing.get("source") not in (None, "smart_schedule"):
            return
        _publish_ev_preserve_state(
            entry_data, active=True,
            source="smart_schedule", reason=reason,
        )

    @property
    def active_preserve_reason(self) -> str | None:
        """Return the battery hold requested by still-charging Smart Schedule cars."""
        if not self._active_charging_preserve_vehicles:
            return None
        return self._smart_schedule_active_preserve_reason("Smart Schedule charging")

    def _smart_schedule_active_preserve_reason(self, fallback: str = "") -> str:
        """Return a representative reason for active Smart Schedule preserve."""
        for vehicle_id in sorted(self._active_charging_preserve_vehicles):
            reason = self._active_charging_preserve_reasons.get(vehicle_id)
            if reason:
                return reason
        return fallback

    def _set_active_charging_preserve_intent(self, vehicle_id: str, reason: str) -> None:
        """Request no-discharge mode while Smart Schedule is actively charging."""
        self._active_charging_preserve_vehicles.add(vehicle_id)
        self._active_charging_preserve_reasons[vehicle_id] = reason
        self._write_smart_schedule_preserve_state(reason)

    def _clear_active_charging_preserve_intent(
        self,
        vehicle_id: str,
        reason: str = "",
    ) -> None:
        """Clear Smart Schedule active-charge preserve intent."""
        from ..const import DOMAIN

        self._active_charging_preserve_vehicles.discard(vehicle_id)
        self._active_charging_preserve_reasons.pop(vehicle_id, None)
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") != "smart_schedule":
            return
        if self._active_charging_preserve_vehicles:
            self._write_smart_schedule_preserve_state(
                self._smart_schedule_active_preserve_reason(reason)
            )
            return
        self._sync_inactive_smart_schedule_preserve_intent(reason)

    def _sync_active_charging_preserve_intent(
        self,
        vehicle_id: str,
        preserve_home_battery: bool,
        state: AutoScheduleState,
        reason: str,
    ) -> None:
        """Keep active Smart Schedule preserve aligned with charging state."""
        if state.is_charging and preserve_home_battery:
            self._set_active_charging_preserve_intent(vehicle_id, reason)
        else:
            self._clear_active_charging_preserve_intent(vehicle_id, reason)

    async def refresh_optimizer_forecast_plans(
        self,
        current_price_cents: Optional[float] = None,
    ) -> None:
        """Refresh EV forecast plans for the optimiser without charger commands."""
        for vehicle_id, settings in self._settings.items():
            if not settings.enabled:
                continue

            try:
                self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
                state = self.get_state(vehicle_id)
                now = _ha_local_now_naive()
                vehicle_vin = self._resolve_vehicle_vin(vehicle_id)

                ev_soc = await self._get_vehicle_soc(vehicle_id)
                if ev_soc is None:
                    state.current_plan = None
                    state.current_window = None
                    state.last_decision = "soc_unavailable"
                    state.last_decision_reason = "EV SOC sensor unavailable or charger association ambiguous"
                    continue
                if ev_soc >= settings.target_soc:
                    state.current_plan = None
                    state.current_window = None
                    state.last_decision = "complete"
                    state.last_decision_reason = (
                        f"EV at {ev_soc}% (target: {settings.target_soc}%)"
                    )
                    continue

                if (
                    state.current_plan is None
                    or state.last_plan_update is None
                    or now - state.last_plan_update > self._plan_update_interval
                ):
                    await self._regenerate_plan(
                        vehicle_id,
                        settings,
                        state,
                        current_soc=ev_soc,
                    )

                location = await get_ev_location(
                    self.hass,
                    self.config_entry,
                    vehicle_vin,
                )
                if location not in ("home", "unknown"):
                    state.last_decision = "away"
                    state.last_decision_reason = (
                        f"Vehicle not at home (location: {location})"
                    )
                    continue

                plugged_in = await is_ev_plugged_in(
                    self.hass,
                    self.config_entry,
                    vehicle_vin,
                )
                if not plugged_in:
                    state.last_decision = "unplugged"
                    state.last_decision_reason = "Vehicle not plugged in"
                    continue

                if state.current_plan is None:
                    state.last_decision = "no_plan"
                    state.last_decision_reason = "No charging plan available"
                else:
                    state.last_decision = "forecast_ready"
                    state.last_decision_reason = (
                        "EV forecast refreshed for Smart Optimization"
                    )

            except Exception as err:
                _LOGGER.debug(
                    "Auto-schedule forecast refresh failed for %s: %s",
                    vehicle_id,
                    err,
                )

        self._sync_inactive_smart_schedule_preserve_intent()

    async def _get_current_price(self) -> Optional[float]:
        """Resolve the same selected retail price used by the periodic evaluator."""
        from .ev_pricing import get_ev_control_import_price

        return get_ev_control_import_price(self.hass, self.config_entry)

    def _is_sigenergy_system(self) -> bool:
        """Check if this is a SigEnergy system (vs Tesla Powerwall)."""
        from ..const import CONF_SIGENERGY_STATION_ID
        return bool(self.config_entry.data.get(CONF_SIGENERGY_STATION_ID))

    async def _get_solar_surplus_config(self) -> dict:
        """Get the solar surplus config from storage.

        Returns:
            Config dict with min_battery_soc, household_buffer_kw, etc.
        """
        try:
            from ..const import DOMAIN
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})

            # Try to get from automation_store
            automation_store = entry_data.get("automation_store")
            if automation_store:
                stored_data = getattr(automation_store, '_data', {}) or {}
                config = stored_data.get("solar_surplus_config", {})
                if config:
                    return normalize_solar_surplus_config(config)

            # Return defaults
            return normalize_solar_surplus_config()
        except Exception as e:
            _LOGGER.debug(f"Failed to get solar surplus config: {e}")
            return normalize_solar_surplus_config()

    async def _get_home_power_settings(self) -> dict:
        """Get home power settings from storage.

        Returns:
            Config dict with phase_type, max_amps_per_phase, etc.
        """
        try:
            from ..const import DOMAIN
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})

            # Try to get from automation_store
            automation_store = entry_data.get("automation_store")
            if automation_store:
                stored_data = getattr(automation_store, '_data', {}) or {}
                config = stored_data.get("home_power_settings", {})
                if config:
                    return config

            # Return defaults
            return {
                "phase_type": "single",
                "max_charge_speed_enabled": False,
                "max_amps_per_phase": 32,
                "max_grid_import_amps": 0,
                "default_voltage": 240,
            }
        except Exception as e:
            _LOGGER.debug(f"Failed to get home power settings: {e}")
            return {
                "phase_type": "single",
                "max_amps_per_phase": 32,
                "max_grid_import_amps": 0,
                "default_voltage": 240,
            }

    async def _get_sigenergy_controller(self):
        """Get a SigEnergy controller instance."""
        from ..const import (
            CONF_SIGENERGY_MODBUS_HOST,
            CONF_SIGENERGY_MODBUS_PORT,
            CONF_SIGENERGY_MODBUS_SLAVE_ID,
            CONF_SIGENERGY_EXPORT_LIMIT_KW,
        )
        from ..inverters.sigenergy import SigenergyController

        modbus_host = self.config_entry.options.get(
            CONF_SIGENERGY_MODBUS_HOST,
            self.config_entry.data.get(CONF_SIGENERGY_MODBUS_HOST)
        )
        if not modbus_host:
            _LOGGER.warning("SigEnergy Modbus host not configured")
            return None

        modbus_port = self.config_entry.options.get(
            CONF_SIGENERGY_MODBUS_PORT,
            self.config_entry.data.get(CONF_SIGENERGY_MODBUS_PORT, 502)
        )
        modbus_slave_id = self.config_entry.options.get(
            CONF_SIGENERGY_MODBUS_SLAVE_ID,
            self.config_entry.data.get(CONF_SIGENERGY_MODBUS_SLAVE_ID, 247)
        )
        export_limit_kw = self.config_entry.data.get(CONF_SIGENERGY_EXPORT_LIMIT_KW)

        return SigenergyController(
            host=modbus_host,
            port=modbus_port,
            slave_id=modbus_slave_id,
            max_export_limit_kw=export_limit_kw,
        )

    async def _get_current_backup_reserve(self) -> Optional[int]:
        """Get the current battery backup reserve percentage.

        Supports both Tesla Powerwall and SigEnergy systems.
        """
        # Check if SigEnergy system
        if self._is_sigenergy_system():
            return await self._get_sigenergy_backup_reserve()

        # Tesla Powerwall
        return await self._get_tesla_backup_reserve()

    async def _get_sigenergy_backup_reserve(self) -> Optional[int]:
        """Get backup reserve from SigEnergy via Modbus."""
        try:
            controller = await self._get_sigenergy_controller()
            if not controller:
                return None

            reserve = await controller.get_backup_reserve()
            await controller.disconnect()

            _LOGGER.debug(f"SigEnergy backup reserve: {reserve}%")
            return reserve

        except Exception as e:
            _LOGGER.error(f"Error getting SigEnergy backup reserve: {e}")
            return None

    async def _get_tesla_backup_reserve(self) -> Optional[int]:
        """Get backup reserve from Tesla Powerwall via Fleet API."""
        try:
            from ..const import (
                CONF_FLEET_API_BASE_URL,
                CONF_TESLA_ENERGY_SITE_ID,
                get_tesla_api_base_url,
            )
            from .. import get_tesla_api_token

            current_token, provider = get_tesla_api_token(self.hass, self.config_entry)
            site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)

            if not site_id or not current_token:
                _LOGGER.debug("No Tesla site ID or token for backup reserve")
                return None

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            headers = {
                "Authorization": f"Bearer {current_token}",
                "Content-Type": "application/json",
            }
            api_base = get_tesla_api_base_url(
                provider, self.config_entry.data.get(CONF_FLEET_API_BASE_URL)
            )

            async with session.get(
                f"{api_base}/api/1/energy_sites/{site_id}/site_info",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    site_info = data.get("response", {})
                    reserve = site_info.get("backup_reserve_percent")
                    _LOGGER.debug(f"Tesla backup reserve: {reserve}%")
                    return reserve
                else:
                    _LOGGER.warning(f"Failed to get Tesla backup reserve: {response.status}")
                    return None

        except Exception as e:
            _LOGGER.error(f"Error getting Tesla backup reserve: {e}")
            return None

    async def _set_backup_reserve(self, percent: int) -> bool:
        """Set the battery backup reserve percentage.

        Supports both Tesla Powerwall and SigEnergy systems.
        """
        # Check if SigEnergy system
        if self._is_sigenergy_system():
            return await self._set_sigenergy_backup_reserve(percent)

        # Tesla Powerwall
        return await self._set_tesla_backup_reserve(percent)

    async def _set_sigenergy_backup_reserve(self, percent: int) -> bool:
        """Set backup reserve on SigEnergy via Modbus."""
        try:
            controller = await self._get_sigenergy_controller()
            if not controller:
                return False

            success = await controller.set_backup_reserve(percent)
            await controller.disconnect()

            if success:
                _LOGGER.info(f"✅ EV Charging: Set SigEnergy backup reserve to {percent}%")
            return success

        except Exception as e:
            _LOGGER.error(f"Error setting SigEnergy backup reserve: {e}")
            return False

    async def _set_tesla_backup_reserve(self, percent: int) -> bool:
        """Request a verified temporary reserve through the canonical service."""
        try:
            if not self._curtailment_runtime_current():
                return False
            result = await self.hass.services.async_call(
                DOMAIN,
                "set_backup_reserve",
                {
                    "percent": percent,
                    "entry_id": self.config_entry.entry_id,
                    "source": "automation_preserve_charge",
                },
                blocking=True,
                return_response=True,
            )
            return (self._curtailment_runtime_current()
                    and isinstance(result, dict) and result.get("success") is True)
        except Exception as err:
            _LOGGER.warning("EV backup reserve %s was not confirmed: %s", percent, err)
            return False

    async def _get_current_export_rule(self) -> Optional[str]:
        """Get the current grid export rule.

        Returns:
            Export rule: "never", "pv_only", or "battery_ok"
        """
        # Only Tesla Powerwall supports export rule control
        if self._is_sigenergy_system():
            return None

        try:
            from ..const import (
                CONF_FLEET_API_BASE_URL,
                CONF_TESLA_ENERGY_SITE_ID,
                get_tesla_api_base_url,
            )
            from .. import get_tesla_api_token

            current_token, provider = get_tesla_api_token(self.hass, self.config_entry)
            site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)

            if not site_id or not current_token:
                return None

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            headers = {
                "Authorization": f"Bearer {current_token}",
                "Content-Type": "application/json",
            }
            api_base = get_tesla_api_base_url(
                provider, self.config_entry.data.get(CONF_FLEET_API_BASE_URL)
            )

            async with session.get(
                f"{api_base}/api/1/energy_sites/{site_id}/site_info",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    site_info = data.get("response", data) if isinstance(data, dict) else {}
                    from ..tesla_export_permissions import tesla_export_rule_from_site_info

                    return tesla_export_rule_from_site_info(site_info)
                return None

        except Exception as e:
            _LOGGER.debug(f"Error getting export rule: {e}")
            return None

    async def _set_export_rule(self, rule: str) -> bool:
        """Apply an export-only intent through the verified site setting service."""
        if self._is_sigenergy_system() or rule not in ("never", "pv_only", "battery_ok"):
            return False
        try:
            if not self._curtailment_runtime_current():
                return False
            # The canonical service owns admission, transport acknowledgement and
            # setting readback. EV intent must not become a manual export override.
            result = await self.hass.services.async_call(
                DOMAIN,
                "set_grid_export",
                {
                    "rule": rule,
                    "entry_id": self.config_entry.entry_id,
                    "_ev_curtailment": True,
                },
                blocking=True,
                return_response=True,
            )
            if (not self._curtailment_runtime_current()
                    or not isinstance(result, dict) or result.get("success") is not True):
                return False
            # Do not infer export permission from the independent grid-charge
            # permission, or accept a requested/cached value as restoration proof.
            observed = await self._get_current_export_rule()
            return self._curtailment_runtime_current() and observed == rule
        except Exception as err:
            _LOGGER.warning("EV export rule %s was not confirmed: %s", rule, err)
            return False

    def _curtailment_entry_data(self) -> dict:
        """Return the entry-scoped shared lease and serialization context."""
        if not hasattr(self, "_curtailment_runtime"):
            self._curtailment_runtime = self.hass.data.setdefault(DOMAIN, {}).setdefault(
                self.config_entry.entry_id, {}
            )
        return self._curtailment_runtime

    def _curtailment_runtime_current(self) -> bool:
        """A reloaded executor cannot submit or retire another executor's lease."""
        runtime = self._curtailment_entry_data()
        return (self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id) is runtime
                and runtime.get("auto_schedule_executor", self) is self
                and not runtime.get("powerwall_local_dispatch_stopping"))

    def _curtailment_export_unowned(self) -> bool:
        """Read ownership before accepting an export rule as an EV baseline."""
        from ..powerwall_control import foreign_site_owner

        site_id = self._curtailment_site_id()
        return (self._curtailment_runtime_current() and site_id is not None
                and not _ev_curtailment_battery_owner_present(self._curtailment_entry_data())
                and foreign_site_owner(self.hass, self.config_entry.entry_id, site_id) is None)

    def _curtailment_site_id(self) -> Optional[str]:
        """Use the same physical site identity as the shared control boundary."""
        from ..powerwall_control import canonical_site_id

        config = {**self.config_entry.data, **self.config_entry.options}
        try:
            return canonical_site_id(
                config.get("tesla_energy_site_id") or config.get("powerwall_local_energy_site_id")
            )
        except (TypeError, ValueError):
            return None

    def _curtailment_recovery_allowed(self, record: dict) -> bool:
        """Retain another/unknown site's journal without applying it here."""
        from ..powerwall_control import canonical_site_id

        try:
            saved_site = canonical_site_id(record.get("site_id"))
        except (TypeError, ValueError):
            saved_site = None
        current_site = self._curtailment_site_id()
        reason = ("site_identity_missing" if saved_site is None or current_site is None
                  else "site_identity_changed" if saved_site != current_site else None)
        entry_data = self._curtailment_entry_data()
        if reason:
            entry_data["ev_curtailment_recovery_blocked"] = {"reason": reason, "site_id": saved_site}
            entry_data.pop("ev_curtailment_override", None)
        else:
            entry_data.pop("ev_curtailment_recovery_blocked", None)
        for vehicle_id in record.get("leases", {}):
            state = self._state.get(vehicle_id)
            if state is not None:
                state.curtailment_restore_blocked = reason
        return reason is None

    def _load_curtailment_recovery(self) -> Optional[dict]:
        """Recover saved obligations without claiming an EV session survived."""
        if not self._curtailment_runtime_current():
            return None
        if hasattr(self, "_curtailment_recovery"):
            if self._curtailment_recovery is not None:
                self._curtailment_recovery_allowed(self._curtailment_recovery)
            return self._curtailment_recovery
        entry_data = self._curtailment_entry_data()
        store = entry_data.get("automation_store")
        if store is None:
            return None  # Setup may still be registering the automation store.
        stored = getattr(store, "_data", {}).get("ev_curtailment_recovery", {})
        record = stored.get(self.config_entry.entry_id) if isinstance(stored, dict) else None
        self._curtailment_recovery = None
        if not isinstance(record, dict) or record.get("original_export_rule") not in (
            "never", "pv_only", "battery_ok"
        ) or not isinstance(record.get("leases"), dict):
            return None
        record = {
            **record,
            "leases": {
                vehicle_id: {**lease, "release_pending": True}
                for vehicle_id, lease in record["leases"].items()
                if isinstance(vehicle_id, str) and isinstance(lease, dict)
            },
        }
        if not record["leases"]:
            return None
        self._curtailment_recovery = record
        # Let every vehicle renew its lease before a disabled first profile
        # can restore settings on behalf of another recovered vehicle.
        self._curtailment_recovery_defer_restore = True
        for vehicle_id in record["leases"]:
            state = self._state.setdefault(vehicle_id, AutoScheduleState(vehicle_id=vehicle_id))
            state.original_export_rule = record["original_export_rule"]
            state.curtailment_override_active = True
        if self._curtailment_recovery_allowed(record):
            entry_data["ev_curtailment_override"] = True
        return record

    async def _persist_curtailment_recovery(self, record: Optional[dict]) -> bool:
        """Persist the restore obligation before changing or releasing settings."""
        if not self._curtailment_runtime_current():
            return False
        obligation = record if record is not None else getattr(self, "_curtailment_recovery", None)
        if obligation is not None and not self._curtailment_recovery_allowed(obligation):
            return False
        store = self._curtailment_entry_data().get("automation_store")
        if store is None or not hasattr(store, "async_save"):
            _LOGGER.warning("EV export override requires durable automation storage")
            return False
        records = store._data.setdefault("ev_curtailment_recovery", {})
        entry_id = self.config_entry.entry_id
        previous = records.get(entry_id)
        if record is None:
            records.pop(entry_id, None)
        else:
            records[entry_id] = {
                **record, "leases": {vin: dict(lease) for vin, lease in record["leases"].items()}
            }
        submitted = records.get(entry_id)
        try:
            await store.async_save()
            return (self._curtailment_runtime_current()
                    and (obligation is None or self._curtailment_recovery_allowed(obligation)))
        except Exception as err:
            # A newer executor may have replaced this entry while the save was
            # awaiting I/O. Never roll its leases back to our old snapshot.
            if self._curtailment_runtime_current() and records.get(entry_id) is submitted:
                if previous is None:
                    records.pop(entry_id, None)
                else:
                    records[entry_id] = previous
            _LOGGER.warning("Could not persist EV export restoration: %s", err)
            return False

    async def _disable_curtailment_for_ev(self, state: AutoScheduleState) -> bool:
        """Acquire this vehicle's share of the temporary solar export override."""
        entry_data = self._curtailment_entry_data()
        lock = entry_data.setdefault("ev_curtailment_lock", asyncio.Lock())
        async with lock:
            if not self._curtailment_export_unowned():
                return False
            record = self._load_curtailment_recovery()
            if record is not None and not self._curtailment_recovery_allowed(record):
                return False
            if record is None:
                site_id = self._curtailment_site_id()
                if site_id is None:
                    return False
                current_rule = await self._get_current_export_rule()
                if not self._curtailment_export_unowned():
                    return False
                if current_rule is None:
                    return False
                if current_rule != "never":
                    return True
                record = {
                    "site_id": site_id,
                    "original_export_rule": current_rule,
                    "override_rule": "pv_only",
                    "source": "smart_schedule",
                    "leases": {},
                }
            lease = record["leases"].get(state.vehicle_id, {})
            if lease and not lease.get("release_pending"):
                state.original_export_rule = record["original_export_rule"]
                state.curtailment_override_active = True
                return True
            record["leases"][state.vehicle_id] = {
                **lease,
                "source": "smart_schedule",
                "acquired_at": lease.get("acquired_at", datetime.now(timezone.utc).isoformat()),
                "release_pending": False,
            }
            self._curtailment_recovery = record
            state.original_export_rule = record["original_export_rule"]
            state.curtailment_override_active = True
            # Persist before the request, including an uncertain/lost outcome.
            if not await self._persist_curtailment_recovery(record):
                record["leases"][state.vehicle_id]["release_pending"] = True
                return False
            entry_data["ev_curtailment_override"] = True
            try:
                confirmed = await self._set_export_rule("pv_only")
            except asyncio.CancelledError:
                record["leases"][state.vehicle_id]["release_pending"] = True
                await asyncio.shield(self._persist_curtailment_recovery(record))
                raise
            if confirmed:
                entry_data["cached_export_rule"] = "pv_only"
                return True
            record["leases"][state.vehicle_id]["release_pending"] = True
            await self._persist_curtailment_recovery(record)
            return False

    async def _restore_curtailment(self, state: AutoScheduleState) -> None:
        """Release one lease; retain the last one until restoration is confirmed."""
        if not state.curtailment_override_active:
            return
        entry_data = self._curtailment_entry_data()
        lock = entry_data.setdefault("ev_curtailment_lock", asyncio.Lock())
        async with lock:
            if not self._curtailment_runtime_current():
                return
            record = self._load_curtailment_recovery()
            if record is None:
                # Preserve obligations created by older, in-memory executors.
                if state.original_export_rule not in ("never", "pv_only", "battery_ok"):
                    return
                record = {
                    "site_id": None,
                    "original_export_rule": state.original_export_rule,
                    "override_rule": "pv_only",
                    "source": "smart_schedule",
                    "leases": {state.vehicle_id: {"source": "smart_schedule"}},
                }
                self._curtailment_recovery = record
            if not self._curtailment_recovery_allowed(record):
                return
            lease = record["leases"].get(state.vehicle_id)
            if lease is None:
                state.curtailment_override_active = False
                state.original_export_rule = None
                return
            lease["release_pending"] = True
            entry_data["ev_curtailment_override"] = True
            if not await self._persist_curtailment_recovery(record):
                return
            if any(not item.get("release_pending") for item in record["leases"].values()):
                # Other vehicles still own the override. Release only this VIN.
                released = record["leases"].pop(state.vehicle_id)
                if not await self._persist_curtailment_recovery(record):
                    record["leases"][state.vehicle_id] = released
                    return
                state.curtailment_override_active = False
                state.original_export_rule = None
                return
            if getattr(self, "_curtailment_recovery_defer_restore", False):
                return
            if time.monotonic() < getattr(self, "_curtailment_restore_after", 0.0):
                return
            rule = record["original_export_rule"]
            if not await self._set_export_rule(rule):
                failures = getattr(self, "_curtailment_restore_failures", 0) + 1
                self._curtailment_restore_failures = failures
                self._curtailment_restore_after = time.monotonic() + min(300, 30 * 2 ** min(failures - 1, 4))
                _LOGGER.warning("EV export restoration remains pending for %s", state.vehicle_id)
                return
            # Hardware may now be restored, but keep retry state if durable
            # completion fails so a restart cannot discard the saved baseline.
            if not await self._persist_curtailment_recovery(None):
                return
            entry_data["cached_export_rule"] = rule
            entry_data.pop("ev_curtailment_override", None)
            self._curtailment_recovery = None
            self._curtailment_restore_after = 0.0
            self._curtailment_restore_failures = 0
            for vehicle_id in record["leases"]:
                restored_state = self._state.get(vehicle_id)
                if restored_state is not None:
                    restored_state.curtailment_override_active = False
                    restored_state.original_export_rule = None
                    restored_state.curtailment_restore_blocked = None
            state.curtailment_override_active = False
            state.original_export_rule = None

    async def _retry_curtailment_restoration(self) -> None:
        """Retry recovered/failed releases once per bounded evaluation interval."""
        record = self._load_curtailment_recovery()
        if record is None or not self._curtailment_recovery_allowed(record):
            return
        self._curtailment_recovery_defer_restore = False
        for vehicle_id, lease in list(record["leases"].items()):
            if lease.get("release_pending"):
                state = self._state.get(vehicle_id)
                if state is not None:
                    await self._restore_curtailment(state)

    def _smart_schedule_owns_running_charge(self, vehicle_id: str) -> bool:
        """Whether Smart Schedule's grid controller still owns this car."""
        try:
            from .ev_ownership import get_active_ev_owner_mode

            return get_active_ev_owner_mode(
                self.hass,
                self.config_entry,
                self._resolve_vehicle_vin(vehicle_id) or vehicle_id,
            ) == "smart_schedule"
        except Exception:  # noqa: BLE001 - bridging is optional
            return False

    def _clear_start_failure(self, vehicle_id: str) -> None:
        """Clear any pending failed-start cooldown for one vehicle."""
        getattr(self, "_start_failure_state", {}).pop(vehicle_id, None)

    def _record_start_failure(self, vehicle_id: str) -> tuple[int, int]:
        """Record a failed start and return its count and bounded retry delay."""
        failures = getattr(self, "_start_failure_state", None)
        if failures is None:
            failures = {}
            self._start_failure_state = failures
        previous_count = failures.get(vehicle_id, (0, 0.0))[0]
        count = previous_count + 1
        delay = min(
            AUTO_SCHEDULE_START_RETRY_BASE_SECONDS
            * (2 ** min(previous_count, 5)),
            AUTO_SCHEDULE_START_RETRY_MAX_SECONDS,
        )
        failures[vehicle_id] = (count, time.monotonic() + delay)
        return count, delay

    async def _start_charging(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        source: str,
        force_max_rate: bool = False,
    ) -> bool:
        """Coalesce one full dynamic start transaction per physical vehicle."""
        from .shared_generic_charger import start_allowed
        if not start_allowed(getattr(self, "hass", None), getattr(self, "config_entry", None), {
            "charger_type": getattr(settings, "charger_type", "tesla"),
            "_shared_generic_profile_id": getattr(settings, "shared_charger_profile_id", None),
        }):
            return False
        failure = getattr(self, "_start_failure_state", {}).get(vehicle_id)
        if failure:
            _count, retry_at = failure
            retry_in = retry_at - time.monotonic()
            if retry_in > 0:
                _LOGGER.debug(
                    "Auto-schedule: Start retry for %s deferred for %.0fs",
                    vehicle_id,
                    retry_in,
                )
                return False

        resolved_vehicle_id = self._resolve_vehicle_vin(vehicle_id)
        physical_vehicle_id = _canonical_auto_schedule_vehicle_id(
            self.hass,
            self.config_entry,
            resolved_vehicle_id or vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", None),
        )
        starts_in_flight = getattr(self, "_start_in_flight", None)
        if starts_in_flight is None:
            starts_in_flight = set()
            self._start_in_flight = starts_in_flight
        if physical_vehicle_id in starts_in_flight:
            _LOGGER.debug(
                "Auto-schedule: Start already in flight for %s; deferring %s",
                physical_vehicle_id,
                vehicle_id,
            )
            return False

        starts_in_flight.add(physical_vehicle_id)
        try:
            return await self._start_charging_transaction(
                vehicle_id,
                settings,
                state,
                source,
                force_max_rate=force_max_rate,
            )
        finally:
            starts_in_flight.discard(physical_vehicle_id)

    async def _start_charging_transaction(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        source: str,
        force_max_rate: bool = False,
    ) -> bool:
        """Start dynamic charging after per-vehicle admission succeeds."""
        from .actions import _action_start_ev_charging_dynamic

        failure = getattr(self, "_start_failure_state", {}).get(vehicle_id)
        if failure:
            _count, retry_at = failure
            retry_in = retry_at - time.monotonic()
            if retry_in > 0:
                _LOGGER.debug(
                    "Auto-schedule: Start retry for %s deferred for %.0fs",
                    vehicle_id,
                    retry_in,
                )
                return False

        opts = {**self.config_entry.data, **self.config_entry.options}
        charger_type = _effective_auto_schedule_charger_type(settings, opts)
        # Resolve an anonymous Tesla loadpoint before any curtailment override,
        # dynamic-session state, or ownership claim can be created.  A default
        # start with multiple (or no) plugged-in Teslas is fail-closed.
        vehicle_vin = (
            self._resolve_vehicle_vin(vehicle_id)
            if vehicle_id != "_default"
            else None
        )
        if charger_type == "tesla" and vehicle_vin is None:
            vehicle_vin = await _resolve_unspecified_tesla_start_vin(
                self.hass,
                self.config_entry,
                None,
            )
            if vehicle_vin is None:
                _LOGGER.info(
                    "Auto-schedule: Start blocked for %s because Tesla default "
                    "loadpoint is not uniquely resolved",
                    vehicle_id,
                )
                return False

        active_charger = None
        if charger_type == "tesla" and re.fullmatch(
            r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_vin or "").upper()
        ):
            active_charger = await self._resolve_effective_charger_capability(
                vehicle_vin,
                settings,
            )
        effective_max_amps = (
            active_charger["max_charge_amps"]
            if active_charger is not None
            else settings.max_charge_amps
        )
        effective_voltage = (
            active_charger["voltage"]
            if active_charger is not None
            else settings.voltage
        )
        effective_phases = (
            active_charger["phases"]
            if active_charger is not None
            else settings.phases
        )
        if (
            active_charger is not None
            and effective_max_amps < settings.max_charge_amps
        ):
            _LOGGER.warning(
                "Auto-schedule: %s is configured for %dA but its active "
                "charger currently reports a %dA limit (%s); preserving the "
                "live limit for commands",
                vehicle_id,
                settings.max_charge_amps,
                effective_max_amps,
                active_charger["max_charge_amps_source"],
            )

        # Determine mode based on source
        control_battery_target = _should_control_battery_target(
            source,
            force_max_rate,
        )
        battery_params = _get_optimizer_battery_params(
            self.hass,
            self.config_entry,
            include_target=control_battery_target,
        )
        target_battery_charge_kw = battery_params.get("target_battery_charge_kw", 0)

        if source == "solar_surplus":
            dynamic_mode = "solar_surplus"
            # Disable curtailment to allow full solar production for EV charging
            # This prevents solar being curtailed when we could use it to charge the EV
            await self._disable_curtailment_for_ev(state)
            solar_surplus_policy = await self.planner._get_solar_surplus_config()
        else:
            dynamic_mode = "battery_target"
            solar_surplus_policy = {}

        params = {
            "vehicle_id": vehicle_id,
            "vehicle_vin": vehicle_vin,
            "vehicle_name": settings.display_name,
            "_shared_generic_profile_id": getattr(settings, "shared_charger_profile_id", None),
            "dynamic_mode": dynamic_mode,
            "owner_mode": "smart_schedule_solar_surplus" if source == "solar_surplus" else "smart_schedule",
            "allow_ownership_takeover": True,
            "min_charge_amps": settings.min_charge_amps,
            "configured_max_charge_amps": settings.max_charge_amps,
            "max_charge_amps": effective_max_amps,
            "max_charge_amps_source": (
                active_charger["max_charge_amps_source"]
                if active_charger is not None
                else "configured_charger"
            ),
            "voltage": effective_voltage,
            "phases": effective_phases,
            "allow_stale_entity_max_override": bool(
                active_charger
                and active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger
                and active_charger.get("prefer_vin_scoped_current_control")
            ),
            "charger_type": charger_type,
            "require_physical_start_confirmation": charger_type == "tesla",
            # Smart Schedule has no minimum to start; it stops at its floor.
            "min_battery_soc": 0,
            "pause_below_soc": settings.consume_battery_level,
            "stop_at_battery_floor": settings.stop_at_battery_floor,
            "charger_switch_entity": settings.charger_switch_entity,
            "charger_amps_entity": settings.charger_amps_entity,
            "charger_status_entity": settings.charger_status_entity,
            "ocpp_charger_id": settings.ocpp_charger_id,
            "pre_charge_wake_entity": settings.pre_charge_wake_entity,
            "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
            "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
            "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
            "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
            "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
            "no_grid_import": settings.limit_grid_import,
            "home_battery_window": source == "home_battery",
            **battery_params,
            "target_battery_charge_kw": target_battery_charge_kw,
            "max_export_price_cents": get_solar_surplus_max_export_price_cents(
                solar_surplus_policy
            ),
            "solar_export_price_deadline_override": bool(
                source == "solar_surplus" and force_max_rate
            ),
        }
        params = _with_configured_charger_entities(self.hass, params, opts, charger_type)
        if charger_type != "tesla":
            configured_vehicle_id = None if settings.vehicle_id == "_default" else settings.vehicle_id
            loadpoint_id = _resolve_dynamic_loadpoint_id(
                charger_type,
                vehicle_vin,
                params,
                configured_vehicle_id,
            )
            params["vehicle_id"] = loadpoint_id
            params["vehicle_vin"] = loadpoint_id
        if force_max_rate:
            params.update({
                "start_amps": effective_max_amps,
                # A deadline requests the fastest safe rate; it cannot bypass
                # initial site headroom or subsequent shared-load adjustment.
                "target_battery_charge_kw": 0,
                "reserve_battery_charge": False,
            })

        refusal_seq_before = _ev_refusal_sequence_or_none(self.hass, self.config_entry)
        try:
            success = await _action_start_ev_charging_dynamic(
                self.hass, self.config_entry, params, context=None
            )

            if success:
                self._clear_start_failure(vehicle_id)
                state.is_charging = True
                state.started_at = datetime.now()
                stop_key = vehicle_vin or vehicle_id
                self._last_external_smart_schedule_stops.pop(stop_key, None)
                _LOGGER.info(f"Auto-schedule: Started {dynamic_mode} charging for {vehicle_id}")
                # Note: Notifications are sent by _action_start_ev_charging_dynamic
                return True
            else:
                if charger_type == "tesla":
                    state.current_plan = None
                    state.current_window = None
                from .ev_ownership import latest_ev_refusal

                refusal = latest_ev_refusal(self.hass, self.config_entry, vehicle_id)
                guard_reason = params.get("_rate_refusal_reason")
                if (
                    guard_reason
                    and refusal_seq_before is not None
                    and _ev_refusal_sequence_or_none(self.hass, self.config_entry)
                    == refusal_seq_before
                ):
                    # The Tesla command guard refuses before the start body
                    # runs, so nothing recorded why (live 2026-12-14: seven
                    # restarts logged "no reason recorded").
                    from .ev_ownership import record_ev_refusal

                    refusal = record_ev_refusal(
                        self.hass,
                        self.config_entry,
                        vehicle_id,
                        command=f"start_{params.get('owner_mode')}",
                        reason=f"command guard refused: {guard_reason}",
                    )
                reason = str((refusal or {}).get("reason") or "")
                if (
                    "already owns this loadpoint" in reason
                    or reason == "Awaiting telemetry confirmation of PowerSync stop"
                    or reason.startswith("Manual stop hold active")
                    or reason.endswith("on the shared circuit")
                ):
                    # Another PowerSync mode (Boost, a probe) holds the car,
                    # its own Stop is settling, or the owner stopped the car a
                    # few minutes ago. That is not a failed start:
                    # counting it built up an 8-minute wait, so solar charging
                    # did not resume when a Boost ended (live 2026-12-01).
                    # Check again on the next cycle.
                    _LOGGER.info(
                        "Auto-schedule: start for %s deferred: %s", vehicle_id, reason
                    )
                    return False
                count, delay = self._record_start_failure(vehicle_id)
                _LOGGER.warning(
                    "Auto-schedule: Failed to start charging for %s "
                    "(attempt %d; retry in %ds): %s",
                    vehicle_id,
                    count,
                    delay,
                    (refusal or {}).get("reason") or "no reason recorded",
                )
                return False
        except Exception as e:
            count, delay = self._record_start_failure(vehicle_id)
            _LOGGER.error(
                "Auto-schedule: Error starting charging for %s "
                "(attempt %d; retry in %ds): %s",
                vehicle_id,
                count,
                delay,
                e,
            )
            return False

    def _external_smart_schedule_stop_recent(
        self,
        vehicle_id: str,
        reason: str,
    ) -> bool:
        """Return whether the same external Smart Schedule stop was just sent."""
        last_stop = self._last_external_smart_schedule_stops.get(vehicle_id)
        if not last_stop:
            return False
        last_reason, last_time = last_stop
        if last_reason != reason:
            return False
        return (
            time.monotonic() - last_time
        ) < EXTERNAL_SMART_SCHEDULE_STOP_SUPPRESS_SECONDS

    async def _stop_external_charging_if_needed(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        reason: str,
    ) -> bool:
        """Stop verified untracked charging while Smart Schedule wants to wait."""
        from ..const import DOMAIN
        from .ev_ownership import owner_family

        vehicle_vin = (
            self._resolve_vehicle_vin(vehicle_id)
            if vehicle_id != "_default"
            else None
        )
        opts = {
            **getattr(self.config_entry, "data", {}),
            **getattr(self.config_entry, "options", {}),
        }
        charger_type = _effective_auto_schedule_charger_type(settings, opts)
        if vehicle_vin is None:
            if charger_type == "tesla":
                vehicle_vin = await _resolve_unspecified_tesla_start_vin(
                    self.hass,
                    self.config_entry,
                    None,
                )
                if vehicle_vin is None:
                    _LOGGER.debug(
                        "Auto-schedule external stop skipped: no unique Tesla loadpoint"
                    )
                    return False
        loadpoint_id = vehicle_vin or vehicle_id
        active_mode = _get_active_dynamic_ev_mode(
            self.hass,
            self.config_entry,
            loadpoint_id,
        )
        if active_mode and owner_family(active_mode) != owner_family("smart_schedule"):
            _LOGGER.info(
                "Auto-schedule leaving %s charging state alone: %s owns the loadpoint",
                loadpoint_id,
                active_mode,
            )
            return False

        if self._external_smart_schedule_stop_recent(loadpoint_id, reason):
            _LOGGER.debug(
                "Auto-schedule external stop suppressed for %s: %s",
                loadpoint_id,
                reason,
            )
            return False

        external_action = _external_session_policy(
            self.hass,
            self.config_entry,
            loadpoint_id,
            "smart_schedule",
        )
        if external_action == "leave_alone":
            _LOGGER.info(
                "Auto-schedule leaving external session alone for %s by policy",
                loadpoint_id,
            )
            return False

        externally_charging = (
            _has_current_non_tesla_charge(
                self.hass,
                self.config_entry,
                loadpoint_id,
            )
            if charger_type != "tesla"
            else await is_ev_actively_charging(
                self.hass,
                self.config_entry,
                vehicle_vin=vehicle_vin,
            )
        )
        if not externally_charging:
            return False

        if external_action != "abort" and _claim_external_charging_ownership(
            self.hass,
            self.config_entry,
            loadpoint_id,
            reason="Charging started outside PowerSync Smart Schedule",
        ):
            _LOGGER.info(
                "Auto-schedule leaving externally-started charging alone for %s",
                loadpoint_id,
            )
            return False

        _LOGGER.info(
            "Auto-schedule detected %s charging while waiting — sending stop: %s",
            loadpoint_id,
            reason,
        )
        stopped = await _stop_coordinated_charging(
            self.hass,
            DOMAIN,
            self.config_entry,
            expected_owner_mode="smart_schedule",
            reason=reason,
            vehicle_vin=loadpoint_id,
            command="stop_smart_schedule_external",
            stop_untracked=True,
            log_prefix="Auto-schedule",
        )
        if stopped:
            state.is_charging = False
            state.started_at = None
            state.current_window = None
            await self._restore_curtailment(state)
            _LOGGER.info(
                "Auto-schedule: Stopped untracked charging for %s",
                vehicle_id,
            )
            self._last_external_smart_schedule_stops[loadpoint_id] = (
                reason,
                time.monotonic(),
            )
        return stopped

    async def _stop_charging(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        *,
        reason: Optional[str] = None,
    ) -> bool:
        """Stop charging for the vehicle and report the decision reason."""
        from ..const import DOMAIN
        from .shared_generic_charger import stop_allowed
        if not stop_allowed(getattr(self, "hass", None), getattr(self, "config_entry", None), {
            "charger_type": getattr(settings, "charger_type", "tesla"),
            "_shared_generic_profile_id": getattr(settings, "shared_charger_profile_id", None),
        }):
            return False

        opts = {**self.config_entry.data, **self.config_entry.options}
        vehicle_vin = (
            self._resolve_vehicle_vin(vehicle_id)
            if vehicle_id != "_default"
            else None
        )
        if vehicle_vin is None and _effective_auto_schedule_charger_type(settings, opts) == "tesla":
            vehicle_vin = await _resolve_unspecified_tesla_start_vin(
                self.hass,
                self.config_entry,
                None,
            )
            if vehicle_vin is None:
                _LOGGER.info(
                    "Auto-schedule: Stop skipped for %s because Tesla default "
                    "loadpoint is not uniquely resolved",
                    vehicle_id,
                )
                return False

        loadpoint_id = vehicle_vin or vehicle_id
        try:
            stopped = await _stop_coordinated_charging(
                self.hass,
                DOMAIN,
                self.config_entry,
                expected_owner_mode="smart_schedule",
                reason=reason or "Auto-schedule window ended",
                vehicle_vin=loadpoint_id,
                command="stop_smart_schedule",
                stop_untracked=False,
                log_prefix="Auto-schedule",
            )
            if not stopped:
                return False
            state.is_charging = False
            state.started_at = None
            state.current_window = None
            _LOGGER.info(f"Auto-schedule: Stopped charging for {vehicle_id}")
            await self._restore_curtailment(state)
            return True
        except Exception as e:
            _LOGGER.error(f"Auto-schedule: Error stopping charging for {vehicle_id}: {e}")
            return False



# Global auto-schedule executor instance
_auto_schedule_executor: Optional[AutoScheduleExecutor] = None


def get_auto_schedule_executor() -> Optional[AutoScheduleExecutor]:
    """Get the global auto-schedule executor instance."""
    return _auto_schedule_executor


def set_auto_schedule_executor(executor: AutoScheduleExecutor) -> None:
    """Set the global auto-schedule executor instance."""
    global _auto_schedule_executor
    _auto_schedule_executor = executor


# ============================================================================
# PRICE-LEVEL CHARGING EXECUTOR
# ============================================================================

@dataclass
class PriceLevelChargingState:
    """State for price-level charging."""
    is_charging: bool = False
    last_decision: str = "idle"
    last_decision_reason: str = ""
    charging_mode: str = ""  # "recovery" or "opportunity"
    # Circuit breaker for charger start failures
    consecutive_start_failures: int = 0
    start_cooldown_until: float = 0.0
    start_retry_reason: str = ""
    consecutive_stop_failures: int = 0
    stop_cooldown_until: float = 0.0
    # Track whether PowerSync has paused the charger
    managed_by_powersync: bool = False
    # A Zaptec installation-current acknowledgement arms a waiting charger,
    # but does not prove physical charging.  Keep that lifecycle separate from
    # the physical charging flag so a price rejection can cancel it exactly.
    start_pending: bool = False
    start_requested_at: float = 0.0
    stop_pending: bool = False
    # Monotonic boundary after the accepted stop command. A cached noncharging
    # sample is not a stop readback unless its poll began after this boundary.
    stop_requested_at: float = 0.0
    # A stop that cancelled a pending start needs post-stop evidence before
    # releasing the battery hold; the start may still take effect.
    stop_hold_requires_readback: bool = False
    zaptec_owned: bool = False
    # Phase 2 grace clocks for data that went missing mid-charge.
    missing_data: dict = field(default_factory=dict)
    # The latest decision refused only because the price is above the limit.
    price_too_high: bool = False
    # The running charge was offered to Solar Surplus on the previous check.
    solar_handover_offered: bool = False
    # Monotonic clocks for a price that keeps crossing the limit.
    price_stop_at: Optional[float] = None
    price_last_high_at: float = 0.0


# After a price stop, wait for the price to stay within the limit this long
# before restarting the car. Prices that stayed high for longer than the window
# are a normal price change, so a later cheap period starts without delay.
PRICE_LEVEL_BOUNCE_SETTLE_SECONDS = 10 * 60
PRICE_LEVEL_BOUNCE_WINDOW_SECONDS = 30 * 60


def _price_level_bounce_wait_seconds(
    state: PriceLevelChargingState, price_cents: Optional[float], now: float,
) -> float:
    """Return how long a restart waits after the price crossed the limit."""
    if state.price_stop_at is None:
        return 0.0
    remaining = state.price_last_high_at + PRICE_LEVEL_BOUNCE_SETTLE_SECONDS - now
    if (
        remaining <= 0
        or (price_cents is not None and price_cents <= 0)
        or state.price_last_high_at - state.price_stop_at
        >= PRICE_LEVEL_BOUNCE_WINDOW_SECONDS
    ):
        state.price_stop_at = None
        return 0.0
    return remaining


def _get_active_dynamic_ev_mode(hass: "HomeAssistant", config_entry: "ConfigEntry", vehicle_id: str) -> Optional[str]:
    """Return the active dynamic EV mode that currently owns a vehicle, if any."""
    try:
        from .ev_ownership import get_active_ev_owner_mode
        owner_mode = get_active_ev_owner_mode(hass, config_entry, vehicle_id)
        if owner_mode:
            return owner_mode
    except Exception:
        pass

    try:
        from .actions import DEFAULT_VEHICLE_ID, _dynamic_ev_state
    except Exception:
        return None

    entry_vehicles = _dynamic_ev_state.get(config_entry.entry_id, {})
    candidate_ids = [vehicle_id]
    if vehicle_id != DEFAULT_VEHICLE_ID:
        candidate_ids.append(DEFAULT_VEHICLE_ID)
    else:
        candidate_ids.extend(vid for vid in entry_vehicles if vid != DEFAULT_VEHICLE_ID)

    for candidate_id in candidate_ids:
        state = entry_vehicles.get(candidate_id)
        if not state or not state.get("active"):
            continue
        params = state.get("params") or {}
        return str(params.get("owner_mode") or params.get("dynamic_mode") or "dynamic")

    return None


def _claim_external_charging_ownership(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str],
    *,
    reason: str,
) -> bool:
    """Latch unowned physical charging before an automated mode can act."""
    from .ev_ownership import ensure_external_ev_ownership

    return ensure_external_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        reason=reason,
    )


def _external_session_policy(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str],
    mode: str,
) -> Optional[str]:
    """Return an explicitly configured external-session action, if active."""
    from .ev_ownership import get_external_session_policy

    return get_external_session_policy(hass, config_entry, vehicle_id, mode)


def _dynamic_ev_owner_suspended_control(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: str,
) -> bool:
    """Return whether the dynamic owner has suspended its own rate control.

    Solar Surplus adopts an externally started charge by setting
    ``external_manual_override`` and returning before every downstream guard,
    so from that point the session commands nothing. The ownership lease still
    names it as the owner, which would otherwise mask the modes that are still
    willing to act on the loadpoint.
    """
    try:
        from .actions import DEFAULT_VEHICLE_ID, _dynamic_ev_state

        entry_vehicles = _dynamic_ev_state.get(
            getattr(config_entry, "entry_id", None), {}
        )
        candidate_ids = [vehicle_id]
        if vehicle_id != DEFAULT_VEHICLE_ID:
            candidate_ids.append(DEFAULT_VEHICLE_ID)
        else:
            candidate_ids.extend(
                vid for vid in entry_vehicles if vid != DEFAULT_VEHICLE_ID
            )

        for candidate_id in candidate_ids:
            state = entry_vehicles.get(candidate_id)
            if not state or not state.get("active"):
                continue
            return bool(state.get("external_manual_override"))
    except Exception as err:
        _LOGGER.debug("Dynamic EV control-suspension check failed: %s", err)

    return False


def _paired_ble_aliases_for_fleet_vins(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicles: list[dict[str, Any]],
) -> set[str]:
    """Return every BLE discovery alias paired to a discovered Fleet VIN.

    The shared identity resolver keeps price-level duplicate suppression
    aligned with command routing, including partial mappings.
    """
    fleet_vins = [
        str(vehicle.get("vin") or "").strip()
        for vehicle in vehicles
        if str(vehicle.get("vin") or "").strip()
        and not str(vehicle.get("vin") or "").strip().startswith("ble_")
    ]
    if not fleet_vins:
        return set()
    opts = {**config_entry.data, **config_entry.options}
    resolved_prefixes = _configured_ble_prefixes(
        config_entry,
        None,
        hass=hass,
    )
    return {
        f"ble_{prefix}"
        for fleet_vin in fleet_vins
        if (
            prefix := vehicle_ble_prefix(
                opts,
                fleet_vin,
                fleet_vins,
                resolved_prefixes,
            )
        )
    }


def _can_stop_owned_loadpoint(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: str,
    *,
    expected_owner_mode: str,
    command: str = "stop",
) -> bool:
    """Return whether a direct charger path may stop a loadpoint."""
    return _can_stop_loadpoint_for_mode(
        hass,
        config_entry,
        vehicle_id,
        expected_owner_mode=expected_owner_mode,
        command=command,
    )


def _boost_start_in_flight(hass: "HomeAssistant", config_entry: "ConfigEntry", vehicle_id: Optional[str]) -> bool:
    """Whether a Boost start for this car is being dispatched right now."""
    from ..const import DOMAIN

    runtime = hass.data.get(DOMAIN, {}).get(getattr(config_entry, "entry_id", None), {})
    sessions = runtime.get("ev_boost_sessions") if isinstance(runtime, dict) else None
    record = sessions.get(str(vehicle_id or "")) if isinstance(sessions, dict) else None
    if not isinstance(record, dict):
        return False
    # A replacement Boost dispatches as the earlier record's pending intent.
    intent = record.get("pending_intent")
    return record.get("start_in_flight") is True or (
        isinstance(intent, dict) and intent.get("start_in_flight") is True)


def _can_stop_loadpoint_for_mode(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str],
    *,
    expected_owner_mode: str,
    command: str = "stop",
    allow_unowned: bool = False,
    allow_no_owner: bool = False,
) -> bool:
    """Return whether a mode may send a physical stop command."""
    try:
        from .ev_ownership import (
            owner_family,
            record_ev_command,
        )

        active_mode = _get_active_dynamic_ev_mode(hass, config_entry, vehicle_id or "_default")
        if active_mode and owner_family(active_mode) == owner_family(expected_owner_mode):
            return True
        if (
            active_mode
            and _dynamic_ev_owner_suspended_control(
                hass, config_entry, vehicle_id or "_default"
            )
        ):
            # The owner suspended its own rate control, so it is not governing
            # this loadpoint and must not block another mode's stop.
            _LOGGER.info(
                "EV ownership for %s ignored: %s holds it but suspended its own "
                "rate control",
                vehicle_id,
                active_mode,
            )
            active_mode = None
        if not active_mode and allow_unowned and _boost_start_in_flight(
                hass, config_entry, vehicle_id):
            # A Boost owns the car from its dispatch, before its lease exists.
            # Stopping "untracked" charging in that gap ended the Boost a few
            # seconds after it started (live 2026-12-01).
            active_mode = "boost"
        if not active_mode and (allow_unowned or allow_no_owner):
            return True

        reason = (
            f"{active_mode} owns this loadpoint"
            if active_mode else
            "loadpoint is not owned by this mode"
        )
        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command=command,
            success=False,
            reason=reason,
            # No stop was sent: another mode legitimately controls charging.
            record_type="refusal",
        )
        _LOGGER.info(
            "EV stop blocked for %s: expected %s, found %s",
            vehicle_id,
            expected_owner_mode,
            active_mode or "unowned",
        )
        return False
    except Exception as err:
        _LOGGER.debug("EV ownership stop guard failed for %s: %s", vehicle_id, err)
        return False


def _sigenergy_charger_soc(hass: Any, entry: Any, vehicle_id: Optional[str]) -> Optional[float]:
    """Return the Sigenergy charger car's SoC, or None to keep other lookups.

    An EVAC can't read the car, so the owner's EV SoC sensor stands in; an
    EVDC's own fresh reading wins. With neither, callers keep their existing
    vehicle-integration lookups.
    """
    if entry is None:
        return None
    opts = {**entry.data, **entry.options}
    if _configured_charger_type(opts) != "sigenergy":
        return None
    if vehicle_id not in (None, "_default", "ev", "sigenergy_charger"):
        return None
    from .generic_charger_soc import resolve_sigenergy_charger_soc

    return resolve_sigenergy_charger_soc(hass, entry)


def _configured_charger_type(opts: Mapping[str, Any]) -> str:
    """Return the configured charger backend used by dynamic EV actions."""
    from ..const import (
        CONF_GENERIC_CHARGER_ENABLED,
        CONF_OCPP_ENABLED,
        CONF_SIGENERGY_CHARGER_ENABLED,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
    )

    if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
        return "zaptec"
    if opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
        return "sigenergy"
    if opts.get(CONF_GENERIC_CHARGER_ENABLED):
        return "generic"
    if opts.get(CONF_OCPP_ENABLED):
        return "ocpp"
    return "tesla"


def _effective_auto_schedule_charger_type(
    settings: AutoScheduleSettings,
    opts: Mapping[str, Any],
) -> str:
    """Return the physical charger backend for Smart Schedule actions."""
    from ..const import CONF_SIGENERGY_CHARGER_ENABLED

    configured_charger_type = _configured_charger_type(opts)
    vehicle_id = str(settings.vehicle_id or "_default").lower()
    configured_synthetic_ids = {
        "generic": {"_default", "ev", "generic_ev"},
        "ocpp": {"_default", "ocpp_charger"},
        "sigenergy": {"_default", "sigenergy_charger"},
        "zaptec": {"_default", "zaptec_standalone"},
    }
    if (
        configured_charger_type != "tesla"
        and (
            vehicle_id in configured_synthetic_ids.get(
                configured_charger_type,
                set(),
            )
            or (
                configured_charger_type == "ocpp"
                and vehicle_id.startswith("ocpp_")
            )
        )
    ):
        return configured_charger_type

    charger_type = str(settings.charger_type or "").lower()
    if not charger_type or charger_type == "tesla":
        return configured_charger_type
    if charger_type == "sigenergy" and not opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
        # A schedule or vehicle profile saved while the Sigenergy charger was
        # enabled must not keep driving it over Modbus once it is disabled.
        return configured_charger_type
    return charger_type


def _canonical_auto_schedule_vehicle_id(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: str | None,
    fleet_vins: Sequence[str] = (),
    resolved_prefixes: Sequence[str] | None = None,
) -> str:
    """Map a stored/runtime ID onto its physical auto-schedule loadpoint."""
    normalized = str(vehicle_id or "_default")

    opts = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    if normalized.startswith("ble_"):
        return canonical_tesla_vehicle_id(
            opts,
            normalized,
            fleet_vins,
            resolved_prefixes,
        )

    if normalized != "_default":
        return normalized

    charger_type = _configured_charger_type(opts)
    if charger_type == "generic":
        return "generic_ev"
    if charger_type == "zaptec":
        return "zaptec_standalone"
    if charger_type == "sigenergy":
        return "sigenergy_charger"
    if charger_type == "ocpp":
        charger_id = _resolve_ocpp_charger_id(
            hass,
            opts.get("ocpp_charger_id"),
        )
        return (
            charger_id
            if charger_id.startswith("ocpp_")
            else f"ocpp_{charger_id}"
        )
    return "_default"


def _normalize_stored_auto_schedule_ids(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    stored_data: dict[str, Any],
    *,
    fleet_vins: Sequence[str] = (),
    resolved_prefixes: Sequence[str] | None = None,
) -> bool:
    """Migrate stored schedule IDs to one profile per physical loadpoint."""
    changed = False
    auto_schedule_data = dict(stored_data.get("auto_schedule_settings", {}) or {})
    cached_soc = dict(stored_data.get("cached_vehicle_soc", {}) or {})

    opts = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    from ..const import CONF_EV_PROVIDER, EV_PROVIDER_TESLA_BLE

    if opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE:
        stale_fleet_ids = [
            str(vehicle_id)
            for vehicle_id in auto_schedule_data
            if len(str(vehicle_id)) == 17
            and str(vehicle_id).isalnum()
            and not str(vehicle_id).isdigit()
        ]
        stale_fleet_cache_ids = [
            str(vehicle_id)
            for vehicle_id in cached_soc
            if len(str(vehicle_id)) == 17
            and str(vehicle_id).isalnum()
            and not str(vehicle_id).isdigit()
        ]
        if stale_fleet_ids or stale_fleet_cache_ids:
            # v2.12.1098 could incorrectly canonicalize multiple standalone BLE
            # aliases onto lingering Fleet VINs. Their intended BLE owner is
            # ambiguous, so fail closed instead of migrating a schedule to the
            # wrong car. The reporter can explicitly re-enable each BLE alias.
            for vehicle_id in stale_fleet_ids:
                auto_schedule_data.pop(vehicle_id, None)
            for vehicle_id in stale_fleet_cache_ids:
                cached_soc.pop(vehicle_id, None)
            _LOGGER.warning(
                "Removed stale Fleet auto-schedule identities in Tesla BLE-only "
                "mode: settings=%s, cached_soc=%s",
                stale_fleet_ids,
                stale_fleet_cache_ids,
            )
            changed = True
    if resolved_prefixes is None:
        resolved_prefixes = _configured_ble_prefixes(
            config_entry,
            None,
            hass=hass,
        )

    # Auto Schedule storage historically used the BLE discovery ID as a
    # separate profile from the Fleet VIN.  Coalesce those profiles before
    # loading runtime settings/state.  The shared helper establishes all VIN
    # profiles first, so a VIN profile wins regardless of persisted order.
    coalesced_data = auto_schedule_data
    if any(str(vehicle_id).startswith("ble_") for vehicle_id in auto_schedule_data):
        stored_configs = [
            {
                **settings,
                "vehicle_id": vehicle_id,
            }
            for vehicle_id, settings in auto_schedule_data.items()
            if isinstance(settings, Mapping)
        ]
        coalesced_data = {}
        # Establish VIN-backed and other non-BLE profiles first so their
        # settings always win over a stale duplicate BLE profile.
        for config in stored_configs:
            vehicle_id = str(config.get("vehicle_id") or "")
            if vehicle_id.startswith("ble_"):
                continue
            coalesced_data[vehicle_id] = {
                **config,
                "vehicle_id": vehicle_id,
            }
        # Then migrate an alias-only profile to the mapped physical VIN.
        # Passing discovered VINs preserves safe single-vehicle inference
        # without inventing an empty VIN profile that discards its settings.
        for config in stored_configs:
            vehicle_id = str(config.get("vehicle_id") or "")
            if not vehicle_id.startswith("ble_"):
                continue
            canonical_id = canonical_tesla_vehicle_id(
                opts,
                vehicle_id,
                fleet_vins,
                resolved_prefixes,
            )
            coalesced_data.setdefault(
                canonical_id,
                {
                    **config,
                    "vehicle_id": canonical_id,
                },
            )
    if coalesced_data != auto_schedule_data:
        auto_schedule_data = coalesced_data
        changed = True

    # Cached SOC is keyed independently from settings.  Move an alias cache to
    # its physical VIN, but never replace a cache already keyed by that VIN.
    canonical_cached_soc: dict[str, Any] = {}
    for vehicle_id, soc_data in cached_soc.items():
        canonical_id = canonical_tesla_vehicle_id(
            opts,
            str(vehicle_id),
            fleet_vins,
            resolved_prefixes,
        )
        if canonical_id not in canonical_cached_soc or canonical_id == vehicle_id:
            canonical_cached_soc[canonical_id] = soc_data
    if canonical_cached_soc != cached_soc:
        cached_soc = canonical_cached_soc
        changed = True

    stable_ids = [
        vehicle_id
        for vehicle_id in auto_schedule_data
        if vehicle_id != "_default" and not vehicle_id.isdigit()
    ]
    stale_ids = [
        vehicle_id
        for vehicle_id in auto_schedule_data
        if vehicle_id == "_default" or vehicle_id.isdigit()
    ]
    if stable_ids and stale_ids:
        for vehicle_id in stale_ids:
            auto_schedule_data.pop(vehicle_id, None)
            cached_soc.pop(vehicle_id, None)
        _LOGGER.info(
            "Removed stale legacy auto-schedule entries %s "
            "(superseded by stable vehicle entries: %s)",
            stale_ids,
            stable_ids,
        )
        changed = True

    canonical_id = _canonical_auto_schedule_vehicle_id(
        hass,
        config_entry,
        "_default",
        fleet_vins,
        resolved_prefixes,
    )
    if canonical_id != "_default":
        if "_default" in auto_schedule_data:
            default_settings = auto_schedule_data.pop("_default")
            if canonical_id not in auto_schedule_data:
                auto_schedule_data[canonical_id] = {
                    **default_settings,
                    "vehicle_id": canonical_id,
                }
            changed = True
        configured_charger_type = _configured_charger_type(
            {
                **getattr(config_entry, "data", {}),
                **getattr(config_entry, "options", {}),
            }
        )
        canonical_settings = auto_schedule_data.get(canonical_id)
        if isinstance(canonical_settings, Mapping):
            normalized_settings = {
                **canonical_settings,
                "vehicle_id": canonical_id,
                "charger_type": configured_charger_type,
            }
            if normalized_settings != canonical_settings:
                auto_schedule_data[canonical_id] = normalized_settings
                changed = True

        if "_default" in cached_soc:
            default_soc = cached_soc.pop("_default")
            if canonical_id not in cached_soc:
                cached_soc[canonical_id] = default_soc
            changed = True

    if changed:
        stored_data["auto_schedule_settings"] = auto_schedule_data
        stored_data["cached_vehicle_soc"] = cached_soc

    return changed


def _resolve_dynamic_loadpoint_id(
    charger_type: str,
    vehicle_vin: Optional[str],
    params: Mapping[str, Any],
    configured_vehicle_id: Optional[str] = None,
) -> Optional[str]:
    """Return the runtime loadpoint id for a configured charger backend."""
    if vehicle_vin:
        return vehicle_vin
    if charger_type == "zaptec":
        return "zaptec_standalone"
    if charger_type == "generic":
        return configured_vehicle_id or "generic_ev"
    if charger_type == "sigenergy":
        return configured_vehicle_id or "sigenergy_charger"
    if charger_type == "ocpp":
        charger_id = str(params.get("ocpp_charger_id") or "ocpp_charger")
        return charger_id if charger_id.startswith("ocpp_") else f"ocpp_{charger_id}"
    return vehicle_vin


def _is_configured_non_tesla_loadpoint(
    hass: "HomeAssistant",
    opts: Mapping[str, Any],
    charger_type: str,
    vehicle_id: Optional[str],
) -> bool:
    """Return whether vehicle_id is the synthetic id for the configured charger."""
    if not vehicle_id:
        return True
    if charger_type == "generic":
        return _vehicle_config_matches(vehicle_id, "generic_ev")
    if charger_type == "zaptec":
        return _vehicle_config_matches(vehicle_id, "zaptec_standalone")
    if charger_type == "sigenergy":
        return _vehicle_config_matches(vehicle_id, "sigenergy_charger")
    if charger_type == "ocpp":
        ocpp_charger_id = _resolve_ocpp_charger_id(hass, opts.get("ocpp_charger_id"))
        expected = _resolve_dynamic_loadpoint_id(
            "ocpp",
            None,
            {"ocpp_charger_id": ocpp_charger_id},
        )
        return _vehicle_config_matches(vehicle_id, expected)
    return False


def _drop_stale_charger_backend(
    hass: "HomeAssistant",
    opts: Mapping[str, Any],
    vehicle_charger_params: dict,
    configured_vehicle_id: Optional[str],
    vehicle_vin: Optional[str],
) -> tuple[dict, Optional[str], Optional[str]]:
    """Discard stale stored backend params when entry config selects a non-Tesla charger."""
    configured_charger_type = _configured_charger_type(opts)
    stored_charger_type = vehicle_charger_params.get("charger_type")
    if (
        configured_charger_type != "tesla"
        and stored_charger_type
        and stored_charger_type != configured_charger_type
        and _is_configured_non_tesla_loadpoint(
            hass,
            opts,
            configured_charger_type,
            vehicle_vin,
        )
    ):
        vehicle_charger_params = {
            key: value
            for key, value in vehicle_charger_params.items()
            if key in ("min_charge_amps", "max_charge_amps", "voltage", "phases")
        }
        configured_vehicle_id = None
        stored_charger_type = None
    return vehicle_charger_params, configured_vehicle_id, stored_charger_type


def _resolve_ocpp_charger_id(
    hass: "HomeAssistant",
    configured_id: Optional[str] = None,
) -> str:
    """Resolve the OCPP charger prefix used by HACS OCPP switch entities."""
    configured = str(configured_id or "ocpp_charger")
    states = getattr(hass, "states", None)
    if states and states.get(f"switch.{configured}_charge_control"):
        return configured

    detected: set[str] = set()

    try:
        from homeassistant.helpers import entity_registry as er
        from .ocpp_status import extract_hacs_ocpp_prefix

        entity_reg = er.async_get(hass)
        for entity in getattr(entity_reg, "entities", {}).values():
            if getattr(entity, "platform", None) != "ocpp":
                continue
            prefix = extract_hacs_ocpp_prefix(getattr(entity, "entity_id", ""))
            if prefix:
                detected.add(prefix)
    except Exception:
        pass

    if states:
        try:
            for entity_id in states.async_entity_ids("switch"):
                if not entity_id.endswith("_charge_control"):
                    continue
                prefix = entity_id.split(".", 1)[1][: -len("_charge_control")]
                if (
                    states.get(f"sensor.{prefix}_status_connector")
                    or states.get(f"sensor.{prefix}_status")
                ):
                    detected.add(prefix)
        except Exception:
            pass

    if len(detected) == 1:
        resolved = next(iter(detected))
        if resolved != configured:
            _LOGGER.debug(
                "OCPP charger id resolved from %s to detected HACS prefix %s",
                configured,
                resolved,
            )
        return resolved

    return configured


def _with_configured_charger_entities(
    hass: "HomeAssistant",
    params: dict,
    opts: Mapping[str, Any],
    charger_type: str,
) -> dict:
    """Attach charger-specific entity ids to dynamic EV action params."""
    if charger_type == "generic":
        from ..const import (
            CONF_GENERIC_CHARGER_AMPS_ENTITY,
            CONF_GENERIC_CHARGER_POWER_ENTITY,
            CONF_GENERIC_CHARGER_STATUS_ENTITY,
            CONF_GENERIC_CHARGER_SWITCH_ENTITY,
        )

        for param_key, option_key in (
            ("charger_switch_entity", CONF_GENERIC_CHARGER_SWITCH_ENTITY),
            ("charger_amps_entity", CONF_GENERIC_CHARGER_AMPS_ENTITY),
            ("charger_status_entity", CONF_GENERIC_CHARGER_STATUS_ENTITY),
            ("charger_power_entity", CONF_GENERIC_CHARGER_POWER_ENTITY),
        ):
            # The synthetic single Generic Charger is configured through the
            # entry options.  Per-vehicle generic profiles retain their own
            # entity overrides for multi-loadpoint/app configurations.
            if str(params.get("vehicle_id") or "").lower() == "generic_ev":
                params[param_key] = opts.get(option_key) or params.get(param_key, "")
            else:
                params[param_key] = params.get(param_key) or opts.get(option_key, "")
    elif charger_type == "ocpp":
        params["ocpp_charger_id"] = _resolve_ocpp_charger_id(
            hass,
            params.get("ocpp_charger_id") or opts.get("ocpp_charger_id"),
        )
    elif charger_type == "sigenergy":
        from ..const import (
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
            CONF_SIGENERGY_CHARGER_HOST,
            CONF_SIGENERGY_CHARGER_PORT,
            CONF_SIGENERGY_CHARGER_SLAVE_ID,
            CONF_SIGENERGY_CHARGER_TYPE,
            CONF_SIGENERGY_MODBUS_HOST,
            DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY,
            DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY,
        )

        params["sigenergy_charger_host"] = params.get("sigenergy_charger_host") or opts.get(
            CONF_SIGENERGY_CHARGER_HOST,
            opts.get(CONF_SIGENERGY_MODBUS_HOST, ""),
        )
        params["sigenergy_charger_port"] = params.get("sigenergy_charger_port") or opts.get(
            CONF_SIGENERGY_CHARGER_PORT
        )
        params["sigenergy_charger_slave_id"] = params.get("sigenergy_charger_slave_id") or opts.get(
            CONF_SIGENERGY_CHARGER_SLAVE_ID
        )
        params["sigenergy_charger_type"] = params.get("sigenergy_charger_type") or opts.get(
            CONF_SIGENERGY_CHARGER_TYPE
        )
        charge_limit_entity = str(
            params.get(CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY)
            or opts.get(CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY)
            or ""
        ).strip()
        discharge_limit_entity = str(
            params.get(CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY)
            or opts.get(CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY)
            or ""
        ).strip()
        if not charge_limit_entity and _valid_state(
            hass.states.get(DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY)
        ):
            charge_limit_entity = DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY
        if not discharge_limit_entity and _valid_state(
            hass.states.get(DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY)
        ):
            discharge_limit_entity = DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY
        if charge_limit_entity:
            params[CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY] = charge_limit_entity
        if discharge_limit_entity:
            params[CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY] = discharge_limit_entity
        normalized_type = str(params.get("sigenergy_charger_type") or "evac").lower()
        is_evdc = normalized_type == "evdc"
        params["sigenergy_charger_type"] = "evdc" if is_evdc else "evac"
        params["supports_rate_control"] = (not is_evdc) or bool(charge_limit_entity)
        params["supports_restart_while_plugged"] = not is_evdc
        params["control_strategy"] = "one_shot" if is_evdc else "dynamic_rate"
        params["solar_control_strategy"] = (
            "dynamic_rate"
            if params["supports_rate_control"]
            else "native_handoff"
        )
        params["charger_capabilities"] = {
            "charger_type": params["sigenergy_charger_type"],
            "supports_start_stop": True,
            "supports_rate_control": params["supports_rate_control"],
            "supports_restart_while_plugged": params["supports_restart_while_plugged"],
            "control_strategy": params["control_strategy"],
            "solar_control_strategy": params["solar_control_strategy"],
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY: charge_limit_entity,
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY: discharge_limit_entity,
        }
    return params


def _safe_vehicle_charging_configs(
    config_entry: "ConfigEntry",
    raw_configs: Sequence[Mapping[str, Any]],
    hass: Optional["HomeAssistant"] = None,
) -> list[dict[str, Any]]:
    """Name saved BLE-only cars by their bridge, as every other mode does.

    A car saved under its VIN but discovered as ``ble_<prefix>`` would hold two
    sessions, each blind to the other. With several bridges, a VIN that is not
    mapped to one of them is ambiguous and is left out.
    """
    configs = [dict(config) for config in raw_configs if isinstance(config, Mapping)]
    opts = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    from ..const import CONF_EV_PROVIDER, EV_PROVIDER_TESLA_BLE

    if opts.get(CONF_EV_PROVIDER) != EV_PROVIDER_TESLA_BLE:
        return configs
    single_bridge = len(configured_ble_prefixes(opts)) <= 1
    resolved_prefixes = _configured_ble_prefixes(config_entry, None, hass=hass)

    safe_configs: list[dict[str, Any]] = []
    rejected_ids: list[str] = []
    profile_ids = {str(config.get("vehicle_id") or "") for config in configs}
    for config in configs:
        vehicle_id = str(config.get("vehicle_id") or "")
        is_stale_vin = (
            len(vehicle_id) == 17
            and vehicle_id.isalnum()
            and not vehicle_id.isdigit()
        )
        if single_bridge and (
            config.get("loadpoint_id")
            or str(config.get("charger_type") or "tesla").lower() != "tesla"
        ):
            # Charged by another charger, so the bridge is not its loadpoint.
            safe_configs.append(config)
            continue
        mapped_prefix = (
            ble_only_profile_prefix(opts, vehicle_id, profile_ids, resolved_prefixes)
            if is_stale_vin else None
        )
        if mapped_prefix:
            # The owner mapped this VIN to a bridge, so its saved settings are
            # that bridge's. The bridge's own profile wins when both exist.
            if f"ble_{mapped_prefix}" not in profile_ids:
                safe_configs.append({**config, "vehicle_id": f"ble_{mapped_prefix}"})
            continue
        if is_stale_vin and not single_bridge:
            rejected_ids.append(vehicle_id)
            continue
        safe_configs.append(config)
    if rejected_ids:
        _LOGGER.warning(
            "Ignoring ambiguous Fleet vehicle charger profiles in Tesla BLE-only "
            "multi-bridge mode: %s",
            rejected_ids,
        )
    return safe_configs


# Entries already told that Solar Surplus is on without a car to charge.
_SOLAR_SURPLUS_NO_VEHICLE_LOGGED: set[str] = set()


def _warn_solar_surplus_without_vehicle(
    config_entry: "ConfigEntry", stored: Mapping[str, Any],
) -> None:
    """Say once why an enabled Solar Surplus never starts a car."""
    solar = stored.get("solar_surplus_config")
    entry_id = str(getattr(config_entry, "entry_id", ""))
    if (
        not isinstance(solar, Mapping)
        or not solar.get("enabled")
        or entry_id in _SOLAR_SURPLUS_NO_VEHICLE_LOGGED
    ):
        return
    _SOLAR_SURPLUS_NO_VEHICLE_LOGGED.add(entry_id)
    _LOGGER.warning(
        "Solar Surplus is on but has no car to charge: no saved EV charging "
        "settings match a configured Tesla. Save each car's EV charging settings "
        "in PowerSync"
    )


def get_solar_surplus_vehicle_configs(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    stored: Mapping[str, Any],
    *,
    include_solar_disabled: bool = False,
) -> list[dict[str, Any]]:
    """Return app solar-surplus vehicle configs, falling back to the entry charger.

    ``include_solar_disabled`` also returns profiles that opted out of solar
    charging: Scheduled Charging and manual sessions still charge them.
    """
    raw_configs = stored.get("vehicle_charging_configs", [])
    # Telemetry-only provider profiles (BYD/Geely capacity metadata) are not
    # loadpoints: they must not replace the entry-configured charger fallback.
    configs = [
        config for config in _safe_vehicle_charging_configs(config_entry, raw_configs, hass)
        if config.get("provider_only") is not True
    ]
    if configs:
        opts = {
            **getattr(config_entry, "data", {}),
            **getattr(config_entry, "options", {}),
        }
        return [
            config
            for config in coalesce_paired_vehicle_configs(
                opts,
                configs,
                _configured_ble_prefixes(config_entry, None, hass=hass),
            )
            if include_solar_disabled
            or config.get("solar_charging_enabled", True) is not False
        ]

    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    charger_type = _configured_charger_type(opts)
    if charger_type == "tesla":
        from ..const import CONF_EV_PROVIDER, EV_PROVIDER_HA_TESLA_BLE, EV_PROVIDER_TESLA_BLE

        # Tesla BLE installations created before the per-vehicle editor can
        # have Solar Surplus enabled without a stored vehicle profile.  A
        # single configured BLE prefix is an unambiguous physical loadpoint;
        # start selection still applies location and plugged-in checks below.
        ble_prefixes = _configured_ble_prefixes(config_entry, None, hass=hass)
        if (
            opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE
            and len(ble_prefixes) == 1
        ):
            return [{
                "vehicle_id": f"ble_{ble_prefixes[0]}",
                "display_name": "Tesla BLE charger",
                "charger_type": "tesla",
            }]
        if opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_HA_TESLA_BLE:
            from ..ha_tesla_ble import configured_vins

            vins = configured_vins(hass, opts)
            if len(vins) == 1:
                return [{
                    "vehicle_id": vins[0],
                    "display_name": "Tesla BLE charger",
                    "charger_type": "tesla",
                }]
        _warn_solar_surplus_without_vehicle(config_entry, stored)
        return []

    params = _with_configured_charger_entities(
        hass,
        {"charger_type": charger_type},
        opts,
        charger_type,
    )
    vehicle_id = _resolve_dynamic_loadpoint_id(charger_type, None, params)
    if not vehicle_id:
        return []

    labels = {
        "generic": "Generic charger",
        "ocpp": "OCPP charger",
        "sigenergy": "Sigenergy charger",
        "zaptec": "Zaptec charger",
    }
    config: dict[str, Any] = {
        "vehicle_id": vehicle_id,
        "display_name": labels.get(charger_type, "EV charger"),
        "charger_type": charger_type,
    }
    for key in (
        "charger_switch_entity",
        "charger_amps_entity",
        "charger_status_entity",
        "charger_power_entity",
        "ocpp_charger_id",
        "sigenergy_charger_host",
        "sigenergy_charger_port",
        "sigenergy_charger_slave_id",
        "sigenergy_charger_type",
        "sigenergy_charger_charge_power_limit_entity",
        "sigenergy_charger_discharge_power_limit_entity",
        "supports_rate_control",
        "supports_restart_while_plugged",
        "control_strategy",
        "solar_control_strategy",
        "charger_capabilities",
    ):
        value = params.get(key)
        if value not in (None, ""):
            config[key] = value
    return [config]


async def get_solar_surplus_start_configs(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_configs: list[dict[str, Any]],
    active_vehicle_ids: set[str],
    *,
    allow_parallel: bool,
) -> list[dict[str, Any]]:
    """Select plugged-in Solar Surplus vehicles in configured priority order."""
    configs_to_start: list[dict[str, Any]] = []
    for config in sorted(
        vehicle_configs,
        key=lambda candidate: candidate.get("priority", 999),
    ):
        vehicle_id = config.get("vehicle_id")
        if vehicle_id and vehicle_id in active_vehicle_ids:
            continue
        smart_schedule = (
            getattr(hass, "data", {}).get(DOMAIN, {}).get(config_entry.entry_id, {})
            .get("auto_schedule_executor")
        )
        if (
            vehicle_id
            and smart_schedule is not None
            and smart_schedule.smart_schedule_wants_charge(vehicle_id)
        ):
            _LOGGER.debug(
                "Solar surplus leaving %s to Smart Schedule, which is charging it now",
                config.get("display_name") or vehicle_id,
            )
            continue
        if vehicle_id and config.get("charger_type", "tesla") == "tesla":
            location = await get_ev_location(
                hass,
                config_entry,
                vehicle_vin=vehicle_id,
            )
            if location not in ("home", "unknown"):
                _LOGGER.info(
                    "Solar surplus leaving %s outside automation scope while away (%s)",
                    config.get("display_name") or vehicle_id,
                    location,
                )
                continue
        if vehicle_id and not await is_ev_plugged_in(
            hass,
            config_entry,
            vehicle_vin=vehicle_id,
        ):
            continue
        if vehicle_id and config.get("charger_type", "tesla") == "tesla":
            # Reject a complete vehicle before a zero-amp dynamic session,
            # ownership lease, history record, or notification can be opened.
            # The later timer guard remains necessary for completion races.
            from .actions import _is_vehicle_charge_complete

            if await _is_vehicle_charge_complete(hass, vehicle_id):
                _LOGGER.debug(
                    "Solar surplus skipping %s because charging is complete",
                    config.get("display_name") or vehicle_id,
                )
                continue
        if vehicle_id:
            from .actions import _dynamic_ev_full_soc_reason

            if await _dynamic_ev_full_soc_reason(hass, config_entry, vehicle_id, config):
                continue
        configs_to_start.append(config)
        if not allow_parallel:
            break
    return configs_to_start


def _build_dynamic_charging_params(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    opts: Mapping[str, Any],
    *,
    owner_mode: str,
    vehicle_vin: Optional[str] = None,
    dynamic_mode: str = "battery_target",
    no_grid_import: bool = False,
    allow_ownership_takeover: bool = False,
) -> dict:
    """Build dynamic EV start params consistently for all coordinated modes."""
    vehicle_charger_params = _get_vehicle_charger_params(
        hass,
        domain,
        config_entry,
        vehicle_vin,
    )
    configured_vehicle_id = vehicle_charger_params.pop("_configured_vehicle_id", None)
    configured_charger_type = _configured_charger_type(opts)
    vehicle_charger_params, configured_vehicle_id, stored_charger_type = (
        _drop_stale_charger_backend(
            hass,
            opts,
            vehicle_charger_params,
            configured_vehicle_id,
            vehicle_vin,
        )
    )
    charger_type = (
        configured_charger_type
        if not stored_charger_type and configured_charger_type != "tesla"
        else stored_charger_type or configured_charger_type
    )

    params = {
        "dynamic_mode": dynamic_mode,
        "owner_mode": owner_mode,
        **vehicle_charger_params,
        **_get_optimizer_battery_params(hass, config_entry),
        "charger_type": charger_type,
        "target_battery_charge_kw": 0,
    }
    if no_grid_import:
        params["no_grid_import"] = True
    if allow_ownership_takeover:
        params["allow_ownership_takeover"] = True
    if charger_type == "generic" and (vehicle_vin or configured_vehicle_id):
        # Keep the stored profile id while attaching entities: the synthetic
        # generic_ev charger takes its switch from the entry options, not a
        # stale app-profile entity that may since have been deleted.
        params["vehicle_id"] = vehicle_vin or configured_vehicle_id
    params = _with_configured_charger_entities(hass, params, opts, charger_type)
    loadpoint_id = _resolve_dynamic_loadpoint_id(
        charger_type,
        vehicle_vin,
        params,
        configured_vehicle_id,
    )
    params["vehicle_vin"] = loadpoint_id
    params["vehicle_id"] = loadpoint_id
    return params


def _build_dynamic_stop_params(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    opts: Mapping[str, Any],
    *,
    vehicle_vin: Optional[str] = None,
    stop_untracked: bool = False,
    reason: Optional[str] = None,
) -> dict:
    """Build dynamic EV stop params consistently for all coordinated modes."""
    vehicle_charger_params = _get_vehicle_charger_params(
        hass,
        domain,
        config_entry,
        vehicle_vin,
    )
    configured_vehicle_id = vehicle_charger_params.pop("_configured_vehicle_id", None)
    configured_charger_type = _configured_charger_type(opts)
    vehicle_charger_params, configured_vehicle_id, stored_charger_type = (
        _drop_stale_charger_backend(
            hass,
            opts,
            vehicle_charger_params,
            configured_vehicle_id,
            vehicle_vin,
        )
    )
    charger_type = stored_charger_type or configured_charger_type

    params = {
        **vehicle_charger_params,
        "charger_type": charger_type,
    }
    if stop_untracked:
        params["stop_untracked"] = True
    if reason:
        params["stop_reason"] = reason
    if charger_type == "generic" and (vehicle_vin or configured_vehicle_id):
        # Keep the stored profile id while attaching entities: the synthetic
        # generic_ev charger takes its switch from the entry options, not a
        # stale app-profile entity that may since have been deleted.
        params["vehicle_id"] = vehicle_vin or configured_vehicle_id
    params = _with_configured_charger_entities(hass, params, opts, charger_type)
    loadpoint_id = _resolve_dynamic_loadpoint_id(
        charger_type,
        vehicle_vin,
        params,
        configured_vehicle_id,
    )
    params["vehicle_id"] = loadpoint_id
    params["vehicle_vin"] = loadpoint_id
    return params


async def _resolve_unspecified_tesla_start_vin(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str],
) -> Optional[str]:
    """Resolve a default Tesla start to one physical home loadpoint.

    Discovery exposes a Fleet row and a BLE row for the same car in BOTH
    mode. Coalesce explicitly paired aliases before counting candidates so a
    single Fleet vehicle does not become spuriously ambiguous.  Unpaired BLE
    rows remain independent loadpoints and therefore keep the fail-closed
    behaviour when more than one physical vehicle is plugged in.
    """
    if vehicle_vin:
        return vehicle_vin

    try:
        vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    except Exception as err:
        _LOGGER.debug("Tesla start VIN discovery unavailable: %s", err)
        return None

    fleet_vins: list[str] = []
    for vehicle in vehicles or []:
        candidate = str(vehicle.get("vin") or vehicle.get("vehicle_id") or "").strip()
        if candidate and not candidate.startswith("ble_"):
            fleet_vins.append(candidate)
    opts = {**config_entry.data, **config_entry.options}
    resolved_prefixes = _configured_ble_prefixes(
        config_entry,
        None,
        hass=hass,
    )
    paired_ble_to_fleet = {
        f"ble_{prefix}": fleet_vin
        for fleet_vin in fleet_vins
        if (
            prefix := vehicle_ble_prefix(
                opts,
                fleet_vin,
                fleet_vins,
                resolved_prefixes,
            )
        )
    }

    # Keep rows grouped by physical loadpoint before querying plug state.  If
    # either a Fleet row or its paired BLE alias reports plugged-in, that
    # physical loadpoint is a candidate exactly once.
    grouped_rows: dict[str, list[str]] = {}
    for vehicle in vehicles or []:
        vin = str(vehicle.get("vin") or vehicle.get("vehicle_id") or "").strip()
        if not vin:
            continue
        physical_id = paired_ble_to_fleet.get(vin, vin)
        grouped_rows.setdefault(physical_id, []).append(vin)

    candidates: list[str] = []
    for physical_id, row_vins in grouped_rows.items():
        for vin in row_vins:
            try:
                location = await get_ev_location(hass, config_entry, vehicle_vin=vin)
                if location not in ("home", "unknown"):
                    continue
                if await is_ev_plugged_in(hass, config_entry, vehicle_vin=vin):
                    candidates.append(physical_id)
                    break
            except Exception as err:
                _LOGGER.debug("Tesla start VIN check failed for %s: %s", vin[:8], err)

    candidates = list(dict.fromkeys(candidates))

    if len(candidates) == 1:
        _LOGGER.debug(
            "Tesla coordinated start resolved default loadpoint to %s",
            candidates[0][:8],
        )
        return candidates[0]
    if len(candidates) > 1:
        _LOGGER.debug(
            "Tesla coordinated start found multiple plugged-in vehicles; keeping default loadpoint"
        )
    return None


async def _start_coordinated_charging(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    *,
    owner_mode: str,
    reason: str,
    vehicle_vin: Optional[str] = None,
    no_grid_import: bool = False,
    allow_ownership_takeover: bool = False,
    cooldown_state: Optional[Any] = None,
    require_physical_start_confirmation: bool = False,
    log_prefix: str = "EV charging",
) -> bool:
    """Start charging through the configured dynamic charger action."""
    opts = {**config_entry.data, **config_entry.options}
    resolved_vehicle_vin = vehicle_vin
    if _configured_charger_type(opts) == "tesla":
        resolved_vehicle_vin = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            vehicle_vin,
        )
        if resolved_vehicle_vin is None:
            _LOGGER.info(
                "%s start blocked: Tesla default loadpoint is not uniquely resolved",
                log_prefix,
            )
            return False
    params = _build_dynamic_charging_params(
        hass,
        domain,
        config_entry,
        opts,
        owner_mode=owner_mode,
        vehicle_vin=resolved_vehicle_vin,
        no_grid_import=no_grid_import,
        allow_ownership_takeover=allow_ownership_takeover,
    )
    charger_type = params.get("charger_type", _configured_charger_type(opts))
    confirm_tesla_start = (
        require_physical_start_confirmation and charger_type == "tesla"
    )
    confirm_generic_start = (
        require_physical_start_confirmation and charger_type == "generic"
    )
    if confirm_tesla_start or confirm_generic_start:
        params["require_physical_start_confirmation"] = True
    loadpoint_id = params.get("vehicle_id") or vehicle_vin
    try:
        from .ev_ownership import can_claim_ev_ownership, record_ev_command

        can_claim, _lease_id, _lease, blocked_reason = can_claim_ev_ownership(
            hass,
            config_entry,
            loadpoint_id,
            owner_mode=owner_mode,
            allow_takeover=allow_ownership_takeover,
        )
        if not can_claim:
            record_ev_command(
                hass,
                config_entry,
                loadpoint_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=blocked_reason,
            )
            _LOGGER.info(
                "%s start blocked for %s: %s",
                log_prefix,
                loadpoint_id,
                blocked_reason,
            )
            return False
    except Exception as err:
        _LOGGER.debug("EV ownership start guard failed for %s: %s", loadpoint_id, err)
        return False

    if (
        charger_type == "zaptec"
        and cooldown_state is not None
        and time.time() < getattr(cooldown_state, "start_cooldown_until", 0.0)
    ):
        remaining = getattr(cooldown_state, "start_cooldown_until", 0.0) - time.time()
        _LOGGER.debug("Zaptec start in cooldown (%.0fs remaining)", remaining)
        return False

    if (
        confirm_tesla_start
        and cooldown_state is not None
        and time.time() < getattr(cooldown_state, "start_cooldown_until", 0.0)
    ):
        remaining = getattr(cooldown_state, "start_cooldown_until", 0.0) - time.time()
        _LOGGER.debug("Tesla physical start retry in cooldown (%.0fs remaining)", remaining)
        return False

    from .actions import _action_start_ev_charging_dynamic

    try:
        success = await _action_start_ev_charging_dynamic(
            hass,
            config_entry,
            params,
            context=None,
        )
        if charger_type == "zaptec" and cooldown_state is not None:
            if success:
                cooldown_state.consecutive_start_failures = 0
                cooldown_state.start_cooldown_until = 0.0
                cooldown_state.start_retry_reason = ""
                cooldown_state.start_pending = bool(params.get("_zaptec_pending_start"))
                cooldown_state.start_requested_at = time.monotonic()
                cooldown_state.stop_pending = False
                cooldown_state.stop_requested_at = 0.0
                cooldown_state.zaptec_owned = True
                if hasattr(cooldown_state, "managed_by_powersync"):
                    cooldown_state.managed_by_powersync = False
            else:
                _record_zaptec_command_failure(cooldown_state, "start")
        if success and confirm_tesla_start and cooldown_state is not None:
            cooldown_state.consecutive_start_failures = 0
            cooldown_state.start_cooldown_until = 0.0
            cooldown_state.start_retry_reason = ""
        elif not success and confirm_tesla_start and cooldown_state is not None:
            cooldown_state.consecutive_start_failures += 1
            cooldown_state.start_retry_reason = (
                "Tesla charging control was not established"
            )
            retry_delay = min(
                PRICE_LEVEL_START_RETRY_BASE_SECONDS
                * (
                    2
                    ** min(
                        5,
                        max(0, cooldown_state.consecutive_start_failures - 1),
                    )
                ),
                PRICE_LEVEL_START_RETRY_MAX_SECONDS,
            )
            cooldown_state.start_cooldown_until = time.time() + retry_delay
            _LOGGER.warning(
                "%s: Tesla charging control was not established; retrying in %ds",
                log_prefix,
                retry_delay,
            )
        return success
    except Exception as err:
        if confirm_tesla_start and cooldown_state is not None:
            cooldown_state.consecutive_start_failures += 1
            cooldown_state.start_retry_reason = (
                "Tesla charging control was not established"
            )
            retry_delay = min(
                PRICE_LEVEL_START_RETRY_BASE_SECONDS
                * (
                    2
                    ** min(
                        5,
                        max(0, cooldown_state.consecutive_start_failures - 1),
                    )
                ),
                PRICE_LEVEL_START_RETRY_MAX_SECONDS,
            )
            cooldown_state.start_cooldown_until = time.time() + retry_delay
        if charger_type == "zaptec" and cooldown_state is not None:
            _record_zaptec_command_failure(cooldown_state, "start")
        _LOGGER.error("%s: Error starting: %s", log_prefix, err)
        return False


def _record_zaptec_command_failure(state: Any, command: str) -> None:
    """Apply the same bounded backoff to rejected and raised action results."""
    failures_key = f"consecutive_{command}_failures"
    failures = getattr(state, failures_key, 0) + 1
    setattr(state, failures_key, failures)
    if failures >= 3:
        setattr(state, f"{command}_cooldown_until", time.time() + 300)
        _LOGGER.warning("Zaptec %s failed %d times, cooling down 5min", command, failures)


async def _stop_coordinated_charging(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    *,
    expected_owner_mode: str,
    reason: str,
    vehicle_vin: Optional[str] = None,
    command: str = "stop",
    stop_untracked: bool = False,
    zaptec_pending_start: bool = False,
    cooldown_state: Optional[Any] = None,
    log_prefix: str = "EV charging",
    outcome: Optional[Dict[str, Any]] = None,
) -> bool:
    """Stop charging through the configured dynamic charger action.

    ``outcome["no_target"]`` is set when no car could be identified to stop.
    """
    opts = {**config_entry.data, **config_entry.options}
    params = _build_dynamic_stop_params(
        hass,
        domain,
        config_entry,
        opts,
        vehicle_vin=vehicle_vin,
        stop_untracked=stop_untracked,
        reason=reason,
    )
    params["owner_mode"] = expected_owner_mode
    if zaptec_pending_start:
        params["_zaptec_pending_start"] = True
    charger_type = params.get("charger_type", _configured_charger_type(opts))
    loadpoint_id = params.get("vehicle_id") or params.get("vehicle_vin")
    if charger_type == "zaptec":
        if cooldown_state is not None and time.time() < getattr(cooldown_state, "stop_cooldown_until", 0.0):
            remaining = getattr(cooldown_state, "stop_cooldown_until", 0.0) - time.time()
            _LOGGER.debug("Zaptec stop in cooldown (%.0fs remaining)", remaining)
            return False

    refused_after_wait: list[bool] = []

    def _ownership_allows_stop() -> bool:
        return _can_stop_loadpoint_for_mode(
            hass,
            config_entry,
            loadpoint_id,
            expected_owner_mode=expected_owner_mode,
            command=command,
            allow_unowned=stop_untracked,
            allow_no_owner=not stop_untracked,
        )

    def _ownership_still_allows_stop() -> bool:
        allowed = _ownership_allows_stop()
        if not allowed:
            refused_after_wait.append(True)
        return allowed

    if not _ownership_allows_stop():
        return False
    # The stop waits for the EV control lock, which a Boost start holds while
    # it claims the car. Check again once the lock is held: live 2026-12-05 a
    # Smart Schedule stop passed this check before a Boost claimed W3RT1E,
    # then ran after it and ended the Boost three seconds after it started.
    params["_ownership_recheck"] = _ownership_still_allows_stop
    if outcome is not None:
        params["_stop_outcome"] = outcome

    from .actions import _action_stop_ev_charging_dynamic

    try:
        success = await _action_stop_ev_charging_dynamic(hass, config_entry, params)
        if refused_after_wait:
            # Nothing was sent: another mode owns the loadpoint now.
            return False
        if charger_type == "zaptec" and cooldown_state is not None:
            if success:
                cooldown_state.consecutive_stop_failures = 0
                cooldown_state.stop_cooldown_until = 0.0
                if hasattr(cooldown_state, "managed_by_powersync"):
                    cooldown_state.managed_by_powersync = True
            else:
                _record_zaptec_command_failure(cooldown_state, "stop")
        return success
    except Exception as err:
        if charger_type == "zaptec" and cooldown_state is not None:
            _record_zaptec_command_failure(cooldown_state, "stop")
        _LOGGER.error("%s: Error stopping: %s", log_prefix, err)
        return False


def _get_vehicle_charger_params(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None,
) -> dict:
    """Get per-vehicle charger params from vehicle_charging_configs or AutoScheduleSettings.

    Looks up charger settings (min/max amps, voltage, phases) for a specific vehicle,
    falling back to the first available config or defaults.

    Priority: vehicle_charging_configs (source of truth from app) > AutoScheduleSettings > defaults
    """
    defaults = {"min_charge_amps": 5, "max_charge_amps": 32, "voltage": 230, "phases": 1}

    # Try vehicle_charging_configs first (source of truth — app writes charger params here)
    selection_ambiguous = False
    try:
        entry_data = hass.data.get(domain, {}).get(config_entry.entry_id, {})
        store = entry_data.get("automation_store")
        if store:
            stored_data = getattr(store, '_data', {}) or {}
            configs = _safe_vehicle_charging_configs(
                config_entry,
                stored_data.get("vehicle_charging_configs", []),
                hass,
            )
            selected_config = _effective_vehicle_charging_config(
                configs,
                stored_data,
                vehicle_vin,
            )
            if selected_config is not None:
                configs = [selected_config]
            elif _ambiguous_vehicle_profile_selection(
                configs,
                stored_data,
                vehicle_vin,
            ):
                selection_ambiguous = True
                configs = []
            for vc in configs:
                if vehicle_vin and _vehicle_config_matches(vehicle_vin, vc.get("vehicle_id")):
                    params = {
                        "_configured_vehicle_id": vc.get("vehicle_id"),
                        "min_charge_amps": _vehicle_config_value(
                            vc, "min_charge_amps", "min_amps", 5
                        ),
                        "max_charge_amps": _vehicle_config_value(
                            vc, "max_charge_amps", "max_amps", 32
                        ),
                        "voltage": vc.get("voltage", 230),
                        "phases": vc.get("phases", 1),
                    }
                    for key in (
                        "charger_type",
                        "charger_switch_entity",
                        "charger_amps_entity",
                        "charger_status_entity",
                        "charger_power_entity",
                        "ocpp_charger_id",
                        "sigenergy_charger_host",
                        "sigenergy_charger_port",
                        "sigenergy_charger_slave_id",
                        "sigenergy_charger_type",
                        "sigenergy_charger_charge_power_limit_entity",
                        "sigenergy_charger_discharge_power_limit_entity",
                        "pre_charge_wake_entity",
                        "pre_charge_wake_duration_seconds",
                        "pre_charge_wake_on_service",
                        "pre_charge_wake_off_service",
                        "pre_charge_wake_on_service_data",
                        "pre_charge_wake_off_service_data",
                    ):
                        if vc.get(key) is not None:
                            params[key] = vc.get(key)
                    return params
            # No VIN match — use first config
            if configs:
                vc = configs[0]
                params = {
                    "_configured_vehicle_id": vc.get("vehicle_id"),
                    "min_charge_amps": _vehicle_config_value(
                        vc, "min_charge_amps", "min_amps", 5
                    ),
                    "max_charge_amps": _vehicle_config_value(
                        vc, "max_charge_amps", "max_amps", 32
                    ),
                    "voltage": vc.get("voltage", 230),
                    "phases": vc.get("phases", 1),
                }
                for key in (
                    "charger_type",
                    "charger_switch_entity",
                    "charger_amps_entity",
                    "charger_status_entity",
                    "charger_power_entity",
                    "ocpp_charger_id",
                    "sigenergy_charger_host",
                    "sigenergy_charger_port",
                    "sigenergy_charger_slave_id",
                    "sigenergy_charger_type",
                    "sigenergy_charger_charge_power_limit_entity",
                    "sigenergy_charger_discharge_power_limit_entity",
                    "pre_charge_wake_entity",
                    "pre_charge_wake_duration_seconds",
                    "pre_charge_wake_on_service",
                    "pre_charge_wake_off_service",
                    "pre_charge_wake_on_service_data",
                    "pre_charge_wake_off_service_data",
                ):
                    if vc.get(key) is not None:
                        params[key] = vc.get(key)
                return params
    except Exception:
        pass

    # Fallback: try AutoScheduleSettings
    try:
        exec_instance = get_auto_schedule_executor()
        if exec_instance:
            if vehicle_vin and not selection_ambiguous:
                for vid, settings in exec_instance._settings.items():
                    if _vehicle_config_matches(vehicle_vin, vid):
                        return {
                            "_configured_vehicle_id": vid,
                            "min_charge_amps": settings.min_charge_amps,
                            "max_charge_amps": settings.max_charge_amps,
                            "voltage": settings.voltage,
                            "phases": settings.phases,
                            "charger_type": settings.charger_type,
                            "charger_switch_entity": settings.charger_switch_entity,
                            "charger_amps_entity": settings.charger_amps_entity,
                            "charger_status_entity": settings.charger_status_entity,
                            "ocpp_charger_id": settings.ocpp_charger_id,
                            "pre_charge_wake_entity": settings.pre_charge_wake_entity,
                            "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
                            "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
                            "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
                            "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
                            "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
                        }
            # No VIN match — use first available settings only for legacy or
            # unambiguous loadpoints. A shared charger without a selection
            # must not inherit one profile's schedule or limits.
            if not selection_ambiguous:
                for vid, settings in exec_instance._settings.items():
                    return {
                    "_configured_vehicle_id": vid,
                    "min_charge_amps": settings.min_charge_amps,
                    "max_charge_amps": settings.max_charge_amps,
                    "voltage": settings.voltage,
                    "phases": settings.phases,
                    "charger_type": settings.charger_type,
                    "charger_switch_entity": settings.charger_switch_entity,
                    "charger_amps_entity": settings.charger_amps_entity,
                    "charger_status_entity": settings.charger_status_entity,
                    "ocpp_charger_id": settings.ocpp_charger_id,
                    "pre_charge_wake_entity": settings.pre_charge_wake_entity,
                    "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
                    "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
                    "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
                    "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
                    "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
                    }
    except Exception:
        pass

    return defaults


def _effective_vehicle_charging_config(
    configs: list[Mapping[str, Any]],
    stored_data: Mapping[str, Any],
    vehicle_id: Any,
) -> Mapping[str, Any] | None:
    """Return the selected profile for a logical or physical loadpoint."""
    try:
        from .ev_loadpoint_profiles import effective_profile_for_id

        return effective_profile_for_id(configs, stored_data, vehicle_id)
    except Exception:
        return None


def _ambiguous_vehicle_profile_selection(
    configs: list[Mapping[str, Any]],
    stored_data: Mapping[str, Any],
    vehicle_id: Any,
) -> bool:
    """Return true when a shared loadpoint lacks one effective profile."""
    try:
        from .ev_loadpoint_profiles import (
            effective_profile_for_id,
            profile_loadpoint_id,
            profiles_for_loadpoint,
        )

        loadpoint_id = profile_loadpoint_id(configs, vehicle_id)
        if loadpoint_id is None:
            # An anonymous or legacy alias cannot safely choose among more
            # than one stored profile, even when its physical key is custom.
            return len(configs) > 1
        candidates = profiles_for_loadpoint(configs, loadpoint_id)
        return len(candidates) > 1 and effective_profile_for_id(
            configs,
            stored_data,
            vehicle_id,
        ) is None
    except Exception:
        return False


def _get_optimizer_battery_params(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    *,
    include_target: bool = False,
) -> dict:
    """Get battery charge/discharge specs from the optimizer coordinator.

    Returns battery capability params derived from the optimizer's auto-detected
    or manually-configured battery specs.
    Falls back to empty dict if the optimizer isn't available.
    """
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        opt_coordinator = entry_data.get("optimization_coordinator")
        if opt_coordinator and hasattr(opt_coordinator, '_config'):
            max_charge_kw = opt_coordinator._config.max_charge_w / 1000.0
            max_discharge_kw = opt_coordinator._config.max_discharge_w / 1000.0
            params = {}
            if max_charge_kw > 0 and max_discharge_kw > 0:
                params = {
                    "max_inverter_kw": max_discharge_kw,
                    "max_battery_charge_rate_kw": max_charge_kw,
                }
                if include_target:
                    params["target_battery_charge_kw"] = max_charge_kw
            return params
    except Exception:
        pass

    return {}


def _generic_charger_charge_state(
    hass: "HomeAssistant", params: Mapping[str, Any],
) -> bool | None:
    """Read fresh charging/stopped evidence without treating missing data as stopped."""
    from .ocpp_status import normalize_ocpp_status

    stopped = False
    for key in ("charger_status_entity", "charger_power_entity"):
        entity_id = params.get(key)
        entity = hass.states.get(entity_id) if entity_id else None
        if entity is None or not is_current_ev_power_observation(
            getattr(entity, "last_reported", None)
            or getattr(entity, "last_updated", None)
            or getattr(entity, "last_changed", None)
        ):
            continue
        if key == "charger_status_entity":
            status = normalize_ocpp_status(entity.state)
            if status == "charging":
                return True
            if status in {
                "connected", "complete", "completed", "finishing", "stopped",
                "suspendedev", "suspendedevse", "available", "disconnected", "idle",
            }:
                stopped = True
        else:
            power_w = _state_power_w(entity)
            if power_w is not None and math.isfinite(power_w) and power_w >= 0:
                if power_w > 50:
                    return True
                stopped = True
    return False if stopped else None


def _has_current_disconnected_sigenergy_evac(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
) -> bool:
    """Require fresh, explicit EVAC disconnection before releasing a battery hold."""
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    observed = entry_data.get("observed_sigenergy_charger_state")
    if not is_current_ev_power_observation(
        entry_data.get("observed_sigenergy_charger_state_at")
    ):
        return False
    return _is_disconnected_sigenergy_evac(observed)


def _is_disconnected_sigenergy_evac(observed: Any) -> bool:
    """Require explicit EVAC disconnection with no contradictory power or status."""
    try:
        power_kw = float(getattr(observed, "power_kw", None))
    except (TypeError, ValueError):
        return False
    return (
        getattr(observed, "charger_type", None) == "evac"
        and getattr(observed, "status", None) == "a1_a2"
        and getattr(observed, "is_connected", None) is False
        and getattr(observed, "is_charging", None) is False
        and getattr(observed, "is_discharging", None) is False
        and math.isfinite(power_kw)
        and abs(power_kw) <= 0.05
    )


def _has_current_non_tesla_charge(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    loadpoint_id: str,
) -> bool:
    """Return true only for fresh, backend-specific non-Tesla charge evidence."""
    from .ocpp_status import OCPP_POWER_SUFFIXES, normalize_ocpp_status

    opts = {**config_entry.data, **config_entry.options}
    params = _build_dynamic_stop_params(
        hass,
        DOMAIN,
        config_entry,
        opts,
        vehicle_vin=loadpoint_id,
    )
    charger_type = params.get("charger_type")
    if charger_type == "sigenergy":
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        observed = entry_data.get("observed_sigenergy_charger_state")
        observed_at = entry_data.get("observed_sigenergy_charger_state_at")
        if not is_current_ev_power_observation(observed_at):
            return False
        try:
            power_kw = float(getattr(observed, "power_kw", 0.0) or 0.0)
        except (TypeError, ValueError):
            power_kw = 0.0
        return bool(getattr(observed, "is_charging", False) or power_kw > 0.05)

    if charger_type == "zaptec":
        from ..zaptec_state import cached_zaptec_charge_state
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        return cached_zaptec_charge_state(entry_data, now=time.monotonic()) is True

    if charger_type == "generic":
        return _generic_charger_charge_state(hass, params) is True
    elif charger_type == "ocpp":
        prefix = params.get("ocpp_charger_id")
        if not prefix:
            return False
        status_ids = [f"sensor.{prefix}_status_connector", f"sensor.{prefix}_status"]
        power_ids = [f"sensor.{prefix}{suffix}" for suffix in OCPP_POWER_SUFFIXES]
    else:
        return False

    for entity_id in status_ids + power_ids:
        entity = hass.states.get(entity_id) if entity_id else None
        if entity is None or not is_current_ev_power_observation(
            getattr(entity, "last_reported", None)
            or getattr(entity, "last_updated", None)
            or getattr(entity, "last_changed", None)
        ):
            continue
        if entity_id in status_ids:
            if normalize_ocpp_status(entity.state) == "charging":
                return True
        else:
            power_w = _state_power_w(entity)
            if power_w is not None and math.isfinite(power_w) and power_w > 50:
                return True
    return False


def _hold_running_charge_through_gap(state, key: str, what: str) -> bool:
    """Phase 2: keep a running charge through a short data gap.

    Returns True while ``state`` is charging and ``key`` has been missing
    for less than the grace period; the caller then keeps the session as
    it is. A clock that is not charging, or has run out, returns False so
    the caller's normal stop or wait applies.
    """
    if not state.is_charging:
        missing_data_grace_expired(state.missing_data, key, missing=False)
        return False
    if missing_data_grace_expired(state.missing_data, key, missing=True):
        return False
    minutes = missing_data_grace_minutes_left(state.missing_data, key)
    reason = f"{what}; continuing for up to {minutes} min while it returns"
    if not state.last_decision_reason.startswith(f"{what}; continuing"):
        _LOGGER.info("Auto-schedule: %s", reason)
    state.last_decision = "charging"
    state.last_decision_reason = reason
    return True


_PRICE_LEVEL_NO_PRICE = "No price data available"
# Planner refusals that only mean "a price is missing", and their grace clock.
_PLANNER_MISSING_PRICE_REASONS = {
    "Current retail price unavailable": "grid_price",
    "Export price unavailable; automatic solar charging paused": "export_price",
}


def _price_level_ride_out_price_gap(state: PriceLevelChargingState, decision):
    """Phase 2: keep a running Price-Level charge through a short price gap.

    Only the missing-price refusal is softened, only while this vehicle is
    already charging, and only for the grace period. Starts still wait.
    """
    price_gap = not decision.should_charge and decision.reason == _PRICE_LEVEL_NO_PRICE
    if not price_gap or not state.is_charging:
        missing_data_grace_expired(state.missing_data, "price", missing=False)
        return decision
    if missing_data_grace_expired(state.missing_data, "price", missing=True):
        return decision
    minutes = missing_data_grace_minutes_left(state.missing_data, "price")
    reason = f"{_PRICE_LEVEL_NO_PRICE}; continuing for up to {minutes} min while it returns"
    if not state.last_decision_reason.startswith(f"{_PRICE_LEVEL_NO_PRICE}; continuing"):
        _LOGGER.info("Price-level charging: %s", reason)
    return replace(decision, should_charge=True, reason=reason, mode=state.charging_mode or decision.mode)


class PriceLevelChargingExecutor:
    """
    Executes price-level charging based on current price thresholds.

    Two modes:
    - Recovery: Below recovery_soc, charge when price <= recovery_price_cents
    - Opportunity: Above recovery_soc, charge when price <= opportunity_price_cents
    """

    def __init__(
        self,
        hass: "HomeAssistant",
        config_entry: "ConfigEntry",
    ):
        from ..const import DOMAIN
        self.hass = hass
        self.config_entry = config_entry
        self._domain = DOMAIN
        self._state = PriceLevelChargingState()  # Legacy single-vehicle state
        self._vehicle_states: Dict[str, PriceLevelChargingState] = {}  # Per-VIN state tracking
        self._preserve_home_battery_active = False
        # Site reading for the current evaluation, set by the coordinator.
        # Set by the coordinator for one evaluation: Scheduled wants to charge
        # now, so a charge nobody owns is Scheduled's to take, not ours to stop.
        self.scheduled_wants_charge = False
        self.live_status: dict = {}

    def _try_solar_handover(self, vehicle_vin: str) -> bool:
        """Offer the charge, but never let a failed check hold back the Stop."""
        try:
            return self._offer_solar_handover(vehicle_vin)
        except Exception as err:
            _LOGGER.warning(
                "Price-level charging: could not check Solar Surplus handover: %s", err,
            )
            return False

    def _offer_solar_handover(self, vehicle_vin: str) -> bool:
        """Offer a running Tesla charge to Solar Surplus instead of stopping it.

        Only when the price alone ended the session and there is enough spare
        solar to keep the car at its minimum current. Solar Surplus runs right
        after this evaluation; an offer it does not take is stopped next time.
        """
        from ..solar_surplus_config import (
            get_solar_surplus_min_battery_soc,
            normalize_solar_surplus_config,
        )
        from .actions import _calculate_solar_surplus, _dynamic_ev_state
        from .ev_ownership import owner_family

        runtime = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        stored = getattr(runtime.get("automation_store"), "_data", {}) or {}
        config = normalize_solar_surplus_config(stored.get("solar_surplus_config", {}))
        session = _dynamic_ev_state.get(self.config_entry.entry_id, {}).get(vehicle_vin) or {}
        params = session.get("params") or {}
        live = self.live_status
        if (
            not config.get("enabled", False)
            or not live
            or live.get("grid_power") is None
            or not session.get("active")
            or params.get("charger_type", "tesla") != "tesla"
            or owner_family(params.get("owner_mode")) != "price_level"
        ):
            return False
        battery_soc = live.get("battery_soc")
        if battery_soc is None or battery_soc < get_solar_surplus_min_battery_soc(config):
            return False
        kw_per_amp = (
            float(params.get("voltage") or 240) * float(params.get("phases") or 1) / 1000
        )
        ev_kw = float(live.get("ev_power") or 0) / 1000
        if ev_kw <= 0.05:
            ev_kw = float(session.get("current_amps") or 0) * kw_per_amp
        minimum_kw = max(1.0, float(params.get("min_charge_amps") or 5)) * kw_per_amp
        # Solar itself must cover the minimum, so an overstated car draw at
        # night can never look like spare solar.
        if (
            float(live.get("solar_power") or 0) / 1000 < minimum_kw
            or _calculate_solar_surplus(live, ev_kw, config, self.hass) < minimum_kw
        ):
            return False
        runtime.setdefault("price_level_solar_handover", set()).add(vehicle_vin)
        return True

    def _get_settings(self) -> dict:
        """Get price-level charging settings from store."""
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        store = entry_data.get("automation_store")

        stored = (getattr(store, "_data", None) or {}).get("price_level_charging")
        return charging_mode_settings("price_level_charging", stored)

    async def _get_home_battery_soc(self) -> Optional[float]:
        """Get home battery (Powerwall/Sigenergy/Sungrow) state of charge.

        Returns the battery percentage from the active battery coordinator or
        other sources.
        """
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})

        def _valid_soc(value: Any) -> Optional[float]:
            if isinstance(value, bool):
                return None
            try:
                soc = float(value)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(soc) or not 0 <= soc <= 100:
                return None
            return soc

        # The active coordinator is the source already selected by setup for
        # the configured battery topology (including native Sigenergy Modbus).
        # Keep Tesla as the legacy fallback for entries created before that
        # active-coordinator key was stored.
        for coordinator_key in ("battery_energy_coordinator", "tesla_coordinator"):
            coordinator = entry_data.get(coordinator_key)
            data = getattr(coordinator, "data", None) if coordinator else None
            if not isinstance(data, Mapping):
                continue
            battery_level = _valid_soc(data.get("battery_level"))
            if battery_level is not None:
                return battery_level

        # Fallback: Try to find battery level from common entity patterns
        entity_patterns = [
            "sensor.powerwall_charge",
            "sensor.powerwall_battery_remaining",
            "sensor.sigenergy_battery_soc",
            "sensor.sungrow_battery_soc",
        ]

        for pattern in entity_patterns:
            # Check for entities matching the pattern
            for entity_id in self.hass.states.async_entity_ids("sensor"):
                if pattern.replace("*", "") in entity_id.lower() or entity_id == pattern:
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unknown", "unavailable"):
                        battery_level = _valid_soc(state.state)
                        if battery_level is not None:
                            return battery_level

        return None

    async def _get_ev_soc(self, vehicle_vin: Optional[str] = None) -> Optional[float]:
        """Get EV's current state of charge from HA entities.

        Searches for battery level sensors from various Tesla integrations:
        - Teslemetry (sensor.*_battery_level)
        - Tesla Custom Integration
        - Tesla BLE

        Args:
            vehicle_vin: Optional VIN to check specific vehicle. If None, returns
                         SoC of first vehicle found (backward compatible).
        """
        from ..const import (
            CONF_GENERIC_CHARGER_ENABLED,
        )
        from .generic_charger_soc import resolve_generic_charger_soc
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        entry = getattr(self, "config_entry", None)
        opts = {**entry.data, **entry.options} if entry else {}
        if str(vehicle_vin or "").startswith("ocpp_") or (
            vehicle_vin in (None, "_default", "ev")
            and _configured_charger_type(opts) == "ocpp"
        ):
            from .generic_charger_soc import resolve_ocpp_charger_soc
            return resolve_ocpp_charger_soc(self.hass, entry, vehicle_vin) if entry else None
        sigenergy_soc = _sigenergy_charger_soc(self.hass, entry, vehicle_vin)
        if sigenergy_soc is not None:
            return sigenergy_soc

        config_entries = getattr(self.hass, "config_entries", None)
        if vehicle_vin in (None, "_default", "generic_ev", "ev") and config_entries:
            for entry in config_entries.async_entries(self._domain):
                opts = {**entry.data, **entry.options}
                if not opts.get(CONF_GENERIC_CHARGER_ENABLED):
                    continue
                generic_soc = resolve_generic_charger_soc(self.hass, opts)
                from .shared_generic_charger import context_for_options
                if context_for_options(self.hass, opts) is not None:
                    return int(generic_soc) if generic_soc is not None else None
                if generic_soc is not None:
                    return int(generic_soc)
                break

        # ESPHome Tesla BLE bridges are not Tesla-domain devices in Home
        # Assistant's registry, so a BLE vehicle id must be resolved directly
        # to its configured charge-level entity before the registry searches.
        if vehicle_vin and vehicle_vin.startswith("ble_"):
            ble_prefix = vehicle_vin[4:]
            ble_state = get_tesla_ble_battery_state(self.hass, ble_prefix)
            if ble_state and ble_state.state not in (
                "unavailable",
                "unknown",
                "None",
                None,
            ):
                try:
                    level = float(ble_state.state)
                    if 0 <= level <= 100:
                        _LOGGER.debug(
                            "Found Tesla BLE battery level from compatibility entity: %s%%",
                            level,
                        )
                        return int(level)
                except (ValueError, TypeError):
                    pass

        # Method 1: Check tesla_vehicles in entry_data (legacy)
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        tesla_vehicles = entry_data.get("tesla_vehicles", [])

        for vehicle in tesla_vehicles:
            # If VIN specified, only return matching vehicle's battery level
            if vehicle_vin is not None:
                if vehicle.get("vin") == vehicle_vin:
                    battery_level = vehicle.get("battery_level")
                    if battery_level is not None:
                        return int(battery_level)
            else:
                battery_level = vehicle.get("battery_level")
                if battery_level is not None:
                    return int(battery_level)

        # Method 2: Search HA entity registry for EV battery sensors
        try:
            entity_reg = er.async_get(self.hass)
            device_reg = dr.async_get(self.hass)

            # Find Tesla devices (with VIN mapping)
            tesla_device_map: Dict[str, str] = {}  # device_id -> VIN
            for device in iter_device_entries(device_reg):
                # Check various Tesla integration identifiers.
                # Bluetooth cars are not matched here: ESPHome bridges
                # register under `esphome` with no VIN, and ha-tesla-ble
                # (domain `tesla_ble`) is read below through its own module.
                for identifier in device.identifiers:
                    if len(identifier) >= 2:
                        domain = identifier[0]
                        id_str = str(identifier[1])
                        if domain in TESLA_INTEGRATIONS:
                            # Only a 17-char VIN identifies a vehicle. The
                            # Powerwall and the Wall Connectors register under
                            # these same integrations with non-VIN identifiers;
                            # they used to be mapped in with an empty VIN,
                            # which then read as "matches every vehicle" below
                            # and let the home battery's state of charge be
                            # returned as a car's SoC.
                            if len(id_str) == 17 and not id_str.isdigit():
                                tesla_device_map[device.id] = id_str
                            break

            # Search for battery level sensors
            for entity in entity_reg.entities.values():
                if entity.device_id not in tesla_device_map:
                    continue

                # If specific VIN requested, skip other vehicles
                device_vin = tesla_device_map.get(entity.device_id, "")
                if vehicle_vin is not None and device_vin != vehicle_vin:
                    continue

                entity_id = entity.entity_id
                entity_id_lower = entity_id.lower()

                # Match battery level sensors
                if entity_id.startswith("sensor.") and any(
                    x in entity_id_lower for x in ["battery_level", "charge_level", "battery"]
                ):
                    # Skip power sensors
                    if "power" in entity_id_lower or "range" in entity_id_lower:
                        continue

                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unavailable", "unknown", "None", None):
                        try:
                            level = float(state.state)
                            if 0 <= level <= 100:
                                _LOGGER.debug(f"Found EV battery level from {entity_id} (VIN: {device_vin}): {level}%")
                                return int(level)
                        except (ValueError, TypeError):
                            continue

        except Exception as e:
            _LOGGER.debug(f"Error searching for EV battery sensor: {e}")

        # The exact VIN's paired BLE bridge, after its native readings.
        try:
            paired_soc = _paired_ble_vehicle_soc(
                self.hass, getattr(self, "config_entry", None), vehicle_vin
            )
        except Exception as e:
            _LOGGER.debug(f"Error reading paired Tesla BLE battery level: {e}")
            paired_soc = None
        if paired_soc is not None:
            _LOGGER.debug("Found EV battery level from paired Tesla BLE bridge: %s%%", paired_soc)
            return int(paired_soc)

        from ..ha_tesla_ble import battery_level

        level = battery_level(self.hass, getattr(self, "config_entry", None), vehicle_vin)
        if level is not None:
            return int(level)

        # Method 3: Search known EV integration platforms for battery sensors
        # Uses entity registry platform field to only match real EV integrations
        EV_PLATFORMS = ("byd_vehicle", "kia_uvo", "hyundai_kia_connect", "bmw_connected_drive",
                        "volkswagencarnet", "mbapi2020", "polestar", "rivian", "myskoda")
        EV_BATTERY_KEYS = ("_elec_percent", "_battery_level", "_charge_level", "_soc", "_battery")
        try:
            for entity in entity_reg.entities.values():
                if entity.platform not in EV_PLATFORMS:
                    continue
                if not entity.entity_id.startswith("sensor."):
                    continue
                entity_lower = entity.entity_id.lower()
                if not any(k in entity_lower for k in EV_BATTERY_KEYS):
                    continue
                # Skip power/range sensors
                if "power" in entity_lower or "range" in entity_lower:
                    continue
                state = self.hass.states.get(entity.entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    try:
                        level = float(state.state)
                        if 0 <= level <= 100:
                            _LOGGER.debug(f"Found EV battery level from {entity.platform} sensor {entity.entity_id}: {level}%")
                            return int(level)
                    except (ValueError, TypeError):
                        continue
        except Exception as e:
            _LOGGER.debug(f"Error in EV platform battery sensor search: {e}")

        _LOGGER.warning(f"Could not find EV battery level from any source (VIN: {vehicle_vin})")
        return None

    def _is_grid_charging_blocked_now(self) -> bool:
        """Return True if grid charging is blocked right now due to demand window.

        Honors the user's CONF_DEMAND_ALLOW_GRID_CHARGING override. Price-level
        charging is always grid-sourced, so this gates the entire decision path.
        """
        from ..const import CONF_DEMAND_ALLOW_GRID_CHARGING
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        dc_coord = entry_data.get("demand_charge_coordinator")
        if not dc_coord or not dc_coord.enabled:
            return False
        allow_override = self.config_entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING,
            self.config_entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
        )
        if allow_override:
            return False
        try:
            return dc_coord._is_in_peak_period(dt_util.now())
        except Exception:
            return False

    def is_grid_charging_blocked_at(self, when: datetime) -> bool:
        """Return whether Price-Level grid charging is blocked in a future slot."""
        from ..const import CONF_DEMAND_ALLOW_GRID_CHARGING

        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id, {}
        )
        dc_coord = entry_data.get("demand_charge_coordinator")
        if not dc_coord or not dc_coord.enabled:
            return False
        allow_override = self.config_entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING,
            self.config_entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
        )
        if allow_override:
            return False
        try:
            return bool(dc_coord._is_in_peak_period(when))
        except Exception:
            return False

    async def collect_projection_snapshots(self) -> list[PriceLevelVehicleSnapshot]:
        """Collect read-only loadpoint facts for the optimiser projection.

        This method deliberately performs no ownership claims or charger actions.
        It reuses the same discovery and identity helpers as live execution.
        """
        from .ev_ownership import (
            get_active_ev_owner_mode,
            manual_stop_hold_reason,
            owner_family,
        )

        opts = {**self.config_entry.data, **self.config_entry.options}
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id, {}
        )
        store = entry_data.get("automation_store")
        stored = getattr(store, "_data", {}) or {}
        raw_configs = _safe_vehicle_charging_configs(
            self.config_entry,
            stored.get("vehicle_charging_configs", []),
            self.hass,
        )
        if _configured_charger_type(opts) == "ocpp" and not opts.get("generic_charger_enabled"):
            # A saved generic profile may outlive switching to OCPP. It is not
            # an active loadpoint and must not suppress OCPP discovery or read
            # another vehicle's SoC. Keep the stored settings intact.
            raw_configs = [config for config in raw_configs
                           if config.get("vehicle_id") != "generic_ev"]

        try:
            discovered = await discover_all_tesla_vehicles(
                self.hass, self.config_entry
            )
        except Exception as err:
            _LOGGER.debug(
                "Price-Level projection vehicle discovery unavailable: %s", err
            )
            discovered = []
        fleet_vins = [
            str(vehicle.get("vin") or "")
            for vehicle in discovered
            if vehicle.get("vin") and not str(vehicle.get("vin")).startswith("ble_")
        ]
        resolved_prefixes = _configured_ble_prefixes(
            self.config_entry, None, hass=self.hass
        )
        try:
            configs = coalesce_paired_vehicle_configs(
                opts,
                raw_configs,
                resolved_prefixes,
            )
        except Exception as err:
            _LOGGER.debug(
                "Price-Level projection identity coalescing unavailable: %s", err
            )
            configs = list(raw_configs)

        # Preserve discovered vehicles even when the user has not opened the
        # per-vehicle charger editor yet. Their charger capability remains
        # unknown, so they can only produce conditional windows.
        for vehicle in discovered:
            vehicle_id = str(vehicle.get("vin") or "")
            if not vehicle_id:
                continue
            physical_id = canonical_tesla_vehicle_id(
                opts,
                vehicle_id,
                fleet_vins,
                resolved_prefixes,
            )
            if any(
                canonical_tesla_vehicle_id(
                    opts,
                    str(config.get("vehicle_id") or ""),
                    fleet_vins,
                    resolved_prefixes,
                )
                == physical_id
                for config in configs
            ):
                continue
            configs.append(
                {
                    "vehicle_id": vehicle_id,
                    "display_name": vehicle.get("name") or vehicle_id,
                    "provider_battery_capacity_kwh": vehicle.get(
                        "provider_battery_capacity_kwh",
                        vehicle.get("battery_capacity_kwh"),
                    ),
                    "vehicle_model": vehicle.get("model"),
                    "vehicle_trim": vehicle.get("trim"),
                    "charger_type": "tesla",
                }
            )

        # Standalone non-Tesla chargers may predate vehicle_charging_configs.
        if not configs:
            charger_type = _configured_charger_type(opts)
            if charger_type != "tesla":
                params = _with_configured_charger_entities(
                    self.hass,
                    {"charger_type": charger_type},
                    opts,
                    charger_type,
                )
                loadpoint_id = _resolve_dynamic_loadpoint_id(
                    charger_type, None, params
                )
                if loadpoint_id:
                    configs.append(
                        {
                            "vehicle_id": loadpoint_id,
                            "display_name": f"{charger_type.title()} charger",
                            "charger_type": charger_type,
                        }
                    )

        try:
            home_battery_soc = await self._get_home_battery_soc()
        except Exception as err:
            _LOGGER.debug(
                "Price-Level projection home-battery observation unavailable: %s",
                err,
            )
            home_battery_soc = None
        force_block_reason = None
        optimizer = entry_data.get("optimization_coordinator")
        if optimizer is not None:
            try:
                force_state = optimizer._get_active_force_state()
                force_block_reason = manual_force_block_reason(force_state)
            except Exception:
                pass

        snapshots: list[PriceLevelVehicleSnapshot] = []
        seen_loadpoints: set[str] = set()
        auto_executor = get_auto_schedule_executor()
        from ..const import CONF_EV_PROVIDER

        for config in configs:
            vehicle_id = str(config.get("vehicle_id") or "").strip()
            if not vehicle_id:
                continue
            loadpoint_id = canonical_tesla_vehicle_id(
                opts,
                vehicle_id,
                fleet_vins,
                resolved_prefixes,
            ) or vehicle_id
            if loadpoint_id in seen_loadpoints:
                continue
            seen_loadpoints.add(loadpoint_id)

            try:
                charger_params = _get_vehicle_charger_params(
                    self.hass,
                    self._domain,
                    self.config_entry,
                    vehicle_id,
                )
            except Exception as err:
                _LOGGER.debug(
                    "Price-Level projection charger config unavailable for %s: %s",
                    obfuscate_log_arg(vehicle_id),
                    err,
                )
                charger_params = {}
            charger_power_known = any(
                config.get(key) is not None
                for key in ("max_charge_amps", "max_amps")
            )
            if not charger_power_known and auto_executor is not None:
                for settings_id, auto_settings in getattr(
                    auto_executor, "_settings", {}
                ).items():
                    if _vehicle_config_matches(vehicle_id, settings_id):
                        charger_power_known = all(
                            float(value) > 0
                            for value in (
                                auto_settings.max_charge_amps,
                                auto_settings.voltage,
                                auto_settings.phases,
                            )
                        )
                        break
            try:
                charger_power_w = (
                    float(charger_params.get("max_charge_amps"))
                    * float(charger_params.get("voltage"))
                    * float(charger_params.get("phases"))
                )
            except (TypeError, ValueError):
                charger_power_w = None

            charger_type = str(
                config.get("charger_type")
                or charger_params.get("charger_type")
                or "tesla"
            )
            anonymous = charger_type in {
                "generic",
                "ocpp",
                "sigenergy",
                "zaptec",
            } and not (
                len(vehicle_id) == 17
                and vehicle_id.isalnum()
                and not vehicle_id.isdigit()
            )
            from ..tesla_vehicle_capacity import with_detected_identity

            known = with_detected_identity(self.hass, vehicle_id, config)
            try:
                resolved_capacity = resolve_ev_battery_capacity(
                    manual_capacity_kwh=(
                        None if anonymous else config.get("battery_capacity_kwh")
                    ),
                    charger_fallback_capacity_kwh=config.get(
                        "charger_fallback_battery_capacity_kwh",
                        config.get("battery_capacity_kwh") if anonymous else None,
                    ),
                    provider_capacity_kwh=known.get(
                        "provider_battery_capacity_kwh"
                    ),
                    model=known.get("vehicle_model", known.get("model")),
                    trim=known.get("vehicle_trim", known.get("trim")),
                    anonymous_loadpoint=anonymous,
                )
                capacity_source = resolved_capacity.battery_capacity_source
                capacity_kwh = (
                    None
                    if capacity_source == CAPACITY_SOURCE_DEFAULT_ESTIMATE
                    else resolved_capacity.effective_battery_capacity_kwh
                )
            except Exception as err:
                _LOGGER.debug(
                    "Price-Level projection capacity unavailable for %s: %s",
                    obfuscate_log_arg(vehicle_id),
                    err,
                )
                capacity_source = None
                capacity_kwh = None

            try:
                location = await get_ev_location(
                    self.hass, self.config_entry, vehicle_id
                )
            except Exception:
                location = "unknown"
            try:
                plugged_in = await is_ev_plugged_in(
                    self.hass, self.config_entry, vehicle_id
                )
            except Exception:
                plugged_in = None
            try:
                ev_soc = await self._get_ev_soc(vehicle_id)
            except Exception:
                ev_soc = None
            try:
                owner_mode = get_active_ev_owner_mode(
                    self.hass, self.config_entry, loadpoint_id
                )
            except Exception:
                owner_mode = None
            blocked_by = None
            blocking_reason = None
            try:
                hold_reason = manual_stop_hold_reason(
                    self.hass, self.config_entry, loadpoint_id
                )
            except Exception:
                hold_reason = None
            if hold_reason:
                blocked_by = "manual_stop"
                blocking_reason = hold_reason
            elif force_block_reason:
                blocked_by = "force_mode"
                blocking_reason = force_block_reason
            elif owner_mode and owner_family(owner_mode) != "price_level":
                blocked_by = owner_family(owner_mode)
                blocking_reason = f"{owner_mode} currently owns this loadpoint"

            assumptions: list[str] = []
            if location == "unknown":
                assumptions.append("Vehicle must still be at home")
            if plugged_in is not True:
                assumptions.append("Vehicle must still be plugged in")
            if capacity_kwh is None:
                assumptions.append("Usable EV battery capacity is unavailable")
            if not charger_power_known:
                assumptions.append("Configured charger capability is unavailable")

            snapshots.append(
                PriceLevelVehicleSnapshot(
                    vehicle_id=vehicle_id,
                    loadpoint_id=loadpoint_id,
                    display_name=str(
                        config.get("display_name")
                        or next(
                            (
                                vehicle.get("name")
                                for vehicle in discovered
                                if str(vehicle.get("vin") or "") == vehicle_id
                            ),
                            None,
                        )
                        or vehicle_id
                    ),
                    ev_soc_percent=float(ev_soc) if ev_soc is not None else None,
                    location=str(location or "unknown"),
                    plugged_in=bool(plugged_in) if plugged_in is not None else None,
                    home_battery_soc_percent=home_battery_soc,
                    charger_power_w=charger_power_w,
                    charger_power_known=charger_power_known,
                    battery_capacity_kwh=capacity_kwh,
                    battery_capacity_source=capacity_source,
                    provider=str(opts.get(CONF_EV_PROVIDER) or charger_type),
                    observation_quality=(
                        "high"
                        if ev_soc is not None
                        and location == "home"
                        and plugged_in is True
                        else "low"
                    ),
                    options=(
                        ("charger_type", charger_type),
                        ("capacity_source", capacity_source),
                    ),
                    blocked_by=blocked_by,
                    blocking_reason=blocking_reason,
                    assumptions=tuple(dict.fromkeys(assumptions)),
                )
            )
        return snapshots

    def _get_or_create_vehicle_state(self, vehicle_vin: str) -> PriceLevelChargingState:
        """Get or create per-vehicle charging state."""
        if vehicle_vin not in self._vehicle_states:
            self._vehicle_states[vehicle_vin] = PriceLevelChargingState()
        return self._vehicle_states[vehicle_vin]

    def _set_preserve_home_battery_intent(self, reason: str) -> None:
        """Publish price-level EV preserve intent for the optimiser to execute."""
        entry_data = self.hass.data.setdefault(self._domain, {}).setdefault(
            self.config_entry.entry_id,
            {},
        )
        _publish_ev_preserve_state(
            entry_data, active=True,
            source="price_level_charging", reason=reason,
        )
        self._preserve_home_battery_active = True

    def _clear_preserve_home_battery_intent(self, reason: str = "") -> None:
        """Clear price-level EV preserve intent without clearing scheduled intent."""
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") not in (None, "price_level_charging"):
            self._preserve_home_battery_active = False
            return
        scheduled = get_scheduled_charging_executor()
        if scheduled and getattr(scheduled, "_preserve_home_battery_active", False):
            _publish_ev_preserve_state(
                entry_data, active=True,
                source="scheduled_charging", reason=reason,
            )
            self._preserve_home_battery_active = False
            return
        _publish_ev_preserve_state(
            entry_data, active=False,
            source="price_level_charging", reason=reason,
        )
        self._preserve_home_battery_active = False

    def _sync_session_grid_rule(self, vehicle_vin: str) -> None:
        """Apply the current Limit grid import setting to a running session.

        The setting is copied into the session when it starts; without this a
        change made while Price-Level is already charging never takes effect.
        """
        from .actions import _dynamic_ev_state
        from .ev_ownership import get_ev_ownership, owner_family

        loadpoint_id, _lease = get_ev_ownership(
            self.hass, self.config_entry, vehicle_vin,
        )
        sessions = _dynamic_ev_state.get(self.config_entry.entry_id, {})
        session = sessions.get(loadpoint_id) or sessions.get(vehicle_vin) or {}
        params = session.get("params")
        if not (
            session.get("active")
            and params
            and owner_family(params.get("owner_mode")) == "price_level"
        ):
            return
        wanted = bool(self._get_settings().get("no_grid_import", False))
        if bool(params.get("no_grid_import", False)) == wanted:
            return
        if wanted:
            params["no_grid_import"] = True
        else:
            params.pop("no_grid_import", None)
        _LOGGER.info(
            "Price-level charging: applied Limit grid import=%s to the running "
            "session for %s",
            wanted,
            vehicle_vin,
        )

    async def apply_preserve_home_battery(
        self,
        wants_charge: bool,
        reason: str,
    ) -> None:
        """Sync preserve-home-battery mode with the price-level decision."""
        preserve_enabled = self._get_settings().get("preserve_home_battery", False)
        if wants_charge and preserve_enabled:
            self._set_preserve_home_battery_intent(reason)
        else:
            self._clear_preserve_home_battery_intent(reason)

    async def _start_charging(
        self,
        mode: str,
        reason: str,
        vehicle_vin: Optional[str] = None
    ) -> bool:
        """Start EV charging.

        Args:
            mode: Charging mode (e.g., "price_level_recovery")
            reason: Reason for starting charging
            vehicle_vin: Optional VIN for specific vehicle. If None, uses default.
        """
        from .actions import _is_vehicle_charge_complete
        from .ev_ownership import manual_stop_hold_reason

        state = (
            self._get_or_create_vehicle_state(vehicle_vin)
            if vehicle_vin
            else self._state
        )

        if vehicle_vin and await _is_vehicle_charge_complete(self.hass, vehicle_vin):
            state.is_charging = False
            state.charging_mode = ""
            state.last_decision = "waiting"
            state.last_decision_reason = "vehicle reports charge complete"
            await self.apply_preserve_home_battery(False, state.last_decision_reason)
            _LOGGER.info(
                "Price-level charging: start suppressed for %s - vehicle reports charge complete",
                vehicle_vin,
            )
            return False

        hold_reason = manual_stop_hold_reason(
            self.hass,
            self.config_entry,
            vehicle_vin,
        )
        if hold_reason:
            state.is_charging = False
            state.last_decision = "waiting"
            state.last_decision_reason = hold_reason
            await self.apply_preserve_home_battery(False, hold_reason)
            _LOGGER.info(
                "Price-level charging: start suppressed for %s - %s",
                vehicle_vin or "_default",
                hold_reason,
            )
            return False

        retry_already_pending = state.start_cooldown_until > time.time()
        success = await _start_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            owner_mode=mode,
            reason=reason,
            vehicle_vin=vehicle_vin,
            no_grid_import=self._get_settings().get("no_grid_import", False),
            allow_ownership_takeover=True,
            cooldown_state=state,
            require_physical_start_confirmation=True,
            log_prefix="Price-level charging",
        )
        if not success:
            state.is_charging = False
            state.start_pending = False
            state.stop_pending = False
            state.stop_requested_at = 0.0
            state.charging_mode = ""
            state.last_decision = "waiting"
            if state.start_cooldown_until > time.time():
                retry_seconds = max(1, round(state.start_cooldown_until - time.time()))
                retry_reason = state.start_retry_reason or "charger start cooling down"
                state.last_decision_reason = (
                    f"{reason}; {retry_reason}, retrying in {retry_seconds}s"
                )
            else:
                state.last_decision_reason = f"{reason}; start failed"
            await self.apply_preserve_home_battery(False, reason)
            if retry_already_pending:
                _LOGGER.info(
                    "Price-level charging: waiting for physical-start retry - %s",
                    state.last_decision_reason,
                )
            else:
                _LOGGER.warning(f"Price-level charging: Failed to start - {reason}")
            return False

        if vehicle_vin:
            state.is_charging = not state.start_pending
            state.charging_mode = mode
            state.last_decision = "starting" if state.start_pending else "started"
            state.last_decision_reason = reason
            status = self._state_for_api(state, vehicle_vin)
            _LOGGER.info(
                "Price-level charging: %s (%s) for VIN %s - %s",
                "armed" if status["start_pending"] else "Started",
                mode,
                vehicle_vin,
                status["last_decision_reason"],
            )
        else:
            state.is_charging = not state.start_pending
            state.charging_mode = mode
            state.last_decision = "starting" if state.start_pending else "started"
            state.last_decision_reason = reason
            status = self._state_for_api(state, vehicle_vin)
            _LOGGER.info(
                "Price-level charging: %s (%s) - %s",
                "armed" if status["start_pending"] else "Started",
                mode,
                status["last_decision_reason"],
            )
        await self.apply_preserve_home_battery(
            state.is_charging or state.start_pending,
            reason,
        )
        return True

    def _scheduled_may_take(self, loadpoint_id: str, *, tesla: bool = False) -> bool:
        """Whether a charge nobody owns should be left for Scheduled to take.

        A demand window, or a car set to stop outside charges, still stops it.
        """
        if not self.scheduled_wants_charge or self._is_grid_charging_blocked_now():
            return False
        if tesla and _configured_charger_type(
            {**self.config_entry.data, **self.config_entry.options}
        ) != "tesla":
            return False  # Scheduled controls the other charger, not this car.
        return _external_session_policy(
            self.hass, self.config_entry, loadpoint_id, "price_level"
        ) != "abort"

    async def _stop_charging(self, reason: str, vehicle_vin: Optional[str] = None) -> bool:
        """Stop EV charging.

        Args:
            reason: Reason for stopping charging
            vehicle_vin: Optional VIN for specific vehicle. If None, uses default.
        """
        expected_owner_mode = "price_level"
        if vehicle_vin:
            expected_owner_mode = self._get_or_create_vehicle_state(vehicle_vin).charging_mode or "price_level"
        elif self._state.charging_mode:
            expected_owner_mode = self._state.charging_mode

        state = (
            self._get_or_create_vehicle_state(vehicle_vin)
            if vehicle_vin
            else self._state
        )
        pending_start = state.start_pending

        success = await _stop_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            expected_owner_mode=expected_owner_mode,
            reason=reason,
            vehicle_vin=vehicle_vin,
            stop_untracked=True,
            zaptec_pending_start=pending_start,
            cooldown_state=state,
            log_prefix="Price-level charging",
        )
        if not success:
            return False
        if reason == GRID_OUTAGE_REASON and vehicle_vin:
            forget_outage_charge(self.hass, self.config_entry, _outage_charge_ids(
                self.hass, self.config_entry, vehicle_vin,
            ))

        opts = {**self.config_entry.data, **self.config_entry.options}
        is_zaptec = _build_dynamic_stop_params(
            self.hass, self._domain, self.config_entry, opts, vehicle_vin=vehicle_vin,
        ).get("charger_type") == "zaptec"
        state.start_pending = False
        if is_zaptec:
            state.stop_pending = True
            state.stop_requested_at = time.monotonic()
            state.stop_hold_requires_readback = pending_start
            cached_state = (
                self.hass.data.get(self._domain, {})
                .get(self.config_entry.entry_id, {})
                .get("zaptec_cached_state", {})
                or {}
            )
            charger_mode = str(cached_state.get("charger_operation_mode", "")).lower()
            try:
                power_w = float(cached_state.get("total_charge_power_w", 0) or 0)
            except (TypeError, ValueError):
                power_w = 0
            state.is_charging = charger_mode == "charging" or power_w > 50
        else:
            state.stop_pending = False
            state.stop_requested_at = 0.0
            state.is_charging = False
        hold = state.is_charging or state.stop_pending
        if is_zaptec:
            hold = hold and self._zaptec_stop_hold_needed(state)

        if vehicle_vin:
            state.charging_mode = ""
            state.last_decision = "stopping" if state.stop_pending else "stopped"
            state.last_decision_reason = reason
            _LOGGER.info(f"Price-level charging: Stopped for VIN {vehicle_vin} - {reason}")
        else:
            state.charging_mode = ""
            state.last_decision = "stopping" if state.stop_pending else "stopped"
            state.last_decision_reason = reason
            _LOGGER.info(f"Price-level charging: Stopped - {reason}")
        await self.apply_preserve_home_battery(hold, reason)
        return True

    async def get_charging_decision(
        self,
        current_price_cents: Optional[float],
        *,
        is_charging: Optional[bool] = None,
    ) -> Tuple[bool, str, str]:
        """
        Get charging decision without taking action.

        Returns:
            Tuple of (should_charge, reason, mode)
            mode is "price_level_recovery" or "price_level_opportunity"
        """
        settings = self._get_settings()

        _LOGGER.debug(
            f"Price-level charging decision: enabled={settings.get('enabled')}, "
            f"price={_format_price_log_value(current_price_cents)}, recovery_soc={settings.get('recovery_soc')}, "
            f"recovery_price={settings.get('recovery_price_cents')}c, "
            f"opportunity_price={settings.get('opportunity_price_cents')}c"
        )

        # Check if enabled
        if not settings.get("enabled", False):
            self._state.last_decision = "disabled"
            self._state.last_decision_reason = "Price-level charging is disabled"
            return False, "Price-level charging is disabled", ""

        # Block grid charging during demand-charge peak windows.
        # Price-level charging is always grid-sourced. Manual/automation-initiated
        # charging (HA service calls, switch presses) bypasses this path.
        if self._is_grid_charging_blocked_now():
            reason = "In demand peak period - grid charging blocked (toggle 'Allow grid charging during demand windows' to override)"
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = reason
            return False, reason, ""

        # Check if vehicle is at home
        location = await get_ev_location(self.hass, self.config_entry)
        if location not in ("home", "unknown") and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, None, self._state.is_charging, location=location,
        ):
            self._state.last_decision = "away"
            self._state.last_decision_reason = f"Vehicle not at home (location: {location})"
            return False, f"Vehicle not at home ({location})", ""

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry)
        if not plugged_in and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, None, self._state.is_charging,
        ):
            self._state.last_decision = "unplugged"
            self._state.last_decision_reason = "Vehicle not plugged in"
            return False, "Vehicle not plugged in", ""

        # Check minimum home battery SOC
        min_home_battery = settings.get("home_battery_minimum", 20)
        if min_home_battery > 0:
            from ..home_battery_floor import home_battery_start_allowed

            home_battery_soc = await self._get_home_battery_soc()
            if home_battery_soc is not None and home_battery_soc < min_home_battery:
                reason = f"Home battery {home_battery_soc:.0f}% < {min_home_battery}% minimum"
                self._state.last_decision = "waiting"
                self._state.last_decision_reason = reason
                return False, reason, ""
            # An unknown level blocks a new start but never stops a running
            # charge. Standalone loadpoints pass their own charging state.
            running = self._state.is_charging if is_charging is None else is_charging
            allowed, reason = home_battery_start_allowed(home_battery_soc, min_home_battery)
            if not allowed and not running:
                self._state.last_decision = "waiting"
                self._state.last_decision_reason = reason
                return False, reason, ""

        # Get current EV SoC. SOC may be unavailable for chargers without a
        # paired vehicle integration (e.g. generic OCPP / Sigen EVAC). In that
        # case we still allow price-driven charging: opportunity price first,
        # then a conservative recovery-price fallback.
        ev_soc = await self._get_ev_soc()
        decision = classify_price_level_policy(
            ev_soc_percent=ev_soc,
            price_cents=current_price_cents,
            recovery_soc=settings.get("recovery_soc", 40),
            recovery_price_cents=settings.get("recovery_price_cents", 30),
            opportunity_price_cents=settings.get("opportunity_price_cents", 10),
        )
        decision = _price_level_ride_out_price_gap(self._state, decision)
        if decision.should_charge and ev_grid_outage_active(self.hass, self.config_entry):
            decision = PriceLevelPolicyDecision(False, GRID_OUTAGE_REASON, "")
        self._state.last_decision = (
            "wants_charge" if decision.should_charge else "waiting"
        )
        self._state.last_decision_reason = decision.reason
        return decision.should_charge, decision.reason, decision.mode

    async def evaluate(self, current_price_cents: Optional[float]) -> None:
        """
        Evaluate charging decision (legacy method for standalone use).
        For coordinated mode, use get_charging_decision() instead.
        """
        should_charge, reason, mode = await self.get_charging_decision(current_price_cents)

        # Take action
        if should_charge and not self._state.is_charging:
            await self._start_charging(mode, reason)
        elif not should_charge and self._state.is_charging:
            await self._stop_charging(reason)
        else:
            self._state.last_decision = "charging" if self._state.is_charging else "waiting"
            self._state.last_decision_reason = reason

    async def get_charging_decision_for_vehicle(
        self,
        vehicle_vin: str,
        current_price_cents: Optional[float]
    ) -> Tuple[bool, str, str]:
        """
        Make charging decision for a specific vehicle.

        Args:
            vehicle_vin: VIN of the vehicle to evaluate
            current_price_cents: Current electricity price in cents

        Returns:
            Tuple of (should_charge, reason, mode)
            mode is "price_level_recovery" or "price_level_opportunity"
        """
        settings = self._get_settings()
        vehicle_state = self._get_or_create_vehicle_state(vehicle_vin)
        vehicle_state.price_too_high = False

        _LOGGER.debug(
            f"Price-level charging decision for VIN {vehicle_vin}: enabled={settings.get('enabled')}, "
            f"price={_format_price_log_value(current_price_cents)}"
        )

        # Check if enabled
        if not settings.get("enabled", False):
            vehicle_state.last_decision = "disabled"
            vehicle_state.last_decision_reason = "Price-level charging is disabled"
            return False, "Price-level charging is disabled", ""

        # Block grid charging during demand-charge peak windows.
        # Price-level charging is always grid-sourced. Manual/automation-initiated
        # charging (HA service calls, switch presses) bypasses this path.
        if self._is_grid_charging_blocked_now():
            reason = "In demand peak period - grid charging blocked (toggle 'Allow grid charging during demand windows' to override)"
            vehicle_state.last_decision = "waiting"
            vehicle_state.last_decision_reason = reason
            return False, reason, ""

        # Check if vehicle is at home
        location = await get_ev_location(self.hass, self.config_entry, vehicle_vin)
        if location not in ("home", "unknown") and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, vehicle_vin, vehicle_state.is_charging, location=location,
        ):
            vehicle_state.last_decision = "away"
            vehicle_state.last_decision_reason = f"Vehicle not at home (location: {location})"
            return False, f"Vehicle not at home ({location})", ""

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry, vehicle_vin)
        if not plugged_in and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, vehicle_vin, vehicle_state.is_charging,
        ):
            vehicle_state.last_decision = "unplugged"
            vehicle_state.last_decision_reason = "Vehicle not plugged in"
            return False, "Vehicle not plugged in", ""

        # Check minimum home battery SOC
        min_home_battery = settings.get("home_battery_minimum", 20)
        if min_home_battery > 0:
            from ..home_battery_floor import home_battery_start_allowed

            home_battery_soc = await self._get_home_battery_soc()
            if home_battery_soc is not None and home_battery_soc < min_home_battery:
                reason = f"Home battery {home_battery_soc:.0f}% < {min_home_battery}% minimum"
                vehicle_state.last_decision = "waiting"
                vehicle_state.last_decision_reason = reason
                return False, reason, ""
            # An unknown level blocks a new start but never stops a running charge.
            allowed, reason = home_battery_start_allowed(home_battery_soc, min_home_battery)
            if not allowed and not vehicle_state.is_charging:
                vehicle_state.last_decision = "waiting"
                vehicle_state.last_decision_reason = reason
                return False, reason, ""

        # Get current EV SoC. May be unavailable for chargers without a paired
        # vehicle integration (generic OCPP, Sigen EVAC, etc). When unknown,
        # still allow price-driven charging: opportunity price first, then a
        # conservative recovery-price fallback.
        ev_soc = await self._get_ev_soc(vehicle_vin)
        decision = classify_price_level_policy(
            ev_soc_percent=ev_soc,
            price_cents=current_price_cents,
            recovery_soc=settings.get("recovery_soc", 40),
            recovery_price_cents=settings.get("recovery_price_cents", 30),
            opportunity_price_cents=settings.get("opportunity_price_cents", 10),
        )
        decision = _price_level_ride_out_price_gap(vehicle_state, decision)
        vehicle_state.price_too_high = decision.price_too_high
        if decision.price_too_high:
            vehicle_state.price_last_high_at = time.monotonic()
        if decision.should_charge and ev_grid_outage_active(self.hass, self.config_entry):
            decision = PriceLevelPolicyDecision(False, GRID_OUTAGE_REASON, "")
        vehicle_state.last_decision = (
            "wants_charge" if decision.should_charge else "waiting"
        )
        vehicle_state.last_decision_reason = decision.reason
        return decision.should_charge, decision.reason, decision.mode

    async def _evaluate_non_tesla_loadpoint(
        self,
        loadpoint_id: str,
        current_price_cents: Optional[float],
    ) -> Tuple[bool, str, str]:
        """Reconcile tracked and plug-in starts against the same Price-Level policy."""
        state = self._get_or_create_vehicle_state(loadpoint_id)
        self._retire_lost_generic_session(loadpoint_id, state)
        decision = await self.get_charging_decision(
            current_price_cents, is_charging=bool(state.is_charging)
        )
        should_charge, reason, mode = decision
        # Phase 2: this loadpoint's own state tracks its charging, so the
        # missing-price grace is applied here rather than on self._state.
        if state.is_charging and not should_charge and reason == "No price data available":
            held = _price_level_ride_out_price_gap(
                state, PriceLevelPolicyDecision(should_charge, reason, mode),
            )
            should_charge, reason, mode = held.should_charge, held.reason, held.mode
            if should_charge and ev_grid_outage_active(self.hass, self.config_entry):
                should_charge, reason, mode = False, GRID_OUTAGE_REASON, ""
            decision = (should_charge, reason, mode)
        elif reason != "No price data available" and isinstance(getattr(state, "missing_data", None), dict):
            # The price is back: the next gap gets a fresh grace period.
            state.missing_data.get("_missing_data_since", {}).pop("price", None)
        if self._state.last_decision in AWAY_EV_DECISIONS:
            state.last_decision = self._state.last_decision
            state.last_decision_reason = reason
        else:
            enabled = reason != "Price-level charging is disabled"
            pending = self.hass.data.get(self._domain, {}).get(
                self.config_entry.entry_id, {}
            ).get("_pending_generic_ev_starts", {}).get(loadpoint_id)
            untracked_charge = (
                enabled and not state.is_charging and not pending
                and self._has_current_non_tesla_charge(loadpoint_id)
            )
            external_action = _external_session_policy(
                self.hass,
                self.config_entry,
                loadpoint_id,
                "price_level",
            )
            if untracked_charge and external_action == "leave_alone":
                state.last_decision = "external"
                state.last_decision_reason = (
                    f"{reason}; external session policy leaves this session alone"
                )
            elif untracked_charge and external_action == "abort":
                stopped = await self._stop_charging(
                    reason,
                    vehicle_vin=loadpoint_id,
                )
                state.last_decision = "stopped" if stopped else "waiting"
                state.last_decision_reason = (
                    reason
                    if stopped
                    else f"{reason}; external stop unconfirmed"
                )
            elif untracked_charge and _claim_external_charging_ownership(
                self.hass, self.config_entry, loadpoint_id,
                reason="Charger started outside PowerSync Price-Level",
            ):
                state.last_decision = "external"
                state.last_decision_reason = f"{reason}; external charging controls this session"
            elif should_charge and not state.is_charging:
                await self._start_charging(mode, reason, vehicle_vin=loadpoint_id)
            elif not should_charge and state.is_charging:
                await self._stop_charging(reason, vehicle_vin=loadpoint_id)
            elif (
                untracked_charge and reason == GRID_OUTAGE_REASON
                and not self._own_outage_charge(loadpoint_id)
            ):
                # The outage hold ends PowerSync's own charging only.
                state.last_decision = "waiting"
                state.last_decision_reason = reason
            elif not should_charge and untracked_charge and self._scheduled_may_take(loadpoint_id):
                state.last_decision = "waiting"
                state.last_decision_reason = (
                    f"{reason}; Scheduled charging allows this charge now"
                )
            elif not should_charge and (pending or (enabled and untracked_charge)):
                # The action seam rechecks ownership before dispatch. A pending
                # start belongs to PowerSync and must be cancellable even before
                # the cloud publishes positive charging telemetry.
                stopped = await self._stop_charging(
                    reason,
                    vehicle_vin=loadpoint_id,
                )
                state.last_decision = "stopped" if stopped else "waiting"
                state.last_decision_reason = (
                    reason if stopped else f"{reason}; external stop unconfirmed"
                )
            else:
                state.last_decision = "charging" if state.is_charging else "waiting"
                state.last_decision_reason = reason
        preserve_charging = state.is_charging
        if preserve_charging and not state.start_pending and not state.stop_pending:
            opts = {**self.config_entry.data, **self.config_entry.options}
            params = _build_dynamic_stop_params(
                self.hass, self._domain, self.config_entry, opts,
                vehicle_vin=loadpoint_id,
            )
            if params.get("charger_type") == "generic":
                # The dynamic session can remain armed after a user stop or
                # vehicle completion. Release only the battery hold on fresh
                # stopped telemetry; retain ownership and restart semantics.
                # Unknown/stale telemetry must not release a possibly active hold.
                preserve_charging = (
                    _generic_charger_charge_state(self.hass, params) is not False
                )
            elif (
                params.get("charger_type") == "sigenergy"
                and state.last_decision == "unplugged"
            ):
                # Keep the logical session armed, but a freshly unplugged EVAC
                # cannot consume home-battery power. Missing or contradictory
                # readback must not release a potentially active battery hold.
                preserve_charging = not _has_current_disconnected_sigenergy_evac(
                    self.hass, self.config_entry,
                )
        await self.apply_preserve_home_battery(preserve_charging, reason)
        return decision

    def _retire_lost_generic_session(
        self, loadpoint_id: str, state: PriceLevelChargingState,
    ) -> None:
        """Forget a generic session that Price-Level no longer owns.

        Unplug cleanup or another mode can end the dynamic session without
        calling back here. A stale flag then kept the battery hold and retried
        a stop that the new owner always refuses (ticket #481).
        """
        if not state.is_charging or state.start_pending or state.stop_pending:
            return
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id, {}
        )
        if loadpoint_id in (entry_data.get("_pending_generic_ev_starts") or {}):
            return
        opts = {**self.config_entry.data, **self.config_entry.options}
        params = _build_dynamic_stop_params(
            self.hass, self._domain, self.config_entry, opts,
            vehicle_vin=loadpoint_id,
        )
        if params.get("charger_type") != "generic":
            return
        from .ev_ownership import owner_family

        owner = _get_active_dynamic_ev_mode(
            self.hass, self.config_entry, loadpoint_id,
        )
        if owner and owner_family(owner) == "price_level":
            return
        state.is_charging = False
        state.charging_mode = ""
        _LOGGER.info(
            "Price-level charging: session for %s ended outside Price-Level "
            "(now %s); releasing its battery hold",
            loadpoint_id,
            owner or "unowned",
        )

    def reconcile_evac_unplug(self, loadpoint_id: str) -> None:
        """Retire this executor's flag after verified dynamic unplug cleanup."""
        state = self._vehicle_states.get(loadpoint_id)
        if state and not state.start_pending and not state.stop_pending:
            state.is_charging = False
            state.charging_mode = ""
            state.last_decision = "unplugged"
            state.last_decision_reason = "Vehicle not plugged in"

    def _has_current_non_tesla_charge(self, loadpoint_id: str) -> bool:
        """Read exact configured charger telemetry; switch-on is not delivered power."""
        return _has_current_non_tesla_charge(
            self.hass,
            self.config_entry,
            loadpoint_id,
        )

    def _zaptec_cached_charge_state(self, *, require_power_draw: bool = False) -> Optional[bool]:
        """Return exact cached Zaptec charging state, or None when unknown."""
        from ..zaptec_state import cached_zaptec_charge_state
        entry_data = (
            self.hass.data.get(self._domain, {})
            .get(self.config_entry.entry_id, {})
            or {}
        )
        return cached_zaptec_charge_state(
            entry_data, now=time.monotonic(), require_power_draw=require_power_draw,
        )

    def _zaptec_stop_hold_needed(self, state: PriceLevelChargingState) -> bool:
        """Keep a stop-side battery hold unless fresh telemetry shows no draw.

        A Zaptec can stay in ``charging`` mode at 0 W after Stop. The stop
        obligation remains, but an idle charger cannot drain the home battery.
        A cancelled start may still take effect, so it needs a post-Stop poll.
        """
        if state.stop_pending and state.stop_hold_requires_readback:
            draw = self._zaptec_cached_readback_after(
                state.stop_requested_at, require_power_draw=True,
            )
        else:
            draw = self._zaptec_cached_charge_state(require_power_draw=True)
        return draw is not False

    def _zaptec_preserve_needed(
        self,
        state: PriceLevelChargingState,
        zaptec_charge_state: Optional[bool],
        *,
        stopping: bool,
    ) -> bool:
        """Return whether this Zaptec lifecycle still needs the battery hold."""
        stop_hold = state.stop_pending or (stopping and state.is_charging)
        return bool(
            state.start_pending
            or (stop_hold and self._zaptec_stop_hold_needed(state))
            or (
                not stop_hold
                and state.is_charging
                and zaptec_charge_state is not False
            )
        )

    def _zaptec_cached_readback_after(
        self, boundary: float, *, require_power_draw: bool = False,
    ) -> Optional[bool]:
        """Return cached state only when its poll began after ``boundary``."""
        from ..zaptec_state import cached_zaptec_charge_state
        if not boundary:
            return None
        entry_data = (
            self.hass.data.get(self._domain, {})
            .get(self.config_entry.entry_id, {})
            or {}
        )
        return cached_zaptec_charge_state(
            entry_data, now=time.monotonic(), after=boundary,
            require_power_draw=require_power_draw,
        )

    def _own_outage_charge(self, vehicle_id: str) -> bool:
        """Whether an unowned running charge is one PowerSync started."""
        return is_own_outage_charge(
            self.hass, self.config_entry,
            _outage_charge_ids(self.hass, self.config_entry, vehicle_id),
        )

    async def stop_own_charges_for_outage(self) -> None:
        """Stop only the charges Price-Level is running."""
        for vin, state in list(self._vehicle_states.items()):
            if state.is_charging or state.start_pending:
                await self._stop_charging(GRID_OUTAGE_REASON, vehicle_vin=vin)

    def _tracked_zaptec_vehicle_ids(self) -> list[str]:
        """Retain physical command obligations independently of discovery rows."""
        opts = {**self.config_entry.data, **self.config_entry.options}
        return [
            vin for vin, state in self._vehicle_states.items()
            if (state.is_charging or state.start_pending or state.stop_pending or state.zaptec_owned)
            and _build_dynamic_stop_params(
                self.hass, self._domain, self.config_entry, opts, vehicle_vin=vin,
            ).get("charger_type") == "zaptec"
        ]

    async def _evaluate_zaptec_loadpoint(self, pseudo_vin: str, decision: tuple) -> tuple:
        """Reconcile one Zaptec lifecycle for either a profile VIN or standalone id."""
        from ..const import CONF_MONITORING_MODE
        from .ev_ownership import (
            get_external_control_policy, get_ev_ownerships, owner_family,
            release_external_ev_ownership,
        )

        should_charge, reason, mode = decision

        vehicle_state = self._get_or_create_vehicle_state(pseudo_vin)
        opts = {**self.config_entry.data, **self.config_entry.options}
        if opts.get(CONF_MONITORING_MODE, False):
            vehicle_state.last_decision = "monitoring"
            vehicle_state.last_decision_reason = reason
            return decision
        enabled = self._get_settings().get("enabled", False)
        if not enabled:
            should_charge, reason, mode = False, "Price-level charging is disabled", ""
            decision = (should_charge, reason, mode)
        zaptec_charge_state = self._zaptec_cached_charge_state()
        zaptec_is_charging = zaptec_charge_state is True
        _LOGGER.debug(
            f"Zaptec standalone decision: should_charge={should_charge}, reason={reason}"
        )

        # A current-limit or Resume acknowledgement is only a pending start.
        # Promote it to physical charging only after fresh Zaptec
        # telemetry says the charger is drawing power.
        start_readback = self._zaptec_cached_readback_after(
            vehicle_state.start_requested_at, require_power_draw=True,
        ) if vehicle_state.start_pending else None
        if start_readback is True:
            vehicle_state.start_pending = False
            vehicle_state.is_charging = True
            vehicle_state.last_decision = "charging"
            vehicle_state.last_decision_reason = (
                f"{reason}; fresh Zaptec charging telemetry"
            )

        # A successful stop command is not itself a
        # physical readback.  Keep the policy lifecycle pending until
        # a poll begun after the command shows that charging has ceased.
        if vehicle_state.stop_pending:
            stop_readback = self._zaptec_cached_readback_after(
                vehicle_state.stop_requested_at
            )
            waited = time.monotonic() - vehicle_state.stop_requested_at
            if stop_readback is not False and waited < ZAPTEC_STOP_READBACK_MAX_SECONDS:
                vehicle_state.is_charging = True
                vehicle_state.last_decision = "stopping"
                vehicle_state.last_decision_reason = (
                    f"{reason}; waiting for Zaptec stop readback"
                )
                await self.apply_preserve_home_battery(
                    self._zaptec_stop_hold_needed(vehicle_state), reason,
                )
                return decision
            if stop_readback is not False:
                _LOGGER.warning(
                    "Price-level charging: Zaptec %s did not report stopped %.0f s "
                    "after Stop (%s); re-evaluating",
                    pseudo_vin, waited,
                    "still charging" if stop_readback else "no fresh telemetry",
                )
                vehicle_state.stop_pending = False
                vehicle_state.stop_requested_at = 0.0
                vehicle_state.is_charging = stop_readback is True
            else:
                vehicle_state.stop_pending = False
                vehicle_state.stop_requested_at = 0.0
                vehicle_state.is_charging = False
                vehicle_state.charging_mode = ""
                vehicle_state.zaptec_owned = False
                vehicle_state.last_decision = "stopped"
                vehicle_state.last_decision_reason = reason

        # Several logical VINs may resolve to the same physical charger. A
        # manual/Boost/external owner on any alias must also protect that charger.
        for other_id, lease in list(get_ev_ownerships(self.hass, self.config_entry).items()):
            if other_id == pseudo_vin or owner_family(lease.get("owner_mode")) == "price_level":
                continue
            if _build_dynamic_stop_params(
                self.hass, self._domain, self.config_entry, opts, vehicle_vin=other_id,
            ).get("charger_type") != "zaptec":
                continue
            if _dynamic_ev_owner_suspended_control(self.hass, self.config_entry, other_id):
                continue
            if (owner_family(lease.get("owner_mode")) == "external"
                    and get_external_control_policy(self.hass, self.config_entry, other_id) == "override"
                    and _external_session_policy(self.hass, self.config_entry, other_id, "price_level") != "leave_alone"):
                if not _claim_external_charging_ownership(
                    self.hass, self.config_entry, other_id,
                    reason="Zaptec alias now uses PowerSync external-control policy",
                ):
                    continue
            vehicle_state.last_decision = "waiting"
            vehicle_state.last_decision_reason = f"{reason}; another profile owns this Zaptec charger"
            await self.apply_preserve_home_battery(
                self._zaptec_preserve_needed(
                    vehicle_state, zaptec_charge_state, stopping=not should_charge,
                ),
                reason,
            )
            return decision

        # A yielded session remains hands-off when the vehicle pauses or fills.
        # Only a fresh disconnected observation retires that external lease.
        active_owner = _get_active_dynamic_ev_mode(self.hass, self.config_entry, pseudo_vin)
        if active_owner == "external":
            runtime = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
            disconnected = (
                zaptec_charge_state is False
                and (runtime.get("zaptec_cached_state") or {}).get("charger_operation_mode") == "disconnected"
            )
            if disconnected:
                release_external_ev_ownership(self.hass, self.config_entry, pseudo_vin)
                vehicle_state.last_decision = "unplugged"
                await self.apply_preserve_home_battery(False, reason)
                return decision
            if get_external_control_policy(self.hass, self.config_entry, pseudo_vin) == "yield":
                vehicle_state.last_decision = "external"
                vehicle_state.last_decision_reason = reason
                await self.apply_preserve_home_battery(False, reason)
                return decision

        if zaptec_charge_state is None and not (
            vehicle_state.is_charging or vehicle_state.start_pending or vehicle_state.zaptec_owned
        ):
            vehicle_state.last_decision = "waiting"
            vehicle_state.last_decision_reason = f"{reason}; waiting for current Zaptec telemetry"
            await self.apply_preserve_home_battery(False, reason)
            return decision

        # Apply an explicit external-session policy only to a fresh
        # charger-positive session that Price-Level did not start.
        # Adopt falls through to the normal price decision; abort
        # stops regardless of that decision; leave_alone has no
        # ownership or battery-preservation side effect.
        if (
            enabled and reason != "Price-level charging is disabled"
            and self._has_current_non_tesla_charge(pseudo_vin)
            and not vehicle_state.is_charging
            and not vehicle_state.start_pending
        ):
            external_action = _external_session_policy(
                self.hass,
                self.config_entry,
                pseudo_vin,
                "price_level",
            )
            if external_action == "leave_alone":
                vehicle_state.last_decision = "external"
                vehicle_state.last_decision_reason = (
                    f"{reason}; external session policy leaves this session alone"
                )
                await self.apply_preserve_home_battery(False, reason)
                return decision
            if _claim_external_charging_ownership(
                self.hass, self.config_entry, pseudo_vin,
                reason="Zaptec charging started outside PowerSync Price-Level",
            ):
                vehicle_state.last_decision = "external"
                vehicle_state.last_decision_reason = (
                    f"{reason}; external charging controls this session"
                )
                await self.apply_preserve_home_battery(False, reason)
                return decision
            if (
                external_action != "abort"
                and not should_charge
                and (
                    # The outage hold ends PowerSync's own charging only.
                    (
                        reason == GRID_OUTAGE_REASON
                        and not vehicle_state.zaptec_owned
                        and not self._own_outage_charge(pseudo_vin)
                    )
                    or self._scheduled_may_take(pseudo_vin)
                )
            ):
                vehicle_state.last_decision = "waiting"
                vehicle_state.last_decision_reason = (
                    reason if reason == GRID_OUTAGE_REASON
                    else f"{reason}; Scheduled charging allows this charge now"
                )
                await self.apply_preserve_home_battery(False, reason)
                return decision
            if external_action == "abort" or not should_charge:
                stopped = await self._stop_charging(
                    reason,
                    vehicle_vin=pseudo_vin,
                )
                vehicle_state.last_decision = (
                    "stopping" if vehicle_state.stop_pending
                    else "stopped" if stopped else "waiting"
                )
                vehicle_state.last_decision_reason = (
                    reason
                    if stopped
                    else f"{reason}; external stop unconfirmed"
                )
                await self.apply_preserve_home_battery(
                    self._zaptec_preserve_needed(
                        vehicle_state, zaptec_charge_state, stopping=True,
                    ),
                    reason,
                )
                return decision

        # Release charger when price-level charging is disabled
        if not should_charge and reason == "Price-level charging is disabled":
            if vehicle_state.is_charging or vehicle_state.start_pending:
                await self._stop_charging(
                    reason,
                    vehicle_vin=pseudo_vin,
                )
                await self.apply_preserve_home_battery(
                    self._zaptec_preserve_needed(
                        vehicle_state, zaptec_charge_state, stopping=True,
                    ),
                    reason,
                )
                return decision
            if vehicle_state.managed_by_powersync:
                from .actions import _action_start_ev_charging

                await _action_start_ev_charging(
                    self.hass,
                    self.config_entry,
                    {
                        "charger_type": "zaptec",
                        "vehicle_id": pseudo_vin,
                        "vehicle_vin": pseudo_vin,
                        "amps": 16,
                    },
                    context=None,
                )
                vehicle_state.managed_by_powersync = False
                vehicle_state.is_charging = False
                _LOGGER.info("Price-level disabled: released Zaptec charger control")
            await self.apply_preserve_home_battery(False, reason)
            return decision

        if should_charge and not (
            vehicle_state.is_charging or vehicle_state.start_pending
        ):
            await self._start_charging(mode, reason, vehicle_vin=pseudo_vin)
        elif not should_charge and (
            vehicle_state.is_charging or vehicle_state.start_pending
        ):
            await self._stop_charging(reason, vehicle_vin=pseudo_vin)
        elif (
            not should_charge
            and zaptec_is_charging
            and vehicle_state.zaptec_owned
        ):
            # The internal session may have been torn down before a
            # delayed Zaptec authorization produced charging telemetry.
            # Keep the original PowerSync attribution and cancel it.
            await self._stop_charging(reason, vehicle_vin=pseudo_vin)
        else:
            vehicle_state.last_decision = (
                "charging"
                if vehicle_state.is_charging
                else "starting"
                if vehicle_state.start_pending
                else "waiting"
            )
            vehicle_state.last_decision_reason = reason

        await self.apply_preserve_home_battery(
            self._zaptec_preserve_needed(
                vehicle_state, zaptec_charge_state, stopping=not should_charge,
            ),
            reason,
        )
        return decision

    async def evaluate_all_vehicles(
        self,
        current_price_cents: Optional[float]
    ) -> Dict[str, Tuple[bool, str, str]]:
        """
        Evaluate charging decisions for all discovered vehicles.

        Args:
            current_price_cents: Current electricity price in cents

        Returns:
            Dict mapping VIN to (should_charge, reason, mode) tuple
        """
        vehicles = await discover_all_tesla_vehicles(self.hass, self.config_entry)
        results: Dict[str, Tuple[bool, str, str]] = {}

        if not vehicles:
            # No Tesla vehicles — check if Zaptec standalone is configured
            # and fall back to single-vehicle evaluation (no VIN needed)
            from ..const import CONF_ZAPTEC_STANDALONE_ENABLED, CONF_ZAPTEC_USERNAME
            opts = {**self.config_entry.data, **self.config_entry.options}
            if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
                tracked = self._tracked_zaptec_vehicle_ids()
                target = tracked[0] if tracked else "zaptec_standalone"
                target_state = self._vehicle_states.get(target)
                decision = await self.get_charging_decision(
                    current_price_cents,
                    is_charging=bool(getattr(target_state, "is_charging", False)),
                )
                if len(tracked) > 1:
                    decision = (False, "Multiple unresolved Zaptec command profiles; cancelling before restart", "")
                results[target] = await self._evaluate_zaptec_loadpoint(target, decision)
                if len(tracked) > 1:
                    zaptec_charge_state = self._zaptec_cached_charge_state()
                    await self.apply_preserve_home_battery(
                        any(
                            self._zaptec_preserve_needed(
                                self._vehicle_states[vin], zaptec_charge_state,
                                stopping=True,
                            )
                            for vin in tracked
                        ),
                        decision[1],
                    )
                return results

            # Also check OCPP
            from ..const import (
                CONF_GENERIC_CHARGER_ENABLED,
                CONF_OCPP_ENABLED,
                CONF_SIGENERGY_CHARGER_ENABLED,
            )
            if opts.get(CONF_OCPP_ENABLED):
                # vehicle_id of the form "ocpp_<charger_id>" so price-level
                # initiated sessions share an identifier with the OCPP poll's
                # session tracker — prevents double-counted sessions when both
                # see the same charging cycle.
                ocpp_charger_id = _resolve_ocpp_charger_id(
                    self.hass,
                    opts.get("ocpp_charger_id"),
                )
                pseudo_vin = f"ocpp_{ocpp_charger_id}"
                results[pseudo_vin] = await self._evaluate_non_tesla_loadpoint(
                    pseudo_vin, current_price_cents
                )
                return results

            if opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
                pseudo_vin = "sigenergy_charger"
                results[pseudo_vin] = await self._evaluate_non_tesla_loadpoint(
                    pseudo_vin,
                    current_price_cents,
                )
                return results

            # Also check Generic Charger (OCPP via lbbrhzn/ocpp or any switch-based charger)
            if opts.get(CONF_GENERIC_CHARGER_ENABLED):
                pseudo_vin = "generic_ev"
                results[pseudo_vin] = await self._evaluate_non_tesla_loadpoint(
                    pseudo_vin, current_price_cents
                )
                return results

            _LOGGER.debug("No Tesla vehicles discovered for multi-vehicle evaluation")
            await self.apply_preserve_home_battery(False, "No Tesla vehicles discovered")
            return results

        has_vehicle_specific_tesla = any(
            not vehicle["vin"].startswith("ble_") for vehicle in vehicles
        )
        paired_ble_aliases = (
            _paired_ble_aliases_for_fleet_vins(
                self.hass,
                self.config_entry,
                vehicles,
            )
            if has_vehicle_specific_tesla
            else set()
        )

        opts = {**self.config_entry.data, **self.config_entry.options}
        zaptec_vins = [
            vehicle["vin"] for vehicle in vehicles
            if vehicle["vin"] not in paired_ble_aliases and _build_dynamic_stop_params(
                self.hass, self._domain, self.config_entry, opts,
                vehicle_vin=vehicle["vin"],
            ).get("charger_type") == "zaptec"
        ]
        # A single associated VIN may supply its SOC/location. If discovery is
        # ambiguous, reconcile an existing obligation but never pick a new car.
        active_zaptec_vins = self._tracked_zaptec_vehicle_ids()
        zaptec_decisions = {}
        selected_zaptec_vin = (
            active_zaptec_vins[0] if active_zaptec_vins
            else zaptec_vins[0] if len(zaptec_vins) == 1 else None
        )
        if selected_zaptec_vin and selected_zaptec_vin not in zaptec_vins:
            # Discovery may temporarily lose the VIN or expose a different
            # alias. Keep the original command namespace for cancellation and
            # post-command readback; never create an independent new session.
            selected_state = self._vehicle_states.get(selected_zaptec_vin)
            decision = await self.get_charging_decision(
                current_price_cents,
                is_charging=bool(getattr(selected_state, "is_charging", False)),
            )
            results[selected_zaptec_vin] = await self._evaluate_zaptec_loadpoint(selected_zaptec_vin, decision)
            zaptec_vins.append(selected_zaptec_vin)
        elif selected_zaptec_vin is None and len(zaptec_vins) > 1:
            from .ev_ownership import (
                get_external_control_policy, normalize_external_control_policy,
                normalize_external_session_policy, owner_family,
            )

            zaptec_decisions = {
                vin: await self.get_charging_decision_for_vehicle(vin, current_price_cents)
                for vin in zaptec_vins
            }
            runtime = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
            stored = getattr(runtime.get("automation_store"), "_data", {}) or {}
            explicit_protection = False
            for profile in stored.get("vehicle_charging_configs", []):
                if not isinstance(profile, Mapping) or profile.get("vehicle_id") not in zaptec_vins:
                    continue
                session_policy = profile.get("external_session_policy")
                if isinstance(session_policy, Mapping):
                    session_policy = session_policy.get("price_level")
                if (normalize_external_control_policy(profile.get("external_control_policy")) == "yield"
                        or normalize_external_session_policy(session_policy) == "leave_alone"):
                    explicit_protection = True
                    break
            # Ambiguity forbids a positive start, but need not disable a price
            # rejection shared by every candidate. Require all policy/ownership
            # contracts to permit that single physical stop.
            if not explicit_protection and all(
                not zaptec_decisions[vin][0]
                and self._get_or_create_vehicle_state(vin).last_decision not in AWAY_EV_DECISIONS
                and get_external_control_policy(self.hass, self.config_entry, vin) == "override"
                and _external_session_policy(self.hass, self.config_entry, vin, "price_level") != "leave_alone"
                and (not (owner := _get_active_dynamic_ev_mode(self.hass, self.config_entry, vin))
                     or owner_family(owner) == "price_level")
                for vin in zaptec_vins
            ):
                selected_zaptec_vin = zaptec_vins[0]

        for vehicle in vehicles:
            vin = vehicle["vin"]
            name = vehicle.get("name", vin)

            # A real VIN uses the first configured BLE prefix as its command
            # fallback. The matching BLE discovery row is therefore a second
            # identifier for the same charger, not an independent vehicle.
            # Suppress it regardless of whether BLE SOC is available; allowing
            # a known-SOC alias to act would reintroduce duplicate starts/stops.
            if vin in paired_ble_aliases:
                reason = (
                    "Tesla BLE control path shares the configured charger with "
                    "another Tesla vehicle; using the vehicle-specific decision"
                )
                results[vin] = (False, reason, "")
                vehicle_state = self._get_or_create_vehicle_state(vin)
                vehicle_state.is_charging = False
                vehicle_state.charging_mode = ""
                vehicle_state.last_decision = "waiting"
                vehicle_state.last_decision_reason = reason
                _LOGGER.debug(
                    "Multi-vehicle decision for %s (%s): should_charge=False, reason=%s",
                    name,
                    vin,
                    reason,
                )
                continue

            if vin in zaptec_vins and vin != selected_zaptec_vin:
                reason = "Zaptec charger vehicle association is ambiguous or owned by another profile"
                results[vin] = (False, reason, "")
                continue

            # Get charging decision for this vehicle
            decision = zaptec_decisions.get(vin)
            if decision is None:
                decision = await self.get_charging_decision_for_vehicle(vin, current_price_cents)

            should_charge, reason, mode = decision
            vehicle_state = self._get_or_create_vehicle_state(vin)

            results[vin] = decision

            _LOGGER.debug(
                f"Multi-vehicle decision for {name} ({vin}): "
                f"should_charge={should_charge}, reason={reason}"
            )

            if vin in zaptec_vins:
                # Preserve the vehicle-scoped decision while sharing the exact
                # same pending-command/readback handling as standalone Zaptec.
                if vehicle_state.last_decision != "away":
                    results[vin] = await self._evaluate_zaptec_loadpoint(vin, decision)
                continue

            if vehicle_state.solar_handover_offered and vehicle_state.is_charging:
                from .ev_ownership import owner_family

                # Another mode has the charge now, or it ended since. Price
                # Level no longer owns it and may start again when the price
                # falls. With no owner at a high price, the Stop below still runs.
                owner = _get_active_dynamic_ev_mode(self.hass, self.config_entry, vin)
                moved_on = owner_family(owner) != "price_level" if owner else should_charge
                if moved_on:
                    vehicle_state.is_charging = False
                    vehicle_state.charging_mode = ""
                    vehicle_state.solar_handover_offered = False
            if should_charge:
                vehicle_state.solar_handover_offered = False

            # Take action per vehicle
            # An away result is a scope boundary, not a stop decision. Price-level
            # policy only manages charging at home; charging at another location
            # may be owned by the driver or that site's charger automation.
            if not should_charge and vehicle_state.last_decision == "away":
                _LOGGER.info(
                    "Price-level charging leaving %s (%s) alone while away: %s",
                    name,
                    vin,
                    reason,
                )
                # Leaving it alone must not keep a stale "charging" flag: on
                # return, should_charge and not is_charging would stay False
                # and Price-Level would never start this car again.
                vehicle_state.is_charging = False
            elif should_charge and not vehicle_state.is_charging:
                wait_seconds = _price_level_bounce_wait_seconds(
                    vehicle_state, current_price_cents, time.monotonic(),
                )
                if wait_seconds > 0:
                    vehicle_state.last_decision = "waiting"
                    vehicle_state.last_decision_reason = (
                        f"{reason}; waiting {max(1, round(wait_seconds / 60))} min "
                        "for the price to settle before restarting"
                    )
                else:
                    await self._start_charging(mode, reason, vehicle_vin=vin)
            elif not should_charge:
                # Stop only if this executor started the session. External
                # charging and other PowerSync modes (solar surplus, scheduled,
                # auto-schedule) must not be treated as price-level ownership.
                stop_due_to_state = vehicle_state.is_charging

                if (
                    stop_due_to_state
                    and vehicle_state.price_too_high
                    and not vehicle_state.solar_handover_offered
                    and self._try_solar_handover(vin)
                ):
                    vehicle_state.solar_handover_offered = True
                    vehicle_state.last_decision_reason = (
                        f"{reason}; handing the running charge to Solar Surplus"
                    )
                    _LOGGER.info(
                        "Price-level charging: offering %s (%s) to Solar Surplus - %s",
                        name, vin, reason,
                    )
                elif stop_due_to_state:
                    vehicle_state.solar_handover_offered = False
                    if (
                        await self._stop_charging(reason, vehicle_vin=vin)
                        and vehicle_state.price_too_high
                    ):
                        vehicle_state.price_stop_at = time.monotonic()
                else:
                    active_dynamic_mode = _get_active_dynamic_ev_mode(self.hass, self.config_entry, vin)
                    if active_dynamic_mode and _dynamic_ev_owner_suspended_control(
                        self.hass, self.config_entry, vin
                    ):
                        # That mode suspended its own rate control for an
                        # externally started charge, so it governs nothing.
                        _LOGGER.info(
                            f"Price-level charging no longer deferring to "
                            f"{active_dynamic_mode} for {name} ({vin}): that session "
                            f"suspended its own rate control"
                        )
                        active_dynamic_mode = None
                    if active_dynamic_mode:
                        vehicle_state.last_decision = "waiting"
                        vehicle_state.last_decision_reason = (
                            f"{reason}; {active_dynamic_mode} mode owns the active charging session"
                        )
                        _LOGGER.info(
                            f"Price-level charging leaving {name} ({vin}) alone: "
                            f"{active_dynamic_mode} mode owns the active session"
                        )
                    elif reason == "Price-level charging is disabled":
                        vehicle_state.last_decision = "disabled"
                        vehicle_state.last_decision_reason = reason
                    elif reason == GRID_OUTAGE_REASON and not (
                        await is_ev_actively_charging(
                            self.hass, self.config_entry, vehicle_vin=vin
                        )
                        and self._own_outage_charge(vin)
                    ):
                        # The outage hold ends PowerSync's own charging only.
                        vehicle_state.last_decision = "waiting"
                        vehicle_state.last_decision_reason = reason
                    else:
                        # Price-level remains enabled, so it may enforce the
                        # user's high-price policy against Tesla auto-start.
                        external_charge = await is_ev_actively_charging(
                            self.hass, self.config_entry, vehicle_vin=vin
                        )
                        if external_charge:
                            if _claim_external_charging_ownership(
                                self.hass,
                                self.config_entry,
                                vin,
                                reason="Tesla charging started outside PowerSync Price-Level",
                            ):
                                vehicle_state.last_decision = "external"
                                vehicle_state.last_decision_reason = (
                                    f"{reason}; external charging controls this session"
                                )
                                _LOGGER.info(
                                    "%s (%s) is externally charging; Price-Level is yielding",
                                    name,
                                    vin,
                                )
                            elif self._scheduled_may_take(vin, tesla=True):
                                vehicle_state.last_decision = "waiting"
                                vehicle_state.last_decision_reason = (
                                    f"{reason}; Scheduled charging allows this charge now"
                                )
                                _LOGGER.info(
                                    "Price-level charging leaving %s (%s) alone: Scheduled "
                                    "charging allows it now",
                                    name,
                                    vin,
                                )
                            else:
                                await self._stop_charging(reason, vehicle_vin=vin)
                        else:
                            vehicle_state.last_decision = "waiting"
                            vehicle_state.last_decision_reason = reason
            else:
                if vehicle_state.is_charging:
                    self._sync_session_grid_rule(vin)
                vehicle_state.last_decision = "charging" if vehicle_state.is_charging else "waiting"
                vehicle_state.last_decision_reason = reason

        zaptec_charge_state = self._zaptec_cached_charge_state()
        zaptec_ids = set(zaptec_vins) | set(self._tracked_zaptec_vehicle_ids())
        any_price_level_charging = any(
            self._zaptec_preserve_needed(
                state, zaptec_charge_state,
                stopping=not (results.get(vin) or (True,))[0],
            )
            if vin in zaptec_ids
            else state.start_pending or state.stop_pending or state.is_charging
            for vin, state in self._vehicle_states.items()
        )
        reason = next(
            (
                state.last_decision_reason
                for state in self._vehicle_states.values()
                if state.is_charging and state.last_decision_reason
            ),
            "No price-level charging active",
        )
        await self.apply_preserve_home_battery(any_price_level_charging, reason)
        return results

    def update_charging_state(self, is_charging: bool, mode: str = "", reason: str = "") -> None:
        """Update internal state when coordinator controls charging."""
        self._state.is_charging = is_charging
        self._state.charging_mode = mode if is_charging else ""
        self._state.last_decision = "charging" if is_charging else "waiting"
        if reason:
            self._state.last_decision_reason = reason

    def update_vehicle_charging_state(
        self,
        vehicle_vin: str,
        is_charging: bool,
        mode: str = "",
        reason: str = ""
    ) -> None:
        """Update per-vehicle state when coordinator controls charging."""
        state = self._get_or_create_vehicle_state(vehicle_vin)
        state.is_charging = is_charging
        state.charging_mode = mode if is_charging else ""
        state.last_decision = "charging" if is_charging else "waiting"
        if reason:
            state.last_decision_reason = reason

    def _state_for_api(
        self, state: PriceLevelChargingState, vehicle_vin: Optional[str] = None,
    ) -> dict:
        """Separate an armed recovery controller from physical charging status."""
        from .actions import DEFAULT_VEHICLE_ID

        runtime = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        session = (runtime.get("dynamic_ev_state") or {}).get(
            vehicle_vin or DEFAULT_VEHICLE_ID, {}
        )
        recovery_pending = bool(
            session.get("active")
            and session.get("transport_recovery_pending")
            and (session.get("params") or {}).get("owner_mode") == state.charging_mode
        )
        opts = {**self.config_entry.data, **self.config_entry.options}
        zaptec_inactive = bool(
            _build_dynamic_stop_params(
                self.hass, self._domain, self.config_entry, opts, vehicle_vin=vehicle_vin,
            ).get("charger_type") == "zaptec"
            and not state.start_pending and not state.stop_pending
            and self._zaptec_cached_charge_state(require_power_draw=True) is not True
        )
        # is_charging also retains executor ownership while recovery is armed.
        # Changing it here would make each eligible cycle replace the session
        # and issue another Stop. Only the public projection is physical status.
        return {
            "is_charging": state.is_charging and not recovery_pending and not zaptec_inactive,
            "charging_mode": state.charging_mode,
            "last_decision": "starting" if recovery_pending else "waiting" if zaptec_inactive else state.last_decision,
            "last_decision_reason": (
                f"{state.last_decision_reason}; waiting for Tesla transport recovery"
                if recovery_pending else state.last_decision_reason
            ),
            "start_pending": state.start_pending or recovery_pending,
            "stop_pending": state.stop_pending,
        }

    def get_state(self) -> dict:
        """Get current state for API."""
        settings = self._get_settings()

        # Build per-vehicle state info
        vehicle_states = {}
        for vin, state in self._vehicle_states.items():
            vehicle_states[vin] = self._state_for_api(state, vin)

        legacy_state = self._state_for_api(self._state)
        return {
            "enabled": settings.get("enabled", False),
            "is_charging": legacy_state["is_charging"],
            "charging_mode": legacy_state["charging_mode"],
            "last_decision": legacy_state["last_decision"],
            "last_decision_reason": legacy_state["last_decision_reason"],
            "preserve_home_battery_active": self._preserve_home_battery_active,
            "settings": settings,
            "vehicle_states": vehicle_states,  # Per-vehicle state tracking
        }


# Global price-level charging executor instance
_price_level_executor: Optional[PriceLevelChargingExecutor] = None


def get_price_level_executor() -> Optional[PriceLevelChargingExecutor]:
    """Get the global price-level charging executor instance."""
    return _price_level_executor


def set_price_level_executor(executor: PriceLevelChargingExecutor) -> None:
    """Set the global price-level charging executor instance."""
    global _price_level_executor
    _price_level_executor = executor


# ============================================================================
# SCHEDULED CHARGING EXECUTOR
# ============================================================================

@dataclass
class ScheduledChargingState:
    """State for scheduled charging."""
    is_charging: bool = False
    last_decision: str = "idle"
    last_decision_reason: str = ""
    # Phase 2 grace clocks for data that went missing mid-charge.
    missing_data: dict = field(default_factory=dict)
    # True while a positive decision only rides out a retail-price gap: keep
    # vehicles already under Scheduled control, start no others.
    price_gap_hold: bool = False


class ScheduledChargingExecutor:
    """
    Executes scheduled charging based on time window and max price.

    Charges when:
    - Current time is within start_time - end_time window
    - Current price is <= max_price_cents
    """

    def __init__(
        self,
        hass: "HomeAssistant",
        config_entry: "ConfigEntry",
    ):
        from ..const import DOMAIN
        self.hass = hass
        self.config_entry = config_entry
        self._domain = DOMAIN
        self._state = ScheduledChargingState()
        self._preserve_home_battery_active = False
        self._vehicle_results: dict[str, dict] = {}
        self._pending_stops: dict[str, dict] = {}
        self._fleet_vins: list[str] = []
        # Loadpoints whose last Start failed; None is the unresolved default.
        self._failed_starts: set[Optional[str]] = set()

    def _get_settings(self) -> dict:
        """Get scheduled charging settings from store."""
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        store = entry_data.get("automation_store")

        stored = (getattr(store, "_data", None) or {}).get("scheduled_charging")
        return charging_mode_settings("scheduled_charging", stored)

    def _set_preserve_home_battery_intent(self, reason: str) -> None:
        """Publish scheduled EV preserve intent for the optimiser to execute."""
        entry_data = self.hass.data.setdefault(self._domain, {}).setdefault(
            self.config_entry.entry_id,
            {},
        )
        _publish_ev_preserve_state(
            entry_data, active=True,
            source="scheduled_charging", reason=reason,
        )
        if not self._preserve_home_battery_active:
            _LOGGER.info(
                "Scheduled charging: requested home battery preserve mode (%s)",
                reason,
            )
        self._preserve_home_battery_active = True

    def _clear_preserve_home_battery_intent(self, reason: str = "") -> None:
        """Clear scheduled EV preserve intent."""
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") not in (None, "scheduled_charging"):
            self._preserve_home_battery_active = False
            return
        price_level = get_price_level_executor()
        if price_level and getattr(price_level, "_preserve_home_battery_active", False):
            _publish_ev_preserve_state(
                entry_data, active=True,
                source="price_level_charging", reason=reason,
            )
            self._preserve_home_battery_active = False
            return
        _publish_ev_preserve_state(
            entry_data, active=False,
            source="scheduled_charging", reason=reason,
        )
        if not self._preserve_home_battery_active:
            return
        self._preserve_home_battery_active = False
        _LOGGER.info(
            "Scheduled charging: cleared home battery preserve request%s",
            f" ({reason})" if reason else "",
        )

    async def apply_preserve_home_battery(
        self,
        wants_charge: bool,
        reason: str,
    ) -> None:
        """Sync preserve-home-battery mode with the current schedule decision."""
        preserve_enabled = self._get_settings().get("preserve_home_battery", False)
        if wants_charge and preserve_enabled:
            self._set_preserve_home_battery_intent(reason)
        else:
            self._clear_preserve_home_battery_intent(reason)

    def _is_in_time_window(self, start_time_str: str, end_time_str: str) -> bool:
        """Check if current time is within the scheduled window."""
        try:
            now = dt_util.now()  # HA tz; container UTC would mis-trigger schedule windows
            current_time = now.time()

            # Parse start and end times
            start_parts = start_time_str.split(":")
            end_parts = end_time_str.split(":")

            start_time = dt_time(int(start_parts[0]), int(start_parts[1]))
            end_time = dt_time(int(end_parts[0]), int(end_parts[1]))

            if start_time == end_time:
                return False

            # Handle overnight windows (e.g., 22:00 - 06:00)
            if start_time < end_time:
                # Same day window
                return start_time <= current_time < end_time
            else:
                # Overnight window
                return current_time >= start_time or current_time < end_time

        except Exception as e:
            _LOGGER.error(f"Error parsing time window: {e}")
            return False

    def _tesla_session_modes(self) -> dict[str, str]:
        """Exact runtime/lease ids only; never spread a default owner to all cars."""
        from .actions import _dynamic_ev_state
        from .ev_ownership import get_ev_ownerships

        modes = {
            vid: str((state.get("params") or {}).get("owner_mode")
                     or (state.get("params") or {}).get("dynamic_mode") or "dynamic")
            for vid, state in _dynamic_ev_state.get(self.config_entry.entry_id, {}).items()
            if state.get("active")
        }
        # A live lease is authoritative over a superseded controller snapshot.
        modes.update({
            vid: str(lease.get("owner_mode") or lease.get("owner") or "")
            for vid, lease in get_ev_ownerships(self.hass, self.config_entry).items()
            if lease.get("owner")
        })
        return modes

    def _physical_tesla_id(self, vehicle_id: str) -> str:
        from .actions import _canonical_dynamic_tesla_vehicle_id

        # Use the actuator's registry-backed identity even before discovery has
        # run (restored sessions can need cleanup immediately after reload).
        command_id = _canonical_dynamic_tesla_vehicle_id(self.hass, self.config_entry, vehicle_id)
        if command_id and command_id != vehicle_id:
            return command_id
        opts = {**self.config_entry.data, **self.config_entry.options}
        return canonical_tesla_vehicle_id(
            opts, vehicle_id, getattr(self, "_fleet_vins", []),
            _configured_ble_prefixes(self.config_entry, None, hass=self.hass),
        )

    def _tesla_owner_groups(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for vid, mode in self._tesla_session_modes().items():
            groups.setdefault(self._physical_tesla_id(vid), []).append(mode)
        return groups

    def _pending_tesla_starts(self) -> set[str]:
        """Scheduled controllers holding a Tesla while its Start is unresolved."""
        from .actions import _dynamic_ev_state

        return {
            self._physical_tesla_id(vid)
            for vid, state in _dynamic_ev_state.get(self.config_entry.entry_id, {}).items()
            if state.get("active") and state.get("transport_recovery_pending")
            and (state.get("params") or {}).get("owner_mode") == "scheduled"
        }

    def _has_scheduled_tesla_sessions(self) -> bool:
        from .ev_ownership import owner_family
        return any(owner_family(mode) == "scheduled" for mode in self._tesla_session_modes().values())

    async def _pending_stop_observed(self, vin: str, pending: dict) -> bool:
        """Observe a later stop without issuing commands or attributing its cause."""
        from .actions import (
            _get_tesla_charging_state, _get_tesla_charging_state_changed_at,
            _get_observed_ev_power_reading_kw, _datetime_is_after,
            _TESLA_NON_CHARGING_STATES, _ACTIVE_EV_POWER_EPSILON_KW,
        )
        params = pending["params"]
        entity = params.get("tesla_charging_state_entity")
        power, available = await _get_observed_ev_power_reading_kw(
            self.hass, vin, params, allow_wall_connector_fallback=False,
        )
        at = pending.get("at")
        if (
            isinstance(at, datetime)
            and (datetime.now(timezone.utc) - at).total_seconds()
            >= SCHEDULED_PENDING_STOP_MAX_SECONDS
            and not (available and power > _ACTIVE_EV_POWER_EPSILON_KW)
        ):
            # A car that was already stopped (or fell asleep) never reports a
            # state change after the Stop. Past the window, only a measured
            # draw may keep Scheduled from restarting it.
            _LOGGER.info(
                "Scheduled charging: no measured draw %d min after an unconfirmed "
                "Stop for %s; releasing the pending stop",
                SCHEDULED_PENDING_STOP_MAX_SECONDS // 60,
                vin,
            )
            return True
        if _get_tesla_charging_state(self.hass, vin, entity) not in _TESLA_NON_CHARGING_STATES:
            return False
        if not _datetime_is_after(
            _get_tesla_charging_state_changed_at(self.hass, vin, entity), pending["at"],
        ):
            return False
        return available and power <= _ACTIVE_EV_POWER_EPSILON_KW

    async def _start_charging(self, reason: str) -> bool:
        """Acquire Scheduled control, then publish only the accepted outcome."""
        # Preserve is requested just before a start command, not before
        # reconciliation: a car already at its limit must not pulse the
        # optimizer's no-discharge hold on and off every cycle. For the same
        # reason a retry after a failed Start requests it only once accepted.
        previously_failed = self._failed_starts
        self._failed_starts = set()
        success = await self._start_scheduled_tesla_vehicles(reason, previously_failed)
        if success is None:
            if None not in previously_failed:
                await self.apply_preserve_home_battery(True, reason)
            success = await _start_coordinated_charging(
                self.hass, self._domain, self.config_entry,
                owner_mode="scheduled", reason=reason,
                no_grid_import=self._get_settings().get("no_grid_import", False),
                allow_ownership_takeover=True, log_prefix="Scheduled charging",
            )
            if not success:
                self._failed_starts.add(None)
            self._state.is_charging = bool(success)
            self._state.last_decision = "started" if success else "start_failed"
            self._state.last_decision_reason = reason if success else f"{reason}; start unsuccessful"
            if (success and _configured_charger_type({**self.config_entry.data, **self.config_entry.options}) == "tesla"
                    and self._pending_tesla_starts()):
                self._state.is_charging = False
                self._state.last_decision = "starting"
                self._state.last_decision_reason = f"{reason}; waiting for Tesla command recovery"
                success = False
        await self.apply_preserve_home_battery(
            bool(success) or self._state.last_decision == "starting" or bool(self._pending_stops)
            or await self._failed_start_still_charging(),
            self._state.last_decision_reason,
        )
        return bool(success)

    async def _failed_start_still_charging(self) -> bool:
        """Whether an unowned car we failed to start charges anyway (e.g. its own schedule)."""
        for vin in self._failed_starts:
            owners = self._tesla_owner_groups()
            if owners if vin is None else owners.get(vin):
                continue  # The mode that has this charge decides about the battery.
            try:
                if await is_ev_actively_charging(self.hass, self.config_entry, vehicle_vin=vin):
                    return True
            except Exception as err:
                _LOGGER.debug("Scheduled charging: charging check failed: %s", err)
        return False

    async def _start_scheduled_tesla_vehicles(
        self, reason: str, previously_failed: set[Optional[str]],
    ) -> Optional[bool]:
        """Reconcile each physical Tesla's ownership, not just charging telemetry."""
        opts = {**self.config_entry.data, **self.config_entry.options}
        if _configured_charger_type(opts) != "tesla":
            return None
        from .ev_ownership import can_take_over_ev_ownership, owner_family

        discovery_failed = False
        try:
            vehicles = await discover_all_tesla_vehicles(self.hass, self.config_entry)
        except Exception as err:
            _LOGGER.debug("Scheduled charging Tesla discovery unavailable: %s", err)
            vehicles = []
            discovery_failed = True
        if vehicles:
            self._fleet_vins = [
                str(v.get("vin") or v.get("vehicle_id") or "") for v in vehicles
                if not str(v.get("vin") or v.get("vehicle_id") or "").startswith("ble_")
            ]
        elif not discovery_failed and not self._has_scheduled_tesla_sessions() and not self._pending_stops:
            self._vehicle_results = {}
            return None  # The fallback still requires unambiguous resolution.

        physical_id = self._physical_tesla_id
        results: dict[str, dict] = {}
        for vehicle in vehicles:
            vin = physical_id(str(vehicle.get("vin") or vehicle.get("vehicle_id") or ""))
            if not vin or vin in results:
                continue
            results[vin] = {"active": False, "reason": "Vehicle is not eligible"}
            try:
                if await get_ev_location(self.hass, self.config_entry, vehicle_vin=vin) not in ("home", "unknown"):
                    continue
                if not await is_ev_plugged_in(self.hass, self.config_entry, vehicle_vin=vin):
                    continue
                session_modes = self._tesla_session_modes()
                if "_default" in session_modes and vin != "_default":
                    results[vin]["reason"] = "Unresolved default loadpoint ownership"
                    continue
                modes = [mode for vid, mode in session_modes.items()
                         if physical_id(vid) == vin]
                blocked = next((mode for mode in modes if not can_take_over_ev_ownership(
                    mode, "scheduled", allow_takeover=True,
                )), None)
                if blocked:
                    results[vin]["reason"] = f"{blocked} owns this loadpoint"
                    continue
                if modes and all(owner_family(mode) == "scheduled" for mode in modes):
                    from .actions import _release_stopped_scheduled_tesla

                    # Keep the current controller unless exact-vehicle telemetry
                    # proves its remembered charging state is stale.
                    if vin in self._pending_stops or not await _release_stopped_scheduled_tesla(
                        self.hass, self.config_entry, vin,
                    ):
                        results[vin] = {"active": True, "reason": "Scheduled control active"}
                    else:
                        # Re-evaluate the price, schedule and battery on the next
                        # cycle before issuing a fresh start after teardown.
                        results[vin]["reason"] = "Vehicle stopped; Scheduled will recheck on the next cycle"
                    continue
                if vin in self._pending_stops:
                    results[vin]["reason"] = "Previous stop unconfirmed; awaiting vehicle observation"
                    if not await self._pending_stop_observed(vin, self._pending_stops[vin]):
                        continue
                    self._pending_stops.pop(vin, None)
                from .actions import _scheduled_tesla_charge_complete

                if await _scheduled_tesla_charge_complete(self.hass, self.config_entry, vin):
                    # A car at its own charge limit draws nothing; do not
                    # start it again or hold the home battery for it.
                    results[vin]["reason"] = "Vehicle reports charge complete"
                    if vin in previously_failed:
                        # Still the same refused car: when this reading ages
                        # and a Start is retried, do not pulse the hold.
                        self._failed_starts.add(vin)
                    _LOGGER.debug("Scheduled charging: %s reports charge complete; not starting", vin[:8])
                    continue
                if self._state.price_gap_hold:
                    # Phase 2: the grace only keeps existing sessions; a car
                    # not yet charging waits for the retail price.
                    results[vin]["reason"] = "Retail price unavailable; not starting another vehicle"
                    continue
                if vin not in previously_failed:
                    await self.apply_preserve_home_battery(True, reason)
                success = await _start_coordinated_charging(
                    self.hass, self._domain, self.config_entry,
                    owner_mode="scheduled", reason=reason, vehicle_vin=vin,
                    no_grid_import=self._get_settings().get("no_grid_import", False),
                    allow_ownership_takeover=True, log_prefix="Scheduled charging",
                )
                if not success:
                    self._failed_starts.add(vin)
                results[vin] = {
                    "active": bool(success),
                    "reason": "Scheduled start accepted" if success else "Scheduled start unsuccessful; will retry",
                }
            except Exception as err:
                results[vin]["reason"] = "Scheduled reconciliation unsuccessful; will retry"
                _LOGGER.warning("Scheduled charging reconciliation failed for %s: %s", vin[:8], err)

        # Re-read after every awaited eligibility/start operation. A manual
        # takeover during those awaits must replace even an earlier success.
        pending_starts = self._pending_tesla_starts()
        for vin, modes in self._tesla_owner_groups().items():
            if modes and all(owner_family(mode) == "scheduled" for mode in modes):
                if vin in pending_starts:
                    results[vin] = {
                        "active": False, "start_pending": True,
                        "reason": "Waiting for Tesla command recovery and charging confirmation",
                    }
                elif not results.get(vin, {}).get("active"):
                    results[vin] = {
                        "active": True,
                        "reason": "Scheduled ownership retained; eligibility unavailable",
                    }
            elif vin in results:
                results[vin] = {"active": False, "reason": "Another mode owns this loadpoint"}
        self._vehicle_results = results
        active = sum(result["active"] for result in results.values())
        self._state.is_charging = active > 0
        self._state.last_decision = "partial" if 0 < active < len(results) else "charging" if active else "start_failed"
        self._state.last_decision_reason = f"{reason}; Scheduled control active for {active}/{len(results)} vehicle(s)"
        waiting = sum(bool(result.get("start_pending")) for result in results.values())
        if waiting:
            if not active:
                self._state.last_decision = "starting"
            self._state.last_decision_reason = (
                f"{reason}; {active} charging, {waiting} waiting for Tesla command recovery"
            )
        return active > 0

    async def _stop_charging(self, reason: str) -> bool:
        """Stop only canonically Scheduled-owned loadpoints; retain uncertain stops."""
        from .ev_ownership import owner_family

        opts = {**self.config_entry.data, **self.config_entry.options}
        if _configured_charger_type(opts) == "tesla":
            groups = self._tesla_owner_groups()
            targets = {vin for vin, modes in groups.items()
                       if modes and all(owner_family(mode) == "scheduled" for mode in modes)}
            success = True
            transferred = any(
                any(owner_family(mode) == "scheduled" for mode in modes)
                and any(owner_family(mode) != "scheduled" for mode in modes)
                for modes in groups.values()
            )
            for vin in sorted(targets | set(self._pending_stops)):
                groups = self._tesla_owner_groups()
                modes = groups.get(vin, [])
                if any(owner_family(mode) != "scheduled" for mode in modes):
                    # A foreign alias owns this physical car. End our tracking,
                    # not its charge, even if another alias has a stale lease.
                    self._pending_stops.pop(vin, None)
                    transferred = True
                    continue
                if vin in self._pending_stops:
                    if await self._pending_stop_observed(vin, self._pending_stops[vin]):
                        self._pending_stops.pop(vin, None)
                        if vin not in targets:
                            continue
                    elif vin not in targets:
                        success = False
                        continue  # Teardown released ownership: no unowned retry.
                # Prior stops and observation checks await. Recheck physical
                # aliases at the last synchronous point before stop dispatch.
                groups = self._tesla_owner_groups()
                modes = groups.get(vin, [])
                if any(owner_family(mode) != "scheduled" for mode in modes):
                    self._pending_stops.pop(vin, None)
                    transferred = True
                    continue
                if not modes:
                    success = not bool(self._pending_stops.get(vin)) and success
                    continue
                if "_default" in groups and len(groups) > 1:
                    success = False
                    continue  # Legacy ambiguous ownership must fail closed.
                params = _build_dynamic_stop_params(
                    self.hass, self._domain, self.config_entry, opts, vehicle_vin=vin,
                )
                from .actions import _dynamic_ev_state
                # Preserve exact entity mappings before teardown deletes them.
                runtime = _dynamic_ev_state.get(self.config_entry.entry_id, {}).get(vin, {})
                params = {**params, **(runtime.get("params") or {})}
                attempted_at = datetime.now(timezone.utc)
                stopped = await _stop_coordinated_charging(
                    self.hass, self._domain, self.config_entry,
                    expected_owner_mode="scheduled", reason=reason,
                    vehicle_vin=vin, log_prefix="Scheduled charging",
                )
                if stopped:
                    self._pending_stops.pop(vin, None)
                else:
                    self._pending_stops.setdefault(vin, {"at": attempted_at, "params": params})
                    success = False
            live_groups = self._tesla_owner_groups()
            self._vehicle_results = {
                vin: {
                    "active": bool(live_groups.get(vin)) and all(
                        owner_family(mode) == "scheduled" for mode in live_groups[vin]
                    ),
                    "reason": (
                        "Stop unconfirmed" if vin in self._pending_stops
                        else "Scheduled control retained" if live_groups.get(vin) and all(
                            owner_family(mode) == "scheduled" for mode in live_groups[vin]
                        ) else "Scheduled control inactive"
                    ),
                }
                for vin in targets | set(self._pending_stops)
            }
            self._state.is_charging = (
                any(result["active"] for result in self._vehicle_results.values())
                if not success else False
            )
        else:
            transferred = False
            success = await _stop_coordinated_charging(
                self.hass, self._domain, self.config_entry,
                expected_owner_mode="scheduled", reason=reason,
                log_prefix="Scheduled charging",
            )
        if not success:
            self._state.last_decision = "stop_failed"
            self._state.last_decision_reason = f"{reason}; stop unconfirmed"
            return False
        self._state.is_charging = False
        self._state.last_decision = "released" if transferred else "stopped"
        self._state.last_decision_reason = f"{reason}; control transferred" if transferred else reason
        self._vehicle_results = {}
        self._clear_preserve_home_battery_intent(reason)
        return True

    def _grid_outage_decision(self) -> Tuple[bool, str, str]:
        """Refuse a charge the schedule would otherwise allow."""
        self._state.last_decision = "waiting"
        self._state.last_decision_reason = GRID_OUTAGE_REASON
        return False, GRID_OUTAGE_REASON, ""

    async def get_charging_decision(self, current_price_cents: Optional[float]) -> Tuple[bool, str, str]:
        """
        Get charging decision without taking action.

        Returns:
            Tuple of (should_charge, reason, mode)
            mode is "scheduled"
        """
        settings = self._get_settings()
        self._state.price_gap_hold = False

        # Check if enabled
        if not settings.get("enabled", False):
            self._state.last_decision = "disabled"
            self._state.last_decision_reason = "Scheduled charging is disabled"
            return False, "Scheduled charging is disabled", ""

        # Check if vehicle is at home
        location = await get_ev_location(self.hass, self.config_entry)
        if location not in ("home", "unknown") and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, None, self._state.is_charging, location=location,
        ):
            self._state.last_decision = "away"
            self._state.last_decision_reason = f"Vehicle not at home (location: {location})"
            return False, f"Vehicle not at home ({location})", ""

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry)
        if not plugged_in and not await _unknown_reading_contradicted(
            self.hass, self.config_entry, None, self._state.is_charging,
        ):
            self._state.last_decision = "unplugged"
            self._state.last_decision_reason = "Vehicle not plugged in"
            return False, "Vehicle not plugged in", ""

        start_time = settings.get("start_time", "00:00")
        end_time = settings.get("end_time", "06:00")
        max_price = settings.get("max_price_cents", 30)

        # Check if in time window
        in_window = self._is_in_time_window(start_time, end_time)

        if not in_window:
            reason = f"Outside schedule ({start_time}-{end_time})"
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = reason
            return False, reason, ""

        # In time window - check price.  The coordinator normally supplies a
        # provider-specific current value.  When that value is unavailable,
        # resolve only the timestamp-aligned retail slot from the optimizer;
        # never treat an unknown price as permission to start.
        if current_price_cents is None:
            from .ev_pricing import get_current_retail_price

            current_price_cents = get_current_retail_price(
                self.hass,
                self.config_entry.entry_id,
                self.config_entry,
            )
            if current_price_cents is None:
                reason = (
                    f"Scheduled: {start_time}-{end_time}, current retail price unavailable"
                )
                if self._state.is_charging and not missing_data_grace_expired(
                    self._state.missing_data, "retail_price", missing=True,
                ):
                    if ev_grid_outage_active(self.hass, self.config_entry):
                        return self._grid_outage_decision()
                    # Phase 2: inside its window, a running scheduled charge
                    # rides out a short price gap; a start still waits.
                    minutes = missing_data_grace_minutes_left(
                        self._state.missing_data, "retail_price",
                    )
                    reason = f"{reason}; continuing for up to {minutes} min while it returns"
                    if not self._state.last_decision_reason.endswith("while it returns"):
                        _LOGGER.info("%s", reason)
                    self._state.last_decision = "wants_charge"
                    self._state.last_decision_reason = reason
                    self._state.price_gap_hold = True
                    return True, reason, "scheduled"
                self._state.last_decision = "waiting"
                self._state.last_decision_reason = reason
                return False, reason, ""
        missing_data_grace_expired(self._state.missing_data, "retail_price", missing=False)

        if price_within_limit_cents(current_price_cents, max_price):
            if ev_grid_outage_active(self.hass, self.config_entry):
                return self._grid_outage_decision()
            reason = f"Scheduled: {start_time}-{end_time}, price {current_price_cents:.1f}c <= {max_price}c"
            self._state.last_decision = "wants_charge"
            self._state.last_decision_reason = reason
            return True, reason, "scheduled"
        else:
            reason = f"Scheduled: {start_time}-{end_time}, but price {current_price_cents:.1f}c > {max_price}c"
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = reason
            return False, reason, ""

    async def evaluate(self, current_price_cents: Optional[float]) -> None:
        """
        Evaluate charging decision (legacy method for standalone use).
        For coordinated mode, use get_charging_decision() instead.
        """
        should_charge, reason, mode = await self.get_charging_decision(current_price_cents)

        # Take action
        if should_charge and (not self._state.is_charging or _configured_charger_type(
            {**self.config_entry.data, **self.config_entry.options}
        ) == "tesla"):
            await self._start_charging(reason)
        elif not should_charge and (self._state.is_charging or self._pending_stops or self._has_scheduled_tesla_sessions()):
            await self._stop_charging(reason)
        else:
            await self.apply_preserve_home_battery(should_charge, reason)
            self._state.last_decision = "charging" if self._state.is_charging else "waiting"
            self._state.last_decision_reason = reason

    def update_charging_state(self, is_charging: bool, reason: str = "") -> None:
        """Update internal state when coordinator controls charging."""
        self._state.is_charging = is_charging
        self._state.last_decision = "charging" if is_charging else "waiting"
        if reason:
            self._state.last_decision_reason = reason

    def get_state(self) -> dict:
        """Get current state for API."""
        settings = self._get_settings()
        return {
            "enabled": settings.get("enabled", False),
            "is_charging": self._state.is_charging,
            "last_decision": self._state.last_decision,
            "last_decision_reason": self._state.last_decision_reason,
            "preserve_home_battery_active": self._preserve_home_battery_active,
            "settings": settings,
            "vehicle_results": dict(getattr(self, "_vehicle_results", {})),
            "pending_stop_vehicle_ids": sorted(getattr(self, "_pending_stops", {})),
        }


# Global scheduled charging executor instance
_scheduled_charging_executor: Optional[ScheduledChargingExecutor] = None


def get_scheduled_charging_executor() -> Optional[ScheduledChargingExecutor]:
    """Get the global scheduled charging executor instance."""
    return _scheduled_charging_executor


def set_scheduled_charging_executor(executor: ScheduledChargingExecutor) -> None:
    """Set the global scheduled charging executor instance."""
    global _scheduled_charging_executor
    _scheduled_charging_executor = executor


def _scheduled_owner_block_reason(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str],
    active_mode: str,
) -> str:
    """Describe the loadpoint owner, naming PowerSync's own unconfirmed Stop."""
    try:
        from .ev_ownership import EXTERNAL_OWNER_MODE, get_ev_ownership

        if active_mode == EXTERNAL_OWNER_MODE:
            _lease_id, lease = get_ev_ownership(hass, config_entry, vehicle_id)
            if lease and lease.get("stop_settling"):
                return "awaiting vehicle confirmation of PowerSync's Stop"
    except Exception as err:
        _LOGGER.debug("Scheduled owner description failed: %s", err)
    return f"{active_mode} owns the active loadpoint"


async def _can_stop_external_scheduled_session(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """Return whether Scheduled Charging may stop an external session."""
    try:
        from .actions import DEFAULT_VEHICLE_ID
        from .ev_ownership import get_active_ev_owner_mode, owner_family

        active_mode = (
            _get_active_dynamic_ev_mode(
                hass,
                config_entry,
                vehicle_id or DEFAULT_VEHICLE_ID,
            )
            or get_active_ev_owner_mode(
                hass,
                config_entry,
                vehicle_id or DEFAULT_VEHICLE_ID,
            )
        )
        if active_mode and owner_family(active_mode) != owner_family("scheduled"):
            return False, _scheduled_owner_block_reason(
                hass, config_entry, vehicle_id or DEFAULT_VEHICLE_ID, active_mode,
            )
    except Exception as err:
        _LOGGER.debug("Scheduled external-stop ownership guard failed: %s", err)

    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    charger_type = _configured_charger_type(opts)
    if charger_type in ("generic", "ocpp", "sigenergy", "zaptec"):
        return True, f"configured {charger_type} home charger"

    location = await get_ev_location(hass, config_entry)
    if location == "home":
        return True, "vehicle is at home"

    return False, f"vehicle location is {location or 'unknown'}"


async def _find_external_scheduled_charging_vehicle(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
) -> Tuple[Optional[str], bool, str]:
    """Return the active Tesla VIN that Scheduled Charging may stop."""
    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    charger_type = _configured_charger_type(opts)
    if charger_type in ("generic", "ocpp", "sigenergy", "zaptec"):
        loadpoint_id = {
            "generic": "generic_ev",
            "ocpp": f"ocpp_{opts.get('ocpp_charger_id') or 'ocpp_charger'}",
            "sigenergy": "sigenergy_charger",
            "zaptec": "zaptec_standalone",
        }[charger_type]
        action = _external_session_policy(
            hass,
            config_entry,
            loadpoint_id,
            "scheduled",
        )
        if action == "leave_alone":
            return loadpoint_id, False, "external session policy leaves it alone"
        can_stop, reason = await _can_stop_external_scheduled_session(
            hass,
            config_entry,
            loadpoint_id,
        )
        if not can_stop:
            return None, False, reason
        externally_charging = _has_current_non_tesla_charge(
            hass,
            config_entry,
            loadpoint_id,
        )
        if externally_charging:
            if action == "abort":
                return loadpoint_id, True, reason
            if _claim_external_charging_ownership(
                hass,
                config_entry,
                loadpoint_id,
                reason="Charging started outside PowerSync Scheduled Charging",
            ):
                return loadpoint_id, False, "external charging controls the loadpoint"
            return loadpoint_id, True, reason
        return loadpoint_id, False, "no active external scheduled session"

    blocked_reason = ""
    saw_home_vehicle = False
    vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    for vehicle in vehicles:
        vehicle_vin = vehicle.get("vin")
        if not vehicle_vin:
            continue

        try:
            from .ev_ownership import get_active_ev_owner_mode, owner_family

            active_mode = (
                _get_active_dynamic_ev_mode(hass, config_entry, vehicle_vin)
                or get_active_ev_owner_mode(hass, config_entry, vehicle_vin)
            )
            if active_mode and owner_family(active_mode) != owner_family("scheduled"):
                blocked_reason = _scheduled_owner_block_reason(
                    hass, config_entry, vehicle_vin, active_mode,
                )
                continue
        except Exception as err:
            _LOGGER.debug(
                "Scheduled external-stop ownership guard failed for %s: %s",
                vehicle_vin,
                err,
            )
            continue

        location = await get_ev_location(hass, config_entry, vehicle_vin)
        if location != "home":
            blocked_reason = f"vehicle location is {location or 'unknown'}"
            continue

        saw_home_vehicle = True
        if await is_ev_actively_charging(hass, config_entry, vehicle_vin):
            if _claim_external_charging_ownership(
                hass,
                config_entry,
                vehicle_vin,
                reason="Tesla charging started outside PowerSync Scheduled Charging",
            ):
                return vehicle_vin, False, "external charging controls the loadpoint"
            return vehicle_vin, True, "vehicle is at home"

    if vehicles:
        if saw_home_vehicle:
            return None, False, "no active external scheduled session"
        return None, False, blocked_reason or "no active external scheduled session"

    can_stop, reason = await _can_stop_external_scheduled_session(hass, config_entry)
    if not can_stop:
        return None, False, reason
    if await is_ev_actively_charging(hass, config_entry):
        if _claim_external_charging_ownership(
            hass,
            config_entry,
            None,
            reason="Charging started outside PowerSync Scheduled Charging",
        ):
            return None, False, "external charging controls the loadpoint"
        return None, True, reason
    return None, False, "no active external scheduled session"


# ============================================================================
# EV CHARGING MODE COORDINATOR
# ============================================================================

@dataclass
class ChargingModeDecision:
    """Decision from a charging mode."""
    mode_name: str
    wants_charge: bool
    reason: str
    source: str  # e.g., "price_level_recovery", "scheduled", "smart_schedule"


def _coordinator_owner_mode(modes: List[str]) -> str:
    """Return the owner mode used by the combined EV charging coordinator."""
    if "Scheduled" in modes:
        return "scheduled"
    return modes[0].lower().replace("-", "_") if modes else "ev_coordinator"


class EVChargingModeCoordinator:
    """
    Coordinates multiple EV charging modes using OR logic.

    If ANY enabled mode says "charge", charging starts.
    Only stops when ALL enabled modes say "don't charge".
    """

    def __init__(
        self,
        hass: "HomeAssistant",
        config_entry: "ConfigEntry",
    ):
        from ..const import DOMAIN
        self.hass = hass
        self.config_entry = config_entry
        self._domain = DOMAIN
        self._is_charging = False
        self._active_modes: List[str] = []
        self._last_reason = ""
        self._last_external_scheduled_stop: Optional[Tuple[Optional[str], str, float]] = None

    async def _start_charging(self, modes: List[str], reason: str) -> bool:
        """Start EV charging."""
        owner_mode = _coordinator_owner_mode(modes)
        success = await _start_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            owner_mode=owner_mode,
            reason=reason,
            allow_ownership_takeover=True,
            log_prefix="EV Coordinator",
        )
        if not success:
            _LOGGER.warning("EV Coordinator: Failed to start charging")
            return False

        self._is_charging = True
        self._active_modes = modes
        self._last_reason = reason
        self._last_external_scheduled_stop = None
        _LOGGER.info(f"EV Coordinator: Started charging - modes: {modes}, reason: {reason}")
        return True

    async def _stop_charging(self, reason: str) -> bool:
        """Stop EV charging."""
        success = await _stop_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            expected_owner_mode=_coordinator_owner_mode(self._active_modes),
            reason=reason,
            log_prefix="EV Coordinator",
        )
        if not success:
            return False

        self._is_charging = False
        self._active_modes = []
        self._last_reason = reason
        _LOGGER.info(f"EV Coordinator: Stopped charging - {reason}")
        return True

    async def _stop_external_scheduled_charging(
        self,
        reason: str,
        vehicle_vin: Optional[str] = None,
    ) -> bool:
        """Stop an externally-started session that violates Scheduled Charging."""
        outcome: Dict[str, Any] = {}
        success = await _stop_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            expected_owner_mode="scheduled",
            reason=reason,
            vehicle_vin=vehicle_vin,
            command="stop_scheduled_external",
            stop_untracked=True,
            log_prefix="Scheduled charging",
            outcome=outcome,
        )
        if not success:
            if outcome.get("no_target"):
                # Nothing to retry until a car can be identified. A Stop that
                # was sent and failed is still retried on the next evaluation.
                self._record_external_scheduled_stop(vehicle_vin, reason)
            return False

        self._is_charging = False
        self._active_modes = []
        self._last_reason = reason
        _LOGGER.info("EV Coordinator: Stopped external scheduled charging - %s", reason)
        return True

    def _external_scheduled_stop_recent(
        self,
        vehicle_vin: Optional[str],
        reason: str,
    ) -> bool:
        """Return true when the same external scheduled stop was just sent."""
        if not self._last_external_scheduled_stop:
            return False
        last_vin, last_reason, last_time = self._last_external_scheduled_stop
        if last_vin != vehicle_vin or last_reason != reason:
            return False
        return (time.monotonic() - last_time) < EXTERNAL_SCHEDULED_STOP_SUPPRESS_SECONDS

    def _record_external_scheduled_stop(
        self,
        vehicle_vin: Optional[str],
        reason: str,
    ) -> None:
        self._last_external_scheduled_stop = (vehicle_vin, reason, time.monotonic())

    async def evaluate(
        self,
        live_status: dict,
        current_price_cents: Optional[float],
    ) -> None:
        """
        Evaluate all charging modes and coordinate start/stop.

        Uses OR logic: if ANY enabled mode wants to charge, charge.
        For Price-Level charging, evaluates all discovered vehicles independently.
        """
        _LOGGER.debug(
            f"EV Coordinator evaluating: price={_format_price_log_value(current_price_cents)}, "
            f"currently_charging={self._is_charging}"
        )

        # Safety: do not start EV charging while force discharge/charge is active.
        # Charging the car while force-discharging the house battery is counterproductive.
        try:
            entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
            fd_state = entry_data.get("force_discharge_state", {})
            fc_state = entry_data.get("force_charge_state", {})
            # The optimiser's own grid charge (and its 0 W full-battery hold)
            # runs at the cheap prices Price-Level waits for; skipping here
            # kept the car from starting for as long as it lasted (ticket 234).
            # Check source only: a local dispatch's scope can outlive it.
            fc_blocks = fc_state.get("active") and (
                str(fc_state.get("source") or "").strip().lower() != "optimizer"
            )
            if fd_state.get("active") or fc_blocks:
                if ev_grid_outage_active(self.hass, self.config_entry):
                    # An outage still ends a charge these modes are running.
                    await self._stop_own_charges_for_outage()
                force_type = "discharge" if fd_state.get("active") else "charge"
                _LOGGER.debug(
                    "EV Coordinator: skipping — force %s active", force_type
                )
                return
        except Exception:
            pass  # Don't let force state check break EV evaluation

        # Get price-level executor for multi-vehicle evaluation
        price_level_exec = get_price_level_executor()
        scheduled_exec = get_scheduled_charging_executor()

        # Multi-vehicle evaluation for Price-Level charging
        # This handles per-vehicle start/stop directly
        if price_level_exec:
            price_level_exec.live_status = live_status or {}
            # Scheduled runs after Price Level. Ask it first, so Price Level
            # does not stop a car Scheduled is about to take (Discord #480).
            price_level_exec.scheduled_wants_charge = False
            if scheduled_exec:
                try:
                    wanted, _reason, _source = await scheduled_exec.get_charging_decision(
                        current_price_cents
                    )
                    price_level_exec.scheduled_wants_charge = bool(
                        wanted and not scheduled_exec._state.price_gap_hold
                    )
                except Exception as err:
                    _LOGGER.debug("Scheduled decision unavailable: %s", err)
            try:
                vehicle_results = await price_level_exec.evaluate_all_vehicles(current_price_cents)
            finally:
                price_level_exec.scheduled_wants_charge = False

            # Log per-vehicle decisions
            for vin, (should_charge, reason, mode) in vehicle_results.items():
                _LOGGER.debug(
                    f"EV Coordinator: Vehicle {vin} - should_charge={should_charge}, "
                    f"mode={mode}, reason={reason}"
                )

            # Track successful Price-Level-owned sessions for coordinator state.
            # ``should_charge`` is only the policy intent; a start may have
            # been rejected by another mode's ownership lease.
            vehicle_states = getattr(price_level_exec, "_vehicle_states", {})
            any_price_level_charging = any(
                getattr(vehicle_states.get(vin), "is_charging", False)
                for vin in vehicle_results
            )
        else:
            any_price_level_charging = False
            vehicle_results = {}

        scheduled_active = False
        scheduled_reason = ""
        if scheduled_exec:
            wants_charge, reason, _source = await scheduled_exec.get_charging_decision(current_price_cents)
            had_scheduled_control = (
                scheduled_exec._state.is_charging or "Scheduled" in self._active_modes
                or scheduled_exec._pending_stops or scheduled_exec._has_scheduled_tesla_sessions()
            )
            if wants_charge:
                is_tesla = _configured_charger_type(
                    {**self.config_entry.data, **self.config_entry.options}
                ) == "tesla"
                if is_tesla or not scheduled_exec._state.is_charging:
                    scheduled_active = await scheduled_exec._start_charging(reason)
                else:
                    scheduled_active = True
                    await scheduled_exec.apply_preserve_home_battery(True, reason)
            elif had_scheduled_control:
                # End Scheduled independently of Price-Level on another car.
                stopped = await scheduled_exec._stop_charging(reason)
                if not stopped and reason == GRID_OUTAGE_REASON:
                    await self._retry_scheduled_outage_stops(scheduled_exec)
                scheduled_active = scheduled_exec._state.is_charging
            elif not any_price_level_charging and reason != "Scheduled charging is disabled":
                external_vehicle_vin, external_charge, external_guard_reason = (
                    await _find_external_scheduled_charging_vehicle(
                        self.hass,
                        self.config_entry,
                    )
                )
                if (
                    external_charge and reason == GRID_OUTAGE_REASON
                    and not (external_vehicle_vin and is_own_outage_charge(
                        self.hass, self.config_entry,
                        _outage_charge_ids(self.hass, self.config_entry, external_vehicle_vin),
                    ))
                ):
                    # The outage hold ends PowerSync's own charging only.
                    external_charge, external_guard_reason = (
                        False, "it was not started by PowerSync",
                    )
                if not external_charge and external_guard_reason != "no active external scheduled session":
                    _LOGGER.info(
                        "Scheduled charging leaving external session alone: %s",
                        external_guard_reason,
                    )
                if external_charge:
                    scheduled_reason = reason or "Scheduled charging inactive"
                    if self._external_scheduled_stop_recent(
                        external_vehicle_vin,
                        scheduled_reason,
                    ):
                        _LOGGER.info(
                            "Scheduled charging suppressing repeat external stop for %s: %s",
                            external_vehicle_vin or "configured charger",
                            scheduled_reason,
                        )
                    else:
                        _LOGGER.info(
                            "Scheduled charging stopping external session: %s",
                            scheduled_reason,
                        )
                        if await self._stop_external_scheduled_charging(
                            scheduled_reason,
                            vehicle_vin=external_vehicle_vin,
                        ):
                            self._record_external_scheduled_stop(
                                external_vehicle_vin,
                                scheduled_reason,
                            )
                            if reason == GRID_OUTAGE_REASON:
                                forget_outage_charge(
                                    self.hass, self.config_entry, _outage_charge_ids(
                                        self.hass, self.config_entry, external_vehicle_vin,
                                    ),
                                )
                            scheduled_exec.update_charging_state(False, scheduled_reason)
                            scheduled_exec._state.last_decision = "stopped"
                            scheduled_exec._state.last_decision_reason = scheduled_reason
                else:
                    self._last_external_scheduled_stop = None
            if not wants_charge and not scheduled_active and not scheduled_exec._pending_stops:
                await scheduled_exec.apply_preserve_home_battery(False, reason)
            scheduled_reason = scheduled_exec._state.last_decision_reason or reason

        self._active_modes = []
        reasons = []
        if scheduled_active:
            self._active_modes.append("Scheduled")
            reasons.append(scheduled_reason)
        if any_price_level_charging:
            self._active_modes.append("Price-Level")
            reasons.append("Per-vehicle Price-Level charging active")
        self._is_charging = bool(self._active_modes)
        self._last_reason = " | ".join(reasons) or scheduled_reason

    async def _stop_own_charges_for_outage(self) -> None:
        price_level = get_price_level_executor()
        if price_level:
            await price_level.stop_own_charges_for_outage()
        scheduled = get_scheduled_charging_executor()
        if scheduled and (
            scheduled._state.is_charging or scheduled._pending_stops
            or scheduled._has_scheduled_tesla_sessions()
        ):
            await scheduled._stop_charging(GRID_OUTAGE_REASON)
            await self._retry_scheduled_outage_stops(scheduled)

    async def _retry_scheduled_outage_stops(self, scheduled: "ScheduledChargingExecutor") -> None:
        """Resend a failed Stop while the car keeps charging off-grid.

        Normally an unconfirmed Stop is only observed. In an outage the car
        would drain the home battery until the house loses power.
        """
        now = datetime.now(timezone.utc)
        for vin, pending in list(scheduled._pending_stops.items()):
            last_sent = pending.get("resent_at") or pending["at"]
            if (now - last_sent).total_seconds() < OUTAGE_STOP_RETRY_SECONDS:
                continue
            if not await is_ev_actively_charging(self.hass, self.config_entry, vehicle_vin=vin):
                continue
            pending["resent_at"] = now
            _LOGGER.warning(
                "Scheduled charging: %s still charging after an unconfirmed Stop "
                "during a grid outage; sending Stop again", vin[:8],
            )
            if await self._stop_external_scheduled_charging(
                GRID_OUTAGE_REASON, vehicle_vin=vin,
            ):
                scheduled._pending_stops.pop(vin, None)

    def get_state(self) -> dict:
        """Get coordinator state for API."""
        return {
            "is_charging": self._is_charging,
            "active_modes": self._active_modes,
            "last_reason": self._last_reason,
        }


def _outage_non_tesla_evidence(
    hass: "HomeAssistant", config_entry: "ConfigEntry", loadpoint: str,
    params: Mapping[str, Any],
) -> Optional[bool]:
    """Return True/False from a current charger reading, or None without one."""
    if _has_current_non_tesla_charge(hass, config_entry, loadpoint):
        return True
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    charger_type = params.get("charger_type")
    if charger_type == "generic":
        return _generic_charger_charge_state(hass, params)
    if charger_type == "zaptec":
        from ..zaptec_state import cached_zaptec_charge_state

        return cached_zaptec_charge_state(entry_data, now=time.monotonic())
    if charger_type == "sigenergy":
        return False if is_current_ev_power_observation(
            entry_data.get("observed_sigenergy_charger_state_at")
        ) else None
    if charger_type == "ocpp":
        prefix = params.get("ocpp_charger_id")
        return _generic_charger_charge_state(hass, {
            "charger_status_entity": f"sensor.{prefix}_status_connector",
        })
    return None


async def _outage_tesla_evidence(
    hass: "HomeAssistant", config_entry: "ConfigEntry", vin: Optional[str],
) -> Optional[bool]:
    """Return True/False from the car's charging state, or None without one."""
    if await is_ev_actively_charging(hass, config_entry, vin):
        return True
    from .actions import _get_tesla_charging_state, _get_tesla_ev_entity

    if _get_tesla_charging_state(hass, vin):
        return False
    entity_id = await _get_tesla_ev_entity(
        hass, r"sensor\..*_charging(?:_\d+)?$", vin, warn_on_missing=False,
    )
    state = hass.states.get(entity_id) if entity_id else None
    known = state is not None and state.state not in ("unknown", "unavailable", "", None)
    return False if known else None


async def _outage_charging_loadpoints(
    hass: "HomeAssistant", config_entry: "ConfigEntry",
) -> List[Tuple[str, dict, Optional[bool]]]:
    """List what PowerSync can stop as (physical charge key, stop params, charging)."""
    from ..const import CONF_OCPP_ENABLED, CONF_ZAPTEC_STANDALONE_ENABLED
    from .actions import (
        DEFAULT_VEHICLE_ID,
        _dynamic_ev_state,
        _dynamic_session_holds_no_charge,
    )

    opts = {**config_entry.data, **config_entry.options}
    # A configured OCPP or Zaptec charger makes every car read as "home". A car
    # charging elsewhere must not be stopped, so ask for its own location.
    location_entry = SimpleNamespace(
        entry_id=config_entry.entry_id,
        data={**opts, CONF_OCPP_ENABLED: False, CONF_ZAPTEC_STANDALONE_ENABLED: False},
        options={},
    )
    vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    aliases = _paired_ble_aliases_for_fleet_vins(hass, config_entry, vehicles)
    vins = [v["vin"] for v in vehicles if v.get("vin") and v["vin"] not in aliases]
    sessions = {
        vid: state
        for vid, state in _dynamic_ev_state.get(config_entry.entry_id, {}).items()
        if state.get("active")
    }
    stored = getattr(
        hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("automation_store"),
        "_data", None,
    ) or {}
    profiles = [
        config.get("vehicle_id")
        for config in stored.get("vehicle_charging_configs", [])
        if isinstance(config, Mapping)
        and str(config.get("charger_type") or "tesla") != "tesla"
    ]
    configured = [None] if _configured_charger_type(opts) != "tesla" else []

    found: Dict[str, Tuple[dict, Optional[bool]]] = {}
    # Sessions first: stopping one also ends PowerSync's control of the car.
    for candidate in [*sessions, *configured, *profiles, *vins]:
        params = _build_dynamic_stop_params(
            hass, DOMAIN, config_entry, opts,
            vehicle_vin=candidate, stop_untracked=True, reason=GRID_OUTAGE_REASON,
        )
        session = sessions.get(candidate)
        if session:
            params = {**params, **{
                key: value for key, value in (session.get("params") or {}).items()
                if key.startswith(("charger_", "ocpp_", "sigenergy_")) and value is not None
            }}
        loadpoint = params.get("vehicle_id")
        if not loadpoint:
            continue
        # A session that is not parked at 0 A may be about to draw power.
        running = bool(session) and not _dynamic_session_holds_no_charge(session)
        charger_type = params.get("charger_type") or "tesla"
        if charger_type != "tesla":
            charger_key = f"{charger_type}:" + str(next((
                params[key] for key in (
                    "charger_switch_entity", "ocpp_charger_id", "charger_entity_id",
                    "sigenergy_charger_host",
                ) if params.get(key)
            ), ""))
            if charger_key not in found:
                found[charger_key] = (params, running or _outage_non_tesla_evidence(
                    hass, config_entry, loadpoint, params,
                ))
            if candidate not in vins or not outage_charger_stop_exhausted(
                hass, config_entry, charger_key, charging=found[charger_key][1],
            ):
                continue
            # The charger shows no charge, or its Stop did not end it. The car
            # may be on another charger, or this one may not report: ask the car.
            params = {
                "charger_type": "tesla", "vehicle_id": loadpoint, "vehicle_vin": loadpoint,
                "stop_untracked": True, "stop_reason": GRID_OUTAGE_REASON,
            }
            session, running = None, False
        elif candidate == DEFAULT_VEHICLE_ID and vins:
            continue  # The car's own VIN also ends the default session.
        key = f"tesla:{loadpoint}"
        if key in found:
            continue
        vin = None if loadpoint == DEFAULT_VEHICLE_ID else loadpoint
        location = await get_ev_location(hass, location_entry, vin)
        # A failed Stop has already ended the session that vouched for this car.
        ours = session or key in failed_outage_stops(hass, config_entry)
        if location != "home" and not (ours and location == "unknown"):
            continue
        found[key] = (params, running or await _outage_tesla_evidence(hass, config_entry, vin))
    return [(key, params, charging) for key, (params, charging) in found.items()]


async def stop_all_charging_for_outage(
    hass: "HomeAssistant", config_entry: "ConfigEntry",
) -> None:
    """Stop every car charging at home off-grid, whoever started it (#480).

    Runs only with the opt-in option on. The charging modes stop their own
    sessions first; this covers the rest and repeats a Stop that did not work.
    """
    if not ev_outage_stops_all_charging(hass, config_entry):
        return
    from .actions import DEFAULT_VEHICLE_ID, _action_stop_ev_charging_dynamic

    targets = await _outage_charging_loadpoints(hass, config_entry)
    known = {key for key, _params, _charging in targets}
    # A failed Stop has already ended its session, which can be the only record
    # of a charger without readings.
    for key, params in failed_outage_stops(hass, config_entry).items():
        if key in known or key.startswith("tesla:"):
            continue
        if params["vehicle_id"] == DEFAULT_VEHICLE_ID:
            # "_default" means "every session", and there is none left to stop.
            params = {**params, "vehicle_id": key, "vehicle_vin": key}
        targets.append((key, params, None))
    for key, params, charging in targets:
        loadpoint = str(params["vehicle_id"])
        if not outage_stop_due(
            hass, config_entry, key, loadpoint, dict(params), charging=charging,
        ):
            continue
        _LOGGER.warning("Grid outage: stopping car charging at %s", loadpoint[:8])
        params = {
            **params,
            "owner_mode": "grid_outage",
            # The stop can wait for the EV control lock; the grid may be back by then.
            "_ownership_recheck": lambda: ev_outage_stops_all_charging(hass, config_entry),
        }
        try:
            if await _action_stop_ev_charging_dynamic(hass, config_entry, params):
                note_outage_stop_accepted(hass, config_entry, key)
            else:
                _LOGGER.warning(
                    "Grid outage: Stop for %s was not accepted (%s); trying again in a minute",
                    loadpoint[:8], params.get("_rate_refusal_reason") or "no reason given",
                )
        except Exception as err:
            _LOGGER.error("Grid outage: could not stop %s: %s", loadpoint[:8], err)


# Global coordinator instance
_ev_charging_coordinator: Optional[EVChargingModeCoordinator] = None


def get_ev_charging_coordinator() -> Optional[EVChargingModeCoordinator]:
    """Get the global EV charging mode coordinator instance."""
    return _ev_charging_coordinator


def set_ev_charging_coordinator(coordinator: EVChargingModeCoordinator) -> None:
    """Set the global EV charging mode coordinator instance."""
    global _ev_charging_coordinator
    _ev_charging_coordinator = coordinator
