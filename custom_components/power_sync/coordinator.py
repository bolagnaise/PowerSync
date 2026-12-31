"""Data update coordinators for PowerSync with improved error handling."""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, date, timezone
import hashlib
import json
import logging
import math
import re
import time
from typing import TYPE_CHECKING, Any, Callable, Optional
import asyncio

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from .powerwall_control_http import async_get_clientsession, controlled_session
from . import solcast_proxy
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

# Dispatcher signal fired by AEMOPriceCoordinator when a new dispatch file is
# detected on NEMWEB (settled price for the period that just ended). TOU sync
# subscribes to this in __init__.py to issue exactly one tariff POST per
# 5-min period, aligned with AEMO's publish event instead of a fixed cron.
SIGNAL_AEMO_NEW_DISPATCH = "power_sync_aemo_new_dispatch"

from .const import (
    DOMAIN,
    UPDATE_INTERVAL_PRICES,
    UPDATE_INTERVAL_ENERGY,
    AMBER_API_BASE_URL,
    TESLEMETRY_API_BASE_URL,
    FLEET_API_BASE_URL,
    POWERSYNC_API_BASE_URL,
    POWERSYNC_AUTH_ME_URL,
    TESLA_PROVIDER_TESLEMETRY,
    TESLA_PROVIDER_FLEET_API,
    TESLA_PROVIDER_POWERSYNC,
    POWER_SYNC_USER_AGENT,
    DEFAULT_SOLCAST_ESTIMATE_TYPE,
    SOLCAST_ESTIMATE,
    SOLCAST_ESTIMATE10,
    SOLCAST_ESTIMATE90,
    DEFAULT_TWAP_WINDOW_DAYS,
    MIN_TWAP_SAMPLES,
    FLOW_POWER_MARKET_AVG,
    FLOW_POWER_KWATCH_REGIONS,
    CONF_FLEET_API_BASE_URL,
    CONF_MONITORING_MODE,
    CONF_DAILY_SUPPLY_CHARGE,
    CONF_MONTHLY_SUPPLY_CHARGE,
    CONF_POWERSYNC_CLIENT_INSTANCE_ID,
    TESLA_SITE_INFO_CACHE_TTL_SECONDS,
    TESLA_SITE_INFO_RETRY_SECONDS,
    TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS,
    CONF_SIGENERGY_CHARGER_ENABLED,
    CONF_SIGENERGY_CHARGER_TYPE,
    CONF_TESLA_BLE_VEHICLE_MAPPING,
    SIGENERGY_CHARGER_EVAC,
    SIGENERGY_CHARGER_EVDC,
)
from .sensitive_logging import obfuscate_log_arg, obfuscate_vin_tokens
from .battery_telemetry import oldest_entity_report, oldest_paired_report
from .demand_charge_config import (
    normalize_demand_charge_billing_day,
    normalize_demand_charge_days,
)
from .powerwall_control import ControlRequestStale
from .tesla_grid_control import (
    TESLA_GRID_WRITE_FENCED,
    TeslaGridWriteStatus,
    TeslaGridWriteOutcome,
    async_set_tesla_grid_charging_confirmed,
)
from .tesla_ble_mapping import (
    TeslaBleMappingError,
    parse_tesla_ble_vehicle_mapping,
)
from .teslemetry_sse import TeslemetryEnergySSEClient

if TYPE_CHECKING:
    from .inverters.solplanet_feedback import ExportSample

_SOLCAST_ESTIMATE_FIELDS = {
    SOLCAST_ESTIMATE: ("pv_estimate", "pv_estimate50"),
    SOLCAST_ESTIMATE10: ("pv_estimate10", "pv_estimate", "pv_estimate50"),
    SOLCAST_ESTIMATE90: ("pv_estimate90", "pv_estimate", "pv_estimate50"),
}


ENERGY_ACC_STORE_VERSION = 1
ENERGY_ACC_SAVE_DELAY = 300  # Flush at most every 5 minutes
ENERGY_ACC_PRICE_COVERAGE_SCHEMA = 5
SOLAREDGE_DAILY_TOTALS_STORE_VERSION = 1
LIFETIME_TOTALS_STORE_VERSION = 1
TESLA_OUTAGE_NOTIFY_FAILURES = 5
TESLA_OUTAGE_NOTIFY_MIN_SECONDS = 300
TESLEMETRY_STREAM_FRESH_SECONDS = 150
LIFETIME_TOTAL_KEYS = (
    "lifetime_solar_kwh",
    "lifetime_grid_import_kwh",
    "lifetime_grid_export_kwh",
    "lifetime_battery_charged_kwh",
    "lifetime_battery_discharged_kwh",
    "lifetime_home_kwh",
)
LIFETIME_DAY_ANCHOR_KEY = "day_anchor"
# Longest offline gap replayed from Tesla Day history before re-seeding.
LIFETIME_DAY_CATCHUP_MAX_DAYS = 31
# Bound Tesla calendar_history calls per hourly lifetime refresh.
LIFETIME_DAY_FETCHES_PER_REFRESH = 4


_TERMINAL_GRID_STATUS_VALUES = {
    "active": "Active",
    "systemgridconnected": "SystemGridConnected",
    "inactive": "Inactive",
    "islanded": "Islanded",
    "off-grid": "Off-Grid",
    "systemislandedactive": "SystemIslandedActive",
}


def _terminal_grid_status(value: Any) -> str | None:
    """Return a canonical terminal grid status, or None while state is unknown."""
    if not isinstance(value, str):
        return None
    return _TERMINAL_GRID_STATUS_VALUES.get(value.strip().lower())


def _grid_status_is_off_grid(value: Any) -> bool | None:
    """Return the terminal grid mode without collapsing unknown transitions."""
    status = _terminal_grid_status(value)
    if status is None:
        return None
    return status in {"Inactive", "Islanded", "Off-Grid", "SystemIslandedActive"}


# Tesla's cloud aggregate can lag the BLE/Fleet EV reading by a full refresh
# interval even when its own timestamp equals the poll time (Discord #463).
_SITE_AGGREGATE_EV_HISTORY_SECONDS = 120.0
# Integer-kW EV sources (BLE) can legitimately read up to ~1 kW above the
# metered draw, so only a larger excess proves the aggregate predates the EV.
_SITE_AGGREGATE_EV_LOAD_TOLERANCE_KW = 1.0


def _ev_power_consistent_with_site_aggregate(
    ev_power_kw: float,
    raw_load_kw: float | None,
    history: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    now: float,
) -> float:
    """Return the EV draw the site aggregate can actually contain.

    The site load includes the EV behind the meter, so an aggregate whose load
    is well below the current EV reading was measured before the car ramped.
    Pairing it with the current reading counts the ramp twice.  In that case use
    the newest recent EV reading that fits inside the aggregate's load, or clamp
    to that load.  Consistent samples are returned unchanged, so a genuinely
    fresh aggregate is never under-counted during a ramp.
    """
    if raw_load_kw is None:
        return ev_power_kw
    try:
        load_kw = max(0.0, float(raw_load_kw))
        current_kw = float(ev_power_kw)
    except (TypeError, ValueError):
        return ev_power_kw
    if not (math.isfinite(load_kw) and math.isfinite(current_kw)):
        return ev_power_kw
    if current_kw <= load_kw + _SITE_AGGREGATE_EV_LOAD_TOLERANCE_KW:
        return ev_power_kw
    for observed_at, value_kw in reversed(tuple(history)):
        if now - observed_at > _SITE_AGGREGATE_EV_HISTORY_SECONDS:
            break
        if 0.0 <= value_kw <= load_kw:
            return value_kw
    return load_kw


def _mapped_tesla_other_charger_power_kw(
    entry: Any,
    vehicles: list[dict[str, Any]],
    connector_vehicle_ids: set[str] | None = None,
) -> float:
    """Return power for a mapped Tesla proven separate from an idle connector.

    A zero from Tesla's native Wall Connector telemetry is authoritative for
    that connector, but not for a second vehicle charging through a UMC.  In
    the common payload where the connector has no VIN, require two explicitly
    mapped vehicles: one actively charging and a different one connected but
    idle.  If the connector does identify its VIN, any other mapped charging
    vehicle is independently attributable.
    """
    config = {
        **getattr(entry, "data", {}),
        **getattr(entry, "options", {}),
    }
    try:
        mapping = parse_tesla_ble_vehicle_mapping(
            config.get(CONF_TESLA_BLE_VEHICLE_MAPPING)
        )
    except TeslaBleMappingError:
        return 0.0
    if len(mapping) < 2:
        return 0.0

    connector_ids = {
        str(vehicle_id).strip().upper()
        for vehicle_id in (connector_vehicle_ids or set())
        if vehicle_id
    }
    active_power_by_vin: dict[str, float] = {}
    connected_idle_vins: set[str] = set()
    for vehicle in vehicles:
        vehicle_id = ""
        for candidate_id in (
            vehicle.get("vehicle_id"),
            vehicle.get("bridge_vehicle_id"),
        ):
            normalized_id = str(candidate_id or "").strip().upper()
            if normalized_id in mapping:
                vehicle_id = normalized_id
                break
        if vehicle_id not in mapping:
            continue
        try:
            power_kw = max(0.0, float(vehicle.get("ev_power_kw") or 0.0))
        except (TypeError, ValueError):
            continue
        if vehicle.get("is_charging") and power_kw > 0.05:
            active_power_by_vin[vehicle_id] = max(
                active_power_by_vin.get(vehicle_id, 0.0),
                power_kw,
            )
        elif vehicle.get("is_connected"):
            connected_idle_vins.add(vehicle_id)

    distinct_active_power = sum(
        power_kw
        for vehicle_id, power_kw in active_power_by_vin.items()
        if vehicle_id not in connector_ids
    )
    if distinct_active_power <= 0.05:
        return 0.0
    if connector_ids:
        return distinct_active_power

    # An unidentified idle connector is only separable when another explicitly
    # mapped Tesla is simultaneously observed connected-but-idle.
    if connected_idle_vins - set(active_power_by_vin):
        return distinct_active_power
    return 0.0


def normalize_custom_power_kw(value: Any, unit: str = "") -> float | None:
    """Normalize custom HA power telemetry to finite kW."""
    if value is None:
        return None
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric_value):
        return None

    normalized_unit = str(unit or "").strip().lower()
    if normalized_unit in ("w", "watt", "watts"):
        return numeric_value / 1000.0
    if normalized_unit in ("mw", "megawatt", "megawatts"):
        return numeric_value * 1000.0
    if normalized_unit in ("kw", "kilowatt", "kilowatts"):
        return numeric_value
    return numeric_value / 1000.0 if abs(numeric_value) > 100 else numeric_value


def _finite_float(value: Any) -> float | None:
    """Return a finite numeric value, preserving missing/invalid telemetry."""
    if isinstance(value, bool):
        return None
    try:
        numeric_value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric_value if math.isfinite(numeric_value) else None


def _foxess_direct_grid_power(raw_grid_kw: Any) -> tuple[float, bool]:
    """Normalize direct FoxESS grid power and retain raw validity."""
    grid_kw = _finite_float(raw_grid_kw)
    return (grid_kw if grid_kw is not None else 0.0, grid_kw is not None)


def _foxess_entity_grid_power_valid(
    telemetry_ready: bool,
    raw_grid_kw: Any,
) -> tuple[float, bool]:
    """Validate entity-bridge readiness and the current grid reading."""
    grid_kw = _finite_float(raw_grid_kw)
    valid = telemetry_ready is True and grid_kw is not None
    return (grid_kw if grid_kw is not None else 0.0, valid)


def _foxess_cloud_grid_power(
    meter_w: Any,
    consumption_w: Any,
    feedin_w: Any,
) -> tuple[float, bool]:
    """Resolve cloud grid power from a finite meter or finite import/export pair."""
    meter_value = _finite_float(meter_w)
    if meter_value is not None:
        return meter_value / 1000.0, True

    import_value = _finite_float(consumption_w)
    export_value = _finite_float(feedin_w)
    if import_value is None or export_value is None:
        return 0.0, False

    grid_kw = (import_value - export_value) / 1000.0
    if not math.isfinite(grid_kw):
        return 0.0, False
    return grid_kw, True


def _merge_foxess_entity_daily_energy(
    energy_summary: dict[str, Any],
    status: dict[str, Any],
    ct2_energy_summary: dict[str, Any] | None = None,
) -> None:
    """Merge FoxESS entity totals, combining a separate positive CT2 total."""
    for status_key, summary_key in (
        ("daily_grid_import_kwh", "grid_import_today_kwh"),
        ("daily_grid_export_kwh", "grid_export_today_kwh"),
        ("daily_battery_charge_kwh", "charge_today_kwh"),
        ("daily_battery_discharge_kwh", "discharge_today_kwh"),
    ):
        value = _finite_float(status.get(status_key))
        if value is None or value < 0:
            continue
        energy_summary[summary_key] = round(float(value), 3)

    dc_solar_kwh = _finite_float(status.get("daily_solar_energy_kwh"))
    if dc_solar_kwh is None or dc_solar_kwh < 0:
        return
    ct2_solar_kwh = 0.0
    if isinstance(ct2_energy_summary, dict):
        raw_ct2_solar_kwh = _finite_float(ct2_energy_summary.get("pv_today_kwh"))
        if raw_ct2_solar_kwh is not None and raw_ct2_solar_kwh > 0:
            ct2_solar_kwh = raw_ct2_solar_kwh
    energy_summary["pv_today_kwh"] = round(
        float(dc_solar_kwh) + ct2_solar_kwh,
        3,
    )


def _configured_sungrow_ac_inverter_attributes(
    hass: HomeAssistant,
    entry_id: str,
    expected_source_id: str,
) -> dict[str, Any]:
    """Return telemetry from the separately configured Sungrow AC inverter."""
    attrs = (
        hass.data.get(DOMAIN, {})
        .get(entry_id, {})
        .get("inverter_attributes")
        or {}
    )
    if not isinstance(attrs, dict):
        return {}
    if str(attrs.get("brand") or "").strip().lower() != "sungrow":
        return {}
    if attrs.get("inverter_source_id") != expected_source_id:
        return {}
    return attrs


def _inverter_poll_datetime(attrs: dict[str, Any]) -> datetime | None:
    """Parse the AC inverter poll timestamp when one is available."""
    raw_value = attrs.get("last_poll")
    if not raw_value:
        return None
    try:
        return datetime.fromisoformat(str(raw_value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _configured_ac_inverter_power_kw(
    hass: HomeAssistant,
    entry_id: str,
    expected_source_id: str,
) -> float:
    """Return fresh output from the separately configured AC inverter in kW."""
    attrs = _configured_sungrow_ac_inverter_attributes(
        hass, entry_id, expected_source_id
    )
    polled_at = _inverter_poll_datetime(attrs)
    if polled_at is None:
        return 0.0
    now = dt_util.now()
    if polled_at.tzinfo is None and now.tzinfo is not None:
        polled_at = polled_at.replace(tzinfo=now.tzinfo)
    elif polled_at.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=polled_at.tzinfo)
    poll_age = (now - polled_at).total_seconds()
    if poll_age < -5 or poll_age > 120:
        return 0.0

    power_w = attrs.get("power_output_w")
    if power_w is None:
        power_w = attrs.get("dc_power")
    try:
        power_kw = float(power_w or 0) / 1000.0
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, power_kw) if math.isfinite(power_kw) else 0.0


def _configured_ac_inverter_daily_energy_kwh(
    hass: HomeAssistant,
    entry_id: str,
    expected_source_id: str,
) -> float | None:
    """Return today's separately configured AC inverter generation counter."""
    attrs = _configured_sungrow_ac_inverter_attributes(
        hass, entry_id, expected_source_id
    )
    value = attrs.get("daily_pv_generation")
    if value is None:
        return None

    recorded_date = attrs.get("daily_pv_generation_date")
    if not recorded_date:
        polled_at = _inverter_poll_datetime(attrs)
        recorded_date = polled_at.date().isoformat() if polled_at else None
    if recorded_date != dt_util.now().date().isoformat():
        return None

    try:
        energy_kwh = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(energy_kwh):
        return None
    return max(0.0, energy_kwh)


def _is_night_for_solar_telemetry(hass: HomeAssistant) -> bool:
    """Return whether real solar telemetry should be impossible or near-zero."""
    try:
        sun_state = getattr(hass, "states", None).get("sun.sun")
        if sun_state is not None:
            if sun_state.state == "below_horizon":
                return True
            if sun_state.state == "above_horizon":
                return False
    except Exception:
        pass

    local_hour = dt_util.now().hour
    return local_hour >= 18 or local_hour < 6


def _stored_battery_health_capacity_kwh(hass: HomeAssistant, entry_id: str) -> float | None:
    """Return the latest BMS-scanned current Powerwall capacity in kWh."""
    health = (
        hass.data.get(DOMAIN, {})
        .get(entry_id, {})
        .get("battery_health")
        or {}
    )
    capacity_wh = health.get("current_capacity_wh")
    try:
        capacity_kwh = float(capacity_wh) / 1000.0
    except (TypeError, ValueError):
        return None
    return round(capacity_kwh, 2) if capacity_kwh > 0 else None


class EnergyAccumulator:
    """Accumulates daily energy totals from instantaneous power readings.

    Integrates power (kW) over time to estimate daily energy (kWh).
    Resets at local midnight. Persisted via HA Store to survive restarts.
    """

    def __init__(self, hass: HomeAssistant | None = None, store_key: str = "", entry_id: str = "") -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._last_update: datetime | None = None
        self._last_date: Any = None
        self.solar_kwh: float = 0.0
        self._solar_segment: str | None = None
        self._solar_interval_valid = True
        self._solar_segment_seen = False
        self._solar_partial_today = False
        self._solar_partial_mtd = False
        self._solar_valid_until: float | None = None
        self._solar_cutover_pending = False
        self._solar_load_interval_valid = True
        self.grid_import_kwh: float = 0.0
        self.grid_export_kwh: float = 0.0
        self.battery_charge_kwh: float = 0.0
        self.battery_discharge_kwh: float = 0.0
        self.load_kwh: float = 0.0
        self.import_cost_today: float = 0.0
        self.export_earnings_today: float = 0.0
        self._daily_cost_state: dict = {}
        self._daily_cost_tracker: Any = None
        self.import_cost_covered_kwh: float = 0.0
        self.export_earnings_covered_kwh: float = 0.0
        # Home Load coverage is sized like priced coverage: how long, and
        # roughly how much energy, was integrated without a Home Load reading.
        self._load_measured_hours = 0.0
        self._load_gap_hours = 0.0
        self._load_gap_kwh = 0.0
        self._mtd_load_measured_hours = 0.0
        self._mtd_load_gap_hours = 0.0
        self._mtd_load_gap_kwh = 0.0
        # A latch stored before the gap was measured has no known size.
        self._load_gap_unsized_today = False
        self._load_gap_unsized_mtd = False
        self.mtd_solar_kwh: float = 0.0
        self.mtd_grid_import_kwh: float = 0.0
        self.mtd_grid_export_kwh: float = 0.0
        self.mtd_battery_charge_kwh: float = 0.0
        self.mtd_battery_discharge_kwh: float = 0.0
        self.mtd_load_kwh: float = 0.0
        self.mtd_import_cost: float = 0.0
        self.mtd_export_earnings: float = 0.0
        self.mtd_import_cost_covered_kwh: float = 0.0
        self.mtd_export_earnings_covered_kwh: float = 0.0
        # Sungrow's daily register can prove energy that the power-sample
        # accumulator did not see.  Keep that unpriced energy separate from
        # the accumulator totals: it must make coverage fail closed, but it
        # must never manufacture a cost or claim that an interval was priced.
        self._hardware_daily_import_coverage_gap_kwh: float = 0.0
        self._hardware_daily_export_coverage_gap_kwh: float = 0.0
        self._mtd_hardware_import_coverage_gap_kwh: float = 0.0
        self._mtd_hardware_export_coverage_gap_kwh: float = 0.0
        # A daily hardware gap that is material at daily scale must remain a
        # coverage failure for the month.  Raw kWh alone is not enough: the
        # proportional MTD tolerance can otherwise dilute a proved daily
        # failure below the monthly threshold.
        self._hardware_daily_import_coverage_partial = False
        self._hardware_daily_export_coverage_partial = False
        self._mtd_hardware_import_coverage_partial = False
        self._mtd_hardware_export_coverage_partial = False
        self._last_month: Any = None
        self._store: Store | None = None
        self._save_pending = False
        if hass and store_key:
            self._store = Store(
                hass,
                ENERGY_ACC_STORE_VERSION,
                f"power_sync.energy_acc.{store_key}",
            )

    @property
    def _load_accounting_partial_today(self) -> bool:
        """Whether today's Home Load gap is too large to publish an average."""
        return self._load_gap_unsized_today or self._load_coverage_is_partial(
            self._load_measured_hours, self._load_gap_hours,
            self.load_kwh, self._load_gap_kwh,
        )

    @property
    def _load_accounting_partial_mtd(self) -> bool:
        """Whether the month's Home Load gap is too large to publish."""
        return self._load_gap_unsized_mtd or self._load_coverage_is_partial(
            self._mtd_load_measured_hours, self._mtd_load_gap_hours,
            self.mtd_load_kwh, self._mtd_load_gap_kwh,
        )

    def _load_coverage_is_partial(
        self,
        measured_hours: float,
        gap_hours: float,
        measured_kwh: float,
        gap_kwh: float,
    ) -> bool:
        """Judge a Home Load gap by both time (2 %) and estimated energy.

        Energy alone could miss a hole whose power readings were also absent;
        time alone could miss a short hole during a very heavy load.  Time has
        no absolute allowance, so a gap just after midnight withholds the
        average until enough of the day has been measured.
        """
        return gap_hours > (
            measured_hours + gap_hours
        ) * 0.02 or self._priced_coverage_is_partial(
            measured_kwh, measured_kwh + gap_kwh
        )

    async def async_restore(self) -> None:
        """Restore accumulated energy from persistent storage."""
        if not self._store:
            return
        try:
            data = await self._store.async_load()
        except Exception as e:
            _LOGGER.warning("Failed to load persisted energy accumulator: %s", e)
            return
        if not data:
            return
        self._daily_cost_state = data.get("daily_cost_state") or {}
        stored_date = data.get("date")
        now = dt_util.now()
        today = now.strftime("%Y-%m-%d")
        migrated_legacy_coverage = False
        try:
            stored_schema = int(data.get("price_coverage_schema", 0) or 0)
        except (TypeError, ValueError):
            stored_schema = 0
        if stored_date == today:
            self.solar_kwh = float(data.get("solar_kwh", 0.0))
            self._solar_segment = data.get("solar_segment")
            self._solar_segment_seen = bool(data.get("solar_segment_seen", False))
            self._solar_partial_today = bool(data.get("solar_partial_today", False))
        if data.get("month") == now.strftime("%Y-%m"):
            self._solar_partial_mtd = bool(data.get("solar_partial_mtd", False))
        if stored_date == today:
            self.grid_import_kwh = float(data.get("grid_import_kwh", 0.0))
            self.grid_export_kwh = float(data.get("grid_export_kwh", 0.0))
            self.battery_charge_kwh = float(data.get("battery_charge_kwh", 0.0))
            self.battery_discharge_kwh = float(data.get("battery_discharge_kwh", 0.0))
            self.load_kwh = float(data.get("load_kwh", 0.0))
            self.import_cost_today = float(data.get("import_cost_today", 0.0))
            self.export_earnings_today = float(data.get("export_earnings_today", 0.0))
            self.import_cost_covered_kwh = float(
                data.get("import_cost_covered_kwh", 0.0)
            )
            self.export_earnings_covered_kwh = float(
                data.get("export_earnings_covered_kwh", 0.0)
            )
            # Migrate a same-day payload written before the priced-coverage
            # counters shipped.  That code accumulated cost in the *same*
            # branch as energy, so its stored cost already corresponds to the
            # energy stored beside it; defaulting the counters to zero instead
            # made a legacy payload indistinguishable from a total coverage
            # hole and blanked the cost sensors for the rest of the day.
            #
            # Keyed on the counters being absent, not on the schema marker:
            # the marker only shipped one release after the counters, so
            # payloads from that gap carry real counters and must be trusted.
            if (
                "import_cost_covered_kwh" not in data
                and "import_cost_today" in data
            ):
                self.import_cost_covered_kwh = self.grid_import_kwh
                migrated_legacy_coverage = True
            if (
                "export_earnings_covered_kwh" not in data
                and "export_earnings_today" in data
            ):
                self.export_earnings_covered_kwh = self.grid_export_kwh
                migrated_legacy_coverage = True
            self._load_measured_hours = float(data.get("load_measured_hours", 0.0))
            self._load_gap_hours = float(data.get("load_gap_hours", 0.0))
            self._load_gap_kwh = float(data.get("load_gap_kwh", 0.0))
            # Payloads without a measured gap only recorded that one existed.
            self._load_gap_unsized_today = bool(
                data.get(
                    "load_gap_unsized_today",
                    data.get("load_accounting_partial_today", False),
                )
            )
            self._hardware_daily_import_coverage_gap_kwh = max(
                0.0, float(data.get("hardware_daily_import_coverage_gap_kwh", 0.0))
            )
            self._hardware_daily_export_coverage_gap_kwh = max(
                0.0, float(data.get("hardware_daily_export_coverage_gap_kwh", 0.0))
            )
            self._hardware_daily_import_coverage_partial = bool(
                data.get(
                    "hardware_daily_import_coverage_partial",
                    self._priced_coverage_is_partial(
                        self.import_cost_covered_kwh,
                        self.grid_import_kwh
                        + self._hardware_daily_import_coverage_gap_kwh,
                    ),
                )
            )
            self._hardware_daily_export_coverage_partial = bool(
                data.get(
                    "hardware_daily_export_coverage_partial",
                    self._priced_coverage_is_partial(
                        self.export_earnings_covered_kwh,
                        self.grid_export_kwh
                        + self._hardware_daily_export_coverage_gap_kwh,
                    ),
                )
            )
            _LOGGER.info(
                "Restored energy accumulator: solar=%.2f grid_in=%.2f grid_out=%.2f "
                "charge=%.2f discharge=%.2f load=%s kWh, cost=$%.2f earn=$%.2f (date=%s)",
                self.solar_kwh, self.grid_import_kwh, self.grid_export_kwh,
                self.battery_charge_kwh, self.battery_discharge_kwh, self.load_kwh,
                self.import_cost_today, self.export_earnings_today,
                stored_date,
            )
            # A restored same-day snapshot is already associated with the
            # current local day.  Keep that ownership marker so the first
            # update after a reload does not treat the restored totals as
            # stale and reset them.
            self._last_date = now.date()
        else:
            _LOGGER.debug(
                "Energy accumulator data from %s (today=%s), starting fresh",
                stored_date, today,
            )
        stored_month = data.get("month")
        current_month = now.strftime("%Y-%m")
        if stored_month == current_month:
            self.mtd_solar_kwh = float(data.get("mtd_solar_kwh", 0.0))
            self.mtd_grid_import_kwh = float(data.get("mtd_grid_import_kwh", 0.0))
            self.mtd_grid_export_kwh = float(data.get("mtd_grid_export_kwh", 0.0))
            self.mtd_battery_charge_kwh = float(data.get("mtd_battery_charge_kwh", 0.0))
            self.mtd_battery_discharge_kwh = float(data.get("mtd_battery_discharge_kwh", 0.0))
            self.mtd_load_kwh = float(data.get("mtd_load_kwh", 0.0))
            self.mtd_import_cost = float(data.get("mtd_import_cost", 0.0))
            self.mtd_export_earnings = float(data.get("mtd_export_earnings", 0.0))
            self.mtd_import_cost_covered_kwh = float(
                data.get("mtd_import_cost_covered_kwh", 0.0)
            )
            self.mtd_export_earnings_covered_kwh = float(
                data.get("mtd_export_earnings_covered_kwh", 0.0)
            )
            self._mtd_hardware_import_coverage_gap_kwh = max(
                0.0, float(data.get("mtd_hardware_import_coverage_gap_kwh", 0.0))
            )
            self._mtd_hardware_export_coverage_gap_kwh = max(
                0.0, float(data.get("mtd_hardware_export_coverage_gap_kwh", 0.0))
            )
            self._mtd_hardware_import_coverage_partial = bool(
                data.get("mtd_hardware_import_coverage_partial", False)
            )
            self._mtd_hardware_export_coverage_partial = bool(
                data.get("mtd_hardware_export_coverage_partial", False)
            )
            # Same one-time migration for the month-to-date buckets.  Without
            # it, Avg Cost per kWh (Month) stayed unknown until the next month
            # rollover for every install that upgraded mid-month.
            if (
                "mtd_import_cost_covered_kwh" not in data
                and "mtd_import_cost" in data
            ):
                self.mtd_import_cost_covered_kwh = self.mtd_grid_import_kwh
                migrated_legacy_coverage = True
            if (
                "mtd_export_earnings_covered_kwh" not in data
                and "mtd_export_earnings" in data
            ):
                self.mtd_export_earnings_covered_kwh = self.mtd_grid_export_kwh
                migrated_legacy_coverage = True
            # A counter-present MTD coverage deficit is evidence, not a schema
            # migration gap.  Schemas 1 and 2 were both written after priced
            # coverage counters existed, and can therefore contain genuine
            # missing-price intervals.  The marker cannot distinguish those
            # from the old mid-month counter-start issue.  Preserve the raw
            # counters and fail closed rather than turn a partial total into a
            # false complete value.  The unambiguous key-absence migrations
            # above still recover payloads that predate the counters entirely.
            self._mtd_load_measured_hours = float(
                data.get("mtd_load_measured_hours", 0.0)
            )
            self._mtd_load_gap_hours = float(data.get("mtd_load_gap_hours", 0.0))
            self._mtd_load_gap_kwh = float(data.get("mtd_load_gap_kwh", 0.0))
            self._load_gap_unsized_mtd = bool(
                data.get(
                    "load_gap_unsized_mtd",
                    data.get("load_accounting_partial_mtd", False),
                )
            )
            # Releases before v2.12.1153 latched the month's Home Load
            # accounting on samples that integrated nothing at all - the first
            # sample after a restart, or one past the 6-minute staleness guard.
            # That fix stopped the latch being set wrongly but left every
            # already-stored latch in place, and the latch clears only at month
            # rollover, so Avg Cost per kWh (Month) stayed Unknown for the rest
            # of the month even after updating.  Clear a latch written before
            # this schema once; a material Home Load gap is measured afresh.
            if stored_schema < 2 and self._load_gap_unsized_mtd:
                self._load_gap_unsized_mtd = False
                migrated_legacy_coverage = True
            # Persist the full year-month rather than only the numeric month;
            # January of a new year must not inherit December/January totals.
            self._last_month = current_month

            # If Home Assistant stopped before the first poll after midnight,
            # today's hardware-only gap was saved in the daily bucket.  The
            # normal rollover below never got a chance to move it into MTD,
            # so recover it once while the stored month is still current.
            if stored_date != today:
                stored_import_gap = max(
                    0.0,
                    float(data.get("hardware_daily_import_coverage_gap_kwh", 0.0)),
                )
                stored_export_gap = max(
                    0.0,
                    float(data.get("hardware_daily_export_coverage_gap_kwh", 0.0)),
                )
                if stored_import_gap or stored_export_gap:
                    self._mtd_hardware_import_coverage_gap_kwh += stored_import_gap
                    self._mtd_hardware_export_coverage_gap_kwh += stored_export_gap
                    self._mtd_hardware_import_coverage_partial = (
                        self._mtd_hardware_import_coverage_partial
                        or bool(
                            data.get(
                                "hardware_daily_import_coverage_partial",
                                self._priced_coverage_is_partial(
                                    float(data.get("import_cost_covered_kwh", 0.0)),
                                    float(data.get("grid_import_kwh", 0.0))
                                    + stored_import_gap,
                                ),
                            )
                        )
                    )
                    self._mtd_hardware_export_coverage_partial = (
                        self._mtd_hardware_export_coverage_partial
                        or bool(
                            data.get(
                                "hardware_daily_export_coverage_partial",
                                self._priced_coverage_is_partial(
                                    float(data.get("export_earnings_covered_kwh", 0.0)),
                                    float(data.get("grid_export_kwh", 0.0))
                                    + stored_export_gap,
                                ),
                            )
                        )
                    )
                    self._hardware_daily_import_coverage_gap_kwh = 0.0
                    self._hardware_daily_export_coverage_gap_kwh = 0.0
                    migrated_legacy_coverage = True

        if migrated_legacy_coverage:
            _LOGGER.info(
                "Migrated legacy energy accumulator payload to priced coverage: "
                "import=%.3f/%.3f kWh export=%.3f/%.3f kWh "
                "(mtd import=%.3f/%.3f kWh export=%.3f/%.3f kWh)",
                self.import_cost_covered_kwh, self.grid_import_kwh,
                self.export_earnings_covered_kwh, self.grid_export_kwh,
                self.mtd_import_cost_covered_kwh, self.mtd_grid_import_kwh,
                self.mtd_export_earnings_covered_kwh, self.mtd_grid_export_kwh,
            )
            # Persist the migrated counters so priced_energy_kwh stays
            # self-consistent and the migration runs at most once per install.
            self._schedule_save()

    async def async_flush(self) -> None:
        """Immediately write current energy data to persistent storage.

        Called during integration unload so the next restore gets the latest
        values, preventing total_increasing sensors from going backwards.
        """
        if not self._store:
            return
        self._save_pending = False
        await self._store.async_save(self._data_to_save())

    def _schedule_save(self) -> None:
        """Checkpoint live totals without postponing an already pending write."""
        if not self._store or getattr(self, "_save_pending", False):
            return
        # Store.async_delay_save debounces: calling it on every telemetry poll
        # postpones the write forever while polls arrive faster than the delay.
        # Keep one deadline and serialize the latest totals when it fires.
        self._save_pending = True

        def snapshot() -> dict:
            self._save_pending = False
            return self._data_to_save()

        self._store.async_delay_save(
            snapshot,
            ENERGY_ACC_SAVE_DELAY,
        )

    def _data_to_save(self) -> dict:
        """Return energy data dict for Store serialization."""
        now = dt_util.now()
        # Delayed Store callbacks can run after local midnight.  Daily and
        # MTD totals belong to the period of the last update, not necessarily
        # the wall-clock time at which serialization happens.
        stored_date = self._last_date or now.date()
        stored_month = self._last_month or stored_date.strftime("%Y-%m")
        return {
            "date": stored_date.strftime("%Y-%m-%d"),
            "daily_cost_state": (
                self._daily_cost_tracker.state
                if self._daily_cost_tracker is not None else self._daily_cost_state
            ),
            "solar_kwh": round(self.solar_kwh, 4),
            "solar_segment": self._solar_segment,
            "solar_segment_seen": self._solar_segment_seen,
            "solar_partial_today": self._solar_partial_today,
            "solar_partial_mtd": self._solar_partial_mtd,
            "grid_import_kwh": round(self.grid_import_kwh, 4),
            "grid_export_kwh": round(self.grid_export_kwh, 4),
            "battery_charge_kwh": round(self.battery_charge_kwh, 4),
            "battery_discharge_kwh": round(self.battery_discharge_kwh, 4),
            "load_kwh": round(self.load_kwh, 4),
            "import_cost_today": round(self.import_cost_today, 4),
            "export_earnings_today": round(self.export_earnings_today, 4),
            "import_cost_covered_kwh": round(self.import_cost_covered_kwh, 4),
            "export_earnings_covered_kwh": round(
                self.export_earnings_covered_kwh, 4
            ),
            "load_accounting_partial_today": self._load_accounting_partial_today,
            "price_coverage_schema": ENERGY_ACC_PRICE_COVERAGE_SCHEMA,
            "month": stored_month,
            "mtd_solar_kwh": round(self.mtd_solar_kwh, 4),
            "mtd_grid_import_kwh": round(self.mtd_grid_import_kwh, 4),
            "mtd_grid_export_kwh": round(self.mtd_grid_export_kwh, 4),
            "mtd_battery_charge_kwh": round(self.mtd_battery_charge_kwh, 4),
            "mtd_battery_discharge_kwh": round(self.mtd_battery_discharge_kwh, 4),
            "mtd_load_kwh": round(self.mtd_load_kwh, 4),
            "mtd_import_cost": round(self.mtd_import_cost, 4),
            "mtd_export_earnings": round(self.mtd_export_earnings, 4),
            "mtd_import_cost_covered_kwh": round(
                self.mtd_import_cost_covered_kwh, 4
            ),
            "mtd_export_earnings_covered_kwh": round(
                self.mtd_export_earnings_covered_kwh, 4
            ),
            "hardware_daily_import_coverage_gap_kwh": round(
                self._hardware_daily_import_coverage_gap_kwh, 4
            ),
            "hardware_daily_export_coverage_gap_kwh": round(
                self._hardware_daily_export_coverage_gap_kwh, 4
            ),
            "mtd_hardware_import_coverage_gap_kwh": round(
                self._mtd_hardware_import_coverage_gap_kwh, 4
            ),
            "mtd_hardware_export_coverage_gap_kwh": round(
                self._mtd_hardware_export_coverage_gap_kwh, 4
            ),
            "hardware_daily_import_coverage_partial": (
                self._hardware_daily_import_coverage_partial
            ),
            "hardware_daily_export_coverage_partial": (
                self._hardware_daily_export_coverage_partial
            ),
            "mtd_hardware_import_coverage_partial": (
                self._mtd_hardware_import_coverage_partial
            ),
            "mtd_hardware_export_coverage_partial": (
                self._mtd_hardware_export_coverage_partial
            ),
            "load_accounting_partial_mtd": self._load_accounting_partial_mtd,
            "load_measured_hours": round(self._load_measured_hours, 6),
            "load_gap_hours": round(self._load_gap_hours, 6),
            "load_gap_kwh": round(self._load_gap_kwh, 4),
            "load_gap_unsized_today": self._load_gap_unsized_today,
            "mtd_load_measured_hours": round(self._mtd_load_measured_hours, 6),
            "mtd_load_gap_hours": round(self._mtd_load_gap_hours, 6),
            "mtd_load_gap_kwh": round(self._mtd_load_gap_kwh, 4),
            "load_gap_unsized_mtd": self._load_gap_unsized_mtd,
        }

    def update(
        self,
        solar_kw: float,
        grid_kw: float,
        battery_kw: float,
        load_kw: float | None,
        buy_price_per_kwh: float | None = None,
        sell_price_per_kwh: float | None = None,
    ) -> None:
        """Update accumulators with current power readings.

        Sign conventions (standard PowerSync format):
            solar_kw: always >= 0
            grid_kw: positive = importing, negative = exporting
            battery_kw: positive = discharging, negative = charging
            load_kw: always >= 0

        Optional cost tracking:
            buy_price_per_kwh: current import price in $/kWh (None = skip cost tracking)
            sell_price_per_kwh: current export/feed-in price in $/kWh (None = skip cost tracking)
        """
        now = dt_util.now()  # Local time for midnight reset
        solar_sample = getattr(self, "_site_solar_sample", None)
        solar_segment = solar_sample.segment if solar_sample is not None else None
        solar_valid = solar_sample.valid if solar_sample is not None else True
        if solar_sample is not None:
            solar_valid = solar_valid and solar_sample.valid_until is not None and now.timestamp() <= solar_sample.valid_until
        solar_valid = solar_valid and not self._solar_cutover_pending
        solar_changed = solar_segment != self._solar_segment
        solar_interval_valid = (
            solar_valid and self._solar_interval_valid and not solar_changed
            and (solar_sample is None or (
                self._solar_valid_until is not None and now.timestamp() <= self._solar_valid_until))
        )
        incoming_load_valid = load_kw is not None
        if solar_sample is not None and solar_sample.load_is_derived and (
            not solar_interval_valid or not self._solar_load_interval_valid
        ):
            load_kw = None
        if self._hass is not None and self._entry_id:
            from .daily_cost import configure_tracker
            self._daily_cost_tracker = configure_tracker(
                self._hass, self._entry_id, now, self._daily_cost_tracker,
                self._daily_cost_state, self.mtd_grid_export_kwh, self._last_month,
            )

        def _finite_price(value: float | None) -> float | None:
            try:
                price = float(value) if value is not None else None
            except (TypeError, ValueError):
                return None
            return price if price is not None and math.isfinite(price) else None

        buy_price_per_kwh = _finite_price(buy_price_per_kwh)
        sell_price_per_kwh = _finite_price(sell_price_per_kwh)

        # Reset MTD at month rollover
        current_month = now.strftime("%Y-%m")
        if self._last_month is not None and current_month != self._last_month:
            self.mtd_solar_kwh = 0.0
            self._solar_partial_mtd = False
            self.mtd_grid_import_kwh = 0.0
            self.mtd_grid_export_kwh = 0.0
            self.mtd_battery_charge_kwh = 0.0
            self.mtd_battery_discharge_kwh = 0.0
            self.mtd_load_kwh = 0.0
            self.mtd_import_cost = 0.0
            self.mtd_export_earnings = 0.0
            self.mtd_import_cost_covered_kwh = 0.0
            self.mtd_export_earnings_covered_kwh = 0.0
            self._hardware_daily_import_coverage_gap_kwh = 0.0
            self._hardware_daily_export_coverage_gap_kwh = 0.0
            self._mtd_hardware_import_coverage_gap_kwh = 0.0
            self._mtd_hardware_export_coverage_gap_kwh = 0.0
            self._hardware_daily_import_coverage_partial = False
            self._hardware_daily_export_coverage_partial = False
            self._mtd_hardware_import_coverage_partial = False
            self._mtd_hardware_export_coverage_partial = False
            self._mtd_load_measured_hours = 0.0
            self._mtd_load_gap_hours = 0.0
            self._mtd_load_gap_kwh = 0.0
            self._load_gap_unsized_mtd = False

        # Reset at local midnight
        if self._last_date is not None and now.date() != self._last_date:
            _LOGGER.info(
                "Energy accumulator midnight reset: solar=%.2f grid_in=%.2f grid_out=%.2f "
                "charge=%.2f discharge=%.2f load=%s kWh, cost=$%.2f earn=$%.2f",
                self.solar_kwh, self.grid_import_kwh, self.grid_export_kwh,
                self.battery_charge_kwh, self.battery_discharge_kwh, self.load_kwh,
                self.import_cost_today, self.export_earnings_today,
            )
            self.solar_kwh = 0.0
            self._solar_partial_today = False
            self._solar_segment_seen = solar_sample is not None
            self.grid_import_kwh = 0.0
            self.grid_export_kwh = 0.0
            self.battery_charge_kwh = 0.0
            self.battery_discharge_kwh = 0.0
            self.load_kwh = 0.0
            self.import_cost_today = 0.0
            self.export_earnings_today = 0.0
            self.import_cost_covered_kwh = 0.0
            self.export_earnings_covered_kwh = 0.0
            self._mtd_hardware_import_coverage_gap_kwh += (
                self._hardware_daily_import_coverage_gap_kwh
            )
            self._mtd_hardware_export_coverage_gap_kwh += (
                self._hardware_daily_export_coverage_gap_kwh
            )
            self._mtd_hardware_import_coverage_partial = (
                self._mtd_hardware_import_coverage_partial
                or self._hardware_daily_import_coverage_partial
            )
            self._mtd_hardware_export_coverage_partial = (
                self._mtd_hardware_export_coverage_partial
                or self._hardware_daily_export_coverage_partial
            )
            self._hardware_daily_import_coverage_gap_kwh = 0.0
            self._hardware_daily_export_coverage_gap_kwh = 0.0
            self._hardware_daily_import_coverage_partial = False
            self._hardware_daily_export_coverage_partial = False
            self._load_measured_hours = 0.0
            self._load_gap_hours = 0.0
            self._load_gap_kwh = 0.0
            self._load_gap_unsized_today = False

        if solar_changed:
            self._solar_partial_today = True
            self._solar_partial_mtd = True
            self._solar_segment_seen = True
        if solar_sample is not None and (
            self._last_update is None
            or (now.timestamp() - self._last_update.timestamp()) >= 360
        ):
            self._solar_partial_today = True
            self._solar_partial_mtd = True
        # Integrate power × time. Solar has its own continuity gate: an invalid
        # AC observation must not discard valid grid, battery or billing data,
        # nor be backfilled by the first valid sample after recovery.
        if self._last_update is not None:
            delta_h = (now.timestamp() - self._last_update.timestamp()) / 3600
            if 0 < delta_h < 0.1:  # Sanity: skip if > 6 min gap (stale/restart)
                mtd_delta_h = min(delta_h, (now.timestamp() - now.replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()) / 3600)
                # A crossing sample belongs only to the current local day.
                delta_h = min(delta_h, (now.timestamp() - now.replace(
                    hour=0, minute=0, second=0, microsecond=0).timestamp()) / 3600)
                if solar_interval_valid:
                    self.solar_kwh += max(0, solar_kw) * delta_h
                else:
                    self._solar_partial_today = True
                    self._solar_partial_mtd = True
                self.grid_import_kwh += max(0, grid_kw) * delta_h
                self.grid_export_kwh += max(0, -grid_kw) * delta_h
                self.battery_charge_kwh += max(0, -battery_kw) * delta_h
                self.battery_discharge_kwh += max(0, battery_kw) * delta_h
                if load_kw is not None:
                    self.load_kwh += max(0, load_kw) * delta_h
                # Accumulate costs if prices available
                if buy_price_per_kwh is not None:
                    import_kwh = max(0, grid_kw) * delta_h
                    self.import_cost_today += import_kwh * buy_price_per_kwh
                    self.import_cost_covered_kwh += import_kwh
                if sell_price_per_kwh is not None:
                    export_kwh = max(0, -grid_kw) * delta_h
                    self.export_earnings_today += export_kwh * sell_price_per_kwh
                    self.export_earnings_covered_kwh += export_kwh
                # MTD accumulation
                if solar_interval_valid:
                    self.mtd_solar_kwh += max(0, solar_kw) * mtd_delta_h
                self.mtd_grid_import_kwh += max(0, grid_kw) * mtd_delta_h
                self.mtd_grid_export_kwh += max(0, -grid_kw) * mtd_delta_h
                self.mtd_battery_charge_kwh += max(0, -battery_kw) * mtd_delta_h
                self.mtd_battery_discharge_kwh += max(0, battery_kw) * mtd_delta_h
                if load_kw is not None:
                    self.mtd_load_kwh += max(0, load_kw) * mtd_delta_h
                if buy_price_per_kwh is not None:
                    import_kwh = max(0, grid_kw) * mtd_delta_h
                    self.mtd_import_cost += import_kwh * buy_price_per_kwh
                    self.mtd_import_cost_covered_kwh += import_kwh
                if sell_price_per_kwh is not None:
                    export_kwh = max(0, -grid_kw) * mtd_delta_h
                    self.mtd_export_earnings += export_kwh * sell_price_per_kwh
                    self.mtd_export_earnings_covered_kwh += export_kwh
                if load_kw is None:
                    # Only an interval that was actually integrated can leave a
                    # hole in Home Load.  The first sample after a restart, and
                    # any sample beyond the 6-minute staleness guard, integrate
                    # nothing, so they add no gap either.  Estimate the missing
                    # energy from the site balance; only a material gap
                    # withholds the average.
                    missing_kw = max(0.0, max(0.0, solar_kw or 0.0) + grid_kw + battery_kw)
                    self._load_gap_hours += delta_h
                    self._load_gap_kwh += missing_kw * delta_h
                    self._mtd_load_gap_hours += mtd_delta_h
                    self._mtd_load_gap_kwh += missing_kw * mtd_delta_h
                else:
                    self._load_measured_hours += delta_h
                    self._mtd_load_measured_hours += mtd_delta_h
                self._schedule_save()

        if self._daily_cost_tracker is not None:
            elapsed = (
                now.timestamp() - self._last_update.timestamp()
                if self._last_update is not None else 0.0
            )
            self._daily_cost_tracker.observe(
                self._last_update, now, max(0.0, -grid_kw),
                sell_price_per_kwh, 0 < elapsed < 360,
                import_kw=grid_kw,
            )
        self._last_update = now
        self._solar_segment = solar_segment
        self._solar_interval_valid = solar_valid
        self._solar_valid_until = solar_sample.valid_until if solar_sample is not None and solar_valid else None
        self._solar_load_interval_valid = incoming_load_valid
        self._last_date = now.date()
        self._last_month = current_month

    def as_dict(self) -> dict:
        """Return accumulated totals as a dict for energy_summary."""
        # Judge coverage with the proportional rule, not exact equality.
        # Priced and measured energy advance in the same integration branch,
        # so covered can never exceed measured and a 1 Wh absolute band was an
        # equality test in practice: a single unpriced interval — or a stored
        # payload written before the counters existed — blanked the cost
        # sensors for the rest of the day and the averages for the rest of the
        # month.  Materially short coverage still fails closed.
        import_cost_complete = not self._priced_coverage_is_partial(
            self.import_cost_covered_kwh,
            self.grid_import_kwh,
        )
        export_earnings_complete = not self._priced_coverage_is_partial(
            self.export_earnings_covered_kwh,
            self.grid_export_kwh,
        )
        mtd_import_cost_complete = (
            not self._mtd_hardware_import_coverage_partial
            and not self._hardware_daily_import_coverage_partial
            and not self._priced_coverage_is_partial(
                self.mtd_import_cost_covered_kwh,
                self.mtd_grid_import_kwh
                + self._mtd_hardware_import_coverage_gap_kwh
                + self._hardware_daily_import_coverage_gap_kwh,
            )
        )
        mtd_export_earnings_complete = (
            not self._mtd_hardware_export_coverage_partial
            and not self._hardware_daily_export_coverage_partial
            and not self._priced_coverage_is_partial(
                self.mtd_export_earnings_covered_kwh,
                self.mtd_grid_export_kwh
                + self._mtd_hardware_export_coverage_gap_kwh
                + self._hardware_daily_export_coverage_gap_kwh,
            )
        )
        import_cost_today = (
            round(self.import_cost_today, 4) if import_cost_complete else None
        )
        export_earnings_today = (
            round(self.export_earnings_today, 4)
            if export_earnings_complete
            else None
        )
        mtd_import_cost = (
            round(self.mtd_import_cost, 4) if mtd_import_cost_complete else None
        )
        mtd_export_earnings = (
            round(self.mtd_export_earnings, 4)
            if mtd_export_earnings_complete
            else None
        )
        avg_today = (
            round((import_cost_today - export_earnings_today) / self.load_kwh, 4)
            if (
                self.load_kwh > 0
                and import_cost_today is not None
                and export_earnings_today is not None
                and not self._load_accounting_partial_today
            )
            else None
        )
        avg_mtd = (
            round((mtd_import_cost - mtd_export_earnings) / self.mtd_load_kwh, 4)
            if (
                self.mtd_load_kwh > 0
                and mtd_import_cost is not None
                and mtd_export_earnings is not None
                and not self._load_accounting_partial_mtd
            )
            else None
        )
        summary = {
            "pv_today_kwh": round(self.solar_kwh, 3),
            "grid_import_today_kwh": round(self.grid_import_kwh, 3),
            "grid_export_today_kwh": round(self.grid_export_kwh, 3),
            "charge_today_kwh": round(self.battery_charge_kwh, 3),
            "discharge_today_kwh": round(self.battery_discharge_kwh, 3),
            "load_today_kwh": round(self.load_kwh, 3),
            "import_cost_today": import_cost_today,
            "export_earnings_today": export_earnings_today,
            "import_cost_covered_kwh": round(self.import_cost_covered_kwh, 3),
            "export_earnings_covered_kwh": round(
                self.export_earnings_covered_kwh, 3
            ),
            "import_cost_coverage": (
                "complete" if import_cost_complete else "partial"
            ),
            "export_earnings_coverage": (
                "complete" if export_earnings_complete else "partial"
            ),
            "avg_cost_per_kwh_today": avg_today,
            "mtd_import_cost": mtd_import_cost,
            "mtd_export_earnings": mtd_export_earnings,
            "mtd_load_kwh": round(self.mtd_load_kwh, 3),
            "avg_cost_per_kwh_mtd": avg_mtd,
            "home_load_coverage": (
                "partial" if self._load_accounting_partial_today else "complete"
            ),
            "home_load_coverage_mtd": (
                "partial" if self._load_accounting_partial_mtd else "complete"
            ),
        }
        if self._solar_segment_seen:
            summary["solar_accounting_coverage"] = (
                "partial" if self._solar_partial_today else "complete"
            )
            summary["solar_accounting_coverage_mtd"] = (
                "partial" if self._solar_partial_mtd else "complete"
            )
        return (
            self._daily_cost_tracker.summary(summary)
            if self._daily_cost_tracker is not None else summary
        )

    def invalidate_site_solar(self, data: dict[str, Any] | None) -> dict[str, Any]:
        """Do not reuse a composed snapshot after a failed primary read."""
        self._solar_interval_valid = False
        result = dict(data or {})
        result.update(solar_power=None, solar_power_valid=False,
                      telemetry_ready=False, solar_accounting_reason="primary_unavailable")
        sample = getattr(self, "_site_solar_sample", None)
        if sample is not None and sample.load_is_derived:
            result.update(load_power=None, raw_home_load_power=None, site_load_power=None)
        return result

    def publish_site_solar(self, data: dict[str, Any]) -> dict[str, Any]:
        """Publish the resolved power and keep primary-only counters out of it."""
        policy = getattr(self, "_site_solar_policy", None)
        if policy is not None:
            return policy.publish(self, data)
        if self._solar_segment_seen:
            data = dict(data)
            if self._solar_cutover_pending:
                data.update(solar_power=None, solar_power_valid=False,
                            solar_accounting_reason="configuration_changed")
            data["energy_summary"] = {
                **(data.get("energy_summary") or {}),
                "pv_today_kwh": self.as_dict()["pv_today_kwh"],
                "solar_accounting_coverage": "partial",
            }
        return data

    def reconcile_hardware_daily_coverage(
        self,
        import_kwh: float | None = None,
        export_kwh: float | None = None,
    ) -> bool:
        """Carry trusted Sungrow daily-register gaps into MTD coverage.

        ``None`` means the register was unavailable for this poll and retains
        the last trusted reading.  A hardware total is used only to add known
        unpriced energy to the coverage denominator; cost and priced-energy
        counters stay untouched.
        """
        changed = False

        def _gap(total: float, accumulated: float) -> float:
            try:
                return max(0.0, float(total) - max(0.0, float(accumulated)))
            except (TypeError, ValueError, OverflowError):
                return 0.0

        if import_kwh is not None:
            import_gap = _gap(import_kwh, self.grid_import_kwh)
            if import_gap != self._hardware_daily_import_coverage_gap_kwh:
                self._hardware_daily_import_coverage_gap_kwh = import_gap
                changed = True
            if self._priced_coverage_is_partial(
                self.import_cost_covered_kwh, import_kwh
            ) and not self._hardware_daily_import_coverage_partial:
                self._hardware_daily_import_coverage_partial = True
                changed = True
        if export_kwh is not None:
            export_gap = _gap(export_kwh, self.grid_export_kwh)
            if export_gap != self._hardware_daily_export_coverage_gap_kwh:
                self._hardware_daily_export_coverage_gap_kwh = export_gap
                changed = True
            if self._priced_coverage_is_partial(
                self.export_earnings_covered_kwh, export_kwh
            ) and not self._hardware_daily_export_coverage_partial:
                self._hardware_daily_export_coverage_partial = True
                changed = True

        if changed:
            self._schedule_save()
        return changed

    def reconcile_price_coverage(self, reference: dict[str, Any] | None) -> bool:
        """Recover priced coverage from the independent optimizer cost ledger.

        Coverage counters were added after the original accumulator store
        schema had already shipped.  Older same-day payloads therefore restore
        their finite costs but default the new counters to zero.  Only adopt
        coverage when the optimizer independently persisted matching energy
        *and* cost totals for the same local day; otherwise retain the
        fail-closed partial state.
        """
        if not isinstance(reference, dict):
            return False

        now = dt_util.now()
        today = now.strftime("%Y-%m-%d")
        if reference.get("date") != today or self._last_date != now.date():
            return False

        def _finite(value: Any) -> float | None:
            if isinstance(value, bool):
                return None
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            return number if math.isfinite(number) else None

        def _close(left: Any, right: Any, tolerance: float) -> bool:
            left_number = _finite(left)
            right_number = _finite(right)
            if left_number is None or right_number is None:
                return False
            return abs(left_number - right_number) <= tolerance

        import_reference_matches = _close(
            self.grid_import_kwh,
            reference.get("import_kwh"),
            0.001,
        ) and _close(
            self.import_cost_today,
            reference.get("import_cost"),
            0.0001,
        )
        export_reference_matches = _close(
            self.grid_export_kwh,
            reference.get("export_kwh"),
            0.001,
        ) and _close(
            self.export_earnings_today,
            reference.get("export_earnings"),
            0.0001,
        )

        changed = False
        if import_reference_matches and not self._coverage_matches(
            self.import_cost_covered_kwh,
            self.grid_import_kwh,
        ):
            self.import_cost_covered_kwh = self.grid_import_kwh
            changed = True
        if export_reference_matches and not self._coverage_matches(
            self.export_earnings_covered_kwh,
            self.grid_export_kwh,
        ):
            self.export_earnings_covered_kwh = self.grid_export_kwh
            changed = True

        # The optimizer reference is daily.  It can corroborate MTD coverage
        # only when the MTD accumulator contains exactly the same energy and
        # cost as the independently verified current day.
        if (
            import_reference_matches
            and _close(
                self.mtd_grid_import_kwh,
                self.grid_import_kwh,
                0.001,
            )
            and _close(
                self.mtd_import_cost,
                self.import_cost_today,
                0.0001,
            )
            and not self._coverage_matches(
                self.mtd_import_cost_covered_kwh,
                self.mtd_grid_import_kwh,
            )
        ):
            self.mtd_import_cost_covered_kwh = self.mtd_grid_import_kwh
            changed = True
        if (
            export_reference_matches
            and _close(
                self.mtd_grid_export_kwh,
                self.grid_export_kwh,
                0.001,
            )
            and _close(
                self.mtd_export_earnings,
                self.export_earnings_today,
                0.0001,
            )
            and not self._coverage_matches(
                self.mtd_export_earnings_covered_kwh,
                self.mtd_grid_export_kwh,
            )
        ):
            self.mtd_export_earnings_covered_kwh = self.mtd_grid_export_kwh
            changed = True

        return changed

    @staticmethod
    def _coverage_matches(
        covered_kwh: float,
        total_kwh: float,
        tolerance_kwh: float = 0.001,
    ) -> bool:
        """Return whether priced and measured energy cover the same intervals."""
        covered = max(0.0, float(covered_kwh or 0.0))
        total = max(0.0, float(total_kwh or 0.0))
        return abs(covered - total) <= max(0.0, tolerance_kwh)

    @staticmethod
    def _priced_coverage_is_partial(
        covered_kwh: float,
        measured_kwh: float,
    ) -> bool:
        """Return whether priced energy is *materially* short of measured.

        Only *under*-coverage means priced intervals were missed.  Priced
        energy at or above the measured total means every metered kWh carried
        a price; the residual is ordinary disagreement between integrated
        power samples and a hardware daily register.

        The same predicate must decide both the accumulator's own gating and
        the Sungrow register cross-check, so the ``coverage`` attribute can
        never disagree with the blanking decision.
        """
        tolerance = max(0.05, abs(float(measured_kwh or 0.0)) * 0.02)
        return float(covered_kwh or 0.0) + tolerance < float(measured_kwh or 0.0)


def _flow_power_export_rate_dollars(config_entry: Any, state: str) -> float:
    """Return configured Flow Power Happy Hour export rate in $/kWh."""
    from .const import CONF_FLOW_POWER_EXPORT_RATE, FLOW_POWER_EXPORT_RATES

    configured_rate = config_entry.options.get(
        CONF_FLOW_POWER_EXPORT_RATE,
        config_entry.data.get(CONF_FLOW_POWER_EXPORT_RATE),
    )
    if configured_rate not in (None, ""):
        try:
            return max(0.0, float(configured_rate) / 100)
        except (ValueError, TypeError):
            pass

    return FLOW_POWER_EXPORT_RATES.get(state, 0.0)


def _get_current_prices(hass: HomeAssistant, entry_id: str) -> tuple[float | None, float | None]:
    """Get current buy/sell prices in $/kWh for cost tracking.

    Priority: Amber-compatible dynamic coordinators → AEMO/Flow Power KWatch
    coordinator → tariff schedule.
    Returns (buy_price_per_kwh, sell_price_per_kwh) or (None, None) on failure.
    """
    try:
        entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})

        # Amber, Localvolts, Octopus and EPEX publish the same real-time
        # current-price shape. Cost tracking must accept each of them just as
        # the optimizer and EV-pricing paths do.
        for coordinator_key in (
            "amber_coordinator",
            "localvolts_coordinator",
            "octopus_coordinator",
            "epex_coordinator",
        ):
            dynamic_coordinator = entry_data.get(coordinator_key)
            if not dynamic_coordinator or not dynamic_coordinator.data:
                continue
            current_prices = dynamic_coordinator.data.get("current", [])
            buy_cents = None
            sell_cents = None
            for price in current_prices:
                channel = price.get("channelType", "")
                if channel == "general":
                    buy_cents = price.get("perKwh")
                elif channel == "feedIn":
                    sell_cents = price.get("perKwh")
            if buy_cents is not None:
                try:
                    buy_cents = float(buy_cents)
                    sell_cents = float(sell_cents) if sell_cents is not None else 0.0
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(buy_cents) or not math.isfinite(sell_cents):
                    continue
                # Amber perKwh is in cents → convert to $/kWh
                buy_dollar = buy_cents / 100.0
                sell_dollar = sell_cents / 100.0
                # Amber feedIn: negative = you earn, positive = you pay to export
                # Negate so sell_price is positive when earning, negative when paying
                return (buy_dollar, -sell_dollar)

        # Provider contracts are the authoritative live price source for
        # providers such as CovaU. Their optimizer path does not populate the
        # legacy tariff_schedule bucket, so skipping this bridge leaves the
        # shared energy accumulator with no prices and permanently-zero costs.
        def _contract_prices(contract: Any) -> tuple[float, float] | None:
            if not isinstance(contract, dict):
                return None
            prices = contract.get("prices") or {}
            if prices.get("unit") == "dollars_per_kwh":
                marginal = prices.get("marginal") or {}
                try:
                    buy_dollars = float(marginal.get("import"))
                    sell_dollars = float(marginal.get("export"))
                except (TypeError, ValueError):
                    return None
                if (
                    not math.isfinite(buy_dollars)
                    or not math.isfinite(sell_dollars)
                ):
                    return None
                return (buy_dollars, sell_dollars)
            try:
                buy_cents = float((prices.get("import") or {}).get("c_per_kwh"))
                sell_cents = float((prices.get("export") or {}).get("c_per_kwh"))
            except (TypeError, ValueError):
                return None
            if (
                not math.isfinite(buy_cents)
                or not math.isfinite(sell_cents)
            ):
                return None
            return (buy_cents / 100.0, sell_cents / 100.0)

        contract_sources = (
            (
                "provider",
                getattr(entry_data.get("covau_quota_runtime"), "contract", None),
            ),
            (
                "optimizer provider",
                getattr(
                    entry_data.get("optimization_coordinator"),
                    "get_provider_contract",
                    None,
                ),
            ),
        )
        for source_name, contract_getter in contract_sources:
            if not callable(contract_getter):
                continue
            try:
                contract_prices = _contract_prices(contract_getter())
            except Exception as exc:
                _LOGGER.debug(
                    "%s contract unavailable for cost tracking: %s",
                    source_name.capitalize(),
                    exc,
                )
                continue
            if contract_prices is not None:
                return contract_prices

        # Both Flow Power market-price sources publish the same Amber-compatible
        # current-price shape. KWatch-only installs do not create the AEMO
        # coordinator, so cost tracking must use their KWatch coordinator.
        aemo_coordinator = (
            entry_data.get("aemo_sensor_coordinator")
            or entry_data.get("flow_power_kwatch_coordinator")
        )
        if aemo_coordinator and aemo_coordinator.data:
            current_prices = aemo_coordinator.data.get("current", [])
            wholesale_cents = None
            sell_cents_raw = None
            for price in current_prices:
                channel = price.get("channelType", "")
                if channel == "general":
                    wholesale_cents = price.get("perKwh")
                elif channel == "feedIn":
                    sell_cents_raw = price.get("perKwh")
            if wholesale_cents is not None:
                config_entry = hass.config_entries.async_get_entry(entry_id)
                if config_entry:
                    from .const import (
                        CONF_ELECTRICITY_PROVIDER,
                        CONF_PEA_ENABLED,
                        CONF_FLOW_POWER_BASE_RATE,
                        CONF_PEA_CUSTOM_VALUE,
                        CONF_FLOW_POWER_STATE,
                        CONF_FLOW_POWER_HAPPY_HOUR_END,
                        FLOW_POWER_DEFAULT_BASE_RATE,
                        flow_power_happy_hour_periods,
                        resolve_flow_power_happy_hour_end,
                    )
                    from .flow_power_pricing import (
                        calculate_flow_power_pea,
                        resolve_flow_power_pricing_context,
                    )
                    provider = config_entry.options.get(
                        CONF_ELECTRICITY_PROVIDER,
                        config_entry.data.get(CONF_ELECTRICITY_PROVIDER, ""),
                    )
                    if provider == "flow_power":
                        pea_enabled = config_entry.options.get(
                            CONF_PEA_ENABLED,
                            config_entry.data.get(CONF_PEA_ENABLED, True),
                        )
                        fp_base_rate = config_entry.options.get(
                            CONF_FLOW_POWER_BASE_RATE,
                            config_entry.data.get(
                                CONF_FLOW_POWER_BASE_RATE,
                                FLOW_POWER_DEFAULT_BASE_RATE,
                            ),
                        )
                        fp_custom_pea = config_entry.options.get(
                            CONF_PEA_CUSTOM_VALUE,
                            config_entry.data.get(CONF_PEA_CUSTOM_VALUE),
                        )
                        try:
                            fp_custom_pea_value = (
                                float(fp_custom_pea)
                                if fp_custom_pea not in (None, "")
                                else None
                            )
                        except (TypeError, ValueError):
                            fp_custom_pea_value = None
                        if fp_custom_pea_value is not None:
                            pea = fp_custom_pea_value
                        elif pea_enabled:
                            pricing = resolve_flow_power_pricing_context(
                                config_entry.options,
                                config_entry.data,
                                entry_data,
                            )
                            pea = calculate_flow_power_pea(
                                wholesale_cents,
                                pricing,
                                tariff_rate=entry_data.get("fp_tariff_rate"),
                                avg_daily_tariff=entry_data.get("fp_avg_daily_tariff"),
                            )
                        else:
                            pea = 0.0
                        buy_cents_fp = fp_base_rate + pea
                        # Export: Flow Power pays a flat happy hour rate, not the AEMO spot price.
                        # The AEMO feedIn channel reflects the wholesale price, which is unrelated
                        # to the fixed 45c/kWh happy hour credit Flow Power actually pays.
                        fp_state = config_entry.options.get(
                            CONF_FLOW_POWER_STATE,
                            config_entry.data.get(CONF_FLOW_POWER_STATE, "QLD1"),
                        )
                        now_local = dt_util.now()
                        period_key = f"PERIOD_{now_local.hour:02d}_{(now_local.minute // 30) * 30:02d}"
                        happy_hour_end = resolve_flow_power_happy_hour_end(
                            config_entry.options.get(
                                CONF_FLOW_POWER_HAPPY_HOUR_END,
                                config_entry.data.get(CONF_FLOW_POWER_HAPPY_HOUR_END),
                            )
                        )
                        sell_dollar_fp = (
                            _flow_power_export_rate_dollars(config_entry, fp_state)
                            if period_key in flow_power_happy_hour_periods(happy_hour_end)
                            else 0.0
                        )
                        return (buy_cents_fp / 100.0, sell_dollar_fp)
                    else:
                        # Generic AEMO (non-Flow-Power): wholesale price is the retail price
                        buy_dollar = wholesale_cents / 100.0
                        sell_dollar = -(sell_cents_raw or 0) / 100.0
                        return (buy_dollar, sell_dollar)

        # Fall back to tariff schedule (TOU rates).
        # Note: buy_prices/sell_prices in tariff_schedule are stored in $/kWh (Tesla
        # tariff format). get_current_price_from_tariff_schedule() multiplies by 100
        # internally for the PERIOD_HH_MM branch, so the return value is always c/kWh.
        tariff_schedule = entry_data.get("tariff_schedule")
        if tariff_schedule:
            from . import get_current_price_from_tariff_schedule
            buy_cents, sell_cents, _ = get_current_price_from_tariff_schedule(tariff_schedule)
            return (buy_cents / 100.0, sell_cents / 100.0)

    except Exception as exc:
        _LOGGER.debug("Failed to get current prices for cost tracking: %s", exc)

    return (None, None)


class SensitiveDataFilter(logging.Filter):
    """
    Logging filter that obfuscates sensitive data like API keys and tokens.
    Shows first 4 and last 4 characters with asterisks in between.
    """

    @staticmethod
    def obfuscate(value: str, show_chars: int = 4) -> str:
        """Obfuscate a string showing only first and last N characters."""
        if len(value) <= show_chars * 2:
            return '*' * len(value)
        return f"{value[:show_chars]}{'*' * (len(value) - show_chars * 2)}{value[-show_chars:]}"

    def _obfuscate_string(self, text: str) -> str:
        """Apply all obfuscation patterns to a string."""
        if not text:
            return text

        # Handle Bearer tokens
        text = re.sub(
            r'(Bearer\s+)([a-zA-Z0-9_-]{20,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle psk_ tokens (Amber API keys)
        text = re.sub(
            r'(psk_)([a-zA-Z0-9]{20,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle authorization headers in websocket/API logs
        text = re.sub(
            r'(authorization:\s*Bearer\s+)([a-zA-Z0-9_-]{20,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle site IDs (alphanumeric, like Amber 01KAR0YMB7JQDVZ10SN1SGA0CV)
        text = re.sub(
            r'(site[_\s]?[iI][dD]["\']?[\s:=]+["\']?)([a-zA-Z0-9-]{15,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text
        )

        # Handle "for site {id}" pattern
        text = re.sub(
            r'(for site\s+)([a-zA-Z0-9-]{15,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle email addresses
        text = re.sub(
            r'([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})',
            lambda m: self.obfuscate(m.group(1)),
            text
        )

        # Handle Tesla energy site IDs (numeric, 13-20 digits) - in URLs and JSON
        text = re.sub(
            r'(energy_site[s]?[/\s:=]+["\']?)(\d{13,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle standalone long numeric IDs (Tesla energy site IDs in various contexts)
        text = re.sub(
            r'(\bsite\s+)(\d{13,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle VIN numbers in JSON format ('vin': 'XXX' or "vin": "XXX")
        text = re.sub(
            r'(["\']vin["\']:\s*["\'])([A-HJ-NPR-Z0-9]{17})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        # Handle VIN numbers plain format
        text = re.sub(
            r'(\bvin[\s:=]+)([A-HJ-NPR-Z0-9]{17})\b',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )
        text = obfuscate_vin_tokens(text, self.obfuscate)

        # Handle DIN numbers in JSON format
        text = re.sub(
            r'(["\']din["\']:\s*["\'])([A-Za-z0-9-]{15,})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        # Handle DIN numbers plain format
        text = re.sub(
            r'(\bdin[\s:=]+["\']?)([A-Za-z0-9-]{15,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle serial numbers in JSON format
        text = re.sub(
            r'(["\']serial_number["\']:\s*["\'])([A-Za-z0-9-]{8,})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        # Handle serial numbers plain format
        text = re.sub(
            r'(serial[\s_]?(?:number)?[\s:=]+["\']?)([A-Za-z0-9-]{8,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle gateway IDs in JSON format
        text = re.sub(
            r'(["\']gateway_id["\']:\s*["\'])([A-Za-z0-9-]{15,})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        # Handle gateway IDs plain format
        text = re.sub(
            r'(gateway[\s_]?(?:id)?[\s:=]+["\']?)([A-Za-z0-9-]{15,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle warp site numbers in JSON format
        text = re.sub(
            r'(["\']warp_site_number["\']:\s*["\'])([A-Za-z0-9-]{8,})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        # Handle warp site numbers plain format
        text = re.sub(
            r'(warp[\s_]?(?:site)?(?:[\s_]?number)?[\s:=]+["\']?)([A-Za-z0-9-]{8,})',
            lambda m: m.group(1) + self.obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE
        )

        # Handle asset_site_id (UUIDs)
        text = re.sub(
            r'(["\']asset_site_id["\']:\s*["\'])([a-f0-9-]{36})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        # Handle device_id (UUIDs)
        text = re.sub(
            r'(["\']device_id["\']:\s*["\'])([a-f0-9-]{36})(["\'])',
            lambda m: m.group(1) + self.obfuscate(m.group(2)) + m.group(3),
            text,
            flags=re.IGNORECASE
        )

        return text

    def _obfuscate_arg(self, arg: Any) -> Any:
        """Obfuscate an argument only if it contains sensitive data, preserving type otherwise."""
        return obfuscate_log_arg(arg, self._obfuscate_string)

    def filter(self, record: logging.LogRecord) -> bool:
        """Filter log record to obfuscate sensitive data."""
        # Handle the message
        if record.msg:
            record.msg = self._obfuscate_string(str(record.msg))

        # Handle args if present (for %-style formatting)
        # Only convert args to strings if obfuscation patterns match
        # This preserves numeric types for format specifiers like %d and %.3f
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._obfuscate_arg(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._obfuscate_arg(a) for a in record.args)

        return True


_LOGGER = logging.getLogger(__name__)


def summarize_tesla_tariff_fields(site_info: Any) -> str:
    """Describe which rate plan each Tesla site_info tariff field holds.

    Tesla returns both ``tariff_content_v2`` (what PowerSync uploads and reads
    back) and the legacy ``tariff_content``. Name, code and Summer period count
    only, so a support log shows whether the two disagree after a restore.
    """
    if not isinstance(site_info, dict):
        return "site_info unavailable"
    parts = []
    for key in ("tariff_content_v2", "tariff_content"):
        tariff = site_info.get(key)
        if not isinstance(tariff, dict) or not tariff:
            parts.append(f"{key}=absent")
            continue
        energy = tariff.get("energy_charges")
        summer = energy.get("Summer") if isinstance(energy, dict) else None
        rates = summer.get("rates", summer) if isinstance(summer, dict) else None
        periods = len(rates) if isinstance(rates, dict) else 0
        parts.append(
            f"{key}=(name={tariff.get('name')!r}, code={tariff.get('code')!r}, "
            f"summer_periods={periods})"
        )
    return ", ".join(parts)

# live_status through the PowerSync Cloud proxy (billed per request) is fetched
# at most this often; 15 s ticks in between reuse the last reading, so it is
# polled every 30 s (Ben, 2026-12-11).
POWERSYNC_PROXY_LIVE_STATUS_MIN_INTERVAL_SECONDS = 25
_LOGGER.addFilter(SensitiveDataFilter())

# Highest Sungrow max-charge setting (33046) that is a solar-export hold rather
# than a normal limit: 0 W, or the 10 W register minimum on firmware that
# rejects 0 W. Mirrors _SUNGROW_CHARGE_HOLD_MAX_KW in optimization/solar_export.
SUNGROW_CHARGE_HOLD_MAX_KW = 0.01


def _parse_retry_after(response: aiohttp.ClientResponse) -> float | None:
    """Parse Retry-After header from an HTTP response.

    Returns delay in seconds, or None if header is missing/invalid.
    Supports both delta-seconds and HTTP-date formats.
    """
    retry_after = response.headers.get("Retry-After")
    if not retry_after:
        return None
    try:
        # Try delta-seconds first (e.g. "30")
        return max(1.0, min(float(retry_after), 300.0))  # Clamp 1-300s
    except (ValueError, TypeError):
        pass
    try:
        # Try HTTP-date format (e.g. "Tue, 11 Feb 2026 03:00:00 GMT")
        from email.utils import parsedate_to_datetime
        retry_date = parsedate_to_datetime(retry_after)
        from homeassistant.util import dt as dt_util
        delay = (retry_date - dt_util.utcnow()).total_seconds()
        return max(1.0, min(delay, 300.0))  # Clamp 1-300s
    except (ValueError, TypeError):
        return None


async def _fetch_with_retry(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict | Callable[[], dict],
    max_retries: int = 3,
    timeout_seconds: int = 60,
    raise_auth_failed: bool = True,
    **kwargs
) -> dict[str, Any]:
    """Fetch data with exponential backoff retry logic.

    Respects Retry-After headers from 429/503 responses. Retries on
    5xx server errors and 429 rate limits; fails immediately on other 4xx.

    Args:
        session: aiohttp client session
        url: URL to fetch
        headers: Request headers, or a zero-argument factory called for
            every attempt. PowerSync Cloud rejects a request whose control
            observation claim predates a newer write, so Tesla callers pass
            a factory instead of retrying with one stale header snapshot.
        max_retries: Maximum number of retry attempts (default: 3)
        timeout_seconds: Request timeout in seconds (default: 60)
        raise_auth_failed: Whether 401 responses should raise
            ConfigEntryAuthFailed instead of UpdateFailed
        **kwargs: Additional arguments to pass to session.get()

    Returns:
        JSON response data

    Raises:
        UpdateFailed: If all retries fail
    """
    last_error = None
    retry_after_delay = None  # Set by Retry-After header

    for attempt in range(max_retries):
        try:
            if attempt > 0:
                # Use Retry-After delay if available, otherwise exponential backoff
                wait_time = retry_after_delay or (2 ** attempt)
                retry_after_delay = None  # Reset for next attempt
                _LOGGER.info(
                    "Retry attempt %d/%d after %.0fs delay",
                    attempt + 1, max_retries, wait_time,
                )
                await asyncio.sleep(wait_time)

            request_headers = headers() if callable(headers) else headers
            async with session.get(
                url,
                headers=request_headers,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                **kwargs
            ) as response:
                if response.status == 200:
                    return await response.json()

                error_text = await response.text()

                if response.status == 429:
                    # Rate limited — retry with Retry-After if provided
                    retry_after_delay = _parse_retry_after(response)
                    _LOGGER.warning(
                        "Rate limited 429 (attempt %d/%d): %s (retry-after: %s)",
                        attempt + 1, max_retries, error_text[:200],
                        f"{retry_after_delay:.0f}s" if retry_after_delay else "not set",
                    )
                    last_error = UpdateFailed(f"Rate limited: 429")
                    continue

                if response.status >= 500:
                    # Server error — retry, respect Retry-After if present
                    retry_after_delay = _parse_retry_after(response)
                    _LOGGER.warning(
                        "Server error (attempt %d/%d): %s - %s",
                        attempt + 1, max_retries, response.status, error_text[:200],
                    )
                    last_error = UpdateFailed(f"Server error: {response.status}")
                    continue

                # 401 → token expired/revoked. Direct token providers should
                # trigger HA reauth. Fleet API tokens are owned/refreshed by
                # the separate tesla_fleet integration, so callers can treat
                # them as transient stale-token failures instead.
                if response.status == 401:
                    if raise_auth_failed:
                        authorization = request_headers.get("Authorization", "")
                        is_powersync_proxy = (
                            url.startswith(f"{POWERSYNC_API_BASE_URL}/")
                            and authorization.startswith("Bearer psync_")
                        )
                        if is_powersync_proxy:
                            # The PowerSync session and its upstream Tesla
                            # authorization have independent lifetimes. A
                            # valid /auth/me cannot recover revoked Tesla
                            # credentials, so honor explicit reauth responses
                            # before checking the PowerSync bearer.
                            try:
                                auth_error = json.loads(error_text)
                            except ValueError:
                                auth_error = None
                            if isinstance(auth_error, dict) and (
                                auth_error.get("error") == "token_revoked"
                                or auth_error.get("action") == "reauth_required"
                            ):
                                _LOGGER.warning(
                                    "Tesla authorization expired or revoked — "
                                    "triggering PowerSync reauthentication"
                                )
                                raise ConfigEntryAuthFailed(
                                    "Tesla connection expired or revoked; "
                                    "sign in again with PowerSync"
                                )
                            bearer_status: bool | None = None
                            try:
                                async with session.get(
                                    POWERSYNC_AUTH_ME_URL,
                                    headers={
                                        "Authorization": authorization,
                                        "User-Agent": request_headers.get(
                                            "User-Agent", POWER_SYNC_USER_AGENT
                                        ),
                                    },
                                    timeout=aiohttp.ClientTimeout(total=10),
                                ) as auth_response:
                                    if auth_response.status == 200:
                                        bearer_status = True
                                    elif auth_response.status == 401:
                                        bearer_status = False
                                    else:
                                        _LOGGER.warning(
                                            "PowerSync bearer confirmation returned %s; "
                                            "treating proxy 401 as transient",
                                            auth_response.status,
                                        )
                            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                                _LOGGER.warning(
                                    "PowerSync bearer confirmation unavailable; "
                                    "treating proxy 401 as transient: %s",
                                    err,
                                )

                            if bearer_status is not False:
                                detail = (
                                    "bearer remains valid"
                                    if bearer_status is True
                                    else "bearer confirmation unavailable"
                                )
                                _LOGGER.warning(
                                    "PowerSync proxy returned 401 but %s; retrying "
                                    "without opening a reauthentication repair",
                                    detail,
                                )
                                last_error = UpdateFailed(
                                    f"Transient PowerSync authentication failure: {detail}"
                                )
                                continue
                        _LOGGER.warning(
                            "Authentication failed (401) — triggering reauth: %s",
                            error_text[:200],
                        )
                        raise ConfigEntryAuthFailed(f"Token rejected by upstream: {error_text[:200]}")
                    _LOGGER.warning(
                        "Authentication failed (401) — token may be refreshing upstream: %s",
                        error_text[:200],
                    )
                    raise UpdateFailed(f"Authentication failed: 401 - {error_text[:200]}")

                # Other 4xx client errors — don't retry
                raise UpdateFailed(f"Client error {response.status}: {error_text}")

        except aiohttp.ClientError as err:
            _LOGGER.warning(
                "Network error (attempt %d/%d): %s",
                attempt + 1, max_retries, err,
            )
            last_error = UpdateFailed(f"Network error: {err}")
            continue

        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Timeout error (attempt %d/%d): Request exceeded %ds",
                attempt + 1, max_retries, timeout_seconds,
            )
            last_error = UpdateFailed(f"Timeout after {timeout_seconds}s")
            continue

    # All retries failed
    raise last_error or UpdateFailed("All retry attempts failed")


def _merge_amber_forecasts(forecast_5min: list, forecast_30min: list) -> list:
    """Merge 5-min near-term with 30-min extended horizon, avoiding overlap.

    5-min data covers today at NEM dispatch resolution; 30-min extends ~40h.
    We keep all 5-min entries and only append 30-min entries that start at or
    after the latest 5-min interval end (nemTime).
    """
    if not forecast_5min:
        return forecast_30min or []
    if not forecast_30min:
        return forecast_5min or []

    # Find latest nemTime (interval END) in 5-min data
    latest_5min_end = max(
        (e.get("nemTime", "") for e in forecast_5min),
        default="",
    )
    if not latest_5min_end:
        return forecast_30min

    try:
        boundary = datetime.fromisoformat(latest_5min_end.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return forecast_30min

    # Keep only 30-min entries whose start is at or after the boundary
    filtered_30min = []
    for entry in forecast_30min:
        nem = entry.get("nemTime", "")
        dur = entry.get("duration", 30)
        if nem:
            try:
                end = datetime.fromisoformat(nem.replace("Z", "+00:00"))
                start = end - timedelta(minutes=dur)
                if start >= boundary:
                    filtered_30min.append(entry)
            except (ValueError, TypeError):
                filtered_30min.append(entry)  # keep if unparseable

    return list(forecast_5min) + filtered_30min


def _merge_kwatch_forecasts(forecast_5min: list, forecast_30min: list) -> list:
    """Use 5-minute coverage only before the first 30-minute interval.

    KWatch's forecast endpoints can refresh at slightly different times.  A
    non-empty 30-minute response may therefore begin after the already
    available 5-minute forecast.  Keep those earlier high-resolution entries,
    then let the 30-minute feed own its complete horizon and overlap boundary.
    """
    if not forecast_5min:
        return forecast_30min or []
    if not forecast_30min:
        return forecast_5min or []

    first_30min_start = None
    for entry in forecast_30min:
        nem_time = entry.get("nemTime")
        if not nem_time:
            continue
        try:
            interval_end = datetime.fromisoformat(nem_time.replace("Z", "+00:00"))
            interval_start = interval_end - timedelta(
                minutes=float(entry.get("duration", 30))
            )
        except (ValueError, TypeError, OverflowError):
            continue
        if first_30min_start is None or interval_start < first_30min_start:
            first_30min_start = interval_start

    if first_30min_start is None:
        return forecast_30min

    earlier_5min = []
    for entry in forecast_5min:
        nem_time = entry.get("nemTime")
        if not nem_time:
            continue
        try:
            interval_end = datetime.fromisoformat(nem_time.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if interval_end <= first_30min_start:
            earlier_5min.append(entry)

    return earlier_5min + list(forecast_30min)


class AmberPriceCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Amber electricity price data."""

    _FORECAST_5MIN_TTL = timedelta(minutes=4, seconds=30)
    _FORECAST_30MIN_TTL = timedelta(minutes=30)

    def __init__(
        self,
        hass: HomeAssistant,
        api_token: str,
        site_id: str | None = None,
        ws_client=None,
    ) -> None:
        """Initialize the coordinator."""
        self.api_token = api_token
        self.site_id = site_id
        self.session = async_get_clientsession(hass)
        self.ws_client = ws_client  # WebSocket client for real-time prices
        self._forecast_5min_cache: list[dict[str, Any]] | None = None
        self._forecast_5min_fetched_at: datetime | None = None
        self._forecast_30min_cache: list[dict[str, Any]] | None = None
        self._forecast_30min_fetched_at: datetime | None = None
        # Optional display-only record of forecast vs settled export prices
        # (amber_forecast_accuracy.py), attached during setup.
        self.forecast_accuracy = None

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_amber_prices",
            update_interval=UPDATE_INTERVAL_PRICES,
        )

    async def _fetch_forecast_with_cache(
        self,
        *,
        url: str,
        headers: dict[str, str],
        params: dict[str, Any],
        label: str,
        ttl: timedelta,
        cache_attr: str,
        fetched_at_attr: str,
    ) -> list[dict[str, Any]]:
        """Fetch Amber forecast data, reusing cached data within the TTL."""
        cached = getattr(self, cache_attr)
        fetched_at = getattr(self, fetched_at_attr)
        now = dt_util.utcnow()

        if cached is not None and fetched_at is not None and now - fetched_at < ttl:
            age_seconds = (now - fetched_at).total_seconds()
            _LOGGER.debug(
                "Using cached Amber %s forecast (age %.0fs, ttl %.0fs)",
                label,
                age_seconds,
                ttl.total_seconds(),
            )
            return cached

        try:
            forecast = await _fetch_with_retry(
                self.session,
                url,
                headers,
                params=params,
                max_retries=2,
                timeout_seconds=30,
            )
        except UpdateFailed:
            if cached is not None:
                age_minutes = (
                    (now - fetched_at).total_seconds() / 60
                    if fetched_at is not None
                    else -1
                )
                _LOGGER.warning(
                    "Amber %s forecast refresh failed; using cached data (age %.1fm)",
                    label,
                    age_minutes,
                )
                return cached
            raise

        setattr(self, cache_attr, forecast or [])
        setattr(self, fetched_at_attr, now)
        return forecast or []

    def _record_forecast_accuracy(self, forecast: list, settled: list) -> None:
        """Feed the display-only accuracy tracker; never fails a price refresh."""
        tracker = getattr(self, "forecast_accuracy", None)
        if tracker is None:
            return
        try:
            tracker.observe(forecast, settled, dt_util.utcnow())
        except Exception as err:  # noqa: BLE001 - display data only
            _LOGGER.debug("Could not record Amber forecast accuracy: %s", err)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Amber API with WebSocket-first approach."""
        headers = {"Authorization": f"Bearer {self.api_token}"}

        try:
            # Try WebSocket first for current prices (real-time, low latency)
            current_prices = None
            if self.ws_client:
                # Retry logic: Try for 10 seconds with 2-second intervals (5 attempts)
                max_age_seconds = 60  # Reduced from 360s to 60s for fresher data
                retry_attempts = 5
                retry_interval = 2  # seconds

                for attempt in range(retry_attempts):
                    current_prices = self.ws_client.get_latest_prices(max_age_seconds=max_age_seconds)

                    if current_prices:
                        # Get health status to log data age
                        health = self.ws_client.get_health_status()
                        age = health.get('age_seconds', 'unknown')
                        _LOGGER.info(f"✓ Using WebSocket prices (age: {age}s, attempt: {attempt + 1}/{retry_attempts})")
                        break

                    # If not last attempt, wait before retry
                    if attempt < retry_attempts - 1:
                        _LOGGER.debug(f"WebSocket data unavailable/stale, retrying in {retry_interval}s (attempt {attempt + 1}/{retry_attempts})")
                        await asyncio.sleep(retry_interval)

                # All retries exhausted
                if not current_prices:
                    _LOGGER.info(f"WebSocket prices unavailable after {retry_attempts} attempts ({max_age_seconds}s staleness threshold), falling back to REST API")

            # Fall back to REST API if WebSocket unavailable
            if not current_prices:
                _LOGGER.info("⚠ Using REST API for current prices (WebSocket unavailable)")
                current_prices = await _fetch_with_retry(
                    self.session,
                    f"{AMBER_API_BASE_URL}/sites/{self.site_id}/prices/current",
                    headers,
                    max_retries=2,  # Less retries for Amber (usually more reliable)
                    timeout_seconds=30,
                )

            # Dual-resolution forecast approach to ensure complete data coverage:
            # 1. Fetch today's 5-min data for CurrentInterval spike detection
            # 2. Fetch forecast at 30-min resolution via /prices/current for full
            #    AEMO horizon (~40h). The `next` param only works on /prices/current,
            #    not /prices (which is date-range based and ignores `next`).

            # Step 1: Get 5-min resolution data for current period spike detection
            forecast_5min = await self._fetch_forecast_with_cache(
                url=f"{AMBER_API_BASE_URL}/sites/{self.site_id}/prices",
                headers=headers,
                params={"resolution": 5},
                label="5-minute",
                ttl=self._FORECAST_5MIN_TTL,
                cache_attr="_forecast_5min_cache",
                fetched_at_attr="_forecast_5min_fetched_at",
            )

            # Step 2: Get 30-min forecast via /prices/current (supports `next`)
            # Request 288 intervals (144h) — API returns whatever AEMO has (~40h)
            forecast_30min = await self._fetch_forecast_with_cache(
                url=f"{AMBER_API_BASE_URL}/sites/{self.site_id}/prices/current",
                headers=headers,
                params={"next": 288, "resolution": 30},
                label="30-minute",
                ttl=self._FORECAST_30MIN_TTL,
                cache_attr="_forecast_30min_cache",
                fetched_at_attr="_forecast_30min_fetched_at",
            )

            result = {
                "current": current_prices,
                "forecast": _merge_amber_forecasts(forecast_5min, forecast_30min),
                "forecast_5min": forecast_5min,  # Keep for TOU sync spike detection
                "last_update": dt_util.utcnow(),
            }
            self._record_forecast_accuracy(result["forecast"], forecast_5min)
            return result

        except UpdateFailed:
            raise  # Re-raise UpdateFailed exceptions
        except Exception as err:
            raise UpdateFailed(f"Unexpected error fetching Amber data: {err}") from err


# ============================================================
# Localvolts Price Coordinator
# ============================================================

def _parse_localvolts_price(value) -> float | None:
    """Return a finite Localvolts price in c/kWh when available."""
    if isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return price if math.isfinite(price) else None


def _localvolts_interval_start(interval_end: str, duration_minutes: int = 5) -> str:
    """Calculate interval start time from interval end time.

    Args:
        interval_end: ISO 8601 datetime string for interval end
        duration_minutes: Duration of interval in minutes (default 5)

    Returns:
        ISO 8601 datetime string for interval start
    """
    try:
        end_dt = datetime.fromisoformat(interval_end.replace("Z", "+00:00"))
        start_dt = end_dt - timedelta(minutes=duration_minutes)
        return start_dt.isoformat()
    except (ValueError, TypeError):
        return interval_end


def _localvolts_interval_is_current(interval_end: Any, now: datetime) -> bool:
    """Check whether an interval end covers the current five-minute period."""
    if not isinstance(interval_end, str):
        return False
    try:
        end = datetime.fromisoformat(interval_end.replace("Z", "+00:00"))
        if end.utcoffset() is None or now.utcoffset() is None:
            return False
        return end - timedelta(minutes=5) <= now < end
    except (ValueError, OverflowError):
        return False


def _localvolts_has_current_prices(data: Any, now: datetime) -> bool:
    """Require both valid actual/expected prices for the current interval."""
    if not isinstance(data, dict):
        return False
    channels = {
        row.get("channelType")
        for row in data.get("current", [])
        if isinstance(row, dict)
        and row.get("price_available") is True
        and _localvolts_interval_is_current(row.get("nemTime"), now)
    }
    return {"general", "feedIn"} <= channels


def _localvolts_single_end(rows: Any) -> str | None:
    """Return the one interval end shared by ``rows``, if there is exactly one."""
    if not isinstance(rows, list):
        return None
    ends = {row.get("nemTime") for row in rows if isinstance(row, dict)}
    if len(ends) != 1:
        return None
    end = next(iter(ends))
    return end if isinstance(end, str) else None


class LocalvoltsPriceCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Localvolts electricity price data.

    Converts Localvolts API data to Amber-compatible format so all downstream
    code (LP optimizer, sensors, TOU sync, curtailment) works unchanged.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        api_key: str,
        partner_id: str,
        nmi: str,
    ) -> None:
        """Initialize the coordinator."""
        from .localvolts_api import LocalvoltsClient

        self.client = LocalvoltsClient(
            async_get_clientsession(hass), api_key, partner_id
        )
        self.nmi = nmi
        self._boundary_poll_lock = asyncio.Lock()
        self._last_boundary_poll: datetime | None = None
        self._boundary_poll_task: asyncio.Task | None = None
        self._boundary_poll_cancel = None
        self._boundary_poll_stopped = False

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_localvolts_prices",
            update_interval=None,
        )

    def async_start_boundary_polling(self):
        """Poll from :10 through :180 of each five-minute interval."""
        from homeassistant.helpers.event import async_track_utc_time_change

        self._boundary_poll_stopped = False
        self._boundary_poll_cancel = async_track_utc_time_change(
            self.hass, self._async_boundary_poll, second=[0, 10, 20, 30, 40, 50],
        )
        return self.async_stop_boundary_polling

    def async_stop_boundary_polling(self) -> None:
        """Cancel the polling timer and any in-flight scheduled request."""
        self._boundary_poll_stopped = True
        if self._boundary_poll_cancel is not None:
            self._boundary_poll_cancel()
            self._boundary_poll_cancel = None
        if self._boundary_poll_task is not None:
            self._boundary_poll_task.cancel()
        p2p_task = getattr(self, "_p2p_task", None)
        if p2p_task is not None and not p2p_task.done():
            p2p_task.cancel()

    async def _async_boundary_poll(self, now: datetime) -> None:
        """Refresh at each boundary and retry missing prices for three minutes."""
        now = dt_util.utcnow()
        if self._boundary_poll_stopped:
            return
        self._expire_current_prices(now)
        boundary = now.replace(
            minute=now.minute - now.minute % 5, second=0, microsecond=0,
        )
        elapsed = (now - boundary).total_seconds()
        if (
            elapsed < 10
            or elapsed > 180
            or self._boundary_poll_lock.locked()
        ):
            return
        async with self._boundary_poll_lock:
            if (
                self._last_boundary_poll == boundary
                and self.last_update_success
                and _localvolts_has_current_prices(self.data, now)
            ):
                return
            self._last_boundary_poll = boundary
            self._boundary_poll_task = asyncio.current_task()
            try:
                await self.async_refresh()
            finally:
                self._boundary_poll_task = None

    def _retained_current_prices(self, now: datetime) -> list[dict[str, Any]]:
        """Retain a complete pair for at most a minute after its interval ends."""
        data = self.data if isinstance(self.data, dict) else {}
        prices = data.get("current", [])
        if not isinstance(prices, list) or len(prices) != 2:
            return []
        if any(not isinstance(row, dict) or row.get("price_available") is not True
               for row in prices):
            return []
        if {row.get("channelType") for row in prices} != {"general", "feedIn"}:
            return []
        ends = {row.get("nemTime") for row in prices}
        if len(ends) != 1:
            return []
        end_value = next(iter(ends))
        if not isinstance(end_value, str):
            return []
        try:
            end = datetime.fromisoformat(end_value.replace("Z", "+00:00"))
            if end.utcoffset() is None or now.utcoffset() is None:
                return []
            if end - timedelta(minutes=5) <= now < end + timedelta(seconds=60):
                return prices
        except (ValueError, OverflowError):
            pass
        return []

    def _expire_current_prices(self, now: datetime) -> None:
        """Notify listeners when a retained price pair passes its grace period."""
        if (isinstance(self.data, dict) and self.data.get("current")
                and not self._retained_current_prices(now)):
            _LOGGER.warning("Localvolts current prices expired; prices are unavailable")
            self.data = {**self.data, "current": []}
            self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Localvolts API and convert to Amber-compatible format."""
        try:
            intervals = await self.client.get_intervals(self.nmi)

            if not intervals:
                raise UpdateFailed("No interval data returned from Localvolts API")

            current_prices = []
            forecast_prices = []

            for interval in intervals:
                nem_time = interval.get("intervalEnd", "")
                quality = interval.get("quality", "Fcst")

                # Import price: costsFlexUp (c/kWh)
                import_ckwh = _parse_localvolts_price(interval.get("costsFlexUp"))
                # Export price: earningsFlexUp (c/kWh)
                # Negate to match Amber convention: Amber feedIn.perKwh is negative
                # when earning; Localvolts earningsFlexUp is positive when earning
                export_ckwh = _parse_localvolts_price(interval.get("earningsFlexUp"))

                start_time = _localvolts_interval_start(nem_time, 5)

                general_entry = {
                    "nemTime": nem_time,
                    "perKwh": import_ckwh if import_ckwh is not None else 0.0,
                    "price_available": import_ckwh is not None,
                    "channelType": "general",
                    "type": "CurrentInterval" if quality in ("Act", "Exp") else "ForecastInterval",
                    "duration": 5,
                    "startTime": start_time,
                }
                feedin_entry = {
                    "nemTime": nem_time,
                    "perKwh": -export_ckwh if export_ckwh is not None else 0.0,
                    "price_available": export_ckwh is not None,
                    "channelType": "feedIn",
                    "type": general_entry["type"],
                    "duration": 5,
                    "startTime": start_time,
                }

                if quality in ("Act", "Exp"):
                    current_prices.extend([general_entry, feedin_entry])
                else:
                    forecast_prices.extend([general_entry, feedin_entry])

            now = dt_util.utcnow()
            matching_prices = [
                row for row in current_prices
                if _localvolts_interval_is_current(row["nemTime"], now)
            ]
            active = {}
            if matching_prices:
                # Consumers use both first and last channel matches. Keep only
                # the active pair in current; retain other intervals for planning.
                for row in matching_prices:
                    channel = row["channelType"]
                    previous = active.get(channel)
                    if previous is None or (
                        not previous["price_available"] and row["price_available"]
                    ):
                        active[channel] = row
            if all(
                active.get(channel, {}).get("price_available") is True
                for channel in ("general", "feedIn")
            ):
                forecast_prices = [
                    row for row in forecast_prices
                    if not (
                        row["channelType"] in active
                        and _localvolts_interval_is_current(row["nemTime"], now)
                    )
                ]
                forecast_prices.extend(
                    row for row in current_prices
                    if not _localvolts_interval_is_current(row["nemTime"], now)
                )
                current_prices = list(active.values())
            else:
                forecast_prices.extend(current_prices)
                current_prices = self._retained_current_prices(now)
                if not current_prices and isinstance(self.data, dict) and self.data.get("current"):
                    _LOGGER.warning("Localvolts current prices expired; prices are unavailable")
            forecast_prices = [row for row in forecast_prices if row["price_available"]]
            p2p = self._p2p_for_current(current_prices)
            _LOGGER.debug(
                "Localvolts data: %d current entries, %d forecast entries",
                len(current_prices),
                len(forecast_prices),
            )

            return {
                "current": current_prices,
                "forecast": forecast_prices,
                "p2p": p2p,
                "last_update": dt_util.utcnow(),
            }

        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Error fetching Localvolts data: {err}") from err

    def _p2p_for_current(self, current_prices: list[dict[str, Any]]) -> dict[str, Any]:
        """Return cached P2P figures for the current interval.

        P2P figures are display-only and come from Localvolts' v2 per-circuit
        rows. They are fetched in the background once per interval and
        published when they arrive, so a slow or failing v2 endpoint never
        delays prices or price-triggered optimization.
        """
        end_value = _localvolts_single_end(current_prices)
        if end_value is None:
            return {}
        if getattr(self, "_p2p_attempted_end", None) != end_value:
            self._p2p_attempted_end = end_value
            fetch = getattr(self.client, "p2p_for_interval", None)
            if fetch is not None:
                self._p2p_task = self.hass.async_create_background_task(
                    self._async_fetch_p2p(end_value, fetch),
                    "powersync_localvolts_p2p",
                )
        figures = getattr(self, "_p2p_figures", None) or {}
        return figures if figures.get("interval_end") == end_value else {}

    async def _async_fetch_p2p(self, end_value: str, fetch) -> None:
        """Fetch one interval's P2P figures and publish them if still current."""
        try:
            end = datetime.fromisoformat(end_value.replace("Z", "+00:00"))
            figures = await fetch(self.nmi, end)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - optional display data
            _LOGGER.debug("Localvolts P2P figures unavailable: %s", err)
            return
        if not figures or self._boundary_poll_stopped:
            return
        self._p2p_figures = {"interval_end": end_value, "circuits": figures}
        data = self.data if isinstance(self.data, dict) else None
        if data and _localvolts_single_end(data.get("current") or []) == end_value:
            self.data = {**data, "p2p": self._p2p_figures}
            self.async_update_listeners()


# ============================================================
# Amber Usage API — actual metered cost data from NEM
# ============================================================

USAGE_FETCH_INTERVAL = timedelta(hours=4)
USAGE_STORAGE_VERSION = 2  # v2: costs in dollars (v1 had cents-as-dollars bug)
USAGE_STORAGE_KEY = "power_sync.amber_usage"
USAGE_MAX_DAYS = 365
AMBER_DEFAULT_MONTHLY_SUPPLY_FEE = 25.0  # Amber's standard $25/month supply charge

# Quality ranking for deciding whether to overwrite existing data
_QUALITY_RANK = {"estimated": 0, "mixed": 1, "billable": 2}


@dataclass
class DayUsage:
    """Actual metered usage and cost for a single day from Amber."""

    date: str                   # "YYYY-MM-DD"
    import_kwh: float           # general channel total
    export_kwh: float           # feedIn channel (absolute)
    controlled_load_kwh: float
    import_cost: float          # $ gross import
    export_earnings: float      # $ gross export earnings
    net_cost: float             # import_cost - export_earnings
    quality: str                # "estimated", "billable", or "mixed"


class AmberUsageCoordinator:
    """Fetches actual metered usage/cost from the Amber Usage API.

    Not a DataUpdateCoordinator — usage data updates infrequently (every 4h).
    Uses HA Store for persistence across restarts.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        api_token: str,
        site_id: str,
        entry_id: str,
        monthly_supply_fee: float = AMBER_DEFAULT_MONTHLY_SUPPLY_FEE,
    ) -> None:
        """Initialize the Amber usage coordinator."""
        self.hass = hass
        self._api_token = api_token
        self._site_id = site_id
        self._entry_id = entry_id
        self._monthly_supply_fee = monthly_supply_fee
        self._session = async_get_clientsession(hass)
        self._store = Store(hass, USAGE_STORAGE_VERSION, f"{USAGE_STORAGE_KEY}.{entry_id}")

        # In-memory state
        self._days: dict[str, DayUsage] = {}
        self._baselines: dict[str, float] = {}  # date → baseline_cost from optimizer
        self._last_fetch: datetime | None = None
        self._cancel_timer: Any = None
        self._cancel_initial: Any = None

    @property
    def last_fetch_iso(self) -> str | None:
        """Return the last fetch time as ISO string."""
        return self._last_fetch.isoformat() if self._last_fetch else None

    def is_fresh(self, max_age: timedelta = timedelta(hours=6)) -> bool:
        """Return whether the usage snapshot is recent enough for live display."""
        if self._last_fetch is None:
            return False
        return (dt_util.now().timestamp() - self._last_fetch.timestamp()) <= (
            max_age.total_seconds()
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Load stored data and schedule periodic fetches."""
        await self._load_store()
        # Delay initial fetch 30-90s to avoid competing with price coordinator
        # at startup for Amber API rate limit budget
        import random
        delay = 30 + random.randint(0, 60)
        _LOGGER.info("Amber usage: first fetch in %ds (avoiding startup rate limit contention)", delay)
        self._cancel_initial = self.hass.loop.call_later(
            delay, lambda: self.hass.async_create_task(self._fetch_usage())
        )
        from homeassistant.helpers.event import async_track_time_interval
        self._cancel_timer = async_track_time_interval(
            self.hass, self._scheduled_fetch, USAGE_FETCH_INTERVAL
        )

    async def async_stop(self) -> None:
        """Cancel the periodic timer and any pending initial fetch."""
        if self._cancel_initial:
            self._cancel_initial.cancel()
            self._cancel_initial = None
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    async def _scheduled_fetch(self, _now=None) -> None:
        """Timer callback for periodic fetch."""
        await self._fetch_usage()

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------

    async def _load_store(self) -> None:
        """Load persisted usage data from HA Store."""
        try:
            stored = await self._store.async_load()
        except Exception as e:
            _LOGGER.warning("Amber usage: store load failed (will re-fetch): %s", e)
            stored = None
        if not stored:
            _LOGGER.info("Amber usage: no stored data (fresh start or version upgrade)")
            return
        # Older aggregates used the interval-end date, moving the last interval
        # into the following day. Re-fetch them; retain independent baselines.
        billing_dates = stored.get("billing_dates") is True
        for day_dict in stored.get("days", []) if billing_dates else []:
            try:
                du = DayUsage(**day_dict)
                self._days[du.date] = du
            except (TypeError, KeyError):
                continue
        self._baselines = stored.get("baselines", {})
        last_ts = stored.get("last_fetch") if billing_dates else None
        if last_ts:
            try:
                self._last_fetch = datetime.fromisoformat(last_ts)
            except (ValueError, TypeError):
                pass
        _LOGGER.info("Amber usage: restored %d days from store", len(self._days))

    def _save_store(self) -> None:
        """Persist current data to HA Store (delayed write)."""
        data = {
            "billing_dates": True,
            "days": [asdict(du) for du in self._days.values()],
            "baselines": self._baselines,
            "last_fetch": self._last_fetch.isoformat() if self._last_fetch else None,
        }
        self._store.async_delay_save(lambda: data, 60)

    # ------------------------------------------------------------------
    # API fetch
    # ------------------------------------------------------------------

    async def _fetch_usage(self) -> None:
        """Fetch usage data from Amber API.

        Uses _fetch_with_retry for consistent 429/retry handling with the
        price coordinator. Checks RateLimit-Remaining header proactively
        and skips the fetch if the budget is low, to avoid starving the
        more important real-time price fetches.

        Amber Usage API has a 7-day max range per request, so large
        back-fills are batched into 7-day chunks.
        """
        now = dt_util.now()
        today = now.date()

        # Determine date range
        if not self._days:
            # First run — fetch 90 days of history
            start_date = today - timedelta(days=90)
        else:
            # Subsequent runs — re-fetch last 3 days for quality upgrades
            start_date = today - timedelta(days=3)

        end_date = today

        headers = {"Authorization": f"Bearer {self._api_token}"}

        # Pre-flight: probe rate limit budget with a lightweight check.
        # If RateLimit-Remaining is low, skip this non-critical fetch
        # to preserve budget for the real-time price coordinator.
        try:
            async with self._session.get(
                f"{AMBER_API_BASE_URL}/sites/{self._site_id}/prices/current",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as probe_resp:
                remaining = probe_resp.headers.get("RateLimit-Remaining")
                if remaining is not None:
                    try:
                        remaining_int = int(remaining)
                        if remaining_int < 10:
                            _LOGGER.info(
                                "Amber usage: skipping fetch — only %d API calls remaining "
                                "(preserving budget for price updates)",
                                remaining_int,
                            )
                            return
                    except (ValueError, TypeError):
                        pass
        except Exception:
            pass  # Probe failed — proceed with fetch anyway

        # Amber Usage API allows max 7-day range per request — batch accordingly
        total_updated = 0
        successful_chunks = 0
        chunk_start = start_date
        url = f"{AMBER_API_BASE_URL}/sites/{self._site_id}/usage"

        while chunk_start <= end_date:
            chunk_end = min(chunk_start + timedelta(days=6), end_date)
            params = {
                "startDate": chunk_start.isoformat(),
                "endDate": chunk_end.isoformat(),
                "resolution": "30",
            }

            try:
                intervals = await _fetch_with_retry(
                    self._session,
                    url,
                    headers,
                    max_retries=2,
                    timeout_seconds=30,
                    params=params,
                )
                successful_chunks += 1
                updated = self._process_intervals(intervals)
                total_updated += updated
                _LOGGER.debug(
                    "Amber usage chunk %s to %s: %d days updated",
                    chunk_start, chunk_end, updated,
                )
            except UpdateFailed as err:
                _LOGGER.warning("Amber usage fetch failed for %s to %s: %s", chunk_start, chunk_end, err)
            except Exception as err:
                _LOGGER.warning("Amber usage fetch failed unexpectedly for %s to %s: %s", chunk_start, chunk_end, err)

            chunk_start = chunk_end + timedelta(days=1)

        if successful_chunks:
            self._last_fetch = now
        self._prune_old_days()
        self._save_store()
        _LOGGER.info(
            "Amber usage fetched: %d days updated across %d successful chunks "
            "(range %s to %s)",
            total_updated,
            successful_chunks,
            start_date,
            end_date,
        )

    def _process_intervals(self, intervals: list[dict]) -> int:
        """Aggregate 30-min intervals into daily DayUsage records.

        Returns count of days updated.
        """
        # Group by date and channel
        day_buckets: dict[str, dict[str, list[dict]]] = {}
        for iv in intervals:
            # Amber's date is the billing day. nemTime is the interval END,
            # so its date is tomorrow for the final interval of a day.
            day_key = iv.get("date", "")
            try:
                # Validate it's a real date
                date.fromisoformat(day_key)
            except (ValueError, TypeError):
                continue
            channel = iv.get("channelType", "general")
            day_buckets.setdefault(day_key, {}).setdefault(channel, []).append(iv)

        updated = 0
        for day_key, channels in day_buckets.items():
            import_kwh = 0.0
            export_kwh = 0.0
            controlled_kwh = 0.0
            import_cost = 0.0
            export_earnings = 0.0
            qualities: set[str] = set()

            for iv in channels.get("general", []):
                kwh = abs(iv.get("kwh", 0))
                import_kwh += kwh
                # Amber API returns cost in cents — convert to dollars
                import_cost += iv.get("cost", 0) / 100
                qualities.add(iv.get("quality", "estimated"))

            for iv in channels.get("feedIn", []):
                kwh = abs(iv.get("kwh", 0))
                export_kwh += kwh
                # Amber feedIn cost: negative = you earned, positive = you paid to export
                # Negate so earnings are positive when earning, negative when paying
                export_earnings += -iv.get("cost", 0) / 100
                qualities.add(iv.get("quality", "estimated"))

            for iv in channels.get("controlledLoad", []):
                kwh = abs(iv.get("kwh", 0))
                controlled_kwh += kwh
                import_cost += iv.get("cost", 0) / 100
                qualities.add(iv.get("quality", "estimated"))

            if "billable" in qualities and "estimated" in qualities:
                quality = "mixed"
            elif "billable" in qualities:
                quality = "billable"
            else:
                quality = "estimated"

            new_du = DayUsage(
                date=day_key,
                import_kwh=round(import_kwh, 3),
                export_kwh=round(export_kwh, 3),
                controlled_load_kwh=round(controlled_kwh, 3),
                import_cost=round(import_cost, 4),
                export_earnings=round(export_earnings, 4),
                net_cost=round(import_cost - export_earnings, 4),
                quality=quality,
            )

            # Only overwrite if new data is same or better quality
            existing = self._days.get(day_key)
            is_partial_today = day_key == dt_util.now().date().isoformat()
            if existing and not is_partial_today:
                existing_rank = _QUALITY_RANK.get(existing.quality, 0)
                new_rank = _QUALITY_RANK.get(quality, 0)
                if new_rank < existing_rank:
                    continue  # Don't downgrade quality

            self._days[day_key] = new_du
            updated += 1

        return updated

    def _prune_old_days(self) -> None:
        """Remove days older than USAGE_MAX_DAYS to limit storage."""
        cutoff = (dt_util.now().date() - timedelta(days=USAGE_MAX_DAYS)).isoformat()
        old_keys = [k for k in self._days if k < cutoff]
        for k in old_keys:
            del self._days[k]
        # Also prune baselines
        old_baselines = [k for k in self._baselines if k < cutoff]
        for k in old_baselines:
            del self._baselines[k]

    # ------------------------------------------------------------------
    # Baseline recording (called from optimization coordinator at midnight)
    # ------------------------------------------------------------------

    def record_baseline(self, date_str: str, baseline_cost: float) -> None:
        """Record the optimizer's baseline cost for a completed day."""
        self._baselines[date_str] = round(baseline_cost, 4)
        self._save_store()
        _LOGGER.info("Amber usage: recorded baseline $%.2f for %s", baseline_cost, date_str)

    # ------------------------------------------------------------------
    # Aggregation
    # ------------------------------------------------------------------

    def get_summary(self, period: str) -> dict[str, Any]:
        """Get aggregated usage for a period.

        period: 'today' (partial), 'yesterday', 'week' (last 7 complete days),
        'month' (calendar month to yesterday), or 'last_month'.
        """
        days = self._get_days_for_period(period)
        return self._aggregate(days)

    def get_savings_summary(self, period: str) -> dict[str, Any]:
        """Get aggregated usage with baseline and savings for a period."""
        days = self._get_days_for_period(period)
        result = self._aggregate(days)

        # Add baseline and savings.
        # Savings = baseline_energy - actual_energy (supply charge excluded
        # from savings calc since it's a fixed cost with or without battery).
        # Baseline includes supply charge so it reflects true "no battery" cost.
        baseline_total = 0.0
        baseline_days = 0
        supply_total = sum(self._daily_supply_fee(du.date) for du in days)
        for du in days:
            bl = self._baselines.get(du.date)
            if bl is not None:
                baseline_total += bl
                baseline_days += 1

        result["baseline_cost"] = round(baseline_total + supply_total, 2) if baseline_days > 0 else None
        result["savings"] = round(baseline_total - (result["net_cost"] - result["supply_charge"]), 2) if baseline_days > 0 else None
        result["baseline_days"] = baseline_days
        return result

    def get_range(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        """Get day-by-day data for a custom date range."""
        result = []
        for day_key in sorted(self._days.keys()):
            if start_date <= day_key <= end_date:
                du = self._days[day_key]
                d = asdict(du)
                daily_fee = self._daily_supply_fee(day_key)
                d["supply_charge"] = round(daily_fee, 2)
                d["net_cost"] = round(du.net_cost + daily_fee, 2)
                bl = self._baselines.get(day_key)
                d["baseline_cost"] = bl
                d["savings"] = round(bl - d["net_cost"], 2) if bl is not None else None
                result.append(d)
        return result

    def _get_days_for_period(self, period: str) -> list[DayUsage]:
        """Return list of DayUsage records for the given period."""
        today = dt_util.now().date()
        yesterday = today - timedelta(days=1)

        if period == "today":
            du = self._days.get(today.isoformat())
            return [du] if du else []
        if period == "yesterday":
            key = yesterday.isoformat()
            du = self._days.get(key)
            return [du] if du else []
        elif period == "week":
            start = (today - timedelta(days=7)).isoformat()
            end = yesterday.isoformat()
        elif period == "month":
            start = today.replace(day=1).isoformat()
            end = yesterday.isoformat()
        elif period == "last_month":
            first_this_month = today.replace(day=1)
            last_day_prev = first_this_month - timedelta(days=1)
            start = last_day_prev.replace(day=1).isoformat()
            end = last_day_prev.isoformat()
        else:
            return []

        return [
            self._days[k] for k in sorted(self._days.keys())
            if start <= k <= end
        ]

    def _daily_supply_fee(self, date_str: str) -> float:
        """Use the saved daily charge, falling back to a prorated monthly fee.

        Read the current entry so API settings saves that skip integration
        reloads also update usage summaries. An explicit daily zero is valid.
        """
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        options = entry.options if entry else {}
        data = entry.data if entry else {}
        daily = options.get(CONF_DAILY_SUPPLY_CHARGE, data.get(CONF_DAILY_SUPPLY_CHARGE))
        try:
            if not isinstance(daily, bool):
                value = float(daily)
                if math.isfinite(value) and value >= 0:
                    return value
        except (ValueError, TypeError):
            pass

        monthly = options.get(
            CONF_MONTHLY_SUPPLY_CHARGE,
            data.get(CONF_MONTHLY_SUPPLY_CHARGE, self._monthly_supply_fee),
        )
        try:
            if isinstance(monthly, bool):
                return 0.0
            monthly = float(monthly)
        except (ValueError, TypeError):
            return 0.0
        if not math.isfinite(monthly) or monthly <= 0:
            return 0.0
        import calendar
        try:
            d = date.fromisoformat(date_str)
            days_in_month = calendar.monthrange(d.year, d.month)[1]
            return monthly / days_in_month
        except (ValueError, TypeError):
            return monthly / 30.0

    def _aggregate(self, days: list[DayUsage]) -> dict[str, Any]:
        """Aggregate a list of DayUsage into a summary dict.

        Includes the configured daily supply fee in the totals.
        """
        if not days:
            return {
                "import_kwh": 0,
                "export_kwh": 0,
                "controlled_load_kwh": 0,
                "import_cost": 0,
                "export_earnings": 0,
                "supply_charge": 0,
                "net_cost": 0,
                "quality": "no_data",
                "days_count": 0,
            }
        qualities = set(du.quality for du in days)
        if len(qualities) == 1:
            quality = qualities.pop()
        elif "billable" in qualities and "estimated" in qualities:
            quality = "mixed"
        else:
            quality = "mixed"

        energy_cost = sum(du.net_cost for du in days)
        supply_charge = sum(self._daily_supply_fee(du.date) for du in days)

        return {
            "import_kwh": round(sum(du.import_kwh for du in days), 2),
            "export_kwh": round(sum(du.export_kwh for du in days), 2),
            "controlled_load_kwh": round(sum(du.controlled_load_kwh for du in days), 2),
            "import_cost": round(sum(du.import_cost for du in days), 2),
            "export_earnings": round(sum(du.export_earnings for du in days), 2),
            "supply_charge": round(supply_charge, 2),
            "net_cost": round(energy_cost + supply_charge, 2),
            "quality": quality,
            "days_count": len(days),
        }


def _tesla_live_status_measured_at(
    live_status: Any, received_at: datetime
) -> datetime:
    """Return when Tesla measured a live_status sample, never after receipt.

    Tesla's cloud live_status is cached and can arrive a minute after its own
    ``timestamp``. Dating its Wall Connector power by receipt time made a
    pre-start standby reading look newer than the car's own fresh charging
    power, so Home Load briefly counted the car's draw as household load.
    """
    raw = live_status.get("timestamp") if isinstance(live_status, dict) else None
    if not isinstance(raw, str) or not raw:
        return received_at
    try:
        measured = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return received_at
    if measured.tzinfo is None:
        return received_at
    try:
        return min(measured, received_at)
    except TypeError:
        return received_at


def _fresh_site_ev_load(
    hass: HomeAssistant,
    entry_id: str,
    fallback_power_kw: float,
    *,
    fallback_by_physical_key: dict[str, float] | None = None,
    fallback_observed_at: datetime | None = None,
) -> tuple[float, bool]:
    """Return the fresh provider-neutral EV total, or a backend fallback."""
    try:
        from .ev_load import EvLoadQuality, reconcile_ev_load_snapshot

        snapshot = hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
            "observed_ev_load_snapshot"
        )
        reconciled = reconcile_ev_load_snapshot(
            snapshot,
            at=dt_util.utcnow(),
            fallback_power_kw=fallback_power_kw,
            fallback_by_physical_key=fallback_by_physical_key,
            fallback_observed_at=fallback_observed_at,
        )
        return (
            reconciled.power_kw,
            reconciled.quality == EvLoadQuality.COMPLETE,
        )
    except (AttributeError, TypeError, ValueError):
        return float(fallback_power_kw or 0.0), True


def _update_energy_accumulator_with_ev_load(
    accumulator: Any,
    hass: HomeAssistant,
    entry_id: str,
    solar_kw: float,
    grid_kw: float,
    battery_kw: float,
    raw_load_kw: float,
    buy: float | None,
    sell: float | None,
) -> bool:
    """Integrate site metering while withholding uncertain Home Load only."""
    ev_power_kw, complete = _fresh_site_ev_load(hass, entry_id, 0.0)
    if not complete:
        # Withholding Home Load is silent otherwise, and it is what makes the
        # daily/month-to-date average-cost sensors report no value.  Name it so
        # a debug capture shows how often it happens and which loadpoint is
        # responsible.
        snapshot = hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
            "observed_ev_load_snapshot"
        )
        _LOGGER.debug(
            "Home Load withheld from energy accounting: EV load attribution "
            "incomplete (snapshot observed_at=%s, unavailable_active_keys=%s)",
            getattr(snapshot, "observed_at", None),
            getattr(snapshot, "unavailable_active_keys", None),
        )
    accumulator.update(
        solar_kw,
        grid_kw,
        battery_kw,
        max(0.0, raw_load_kw - ev_power_kw)
        if complete and raw_load_kw is not None else None,
        buy,
        sell,
    )
    return complete


def _fresh_local_config_snapshot(hass: Any, entry_id: str) -> Any | None:
    """Return the local Powerwall snapshot only when its config.json read is fresh.

    The gateway export limit comes from config.json, which the local client
    reads alongside each DeviceControllerQuery. A snapshot whose config read
    failed, or that has aged out, carries no usable limit.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
    local_runtime = entry_data.get("powerwall_local") or {}
    local_coordinator = local_runtime.get("coordinator")
    snap = getattr(local_coordinator, "data", None)
    if snap is None or getattr(local_coordinator, "reachable", False) is not True:
        return None
    observed = getattr(snap, "config_observed_monotonic", None)
    if type(observed) not in (int, float):
        return None
    if not 0 <= time.monotonic() - observed <= TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS:
        return None
    return snap


def _managed_tesla_export_rule(hass: Any, entry_id: str) -> str | None:
    """Return the export rule PowerSync's curtailment holds, if it manages one.

    The cached rule is reconciled with Tesla only while curtailment is enabled.
    With it off the cache can stay on an old value, so it is ignored.
    """
    from .curtailment_config import get_effective_solar_curtailment_configuration

    entries = getattr(hass, "config_entries", None)
    entry = entries.async_get_entry(entry_id) if entries is not None else None
    if entry is None or not get_effective_solar_curtailment_configuration(entry)[0]:
        return None
    return hass.data.get(DOMAIN, {}).get(entry_id, {}).get("cached_export_rule")


def _watch_tesla_no_discharge(hass, entry_id, battery_kw, soc, sampled_at) -> None:
    """Pass a local gateway sample to the idle force-discharge notice."""
    from .tesla_discharge_watch import update_no_discharge_alert

    update_no_discharge_alert(hass, entry_id, battery_kw, soc, sampled_at)


def _tesla_export_limit_fields(
    hass: Any, entry_id: str, grid_kw: Any, battery_kw: Any, solar_kw: Any,
    soc_pct: Any, grid_status: Any,
) -> dict[str, Any]:
    """Native export limit and the inferred export-limit clamp (never raises)."""
    from .tesla_export_limit import export_limit_fields

    try:
        off_grid = _grid_status_is_off_grid(grid_status)
        return export_limit_fields(
            _fresh_local_config_snapshot(hass, entry_id),
            grid_kw=grid_kw,
            battery_kw=battery_kw,
            solar_kw=solar_kw,
            soc_pct=soc_pct,
            grid_connected=None if off_grid is None else not off_grid,
            export_rule=_managed_tesla_export_rule(hass, entry_id),
        )
    except Exception as err:  # telemetry enrichment must never fail a poll
        _LOGGER.debug("Export-limit clamp inference failed: %s", err)
        return {
            "native_export_limit_kw": None,
            "export_limit_clamped": False,
            "tesla_export_blocked": False,
            "is_curtailed": False,
        }


class TeslaEnergyCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Tesla energy data from Tesla API (Teslemetry or Fleet API)."""

    def __init__(
        self,
        hass: HomeAssistant,
        site_id: str,
        api_token: str,
        api_provider: str = TESLA_PROVIDER_TESLEMETRY,
        token_getter: callable = None,
        entry_id: str = "",
        fleet_base_url: str | None = None,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            site_id: Tesla energy site ID
            api_token: Initial API token (used if token_getter not provided)
            api_provider: API provider (teslemetry or fleet_api)
            token_getter: Optional callable that returns (token, provider) tuple.
                          If provided, this is called before each request to get fresh token.
            entry_id: Config entry ID for price lookups
            fleet_base_url: Regional Fleet API base URL override (EU/AP users).
                            Stored in entry.data[CONF_FLEET_API_BASE_URL].
        """
        self.site_id = site_id
        self._api_token = api_token  # Fallback token
        self._token_getter = token_getter  # Callable to get fresh token
        self.api_provider = api_provider
        self._entry_id = entry_id
        self._fleet_base_url = fleet_base_url  # Per-entry regional URL override
        self.session = controlled_session(hass, async_get_clientsession(hass), entry_id=entry_id or None)
        self._site_info_cache = None  # Cache site_info (normally refreshed every 6 hours)
        self._site_info_last_fetch: float = 0  # Timestamp of last successful fetch
        # Nameplate capability survives writes to mutable site settings. Keep
        # only this field, with its original observation time and normal TTL.
        self._site_capacity_cache: dict[str, Any] | None = None
        self._site_capacity_last_fetch: float = 0
        self._site_info_fetch_failed = False
        self._site_info_retry_at: float = 0  # Bounded negative cache after read failures
        self._energy_acc = EnergyAccumulator(hass, "tesla", entry_id)
        self._firmware = None  # Extracted from site_info gateways
        self._last_valid_battery_level_pct: float | None = None
        self._teslemetry_stream: TeslemetryEnergySSEClient | None = None
        self._teslemetry_stream_connected = False
        self._teslemetry_stream_last_event: float = 0
        self._teslemetry_stream_created_at: datetime | None = None
        self._teslemetry_stream_live_status: dict[str, Any] | None = None
        self._teslemetry_stream_generation = 0
        self._teslemetry_stream_processed_generation = 0

        # Tesla Energy Site capability detection (populated by probe on first site_info fetch).
        # Keys: storm_mode, off_grid_vehicle_charging_reserve, vpp_programs.
        # Value True means the feature is supported by this site; False means unsupported
        # (either Tesla returned 4xx on probe, or the feature is not available in this country).
        self.tesla_capabilities: dict[str, bool] = {}
        self._capabilities_probed = False
        self._site_country: str | None = None  # From site_info (used to gate region-locked features)

        # Cached current-state values for new energy-site controls (populated opportunistically)
        self._storm_mode_enabled: bool | None = None
        self._off_grid_reserve_percent: int | None = None
        self._vpp_programs_cache: list[dict] | None = None

        # Grid status tracking (off-grid / islanding detection)
        self._last_grid_status: str | None = None

        # Tesla server outage tracking
        self._consecutive_failures: int = 0
        self._failure_streak_start: float = 0  # monotonic timestamp
        self._outage_notified: bool = False
        self._outage_start: float = 0  # monotonic timestamp
        self._last_outage_notification: float = 0  # monotonic timestamp (cooldown)
        self._auth_expiry_notified = False

        # Lifetime energy totals (refreshed hourly from calendar_history period=lifetime)
        self._lifetime_totals: dict[str, float] | None = None
        self._lifetime_last_fetch: float = 0
        self._lifetime_fetch_failed: bool = False
        self._lifetime_totals_restored: bool = False
        # Site-local day whose Tesla day totals were last folded into the
        # lifetime counters: {"date": "YYYY-MM-DD", "values": {key: kWh}}.
        self._lifetime_day_anchor: dict[str, Any] | None = None
        self._lifetime_totals_store = Store(
            hass,
            LIFETIME_TOTALS_STORE_VERSION,
            f"power_sync.lifetime_totals.{entry_id or site_id}",
        )

        # Determine API base URL based on provider
        if api_provider == TESLA_PROVIDER_POWERSYNC:
            self.api_base_url = POWERSYNC_API_BASE_URL
            _LOGGER.info(
                f"TeslaEnergyCoordinator initialized with PowerSync.cc proxy for site "
                f"{SensitiveDataFilter.obfuscate(str(site_id))}"
            )
        elif api_provider == TESLA_PROVIDER_FLEET_API:
            self.api_base_url = fleet_base_url or FLEET_API_BASE_URL
            _LOGGER.info(
                f"TeslaEnergyCoordinator initialized with Fleet API for site "
                f"{SensitiveDataFilter.obfuscate(str(site_id))} (base: {self.api_base_url})"
            )
        else:
            self.api_base_url = TESLEMETRY_API_BASE_URL
            _LOGGER.info(
                f"TeslaEnergyCoordinator initialized with Teslemetry for site "
                f"{SensitiveDataFilter.obfuscate(str(site_id))}"
            )

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_tesla_energy",
            update_interval=UPDATE_INTERVAL_ENERGY,
        )

    @staticmethod
    def _parse_teslemetry_stream_timestamp(value: Any) -> datetime | None:
        """Parse an SSE ``createdAt`` timestamp as UTC."""
        if not isinstance(value, str) or not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _set_teslemetry_stream_connected(self, connected: bool) -> None:
        """Track stream connection state for the REST fallback gate."""
        was_connected = bool(
            getattr(self, "_teslemetry_stream_connected", False)
        )
        self._teslemetry_stream_connected = connected
        if connected and not was_connected:
            _LOGGER.info(
                "Teslemetry Energy Site SSE connected for site %s",
                self.site_id,
            )
        elif not connected and was_connected:
            _LOGGER.info(
                "Teslemetry Energy Site SSE disconnected for site %s; "
                "REST polling fallback active",
                self.site_id,
            )

    async def _async_handle_teslemetry_stream_event(
        self,
        event: dict[str, Any],
    ) -> None:
        """Cache a full Teslemetry live_status event and refresh entities."""
        if self.api_provider != TESLA_PROVIDER_TESLEMETRY:
            return
        if str(event.get("site_id", "")) != str(self.site_id):
            return
        if "live_status" not in event:
            # Compatibility-mode streams can also carry site_info or tariff
            # topics. They are unrelated to the high-frequency telemetry path.
            return
        live_status = event.get("live_status")
        if not isinstance(live_status, dict) or not live_status:
            _LOGGER.debug(
                "Ignoring empty Teslemetry SSE live_status for site %s",
                self.site_id,
            )
            # Do not keep serving the previous stream sample as healthy after
            # an explicit empty document. Force the coordinator through REST
            # immediately so its existing local-Powerwall fallback can run.
            self._teslemetry_stream_last_event = 0
            await self.async_request_refresh()
            return

        created_at = self._parse_teslemetry_stream_timestamp(
            event.get("createdAt")
        )
        self._teslemetry_stream_last_event = time.monotonic()
        previous_created_at = getattr(
            self,
            "_teslemetry_stream_created_at",
            None,
        )

        # Reconnects replay the latest cache snapshot.  Do not integrate the
        # same power sample twice or let an out-of-order replay replace newer
        # live data.
        if (
            created_at is not None
            and previous_created_at is not None
            and created_at <= previous_created_at
        ):
            return

        self._teslemetry_stream_created_at = created_at
        self._teslemetry_stream_live_status = dict(live_status)
        self._teslemetry_stream_generation = (
            getattr(self, "_teslemetry_stream_generation", 0) + 1
        )
        await self.async_request_refresh()

    def _fresh_teslemetry_stream_snapshot(
        self,
    ) -> tuple[dict[str, Any], int, datetime | None] | None:
        """Return a current SSE snapshot or None so the caller polls REST."""
        if (
            self.api_provider != TESLA_PROVIDER_TESLEMETRY
            or not getattr(self, "_teslemetry_stream_connected", False)
            or not getattr(self, "_teslemetry_stream_live_status", None)
            or not getattr(self, "_teslemetry_stream_last_event", 0)
        ):
            return None

        if (
            time.monotonic()
            - getattr(self, "_teslemetry_stream_last_event", 0)
            > TESLEMETRY_STREAM_FRESH_SECONDS
        ):
            return None

        created_at = getattr(self, "_teslemetry_stream_created_at", None)
        if created_at is not None:
            now = dt_util.utcnow()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            if (
                now.astimezone(timezone.utc) - created_at
            ).total_seconds() > TESLEMETRY_STREAM_FRESH_SECONDS:
                # The connect-time replay can be much older than its arrival.
                # Keep polling until Teslemetry emits a genuinely fresh sample.
                return None

        return (
            dict(getattr(self, "_teslemetry_stream_live_status")),
            getattr(self, "_teslemetry_stream_generation", 0),
            created_at,
        )

    def async_start_teslemetry_stream(self) -> None:
        """Start push updates for Teslemetry-backed Energy Sites."""
        if (
            self.api_provider != TESLA_PROVIDER_TESLEMETRY
            or getattr(self, "_teslemetry_stream", None) is not None
        ):
            return

        async def _token_getter() -> str | None:
            token = self._get_current_token()
            if self.api_provider != TESLA_PROVIDER_TESLEMETRY:
                return None
            return token

        self._teslemetry_stream = TeslemetryEnergySSEClient(
            self.session,
            base_url=TESLEMETRY_API_BASE_URL,
            site_id=str(self.site_id),
            token_getter=_token_getter,
            event_callback=self._async_handle_teslemetry_stream_event,
            connection_callback=self._set_teslemetry_stream_connected,
            user_agent=POWER_SYNC_USER_AGENT,
        )
        self._teslemetry_stream.start(self.hass.async_create_background_task)

    async def async_shutdown(self) -> None:
        """Stop the Teslemetry stream during config-entry unload."""
        stream = getattr(self, "_teslemetry_stream", None)
        self._teslemetry_stream = None
        if stream is not None:
            await stream.async_stop()
        self._teslemetry_stream_connected = False

    def _resolve_battery_level_pct(self, live_status: dict[str, Any]) -> float | None:
        """Return Tesla SOC, preserving the last valid value when omitted."""
        raw_soc = live_status.get("percentage_charged")
        if raw_soc is not None:
            try:
                soc = float(raw_soc)
            except (TypeError, ValueError):
                soc = None
            if soc is not None and 0 <= soc <= 100:
                self._last_valid_battery_level_pct = soc
                return soc

        if self._last_valid_battery_level_pct is not None:
            _LOGGER.debug(
                "Tesla live_status omitted percentage_charged; keeping last valid SOC %.1f%%",
                self._last_valid_battery_level_pct,
            )
            return self._last_valid_battery_level_pct

        _LOGGER.debug("Tesla live_status omitted percentage_charged and no cached SOC is available")
        return None

    def _record_tesla_update_failure(self, now: float) -> tuple[bool, float]:
        """Record a Tesla update failure and return whether to send outage notice."""
        self._consecutive_failures += 1
        if self._consecutive_failures == 1 or not self._failure_streak_start:
            self._failure_streak_start = now
        failure_duration = now - self._failure_streak_start
        should_notify = (
            self._consecutive_failures >= TESLA_OUTAGE_NOTIFY_FAILURES
            and failure_duration >= TESLA_OUTAGE_NOTIFY_MIN_SECONDS
            and not self._outage_notified
        )
        return should_notify, failure_duration

    def _local_powerwall_energy_data(self) -> dict[str, Any] | None:
        """Return fresh, complete telemetry from the paired local Powerwall."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        local_runtime = entry_data.get("powerwall_local") or {}
        local_coordinator = local_runtime.get("coordinator")
        snap = getattr(local_coordinator, "data", None)
        last_success = getattr(local_coordinator, "last_success_monotonic", None)
        if (
            snap is None
            or getattr(local_coordinator, "reachable", False) is not True
            or type(last_success) not in (int, float)
        ):
            return None
        age = time.monotonic() - last_success
        if not 0 <= age <= TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS:
            return None
        # A cached snapshot can survive a failed local poll. Missing meter
        # values are unknown, never measured zero, even during a cloud outage.
        for field in ("solar_w", "grid_w", "battery_w", "load_w"):
            raw = getattr(snap, field, None)
            try:
                if raw is None or isinstance(raw, bool) or not math.isfinite(float(raw)):
                    return None
            except (TypeError, ValueError, OverflowError):
                return None

        if getattr(local_coordinator, "needs_repair", False):
            return None

        def _kw(value: Any) -> float:
            try:
                return round(float(value or 0.0) / 1000.0, 3)
            except (TypeError, ValueError):
                return 0.0

        solar_kw = _kw(getattr(snap, "solar_w", None))
        grid_kw = _kw(getattr(snap, "grid_w", None))
        battery_kw = _kw(getattr(snap, "battery_w", None))
        raw_load_kw = _kw(getattr(snap, "load_w", None))
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, raw_load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, raw_load_kw,
                already_included=False,
                primary_source="tesla_local",
                primary_observed_at=dt_util.utcnow() - timedelta(seconds=age),
                primary_valid=True,
            )

        # The raw gateway load (snap.load_w) includes EV charging power (eg a
        # Tesla Wall Connector), same as Tesla cloud's live_status.load_power
        # above. The main cloud path subtracts ev_power_kw before it ever
        # reaches the load estimator (see load_kw computation earlier in this
        # method) — mirror that here using the same "observed EV power"
        # signal PowerwallLocalCoordinator.snapshot_as_api() subtracts via
        # its _observed_ev_power_w() (powerwall_local/coordinator.py), so a
        # Tesla cloud outage with a car charging doesn't poison home_load's
        # recorder history with EV draw. Defensive: EV power may be
        # unavailable (older/duck-typed coordinator) — treat as 0 and never
        # let load go negative.
        observed_ev_power_w = getattr(local_coordinator, "_observed_ev_power_w", None)
        ev_power_kw = 0.0
        ev_load_complete = True
        if callable(observed_ev_power_w):
            try:
                observed = observed_ev_power_w()
                if isinstance(observed, tuple):
                    observed, ev_load_complete = observed
                ev_power_kw = _kw(observed)
            except Exception:
                ev_power_kw = 0.0
                ev_load_complete = False
        load_kw = (
            max(0.0, raw_load_kw - ev_power_kw)
            if ev_load_complete and raw_load_kw is not None
            else None
        )

        # Grid, battery and cost metering must continue while Home Load is
        # withheld for an uncertain EV (ticket #336, live 2026-11-14): the
        # accumulator skips only the unknown load and marks it partial.
        buy, sell = _get_current_prices(self.hass, self._entry_id)
        self._energy_acc.update(
            max(0, solar_kw), grid_kw, battery_kw, load_kw, buy, sell
        )

        local_is_off_grid = _grid_status_is_off_grid(
            getattr(snap, "grid_status", None)
        )
        grid_status = (
            None
            if local_is_off_grid is None
            else "Off-Grid" if local_is_off_grid else "Active"
        )
        soc_pct = getattr(snap, "soc", None)
        if soc_pct is not None:
            try:
                soc_pct = float(soc_pct)
            except (TypeError, ValueError):
                soc_pct = None
            else:
                self._last_valid_battery_level_pct = soc_pct

        total_pack_kwh: float | None = None
        total_pack_wh = getattr(snap, "total_pack_full_wh", None)
        if total_pack_wh is not None:
            try:
                total_pack_kwh = round(float(total_pack_wh) / 1000.0, 2)
            except (TypeError, ValueError):
                total_pack_kwh = None
        if total_pack_kwh is None:
            total_pack_kwh = _stored_battery_health_capacity_kwh(self.hass, self._entry_id)

        energy_left_kwh: float | None = None
        remaining_wh = getattr(snap, "total_pack_remaining_wh", None)
        if remaining_wh is not None:
            try:
                energy_left_kwh = round(float(remaining_wh) / 1000.0, 2)
            except (TypeError, ValueError):
                energy_left_kwh = None
        if energy_left_kwh is None and total_pack_kwh is not None and soc_pct is not None:
            energy_left_kwh = round(total_pack_kwh * (soc_pct / 100.0), 2)

        backup_hours: float | None = None
        if energy_left_kwh is not None and load_kw and load_kw > 0.05:
            backup_hours = round(min(999.0, energy_left_kwh / load_kw), 1)

        site_solar_data = {
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "raw_home_load_power": raw_load_kw,
            "home_load_basis": (
                "excludes_ev" if ev_load_complete else "unknown"
            ),
            "home_load_normalization_quality": (
                "complete" if ev_load_complete else "incomplete"
            ),
            "battery_level": soc_pct,
            "grid_status": grid_status,
            "ev_power": ev_power_kw,
            "last_update": dt_util.utcnow() - timedelta(seconds=age),
            "energy_summary": self._energy_acc.as_dict(),
            "firmware": self._firmware,
            "battery_max_charge_power": None,
            "battery_max_discharge_power": None,
            "battery_max_charge_power_w": None,
            "battery_max_discharge_power_w": None,
            "total_pack_energy_kwh": total_pack_kwh,
            "energy_left_kwh": energy_left_kwh,
            "backup_time_remaining_hours": backup_hours,
            "grid_services_active": False,
            "grid_services_power_kw": 0.0,
            "lifetime_totals": self._lifetime_totals,
            "data_source": "powerwall_local",
        }
        if getattr(snap, "battery_w", None) is not None:
            _watch_tesla_no_discharge(
                self.hass, self._entry_id, battery_kw, soc_pct,
                dt_util.utcnow() - timedelta(seconds=age),
            )
        site_solar_data.update(_tesla_export_limit_fields(
            self.hass, self._entry_id, grid_kw, battery_kw, solar_kw, soc_pct, grid_status,
        ))
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(site_solar_data)
        return site_solar_data

    def _get_current_token(self) -> str | None:
        """Get the current API token, fetching fresh if token_getter is available.

        Returns None if token_getter is set but returned no token — callers must
        treat this as a transient failure and raise UpdateFailed rather than
        falling back to the potentially stale startup token.
        """
        if self._token_getter:
            try:
                token, provider = self._token_getter()
                if token:
                    # Update provider and base URL if it changed
                    if provider != self.api_provider:
                        self.api_provider = provider
                        if provider == TESLA_PROVIDER_POWERSYNC:
                            self.api_base_url = POWERSYNC_API_BASE_URL
                        elif provider == TESLA_PROVIDER_FLEET_API:
                            self.api_base_url = self._fleet_base_url or FLEET_API_BASE_URL
                        else:
                            self.api_base_url = TESLEMETRY_API_BASE_URL
                        _LOGGER.debug("Token provider changed to %s", provider)
                    return token
                # token_getter returned None — fleet integration may be mid-refresh
                _LOGGER.warning("Token getter returned no token (fleet integration may be refreshing) — skipping poll")
                return None
            except Exception as e:
                _LOGGER.warning("Token getter failed — skipping poll: %s", e)
                return None
        return self._api_token

    def _coerce_lifetime_totals(self, data: Any) -> dict[str, float]:
        """Extract persisted lifetime totals as floats."""
        if not isinstance(data, dict):
            return {}
        totals: dict[str, float] = {}
        for key in LIFETIME_TOTAL_KEYS:
            value = data.get(key)
            if value is None:
                continue
            try:
                totals[key] = float(value)
            except (TypeError, ValueError):
                continue
        return totals

    def _clamp_lifetime_totals(self, totals: dict[str, float]) -> dict[str, float]:
        """Keep lifetime counters monotonic for total_increasing sensors."""
        previous = self._lifetime_totals or {}
        if not previous:
            return totals

        clamped = dict(totals)
        for key, value in totals.items():
            previous_value = previous.get(key)
            if previous_value is None or value >= previous_value:
                continue
            clamped[key] = previous_value
            _LOGGER.debug(
                "Keeping %s monotonic: Tesla reported %.3f kWh after %.3f kWh",
                key,
                value,
                previous_value,
            )
        return clamped

    async def async_restore_lifetime_totals(self) -> None:
        """Restore persisted lifetime totals before the first coordinator state."""
        if self._lifetime_totals_restored:
            return
        self._lifetime_totals_restored = True

        if not hasattr(self._lifetime_totals_store, "async_load"):
            return
        try:
            data = await self._lifetime_totals_store.async_load()
        except Exception as err:
            _LOGGER.warning("Failed to load persisted lifetime totals: %s", err)
            return

        totals = self._coerce_lifetime_totals(data)
        if not totals:
            return

        self._lifetime_totals = totals
        anchor = data.get(LIFETIME_DAY_ANCHOR_KEY) if isinstance(data, dict) else None
        if isinstance(anchor, dict) and isinstance(anchor.get("date"), str):
            try:
                date.fromisoformat(anchor["date"])
            except ValueError:
                anchor = None
            else:
                self._lifetime_day_anchor = {
                    "date": anchor["date"],
                    "values": self._coerce_lifetime_totals(anchor.get("values")),
                }
        _LOGGER.info("Restored Tesla lifetime totals from storage")

    async def async_flush_lifetime_totals(self) -> None:
        """Persist lifetime totals so recorder-safe maxima survive restarts."""
        if not self._lifetime_totals or not hasattr(self._lifetime_totals_store, "async_save"):
            return
        payload: dict[str, Any] = {
            key: round(value, 3) for key, value in self._lifetime_totals.items()
        }
        if self._lifetime_day_anchor:
            payload[LIFETIME_DAY_ANCHOR_KEY] = {
                "date": self._lifetime_day_anchor["date"],
                "values": {
                    key: round(value, 3)
                    for key, value in self._lifetime_day_anchor["values"].items()
                },
            }
        await self._lifetime_totals_store.async_save(payload)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Tesla API (Teslemetry or Fleet API)."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()
        if not self._lifetime_totals_restored:
            await self.async_restore_lifetime_totals()

        if getattr(self, "_additional_solar_enabled", False) is True:
            # Use the same local-first primary selection for canonical Solar,
            # Home Load and their accounting rather than a later sensor sum.
            local_energy_data = self._local_powerwall_energy_data()
            if local_energy_data is not None:
                return local_energy_data

        stream_snapshot = self._fresh_teslemetry_stream_snapshot()
        stream_generation: int | None = None
        stream_created_at: datetime | None = None
        if stream_snapshot is not None:
            stream_live_status, stream_generation, stream_created_at = stream_snapshot
            if (
                stream_generation
                == getattr(
                    self,
                    "_teslemetry_stream_processed_generation",
                    0,
                )
                and getattr(self, "data", None)
                and getattr(self, "_additional_solar_enabled", False) is not True
            ):
                # The 15-second coordinator timer remains the failover health
                # check, but a healthy stream must not produce another REST
                # request or integrate the same power sample twice.
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(self.data)
                return self.data
            current_token = None
        else:
            stream_live_status = None
            current_token = self._get_current_token()
            if not current_token:
                local_energy_data = self._local_powerwall_energy_data()
                if local_energy_data is not None:
                    return local_energy_data
                raise UpdateFailed(
                    "Tesla token temporarily unavailable — will retry next poll"
                )
            # Each live_status through the PowerSync Cloud proxy is a billed
            # Worker request; poll it every 30 s (Ben, 2026-12-11) rather
            # than every 15 s tick. Direct Fleet API and Teslemetry keep 15 s.
            last_cloud_poll = getattr(self, "_powersync_live_status_polled_at", None)
            if (
                self.api_provider == TESLA_PROVIDER_POWERSYNC
                and getattr(self, "data", None)
                and last_cloud_poll is not None
                and 0 <= time.monotonic() - last_cloud_poll
                < POWERSYNC_PROXY_LIVE_STATUS_MIN_INTERVAL_SECONDS
                # Additional-solar sites recompose and integrate solar on every
                # tick; reusing a snapshot there would break that accounting.
                and getattr(self, "_additional_solar_enabled", False) is not True
                # Only reuse a reading after a successful poll: a failed one
                # retries next tick rather than looking healthy again.
                and getattr(self, "last_update_success", True) is True
            ):
                return self.data
            if self.api_provider == TESLA_PROVIDER_POWERSYNC:
                self._powersync_live_status_polled_at = time.monotonic()

        try:
            if stream_live_status is not None:
                live_status = stream_live_status
                _LOGGER.debug(
                    "Teslemetry SSE live_status response: %s",
                    live_status,
                )
            else:
                # Fleet API, PowerSync Cloud, and an unhealthy Teslemetry
                # stream continue through the proven REST retry path.
                try:
                    data = await _fetch_with_retry(
                        self.session,
                        f"{self.api_base_url}/api/1/energy_sites/{self.site_id}/live_status",
                        lambda: self._tesla_headers(current_token),
                        max_retries=3,
                        timeout_seconds=60,
                        raise_auth_failed=self.api_provider
                        != TESLA_PROVIDER_FLEET_API,
                    )
                except UpdateFailed:
                    # The REST retry helper wraps transient network, timeout
                    # and upstream-token failures in UpdateFailed. Keep HA's
                    # ConfigEntryAuthFailed path intact for revoked credentials.
                    local_energy_data = self._local_powerwall_energy_data()
                    if local_energy_data is not None:
                        _LOGGER.debug(
                            "Tesla live_status unavailable; using paired Powerwall "
                            "local snapshot for energy telemetry"
                        )
                        return local_energy_data
                    raise
                live_status = data.get("response") or {}
                _LOGGER.debug("Tesla API live_status response: %s", live_status)

            # Tesla returns {"response": null} occasionally during transient failures
            # or right after a token mint when the account state is still propagating.
            # Treat null/missing response as a temporary outage to avoid crashing.
            if not live_status:
                local_energy_data = self._local_powerwall_energy_data()
                if local_energy_data is not None:
                    _LOGGER.warning(
                        "Tesla returned empty live_status response; using paired "
                        "Powerwall local snapshot for energy telemetry"
                    )
                    return local_energy_data
                raise UpdateFailed("Tesla returned empty live_status response")

            sample_observed_at = stream_created_at or dt_util.utcnow()
            wall_connector_observed_at = _tesla_live_status_measured_at(
                live_status, sample_observed_at
            )

            # Extract EV charging power from Tesla Wall Connectors
            ev_power_kw = 0.0
            wall_connector_power_reported = False
            wall_connector_power_by_load_key: dict[str, float] = {}
            idle_wall_connector_reported = False
            idle_wall_connector_vehicle_ids: set[str] = set()
            wall_connectors_raw = live_status.get("wall_connectors")
            if wall_connectors_raw:
                try:
                    # wall_connectors can be a JSON string or a list
                    if isinstance(wall_connectors_raw, str):
                        try:
                            wall_connectors = json.loads(wall_connectors_raw)
                        except (TypeError, ValueError):
                            import ast
                            wall_connectors = ast.literal_eval(wall_connectors_raw)
                    else:
                        wall_connectors = wall_connectors_raw
                    for wc in wall_connectors:
                        if not isinstance(wc, dict):
                            continue
                        wc_power_raw = wc.get("wall_connector_power")
                        if wc_power_raw is None or isinstance(wc_power_raw, bool):
                            continue
                        try:
                            wc_power = float(wc_power_raw)
                        except (TypeError, ValueError, OverflowError):
                            continue
                        if not math.isfinite(wc_power) or wc_power < 0:
                            continue
                        # An explicit zero is a valid stopped-charging sample.
                        # Do not replace it with a stale Fleet/BLE vehicle value.
                        wall_connector_power_reported = True
                        connector_vehicle_id = (
                            wc.get("vin") or wc.get("vehicle_vin")
                        )
                        if connector_vehicle_id:
                            physical_load_key = "vehicle:" + re.sub(
                                r"[^a-z0-9]+",
                                "",
                                str(connector_vehicle_id).lower(),
                            )
                        else:
                            connector_id = (
                                wc.get("wall_connector_id")
                                or wc.get("id")
                                or wc.get("din")
                                or wc.get("serial_number")
                            )
                            physical_load_key = (
                                f"tesla:wall_connector_{connector_id}"
                                if connector_id is not None
                                else ""
                            )
                        if physical_load_key:
                            wall_connector_power_by_load_key[
                                physical_load_key
                            ] = max(
                                wall_connector_power_by_load_key.get(
                                    physical_load_key, 0.0
                                ),
                                wc_power / 1000,
                            )
                        if wc_power > 0:
                            ev_power_kw += wc_power / 1000
                        elif _finite_float(wc.get("wall_connector_state")) in (
                            4,
                            6,
                            7,
                            11,
                        ):
                            idle_wall_connector_reported = True
                            connector_vehicle_id = (
                                wc.get("vin") or wc.get("vehicle_vin")
                            )
                            if connector_vehicle_id:
                                idle_wall_connector_vehicle_ids.add(
                                    str(connector_vehicle_id).strip().upper()
                                )
                except Exception:
                    pass

            # Fallback: get EV power from BLE/Fleet vehicle sensors when
            # Wall Connector power is absent from the Powerwall gateway.
            # Without this, EV charging power is counted as home load.
            if not wall_connector_power_reported:
                try:
                    entry = self.hass.config_entries.async_get_entry(self._entry_id)
                    if entry:
                        from . import _get_ev_vehicle_status
                        ev_status = _get_ev_vehicle_status(self.hass, entry)
                        ev_power_kw = ev_status.get("ev_power_kw", 0) or 0
                except Exception:
                    pass
            elif ev_power_kw <= 0 and idle_wall_connector_reported:
                # A site may also have a UMC or another non-native charger. An
                # idle Wall Connector's zero must not suppress independently
                # identified power from a different, explicitly mapped Tesla.
                try:
                    entry = self.hass.config_entries.async_get_entry(self._entry_id)
                    if entry:
                        from . import _get_ev_vehicles_status

                        ev_power_kw = _mapped_tesla_other_charger_power_kw(
                            entry,
                            _get_ev_vehicles_status(self.hass, entry),
                            idle_wall_connector_vehicle_ids,
                        )
                except Exception:
                    pass

            ev_power_kw, ev_load_complete = _fresh_site_ev_load(
                self.hass,
                self._entry_id,
                ev_power_kw,
                fallback_by_physical_key=wall_connector_power_by_load_key,
                fallback_observed_at=wall_connector_observed_at,
            )

            # A partial non-empty Tesla response is not a valid battery sample.
            # In particular, treating an omitted battery_power as 0 W makes a
            # missing measurement look like an observed idle Powerwall and lets
            # it enter optimizer planning.  Preserve an explicit numeric zero.
            battery_power_w = _finite_float(live_status.get("battery_power"))
            if battery_power_w is None:
                local_energy_data = self._local_powerwall_energy_data()
                if local_energy_data is not None:
                    return local_energy_data
                raise UpdateFailed(
                    "Tesla live_status response omitted valid battery_power"
                )

            # Map Teslemetry API response to our data structure.
            solar_kw = live_status.get("solar_power", 0) / 1000
            grid_kw = live_status.get("grid_power", 0) / 1000
            battery_kw = battery_power_w / 1000
            raw_load_kw = live_status.get("load_power", 0) / 1000
            if getattr(self, "_additional_solar_enabled", False) is True:
                solar_kw, raw_load_kw = self._energy_acc._site_solar_policy.prepare(
                    self._energy_acc, solar_kw, grid_kw, battery_kw, raw_load_kw,
                    already_included=False,
                    primary_source="tesla_cloud",
                    primary_observed_at=stream_created_at or sample_observed_at,
                    primary_valid=_finite_float(live_status.get("solar_power")) is not None,
                )
            load_kw = (
                max(0.0, raw_load_kw - ev_power_kw)
                if ev_load_complete and raw_load_kw is not None
                else None
            )

            # Tesla caches the site aggregate upstream for ~60s while the wall
            # connector reading in the same payload refreshes every poll. Record
            # the EV power observed when the aggregate last moved so consumers
            # can keep both terms the same vintage; splicing a newer EV number
            # into an older aggregate breaks its energy balance. Discord #284.
            # The aggregate can also arrive one refresh late, after the car has
            # already ramped (Discord #463), so the change-time EV reading is
            # checked against the aggregate's own load before it is recorded.
            ev_history_now = time.monotonic()
            ev_history = [
                item
                for item in (getattr(self, "_site_aggregate_ev_history", None) or ())
                if ev_history_now - item[0] <= _SITE_AGGREGATE_EV_HISTORY_SECONDS
            ]
            aggregate_sample = (solar_kw, grid_kw, battery_kw, raw_load_kw)
            if aggregate_sample != getattr(self, "_site_aggregate_sample", None):
                self._site_aggregate_sample = aggregate_sample
                self._site_aggregate_ev_power_kw = (
                    _ev_power_consistent_with_site_aggregate(
                        ev_power_kw, raw_load_kw, ev_history, ev_history_now
                    )
                )
            if _finite_float(ev_power_kw) is not None:
                ev_history.append((ev_history_now, float(ev_power_kw)))
            self._site_aggregate_ev_history = ev_history
            aggregate_ev_power_kw = getattr(
                self, "_site_aggregate_ev_power_kw", ev_power_kw
            )

            # Accumulate daily energy from power readings (with cost tracking)
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            # Keep metering grid, battery and cost while Home Load is withheld
            # for an uncertain EV (ticket #336); only the load is skipped.
            self._energy_acc.update(
                max(0, solar_kw), grid_kw, battery_kw, load_kw, buy, sell
            )

            # Fetch site_info periodically to detect firmware updates (every 6 hours)
            _site_info_stale = (
                time.monotonic() - self._site_info_last_fetch
            ) > TESLA_SITE_INFO_CACHE_TTL_SECONDS
            if _site_info_stale:
                try:
                    await self.async_get_site_info()
                except Exception:
                    pass  # Non-critical, don't fail the update

            grid_status = _terminal_grid_status(live_status.get("grid_status"))

            # Detect grid status transitions and send push notifications.
            # Unknown/intermediate states neither notify nor replace the last
            # terminal state. The first terminal sample establishes baseline.
            is_off_grid = _grid_status_is_off_grid(grid_status)
            prev_is_off_grid = _grid_status_is_off_grid(self._last_grid_status)
            if grid_status is not None:
                self._last_grid_status = grid_status
            if (
                is_off_grid is not None
                and prev_is_off_grid is not None
                and is_off_grid != prev_is_off_grid
            ):
                try:
                    from .automations.actions import _send_expo_push
                    if is_off_grid:
                        _LOGGER.warning(
                            "Grid outage detected — Powerwall off-grid (site %s)",
                            self.site_id,
                        )
                        await _send_expo_push(
                            self.hass,
                            "Grid Outage Detected",
                            "Your Powerwall is running off-grid. Grid power is unavailable.",
                            notification_type="grid_outage",
                        )
                    else:
                        _LOGGER.info(
                            "Grid restored — Powerwall back on-grid (site %s)",
                            self.site_id,
                        )
                        await _send_expo_push(
                            self.hass,
                            "Grid Power Restored",
                            "Grid power has been restored. Your Powerwall is back on-grid.",
                            notification_type="grid_restored",
                        )
                except Exception:
                    pass

            # Derive the per-site nameplate power from cached site_info
            # (refreshed every 6 hours). Powerwall 2 is 5 kW continuous and
            # Powerwall 3 is 11.5 kW continuous; nameplate_power on Tesla's
            # /live_status payload is the total site rating in watts so it
            # covers single- and multi-unit installs. Both charge and
            # discharge use the same ceiling.
            nameplate_w = None
            if self._site_info_cache:
                nameplate_w = self._site_info_cache.get("nameplate_power")
            nameplate_kw = round(nameplate_w / 1000.0, 2) if nameplate_w else None

            # Total pack energy (nameplate Wh) and energy_left (stored Wh) come
            # from live_status when Tesla supplies them. When live_status omits
            # pack capacity, prefer the BMS-scanned Battery Health capacity over
            # the static battery_count × per-unit nameplate fallback.
            total_pack_kwh: float | None = None
            tpe_w = live_status.get("total_pack_energy")
            if tpe_w is not None:
                try:
                    total_pack_kwh = round(float(tpe_w) / 1000.0, 2)
                except (TypeError, ValueError):
                    total_pack_kwh = None
            if total_pack_kwh is None:
                total_pack_kwh = _stored_battery_health_capacity_kwh(
                    self.hass,
                    self._entry_id,
                )
            if total_pack_kwh is None and self._site_info_cache:
                # Last-resort fallback when no BMS scan has populated live
                # capacity yet.
                count = (
                    (self._site_info_cache.get("components") or {}).get("battery_count")
                    or self._site_info_cache.get("battery_count")
                )
                if count:
                    try:
                        total_pack_kwh = round(int(count) * 13.5, 2)
                    except (TypeError, ValueError):
                        pass

            soc_pct = self._resolve_battery_level_pct(live_status)
            measured_soc = _finite_float(live_status.get("percentage_charged"))
            # A cached SOC keeps displays stable through partial responses.
            # Only the raw SOC and power from this acquisition can form a
            # battery efficiency observation.
            battery_observed_at = (
                stream_created_at if stream_live_status is not None else sample_observed_at
            )
            energy_left_kwh: float | None = None
            el_w = live_status.get("energy_left")
            if el_w is not None:
                try:
                    energy_left_kwh = round(float(el_w) / 1000.0, 2)
                except (TypeError, ValueError):
                    energy_left_kwh = None
            if energy_left_kwh is None and total_pack_kwh is not None and soc_pct is not None:
                energy_left_kwh = round(total_pack_kwh * (soc_pct / 100.0), 2)

            # Backup time remaining (hours): stored kWh / current home load.
            # Caps at 999 to keep the UI sane when load drops near zero.
            backup_hours: float | None = None
            if energy_left_kwh is not None and load_kw and load_kw > 0.05:
                backup_hours = round(min(999.0, energy_left_kwh / load_kw), 1)

            # Grid services / VPP — present in live_status when site is enrolled.
            # When the site has no VPP the field is typically absent or 0;
            # default the power reading to 0 so the sensor reads a real value
            # ("0 W") rather than "Unknown" — much more useful for graphs.
            grid_services_active = bool(live_status.get("grid_services_active", False))
            grid_services_power_kw: float = 0.0
            gsp = live_status.get("grid_services_power")
            if gsp is not None:
                try:
                    grid_services_power_kw = round(float(gsp) / 1000.0, 3)
                except (TypeError, ValueError):
                    grid_services_power_kw = 0.0

            energy_data = {
                "solar_power": solar_kw,
                "grid_power": grid_kw,
                "battery_power": battery_kw,
                "load_power": load_kw,
                "raw_home_load_power": raw_load_kw,
                "home_load_basis": (
                    "excludes_ev" if ev_load_complete else "unknown"
                ),
                "home_load_normalization_quality": (
                    "complete" if ev_load_complete else "incomplete"
                ),
                "site_load_power": max(0.0, raw_load_kw) if raw_load_kw is not None else None,
                "battery_level": soc_pct,
                "grid_status": grid_status,
                "ev_power": ev_power_kw,
                "ev_power_at_site_sample": aggregate_ev_power_kw,
                "ev_power_fallback_by_physical_key": dict(
                    wall_connector_power_by_load_key
                ),
                "ev_power_fallback_observed_at": wall_connector_observed_at,
                "wall_connectors_raw": wall_connectors_raw,
                "last_update": sample_observed_at,
                # Tesla's cloud live_status can be a minute older than its
                # receipt. EV control must not treat a pre-command site total
                # as a reading that already includes its last rate change.
                "site_measured_at": wall_connector_observed_at,
                "telemetry_observed_at": {
                    "battery_level": (
                        battery_observed_at if measured_soc is not None and 0 <= measured_soc <= 100
                        else None
                    ),
                    "battery_power": battery_observed_at,
                },
                "energy_summary": self._energy_acc.as_dict(),
                "firmware": self._firmware,
                # BMS ceiling for the mobile force-mode picker's Max chip
                "battery_max_charge_power": nameplate_kw,
                "battery_max_discharge_power": nameplate_kw,
                "battery_max_charge_power_w": nameplate_w,
                "battery_max_discharge_power_w": nameplate_w,
                # Powerwall extended fields
                "total_pack_energy_kwh": total_pack_kwh,
                "energy_left_kwh": energy_left_kwh,
                "backup_time_remaining_hours": backup_hours,
                "grid_services_active": grid_services_active,
                "grid_services_power_kw": grid_services_power_kw,
                "lifetime_totals": self._lifetime_totals,
            }
            energy_data.update(_tesla_export_limit_fields(
                self.hass, self._entry_id, grid_kw, battery_kw, solar_kw, soc_pct, grid_status,
            ))

            # The feature-enabled setting and cached site_info do not establish
            # active protection. Observe the fresh Fleet/Teslemetry live sample.
            from .tesla_storm_watch import update_storm_watch_alert

            update_storm_watch_alert(
                self.hass, self._entry_id, self.site_id,
                live_status.get("storm_mode_active"),
            )
            from .tesla_discharge_watch import update_no_discharge_alert

            update_no_discharge_alert(
                self.hass, self._entry_id, battery_kw, soc_pct,
                wall_connector_observed_at,
            )

            # Refresh lifetime totals once per hour (best-effort, never fails the poll)
            _lifetime_stale = (time.monotonic() - self._lifetime_last_fetch) > 3600
            if _lifetime_stale and not self._lifetime_fetch_failed:
                try:
                    await self.async_refresh_lifetime_totals()
                    energy_data["lifetime_totals"] = self._lifetime_totals
                except Exception as err:
                    _LOGGER.debug("Lifetime totals refresh failed: %s", err)

            # Tesla API recovered — send recovery notification if we were in outage
            if self._outage_notified:
                outage_mins = int((time.monotonic() - self._outage_start) / 60)
                _LOGGER.warning(
                    "Tesla API recovered after %d min outage (site %s)",
                    outage_mins, self.site_id,
                )
                try:
                    from .automations.actions import _send_expo_push
                    await _send_expo_push(
                        self.hass,
                        "Tesla Server Recovered",
                        f"Tesla API is back online after {outage_mins} min outage",
                        notification_type="tesla_api_recovered",
                    )
                except Exception:
                    pass
            self._consecutive_failures = 0
            self._failure_streak_start = 0
            self._outage_notified = False
            if stream_generation is not None:
                self._teslemetry_stream_processed_generation = max(
                    getattr(
                        self,
                        "_teslemetry_stream_processed_generation",
                        0,
                    ),
                    stream_generation,
                )

            if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
                return self._energy_acc.publish_site_solar(energy_data)
            return energy_data

        except ConfigEntryAuthFailed:
            # Home Assistant opens the repair/reauth flow, but that is easy to
            # miss when the user primarily monitors PowerSync from the mobile
            # app.  Notify every registered app device once per coordinator
            # before handing control back to HA.  Notification failures must
            # never mask or delay the reauth exception.
            if not self._auth_expiry_notified:
                self._auth_expiry_notified = True
                try:
                    from .automations.actions import _send_expo_push

                    await _send_expo_push(
                        self.hass,
                        "PowerSync Connection Expired",
                        "Re-authenticate in Home Assistant Settings > Repairs. "
                        "Automations and battery control may be unavailable.",
                        notification_type="connection_expired",
                    )
                except Exception as notify_err:
                    _LOGGER.debug(
                        "Could not send PowerSync authentication-expired notification: %s",
                        notify_err,
                    )
            # Don't retry — let HA's reauth flow take over.
            raise
        except (UpdateFailed, Exception) as err:
            now = time.monotonic()
            should_notify, failure_duration = self._record_tesla_update_failure(now)

            # Notify only after a sustained failure window. Refreshes can be
            # requested faster than the normal update interval, so attempt
            # count alone can report a short Tesla empty-response burst as a
            # server outage.
            if should_notify:
                self._outage_notified = True
                self._outage_start = self._failure_streak_start
                self._last_outage_notification = now
                _LOGGER.error(
                    "Tesla server outage detected: %d consecutive failures over %.0fs (site %s)",
                    self._consecutive_failures, failure_duration, self.site_id,
                )
                try:
                    from .automations.actions import _send_expo_push
                    await _send_expo_push(
                        self.hass,
                        "Tesla Server Outage",
                        f"Tesla API unreachable — optimization paused. Error: {err}",
                        notification_type="tesla_api_outage",
                    )
                except Exception:
                    pass
            elif self._outage_notified and (now - self._last_outage_notification) > 1800:
                # Repeat notification every 30 min during ongoing outage
                outage_mins = int((now - self._outage_start) / 60)
                self._last_outage_notification = now
                try:
                    from .automations.actions import _send_expo_push
                    await _send_expo_push(
                        self.hass,
                        "Tesla Server Outage",
                        f"Tesla API still unreachable after {outage_mins} min",
                        notification_type="tesla_api_outage",
                    )
                except Exception:
                    pass

            if isinstance(err, UpdateFailed):
                raise
            raise UpdateFailed(f"Unexpected error fetching Tesla energy data: {err}") from err

    async def async_get_site_info(
        self,
        max_age: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Fetch site_info from Tesla API (Teslemetry or Fleet API).

        Includes installation_time_zone which is critical for correct TOU schedule alignment.
        Results are cached since site info (especially timezone) doesn't change.

        Returns:
            Site info dict containing installation_time_zone, or None if fetch fails
        """
        cache_ttl = (
            TESLA_SITE_INFO_CACHE_TTL_SECONDS
            if max_age is None
            else max(0, float(max_age))
        )

        cached = self._fresh_site_info_cache(cache_ttl)
        if cached is not None:
            return cached
        if self._site_info_retry_pending():
            return None

        # Single flight: Home Assistant updates each platform's Tesla control
        # entities concurrently, and each refreshes site_info with the same
        # max_age. Without this, every entity whose window expired on the same
        # tick sent its own identical GET. Waiters re-check against their own
        # max_age once the in-flight read settles.
        lock = getattr(self, "_site_info_lock", None)
        if lock is None:
            lock = self._site_info_lock = asyncio.Lock()
        async with lock:
            cached = self._fresh_site_info_cache(cache_ttl)
            if cached is not None:
                return cached
            if self._site_info_retry_pending():
                return None
            return await self._async_fetch_site_info()

    def _fresh_site_info_cache(self, cache_ttl: float) -> dict[str, Any] | None:
        """Return the cached site_info when it is inside ``cache_ttl``."""
        if (
            self._site_info_cache
            and (time.monotonic() - self._site_info_last_fetch) <= cache_ttl
        ):
            _LOGGER.debug("Returning cached site_info")
            return self._site_info_cache
        return None

    def _site_info_retry_pending(self) -> bool:
        """Bound retries after exhausted reads without pinning controls until restart."""
        return bool(self._site_info_fetch_failed) and time.monotonic() < getattr(
            self, "_site_info_retry_at", 0.0
        )

    async def _async_fetch_site_info(self) -> dict[str, Any] | None:
        """Read site_info from Tesla and adopt it unless a write invalidated it meanwhile."""
        generation = getattr(self, "_site_info_generation", 0)
        current_token = self._get_current_token()

        try:
            _LOGGER.info(f"Fetching site_info for site {self.site_id}")

            data = await _fetch_with_retry(
                self.session,
                f"{self.api_base_url}/api/1/energy_sites/{self.site_id}/site_info",
                lambda: self._tesla_headers(current_token),
                max_retries=3,
                timeout_seconds=60,
                raise_auth_failed=self.api_provider != TESLA_PROVIDER_FLEET_API,
            )

            site_info = data.get("response", {})
            if getattr(self, "_site_info_generation", 0) != generation:
                # invalidate_site_info_cache() ran while this read was in
                # flight, so it may predate a write. Return it to this caller
                # as before, but never cache or adopt it: a queued or later
                # caller must read the post-write state.
                _LOGGER.debug("Discarding site_info read that started before an invalidation")
                return site_info

            # Log timezone info for debugging
            installation_tz = site_info.get("installation_time_zone")
            if installation_tz:
                _LOGGER.info(f"Found Powerwall timezone: {installation_tz}")
            else:
                _LOGGER.warning("No installation_time_zone in site_info response")

            # Log battery capacity info for debugging
            _LOGGER.debug(f"Site info keys: {list(site_info.keys())}")
            _LOGGER.debug("Site info tariff fields: %s", summarize_tesla_tariff_fields(site_info))
            components = site_info.get("components", {})
            if components:
                _LOGGER.debug(f"Site info components keys: {list(components.keys())}")
                # Log battery-related fields
                battery_fields = {k: v for k, v in site_info.items()
                                 if 'battery' in k.lower() or 'pack' in k.lower() or 'energy' in k.lower() or 'power' in k.lower()}
                if battery_fields:
                    _LOGGER.debug(f"Site info battery fields: {battery_fields}")
                component_battery = {k: v for k, v in components.items()
                                    if 'battery' in k.lower() or 'nameplate' in k.lower()}
                if component_battery:
                    _LOGGER.debug(f"Components battery fields: {component_battery}")

            # Extract firmware version
            gateways = components.get("gateways", []) or site_info.get("gateways", [])
            if gateways:
                gateway = gateways[0]
                _LOGGER.info("Gateway keys: %s", list(gateway.keys()))
                fw_version = (
                    gateway.get("firmware_version")
                    or gateway.get("version")
                    or gateway.get("gateway_firmware_version")
                    or gateway.get("fw_version")
                    or ""
                )
                if fw_version:
                    self._firmware = fw_version
                    _LOGGER.info("Firmware version: %s", fw_version)
                else:
                    _LOGGER.info("No firmware key found in gateway: %s", gateway)

            # Extract country (used for region-gating; Tesla reports ISO country code
            # in site_info for Energy Sites, though the key has varied historically).
            self._site_country = (
                site_info.get("country")
                or site_info.get("installation_country")
                or components.get("country")
            )

            # Opportunistically capture current state for new energy-site controls.
            # Tesla returns these in site_info when available; otherwise we fall back
            # to explicit GET calls during the capability probe.
            if "off_grid_vehicle_charging_reserve_percent" in site_info:
                self._off_grid_reserve_percent = site_info.get(
                    "off_grid_vehicle_charging_reserve_percent"
                )
            elif "off_grid_vehicle_charging_reserve_percent" in components:
                self._off_grid_reserve_percent = components.get(
                    "off_grid_vehicle_charging_reserve_percent"
                )

            storm_mode_active = (
                site_info.get("storm_mode_active")
                if "storm_mode_active" in site_info
                else components.get("storm_mode_active")
            )
            storm_mode_enabled = (
                site_info.get("user_settings", {}).get("storm_mode_enabled")
                if isinstance(site_info.get("user_settings"), dict)
                else None
            )
            if storm_mode_enabled is not None:
                self._storm_mode_enabled = bool(storm_mode_enabled)
            elif storm_mode_active is not None:
                self._storm_mode_enabled = bool(storm_mode_active)

            # Cache the result with timestamp
            self._site_info_cache = site_info
            self._site_info_last_fetch = time.monotonic()
            # Replace even missing/invalid ratings: a newer successful read
            # must not silently revive an older, larger capability.
            self._site_capacity_cache = {"nameplate_power": site_info.get("nameplate_power")}
            self._site_capacity_last_fetch = self._site_info_last_fetch
            self._site_info_fetch_failed = False
            self._site_info_retry_at = 0.0

            # Schedule one-shot capability probe on first successful fetch.
            # Runs in background to avoid blocking the main fetch path.
            if not self._capabilities_probed:
                self._capabilities_probed = True
                self.hass.async_create_task(
                    self._async_probe_tesla_capabilities(site_info),
                    name=f"{DOMAIN}_tesla_capability_probe",
                )

            return site_info

        except UpdateFailed as err:
            _LOGGER.warning("Failed to fetch site_info: %s (retrying after %ss)", err, TESLA_SITE_INFO_RETRY_SECONDS)
            self._latch_site_info_failure(generation)
            return None
        except Exception as err:
            _LOGGER.warning("Unexpected error fetching site_info: %s (retrying after %ss)", err, TESLA_SITE_INFO_RETRY_SECONDS)
            self._latch_site_info_failure(generation)
            return None

    def _latch_site_info_failure(self, generation: int) -> None:
        """Back off after a failed read, unless a write invalidated the cache meanwhile.

        A post-write invalidation clears the latch so the confirming read can
        run at once; a pre-write read failing later must not re-arm it.
        """
        if getattr(self, "_site_info_generation", 0) != generation:
            return
        self._site_info_fetch_failed = True
        self._site_info_retry_at = time.monotonic() + TESLA_SITE_INFO_RETRY_SECONDS

    def invalidate_site_info_cache(self) -> None:
        """Force the next async_get_site_info() call to re-fetch from Tesla.

        Call this after any write that modifies site_info-level fields
        (backup reserve, operation mode, grid export rule, grid charging,
        storm mode, off-grid EV reserve, VPP enrollment) so that HA
        entities reading from the cache don't display stale values for
        up to six hours until the next natural refresh.
        """
        # Clear the cached payload itself, not just the timestamp.
        # async_get_site_info() returns cached data while it is inside the
        # caller's max_age window. Resetting only _site_info_last_fetch can
        # still leave a shorter-uptime HA instance inside that window, so clear
        # the cached payload itself to force the next call to refetch.
        self._site_info_cache = None
        self._site_info_last_fetch = 0
        self._site_info_fetch_failed = False
        self._site_info_retry_at = 0.0
        # Fence any read already in flight so it cannot repopulate the cache
        # with a snapshot that predates the write.
        self._site_info_generation = getattr(self, "_site_info_generation", 0) + 1
        _LOGGER.debug("Tesla site_info cache invalidated — next read will refetch")

    async def set_grid_charging_enabled_outcome(
        self, enabled: bool
    ) -> TeslaGridWriteOutcome:
        """Set grid charging and return its structured direct-readback result."""
        _LOGGER.info(
            "Setting grid charging %s for site %s",
            "enabled" if enabled else "disabled",
            self.site_id,
        )
        try:
            outcome = await async_set_tesla_grid_charging_confirmed(
                self.session,
                self.api_base_url,
                str(self.site_id),
                # Rebuild per request: a fixed snapshot's control claim goes
                # stale when another write lands during confirmation.
                lambda: self._tesla_headers(self._get_current_token()),
                enabled,
            )
        except ControlRequestStale as err:
            # Refused at the final fence, before anything reached Tesla.
            _LOGGER.warning("Grid charging write not sent: %s", err)
            return TeslaGridWriteOutcome(
                TeslaGridWriteStatus.TRANSPORT_ERROR,
                detail=TESLA_GRID_WRITE_FENCED,
            )
        except Exception as err:
            _LOGGER.error("Error setting grid charging: %s", err)
            return TeslaGridWriteOutcome(
                TeslaGridWriteStatus.TRANSPORT_ERROR,
                detail=str(err) or err.__class__.__name__,
            )
        if outcome.applied:
            self.invalidate_site_info_cache()
            return outcome

        # Tesla omits the field while grid charging is allowed, so an accepted
        # enable with that omission is the documented compatibility outcome,
        # not a fault. Keep it visible without logging an ERROR each time.
        log = (
            _LOGGER.warning
            if enabled and outcome.status is TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT
            else _LOGGER.error
        )
        log(
            "Grid charging %s did not verify for site %s (%s%s)",
            "enable" if enabled else "disable",
            self.site_id,
            outcome.status.value,
            f": {outcome.detail}" if outcome.detail else "",
        )
        return outcome

    async def set_grid_charging_enabled(self, enabled: bool) -> bool:
        """Set grid charging and return only after direct readback confirms it."""
        return (
            await self.set_grid_charging_enabled_outcome(enabled)
        ).applied

    # ------------------------------------------------------------------
    # Unified Tesla Energy Site API helper
    # ------------------------------------------------------------------

    def _tesla_headers(self, token: str | None = None) -> dict[str, str]:
        """Build authorization headers using the freshest token."""
        headers = {
            "Authorization": f"Bearer {token or self._get_current_token()}",
            "Content-Type": "application/json",
            "User-Agent": POWER_SYNC_USER_AGENT,
        }
        if self.api_provider == TESLA_PROVIDER_POWERSYNC:
            monitoring_mode = False
            if self._entry_id:
                entry = self.hass.config_entries.async_get_entry(self._entry_id)
                if entry:
                    monitoring_mode = bool(
                        entry.options.get(
                            CONF_MONITORING_MODE,
                            entry.data.get(CONF_MONITORING_MODE, False),
                        )
                    )
            headers["X-PowerSync-Client-Type"] = "home_assistant"
            if self._entry_id:
                entry = self.hass.config_entries.async_get_entry(self._entry_id)
                client_instance_id = (
                    entry.data.get(CONF_POWERSYNC_CLIENT_INSTANCE_ID)
                    if entry
                    else None
                ) or self._entry_id
                headers["X-PowerSync-Client-Instance-Id"] = client_instance_id
            headers["X-PowerSync-Control-Mode"] = (
                "monitoring" if monitoring_mode else "actuating"
            )
            headers["X-PowerSync-Control-Observed-At"] = str(int(time.time() * 1000))
        return headers

    async def _tesla_api_call(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        max_retries: int = 3,
        timeout_seconds: int = 30,
    ) -> tuple[int, dict | None]:
        """Make a Tesla Energy Site API call with retry/backoff.

        Returns (status_code, response_json_or_none). Retries on 429/5xx using
        Retry-After if provided, otherwise exponential backoff. Does NOT raise
        on 4xx — callers interpret status codes (e.g. probe uses 4xx to detect
        unsupported features).
        """
        url = f"{self.api_base_url}{path}"
        last_status = 0
        retry_after_delay: float | None = None
        mutation = method.upper() not in ("GET", "HEAD", "OPTIONS")
        runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id) if mutation else None
        entry = self.hass.config_entries.async_get_entry(self._entry_id) if mutation else None
        site_id = str(self.site_id)
        entry_site_id = str(entry.data.get("tesla_energy_site_id")) if entry else None
        session = self.session

        def current():
            return (runtime is not None and entry is not None
                    and self.hass.data.get(DOMAIN, {}).get(self._entry_id) is runtime
                    and runtime.get("tesla_coordinator") is self
                    and not runtime.get("powerwall_local_dispatch_stopping")
                    and self.hass.config_entries.async_get_entry(self._entry_id) is entry
                    and str(self.site_id) == site_id == entry_site_id
                    and str(entry.data.get("tesla_energy_site_id")) == entry_site_id
                    and self.session is session)

        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    wait_time = retry_after_delay or (2 ** attempt)
                    retry_after_delay = None
                    await asyncio.sleep(wait_time)

                if mutation and not current():
                    return 0, None
                headers = self._tesla_headers()
                request = session.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body if method.upper() != "GET" else None,
                    timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                    **({"_power_sync_is_current": current} if mutation else {}),
                )
                async with request as response:
                    last_status = response.status
                    if response.status == 200:
                        try:
                            return response.status, await response.json()
                        except Exception:
                            return response.status, None

                    if response.status in (429, 500, 502, 503, 504):
                        retry_after_delay = _parse_retry_after(response)
                        _LOGGER.warning(
                            "Tesla %s %s attempt %d/%d: %s",
                            method, path, attempt + 1, max_retries, response.status,
                        )
                        continue

                    # Non-retryable status — return as-is for caller inspection
                    try:
                        return response.status, await response.json()
                    except Exception:
                        return response.status, None

            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "Tesla %s %s attempt %d/%d timed out",
                    method, path, attempt + 1, max_retries,
                )
                continue
            except aiohttp.ClientError as err:
                _LOGGER.warning(
                    "Tesla %s %s attempt %d/%d network error: %s",
                    method, path, attempt + 1, max_retries, err,
                )
                continue

        return last_status or 0, None

    # ------------------------------------------------------------------
    # Capability probe (run once after first site_info fetch)
    # ------------------------------------------------------------------

    @staticmethod
    def _site_info_capabilities(site_info: Any) -> dict[str, bool]:
        """Return the capabilities Tesla states in site_info.

        The storm_mode and off_grid_vehicle_charging_reserve endpoints only
        accept POST, so a GET probe is answered 404 even on a supported site.
        A capability site_info does not mention is left out.
        """
        if not isinstance(site_info, dict):
            return {}
        components = site_info.get("components")
        if not isinstance(components, dict):
            components = {}
        stated: dict[str, bool] = {}
        storm = components.get("storm_mode_capable")
        if isinstance(storm, bool):
            stated["storm_mode"] = storm
        reserve = components.get("off_grid_vehicle_charging_reserve_supported")
        percent_key = "off_grid_vehicle_charging_reserve_percent"
        if site_info.get(percent_key, components.get(percent_key)) is not None:
            stated["off_grid_vehicle_charging_reserve"] = True
        elif isinstance(reserve, bool):
            stated["off_grid_vehicle_charging_reserve"] = reserve
        return stated

    async def _async_probe_tesla_capabilities(self, site_info: Any = None) -> None:
        """Probe Tesla Energy Site endpoints to determine which features are supported.

        What site_info states wins. For anything it leaves out we attempt a
        harmless GET on the endpoint and interpret the response:
          - 200: feature supported → True
          - 404 / 501 / 400 "not_supported": unsupported → False
          - other 4xx: unknown (assume supported so user can retry)
          - 5xx / network error: unknown (assume supported; probe again later)
        Results are cached in self.tesla_capabilities and persist until restart.
        """
        _LOGGER.info(
            "Probing Tesla Energy Site capabilities for site %s",
            SensitiveDataFilter.obfuscate(str(self.site_id)),
        )

        stated = self._site_info_capabilities(site_info)

        async def _probe(name: str, path: str) -> bool:
            if name in stated:
                _LOGGER.info(
                    "Tesla capability '%s' %s (site_info)",
                    name, "supported" if stated[name] else "unsupported",
                )
                return stated[name]
            status, _body = await self._tesla_api_call("GET", path, max_retries=1, timeout_seconds=15)
            if status == 200:
                _LOGGER.info("Tesla capability '%s' supported (200)", name)
                return True
            if status in (400, 404, 405, 501):
                _LOGGER.info("Tesla capability '%s' unsupported (%d)", name, status)
                return False
            _LOGGER.info(
                "Tesla capability '%s' probe inconclusive (%d) — assuming supported",
                name, status,
            )
            return True

        # Run probes sequentially to be gentle on Tesla rate limits.
        base = f"/api/1/energy_sites/{self.site_id}"
        self.tesla_capabilities["storm_mode"] = await _probe(
            "storm_mode", f"{base}/storm_mode",
        )
        self.tesla_capabilities["off_grid_vehicle_charging_reserve"] = await _probe(
            "off_grid_vehicle_charging_reserve",
            f"{base}/off_grid_vehicle_charging_reserve",
        )
        # VPP programs endpoint returns the list of programs the site is eligible for.
        # An empty list still means the endpoint is supported (just no programs).
        status, body = await self._tesla_api_call(
            "GET", f"{base}/programs", max_retries=1, timeout_seconds=15,
        )
        if status == 200:
            programs = []
            if isinstance(body, dict):
                resp = body.get("response", body)
                if isinstance(resp, dict):
                    programs = resp.get("programs") or resp.get("enrolled_programs") or []
                elif isinstance(resp, list):
                    programs = resp
            self._vpp_programs_cache = programs if isinstance(programs, list) else []
            self.tesla_capabilities["vpp_programs"] = True
            _LOGGER.info(
                "Tesla capability 'vpp_programs' supported — %d programs available",
                len(self._vpp_programs_cache),
            )
        elif status in (400, 404, 405, 501):
            self.tesla_capabilities["vpp_programs"] = False
            _LOGGER.info("Tesla capability 'vpp_programs' unsupported (%d)", status)
        else:
            self.tesla_capabilities["vpp_programs"] = True
            _LOGGER.info(
                "Tesla capability 'vpp_programs' probe inconclusive (%d) — assuming supported",
                status,
            )

        # Notify platforms so entities can be (re)created now that capabilities are known.
        # The probe can complete before async_setup_entry publishes its full
        # hass.data entry, so create the per-entry dict instead of writing to a
        # throwaway default.
        entry_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(self._entry_id, {})
        entry_data["tesla_capabilities"] = dict(self.tesla_capabilities)
        entry_data["tesla_site_country"] = self._site_country

        # Prune orphaned entities from prior sessions where a capability was
        # supported at the time but is no longer. Without this, the entity
        # registry keeps stale unique_ids which HA displays as "unavailable"
        # and the dashboard strategy will surface them as broken controls.
        self._cleanup_unsupported_tesla_entities()

    def _cleanup_unsupported_tesla_entities(self) -> None:
        """Remove registry entries for Tesla capabilities that the current
        site does not support. Called after every capability probe so that
        upgrading from a version where a capability was incorrectly detected
        (or switching sites) cleans up the orphans automatically."""
        try:
            from homeassistant.helpers import entity_registry as er
        except Exception:
            return
        try:
            ent_reg = er.async_get(self.hass)
        except Exception:
            return

        removed = 0

        def _remove_by_unique_id(domain: str, unique_id: str) -> None:
            nonlocal removed
            eid = ent_reg.async_get_entity_id(domain, DOMAIN, unique_id)
            if eid:
                try:
                    ent_reg.async_remove(eid)
                    removed += 1
                    _LOGGER.debug("Removed orphaned Tesla entity %s", eid)
                except Exception as err:
                    _LOGGER.debug("Failed to remove %s: %s", eid, err)

        if self.tesla_capabilities.get("storm_mode") is False:
            _remove_by_unique_id("switch", f"{self._entry_id}_tesla_storm_watch")
            _remove_by_unique_id("binary_sensor", f"{self._entry_id}_tesla_storm_watch_active")

        if self.tesla_capabilities.get("off_grid_vehicle_charging_reserve") is False:
            _remove_by_unique_id("number", f"{self._entry_id}_tesla_off_grid_ev_reserve")

        if self.tesla_capabilities.get("vpp_programs") is False:
            # Remove every vpp_* switch created under this entry
            try:
                for reg_entry in list(ent_reg.entities.values()):
                    if (reg_entry.config_entry_id == self._entry_id
                        and reg_entry.domain == "switch"
                        and reg_entry.platform == DOMAIN
                        and "_tesla_vpp_" in (reg_entry.unique_id or "")):
                        ent_reg.async_remove(reg_entry.entity_id)
                        removed += 1
                        _LOGGER.debug("Removed orphaned VPP switch %s", reg_entry.entity_id)
            except Exception as err:
                _LOGGER.debug("Failed to scan VPP switches: %s", err)

        if removed > 0:
            _LOGGER.info(
                "Cleaned up %d orphaned Tesla capability entities (site no longer supports them)",
                removed,
            )

    # ------------------------------------------------------------------
    # New Energy Site controls (storm mode, off-grid EV reserve, VPP programs)
    # ------------------------------------------------------------------

    async def async_set_storm_watch(self, enabled: bool) -> bool:
        """Enable or disable Tesla Storm Watch (predictive pre-charging)."""
        path = f"/api/1/energy_sites/{self.site_id}/storm_mode"
        status, _body = await self._tesla_api_call(
            "POST", path, json_body={"enabled": bool(enabled)},
        )
        if status == 200:
            self._storm_mode_enabled = bool(enabled)
            self.invalidate_site_info_cache()
            _LOGGER.info("Storm Watch %s for site %s", "enabled" if enabled else "disabled", self.site_id)
            return True
        _LOGGER.error("Failed to set storm mode for site %s: HTTP %s", self.site_id, status)
        return False

    async def async_get_storm_watch_status(self) -> dict | None:
        """Fetch current storm watch enabled + active state."""
        path = f"/api/1/energy_sites/{self.site_id}/storm_mode"
        status, body = await self._tesla_api_call("GET", path)
        if status != 200 or not isinstance(body, dict):
            return None
        resp = body.get("response", body)
        if not isinstance(resp, dict):
            return None
        if "enabled" in resp:
            self._storm_mode_enabled = bool(resp.get("enabled"))
        return resp

    async def async_set_off_grid_ev_reserve(self, percent: int) -> bool:
        """Set off-grid vehicle charging reserve percent (0-100)."""
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            _LOGGER.error("Invalid off-grid EV reserve value: %r", percent)
            return False
        percent = max(0, min(100, percent))
        path = f"/api/1/energy_sites/{self.site_id}/off_grid_vehicle_charging_reserve"
        status, _body = await self._tesla_api_call(
            "POST", path, json_body={"off_grid_vehicle_charging_reserve_percent": percent},
        )
        if status == 200:
            self._off_grid_reserve_percent = percent
            self.invalidate_site_info_cache()
            _LOGGER.info("Off-grid EV reserve set to %d%% for site %s", percent, self.site_id)
            return True
        _LOGGER.error("Failed to set off-grid EV reserve for site %s: HTTP %s", self.site_id, status)
        return False

    async def async_get_vpp_programs(self, force_refresh: bool = False) -> list[dict]:
        """Fetch VPP / grid-services programs the site is eligible for.

        Each program is a dict; Tesla's schema has varied but typically includes
        ``id`` / ``program_id``, ``name``, and an ``enrolled`` / ``is_enrolled``
        flag.
        """
        if self._vpp_programs_cache is not None and not force_refresh:
            return self._vpp_programs_cache
        path = f"/api/1/energy_sites/{self.site_id}/programs"
        status, body = await self._tesla_api_call("GET", path)
        if status != 200 or not isinstance(body, dict):
            return self._vpp_programs_cache or []
        resp = body.get("response", body)
        programs: list[dict] = []
        if isinstance(resp, dict):
            raw = resp.get("programs") or resp.get("enrolled_programs") or []
            if isinstance(raw, list):
                programs = [p for p in raw if isinstance(p, dict)]
        elif isinstance(resp, list):
            programs = [p for p in resp if isinstance(p, dict)]
        self._vpp_programs_cache = programs
        return programs

    async def async_set_vpp_enrollment(self, program_id: str, enrolled: bool) -> bool:
        """Opt in or out of a Tesla VPP / grid-services program."""
        if not program_id:
            _LOGGER.error("Missing program_id for VPP enrollment")
            return False
        path = f"/api/1/energy_sites/{self.site_id}/programs"
        payload = {
            "program_id": program_id,
            "enrolled": bool(enrolled),
        }
        status, _body = await self._tesla_api_call("POST", path, json_body=payload)
        if status == 200:
            # Invalidate caches so next reads pick up new state.
            self._vpp_programs_cache = None
            self.invalidate_site_info_cache()
            _LOGGER.info(
                "VPP program %s %s for site %s",
                program_id, "enrolled" if enrolled else "unenrolled", self.site_id,
            )
            return True
        _LOGGER.error(
            "Failed to set VPP enrollment for site %s program %s: HTTP %s",
            self.site_id, program_id, status,
        )
        return False

    async def async_get_calendar_history(
        self,
        period: str = "day",
        kind: str = "energy",
        end_date: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Fetch calendar history from Tesla API.

        Args:
            period: 'day', 'week', 'month', 'year', or 'lifetime'
            kind: 'energy' or 'power'
            end_date: Optional end date in YYYY-MM-DD format (defaults to today)

        Returns:
            Calendar history data with time_series array, or None if fetch fails
        """
        current_token = self._get_current_token()
        headers = self._tesla_headers(current_token)

        try:
            # Get site timezone from site_info
            site_info = await self.async_get_site_info()
            timezone = "Australia/Brisbane"  # Default fallback
            if site_info:
                timezone = site_info.get("installation_time_zone", timezone)

            # Calculate end_date in site's timezone
            from zoneinfo import ZoneInfo
            from datetime import timedelta
            user_tz = ZoneInfo(timezone)

            # Use provided end_date or default to now
            if end_date:
                try:
                    reference_date = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=user_tz)
                except ValueError:
                    reference_date = datetime.now(user_tz)
            else:
                reference_date = datetime.now(user_tz)

            end_dt = reference_date.replace(hour=23, minute=59, second=59)
            end_date_iso = end_dt.isoformat()

            _LOGGER.info(f"Fetching calendar history for site {self.site_id}: period={period}, kind={kind}, end_date={end_date}")

            params = {
                "kind": kind,
                "period": period,
                "end_date": end_date_iso,
                "time_zone": timezone,
            }

            url = f"{self.api_base_url}/api/1/energy_sites/{self.site_id}/calendar_history"

            async with self.session.get(
                url,
                headers=headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status != 200:
                    text = await response.text()
                    _LOGGER.error(f"Failed to fetch calendar history: {response.status} - {text}")
                    return None

                data = await response.json()
                result = data.get("response", {})
                time_series = result.get("time_series", [])

                _LOGGER.info(f"Fetched {len(time_series)} raw records from Tesla for period='{period}'")

                # Tesla API often returns all historical data regardless of period
                # Filter client-side based on requested period and end_date
                if time_series and period in ["day", "week", "month", "year"]:
                    # Calculate cutoff date based on period, relative to reference_date
                    if period == "day":
                        cutoff = reference_date.replace(hour=0, minute=0, second=0, microsecond=0)
                    elif period == "week":
                        cutoff = (reference_date - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
                    elif period == "month":
                        cutoff = (reference_date - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0)
                    elif period == "year":
                        cutoff = (reference_date - timedelta(days=365)).replace(hour=0, minute=0, second=0, microsecond=0)

                    # End of reference day as upper bound
                    end_of_day = reference_date.replace(hour=23, minute=59, second=59, microsecond=999999)

                    filtered_series = []
                    for entry in time_series:
                        try:
                            ts_str = entry.get("timestamp", "")
                            if ts_str:
                                entry_dt = datetime.fromisoformat(ts_str)
                                if cutoff <= entry_dt <= end_of_day:
                                    filtered_series.append(entry)
                        except (ValueError, TypeError) as e:
                            _LOGGER.warning(f"Failed to parse timestamp: {entry.get('timestamp')}: {e}")
                            continue

                    _LOGGER.info(f"Filtered calendar history from {len(time_series)} to {len(filtered_series)} records for period='{period}' (cutoff={cutoff.date()}, end={end_of_day.date()})")
                    time_series = filtered_series

                _LOGGER.info(f"Successfully fetched calendar history: {len(time_series)} records for period='{period}'")

                return {
                    "period": period,
                    "time_series": time_series,
                    "serial_number": result.get("serial_number"),
                    "installation_date": result.get("installation_date"),
                }

        except asyncio.TimeoutError:
            _LOGGER.error("Timeout fetching calendar history")
            return None
        except Exception as err:
            _LOGGER.error(f"Error fetching calendar history: {err}")
            return None

    @staticmethod
    def _sum_calendar_energy_totals(time_series: Any) -> dict[str, float]:
        """Sum Tesla calendar_history energy rows (Wh) into lifetime keys (kWh)."""
        totals = {key: 0.0 for key in LIFETIME_TOTAL_KEYS}
        for ts in time_series or []:
            if not isinstance(ts, dict):
                continue
            totals["lifetime_solar_kwh"] += (ts.get("solar_energy_exported") or 0)
            totals["lifetime_grid_import_kwh"] += (ts.get("grid_energy_imported") or 0)
            totals["lifetime_grid_export_kwh"] += (
                (ts.get("grid_energy_exported_from_solar") or 0)
                + (ts.get("grid_energy_exported_from_battery") or 0)
            )
            totals["lifetime_battery_charged_kwh"] += (
                (ts.get("battery_energy_imported_from_grid") or 0)
                + (ts.get("battery_energy_imported_from_solar") or 0)
            )
            totals["lifetime_battery_discharged_kwh"] += (ts.get("battery_energy_exported") or 0)
            totals["lifetime_home_kwh"] += (
                (ts.get("consumer_energy_imported_from_grid") or 0)
                + (ts.get("consumer_energy_imported_from_solar") or 0)
                + (ts.get("consumer_energy_imported_from_battery") or 0)
            )

        # Tesla returns Wh; convert to kWh
        return {key: round(value / 1000.0, 3) for key, value in totals.items()}

    async def _async_calendar_energy_totals(
        self, period: str, end_date: str | None = None
    ) -> dict[str, float] | None:
        """Fetch one calendar_history period and sum it, or None on failure."""
        history = await self.async_get_calendar_history(period=period, end_date=end_date)
        if not history:
            return None
        return self._sum_calendar_energy_totals(history.get("time_series"))

    async def _async_site_today(self) -> date:
        """Return today's date in the Tesla site's installation time zone."""
        from zoneinfo import ZoneInfo

        tz_name = "Australia/Brisbane"
        site_info = await self.async_get_site_info()
        if site_info:
            tz_name = site_info.get("installation_time_zone") or tz_name
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("Australia/Brisbane")
        return datetime.now(tz).date()

    async def async_refresh_lifetime_totals(self) -> dict[str, float] | None:
        """Advance the lifetime kWh counters from Tesla's day-by-day history.

        Tesla's ``period=lifetime`` aggregate can grow more slowly than its own
        Day totals (#480), so it only seeds the counters. After that, the growth
        of each site-local day's ``period=day`` totals is added, including the
        remainder of days that ended between refreshes. Values are cached in
        ``self._lifetime_totals`` and persisted with the day anchor.
        """
        today = await self._async_site_today()
        anchor = self._lifetime_day_anchor
        anchor_date: date | None = None
        if anchor:
            try:
                anchor_date = date.fromisoformat(anchor["date"])
            except (KeyError, TypeError, ValueError):
                anchor_date = None
            if anchor_date is not None and (
                anchor_date > today
                or (today - anchor_date).days > LIFETIME_DAY_CATCHUP_MAX_DAYS
            ):
                _LOGGER.warning(
                    "Lifetime totals day anchor %s is outside the catch-up window "
                    "(today %s); re-seeding from Tesla's lifetime history",
                    anchor_date,
                    today,
                )
                anchor_date = None

        if anchor_date is None or not self._lifetime_totals:
            seed = await self._async_calendar_energy_totals("lifetime")
            if seed is None:
                return self._lifetime_totals
            today_values = await self._async_calendar_energy_totals(
                "day", today.isoformat()
            )
            if today_values is None:
                return self._lifetime_totals
            # Tesla's lifetime aggregate already includes today so far, so the
            # new anchor starts from today's current values without adding them.
            self._lifetime_totals = self._clamp_lifetime_totals(seed)
            self._lifetime_day_anchor = {"date": today.isoformat(), "values": today_values}
            self._lifetime_last_fetch = time.monotonic()
            await self.async_flush_lifetime_totals()
            return self._lifetime_totals

        totals = dict(self._lifetime_totals)
        anchor_values = dict(anchor.get("values") or {})
        day = anchor_date
        fetches = 0
        while fetches < LIFETIME_DAY_FETCHES_PER_REFRESH:
            values = await self._async_calendar_energy_totals("day", day.isoformat())
            fetches += 1
            if values is None:
                break
            for key in LIFETIME_TOTAL_KEYS:
                value = values.get(key, 0.0)
                seen = anchor_values.get(key, 0.0) if day == anchor_date else 0.0
                if value > seen:
                    totals[key] = round(totals.get(key, 0.0) + value - seen, 3)
                values[key] = max(value, seen)
            anchor_values = values
            anchor_date = day
            self._lifetime_day_anchor = {"date": day.isoformat(), "values": values}
            if day >= today:
                break
            day = day + timedelta(days=1)

        if fetches and self._lifetime_day_anchor is not anchor:
            self._lifetime_totals = self._clamp_lifetime_totals(totals)
            self._lifetime_last_fetch = time.monotonic()
            await self.async_flush_lifetime_totals()
        return self._lifetime_totals


class DemandChargeCoordinator(DataUpdateCoordinator):
    """Coordinator to track demand charges."""

    def __init__(
        self,
        hass: HomeAssistant,
        energy_coordinator: DataUpdateCoordinator,
        enabled: bool = False,
        rate: float = 0.0,
        start_time: str = "14:00",
        end_time: str = "20:00",
        days: str = "All Days",
        billing_day: int = 1,
        daily_supply_charge: float = 0.0,
        monthly_supply_charge: float = 0.0,
        entry_id: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.tesla_coordinator = energy_coordinator
        self.enabled = enabled
        self.rate = rate
        self.start_time = start_time
        self.end_time = end_time
        self.days = normalize_demand_charge_days(days)
        self.billing_day = normalize_demand_charge_billing_day(billing_day)
        self.daily_supply_charge = daily_supply_charge
        self.monthly_supply_charge = monthly_supply_charge

        # Track peak demand (persists across coordinator updates)
        self._peak_demand_kw = 0.0
        # Never replace an unknown restored peak with the constructor's zero.
        # A Store error can otherwise turn a same-cycle peak into a plausible
        # but incorrect zero during the next unload or update.
        self._peak_demand_restore_unresolved = False
        self._peak_demand_restore_error_logged = False
        # A failed write leaves the in-memory value ahead of durable storage.
        # Do not report that value as settled accounting until a retry succeeds.
        self._peak_demand_persistence_unresolved = False
        self._peak_demand_save_error_logged = False
        self._last_billing_day_check = None
        self._store = (
            Store(hass, 1, f"{DOMAIN}.demand_charge.{entry_id}")
            if entry_id
            else None
        )

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_demand_charge",
            update_interval=timedelta(minutes=1),  # Check every minute
        )

    def _billing_cycle_key(self, now: datetime) -> str:
        """Return the configured billing cycle containing ``now``."""
        year, month = now.year, now.month
        if now.day < self.billing_day:
            if month == 1:
                year, month = year - 1, 12
            else:
                month -= 1
        return f"{year:04d}-{month:02d}-{self.billing_day:02d}"

    def _store_identity(self) -> dict[str, Any]:
        """Return settings that define which samples belong to this peak."""
        return {
            "billing_day": self.billing_day,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "days": self.days,
        }

    async def async_load(self) -> None:
        """Restore a peak only when it belongs to this configured cycle."""
        if self._store is None:
            return
        try:
            stored = await self._store.async_load()
        except Exception as err:
            self._mark_peak_restore_unresolved("could not load", err)
            return
        if stored is None:
            self._peak_demand_restore_unresolved = False
            self._peak_demand_restore_error_logged = False
            return
        if not isinstance(stored, dict):
            self._mark_peak_restore_unresolved("has invalid stored data")
            return
        current_cycle = self._billing_cycle_key(dt_util.now())
        stored_cycle = stored.get("cycle")
        if not isinstance(stored_cycle, str):
            self._mark_peak_restore_unresolved("has an invalid stored billing cycle")
            return
        if stored_cycle != current_cycle:
            # A different billing cycle or changed demand window intentionally
            # starts a new, incomparable peak.
            self._peak_demand_restore_unresolved = False
            self._peak_demand_restore_error_logged = False
            return
        stored_identity = stored.get("identity")
        if not isinstance(stored_identity, dict):
            self._mark_peak_restore_unresolved("has an invalid stored identity")
            return
        if stored_identity != self._store_identity():
            # The current billing cycle is not comparable after a demand-window
            # configuration change.
            self._peak_demand_restore_unresolved = False
            self._peak_demand_restore_error_logged = False
            return
        try:
            peak = float(stored["peak_demand_kw"])
        except (KeyError, TypeError, ValueError):
            self._mark_peak_restore_unresolved("has an invalid stored peak")
            return
        if not math.isfinite(peak) or peak < 0:
            self._mark_peak_restore_unresolved("has a non-finite stored peak")
            return
        self._peak_demand_kw = max(self._peak_demand_kw, peak)
        self._peak_demand_restore_unresolved = False
        self._peak_demand_restore_error_logged = False

    def _mark_peak_restore_unresolved(
        self, reason: str, err: Exception | None = None
    ) -> None:
        """Keep a failed same-cycle restoration visible and non-destructive."""
        self._peak_demand_restore_unresolved = True
        detail = f": {err}" if err is not None else ""
        if not self._peak_demand_restore_error_logged:
            _LOGGER.warning(
                "Demand Charge peak %s; keeping Peak Demand This Cycle unavailable "
                "until the stored value can be read%s",
                reason,
                detail,
            )
            self._peak_demand_restore_error_logged = True
        else:
            _LOGGER.debug("Demand Charge peak restoration remains unresolved%s", detail)

    async def async_save(self, now: datetime | None = None) -> None:
        """Persist the current peak for the active configured billing cycle."""
        if self._store is None:
            return
        if self._peak_demand_restore_unresolved:
            _LOGGER.debug(
                "Not saving Demand Charge peak while its prior same-cycle value "
                "is unresolved"
            )
            return
        now = now or dt_util.now()
        try:
            await self._store.async_save(
                {
                    "cycle": self._billing_cycle_key(now),
                    "identity": self._store_identity(),
                    "peak_demand_kw": self._peak_demand_kw,
                }
            )
        except Exception as err:
            self._peak_demand_persistence_unresolved = True
            if not self._peak_demand_save_error_logged:
                _LOGGER.warning(
                    "Could not save Demand Charge peak; keeping Peak Demand "
                    "This Cycle unavailable until persistence succeeds: %s",
                    err,
                )
                self._peak_demand_save_error_logged = True
            else:
                _LOGGER.debug("Demand Charge peak persistence remains unresolved: %s", err)
        else:
            self._peak_demand_persistence_unresolved = False
            self._peak_demand_save_error_logged = False

    def _is_in_peak_period(self, now: datetime) -> bool:
        """Check if current time is within peak period and correct day."""
        try:
            # Check if today matches the configured days filter
            weekday = now.weekday()  # 0=Monday, 6=Sunday
            if self.days == "Weekdays Only" and weekday >= 5:
                return False  # Saturday or Sunday
            elif self.days == "Weekends Only" and weekday < 5:
                return False  # Monday through Friday

            # Check if current time is within peak period
            # Handle both "HH:MM" and "HH:MM:SS" formats
            start_parts = self.start_time.split(":")
            start_hour, start_minute = int(start_parts[0]), int(start_parts[1])
            end_parts = self.end_time.split(":")
            end_hour, end_minute = int(end_parts[0]), int(end_parts[1])

            current_minutes = now.hour * 60 + now.minute
            start_minutes = start_hour * 60 + start_minute
            end_minutes = end_hour * 60 + end_minute

            # Handle overnight periods (e.g., 22:00 to 06:00)
            if end_minutes <= start_minutes:
                # Peak period wraps around midnight
                return current_minutes >= start_minutes or current_minutes < end_minutes
            else:
                # Normal daytime peak period
                return start_minutes <= current_minutes < end_minutes

        except (ValueError, AttributeError) as err:
            _LOGGER.error("Invalid time format for demand charge period: %s", err)
            return False

    async def _async_update_data(self) -> dict[str, Any]:
        """Update demand charge tracking data."""
        if not self.enabled:
            return {
                "in_peak_period": False,
                "grid_import_power_kw": 0.0,
                "peak_demand_kw": 0.0,
                "estimated_cost": 0.0,
            }

        # Check for billing cycle reset
        now = dt_util.now()
        current_day = now.day

        # A transient Store failure is retried on the next regular update. The
        # session candidate is retained and merged with a recovered stored peak.
        if self._peak_demand_restore_unresolved:
            await self.async_load()

        # A peak can fail to persist after it was observed, even without a
        # higher sample on the next minute. Retry that exact retained peak so a
        # transient Store failure cannot leave accounting state behind.
        if self._peak_demand_persistence_unresolved:
            await self.async_save(now)

        # If we've crossed the billing day, reset peak demand
        if self._last_billing_day_check is not None:
            # Check if we've passed the billing day since last check
            last_check_day = self._last_billing_day_check.day
            if current_day == self.billing_day and last_check_day != self.billing_day:
                _LOGGER.info("Billing cycle reset triggered on day %d", self.billing_day)
                self.reset_peak_demand()
                self._peak_demand_restore_unresolved = False
                self._peak_demand_restore_error_logged = False
                await self.async_save(now)

        self._last_billing_day_check = now

        # Get current grid power from energy coordinator (Tesla, FoxESS, Sigenergy, or Sungrow)
        energy_data = self.tesla_coordinator.data or {}
        grid_power_kw = energy_data.get("grid_power", 0.0)

        # Grid import is positive, export is negative
        # We only care about import for demand charges
        grid_import_kw = max(0, grid_power_kw)

        # Check if in peak period
        in_peak_period = self._is_in_peak_period(now)

        # Update peak demand only for samples inside the billable demand window.
        if in_peak_period and grid_import_kw > self._peak_demand_kw:
            self._peak_demand_kw = grid_import_kw
            _LOGGER.info("New peak demand: %.2f kW", self._peak_demand_kw)
            await self.async_save(now)

        # Do not publish the constructor's zero as an accounting value when a
        # same-cycle restore is unresolved.
        peak_demand_kw = (
            None
            if (
                self._peak_demand_restore_unresolved
                or self._peak_demand_persistence_unresolved
            )
            else self._peak_demand_kw
        )
        estimated_demand_cost = (
            None if peak_demand_kw is None else peak_demand_kw * self.rate
        )

        # Calculate days elapsed in current billing cycle
        days_elapsed = self._calculate_days_elapsed(now)

        # Calculate days until next billing cycle reset
        days_until_reset = self._calculate_days_until_reset(now)

        # Calculate daily supply charge cost (accumulates daily)
        daily_supply_cost = self.daily_supply_charge * days_elapsed

        # Calculate total monthly cost
        total_monthly_cost = (
            None
            if estimated_demand_cost is None
            else estimated_demand_cost + daily_supply_cost + self.monthly_supply_charge
        )

        return {
            "in_peak_period": in_peak_period,
            "grid_import_power_kw": grid_import_kw,
            "peak_demand_kw": peak_demand_kw,
            "estimated_cost": estimated_demand_cost,
            "daily_supply_charge_cost": daily_supply_cost,
            "monthly_supply_charge": self.monthly_supply_charge,
            "total_monthly_cost": total_monthly_cost,
            "days_until_reset": days_until_reset,
            "last_update": dt_util.utcnow(),
        }

    def reset_peak_demand(self) -> None:
        """Reset peak demand tracking (e.g., at start of new billing cycle)."""
        _LOGGER.info("Resetting peak demand from %.2f kW to 0", self._peak_demand_kw)
        self._peak_demand_kw = 0.0

    def _calculate_days_elapsed(self, now: datetime) -> int:
        """Calculate days elapsed since last billing day."""
        current_day = now.day

        if current_day >= self.billing_day:
            # We're past the billing day this month
            days_elapsed = current_day - self.billing_day + 1
        else:
            # We haven't reached the billing day this month yet
            # Need to count from last month's billing day
            # Get the last day of previous month
            first_of_this_month = now.replace(day=1)
            last_month = first_of_this_month - timedelta(days=1)
            last_day_of_last_month = last_month.day

            # Days from billing day last month to end of last month
            if self.billing_day <= last_day_of_last_month:
                days_in_last_month = last_day_of_last_month - self.billing_day + 1
            else:
                # Billing day doesn't exist in last month (e.g., Feb 30)
                # Start from last day of last month
                days_in_last_month = 1

            # Plus days in current month
            days_elapsed = days_in_last_month + current_day

        return days_elapsed

    def _calculate_days_until_reset(self, now: datetime) -> int:
        """Calculate days until next billing cycle reset."""
        current_day = now.day

        if current_day < self.billing_day:
            # Next reset is this month
            return self.billing_day - current_day
        else:
            # Next reset is next month
            # Get the last day of this month
            if now.month == 12:
                next_month = now.replace(year=now.year + 1, month=1, day=1)
            else:
                next_month = now.replace(month=now.month + 1, day=1)

            last_day_this_month = (next_month - timedelta(days=1)).day

            # Days remaining in this month plus billing day in next month
            days_remaining_this_month = last_day_this_month - current_day
            return days_remaining_this_month + self.billing_day


class AEMOPriceCoordinator(DataUpdateCoordinator):
    """Coordinator that fetches AEMO price data directly from AEMO API.

    This coordinator provides an alternative to AmberPriceCoordinator for users
    who want to use AEMO wholesale pricing without an Amber subscription.

    Fetches data directly from AEMO NEMWeb - no external integration required.
    The data is converted to Amber-compatible format so the existing tariff
    converter can be reused.

    Uses adaptive polling to catch new dispatch files quickly:
      WAIT       (>10 s until boundary)  -> 45 s intervals, skip NEMWEB fetch
      PRE-ACTIVE (-10 s ... +15 s)       -> 5 s intervals, fetch NEMWEB
      ACTIVE     (>15 s past boundary)   -> 1 s intervals, fetch NEMWEB
    """

    # Adaptive polling thresholds (seconds relative to the next 5-minute boundary)
    _WAIT_INTERVAL = 45       # Poll interval while well away from the boundary (s)
    _PRE_ACTIVE_WINDOW = 10   # Start gentle polling this many seconds before boundary
    _PRE_ACTIVE_INTERVAL = 5  # Poll interval in the pre-active window (s)
    _ACTIVE_WINDOW = 15       # Switch to rapid polling this many seconds after boundary
    _ACTIVE_INTERVAL = 1      # Poll interval during active file search (s)

    def __init__(
        self,
        hass: HomeAssistant,
        region: str,
        session: aiohttp.ClientSession,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            region: NEM region code (NSW1, QLD1, VIC1, SA1, TAS1)
            session: aiohttp client session for API requests
        """
        from .aemo_api import AEMOAPIClient

        self.region = region
        self._client = AEMOAPIClient(session)

        # Adaptive polling state
        self._next_boundary: datetime | None = None
        self._polling_mode: str = "active"  # Start active to get first data fast
        self._wholesale_forecast: list[dict[str, Any]] | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_aemo",
            # Start with 1s interval; adaptive logic will adjust after first data
            update_interval=timedelta(seconds=self._ACTIVE_INTERVAL),
        )

    # ------------------------------------------------------------------
    # Adaptive polling helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_aemo_timestamp(timestamp_str: str) -> datetime | None:
        """Parse AEMO dispatch timestamp (always AEST UTC+10) to naive local datetime."""
        if not timestamp_str or "/" not in timestamp_str:
            return None
        try:
            from datetime import timezone as _tz, timedelta as _td
            aest = _tz(_td(hours=10))
            dt_naive = datetime.strptime(timestamp_str, "%Y/%m/%d %H:%M:%S")
            dt_aest = dt_naive.replace(tzinfo=aest)
            return dt_aest.astimezone().replace(tzinfo=None)
        except (ValueError, TypeError) as e:
            _LOGGER.debug("Failed to parse dispatch timestamp '%s': %s", timestamp_str, e)
            return None

    @staticmethod
    def _calc_next_boundary() -> datetime:
        """Return the next 5-minute wall-clock boundary from now (naive local)."""
        now = datetime.now()
        next_min = ((now.minute // 5) + 1) * 5
        if next_min >= 60:
            return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return now.replace(minute=next_min, second=0, microsecond=0)

    def _adjust_poll_interval(self) -> bool:
        """Set update_interval based on proximity to the next dispatch boundary.

        Returns True when we should actually hit NEMWEB this cycle, False when
        we should serve cached data and wait for the boundary.
        """
        if self._next_boundary is None:
            # No boundary known yet - poll now to get first data
            return True

        now = datetime.now()
        secs = (self._next_boundary - now).total_seconds()

        # Mode-transition logs are demoted to DEBUG: each one fires once per
        # 5-min period and the wording ("ACTIVE mode (1 s intervals) -
        # searching for new dispatch file") read as alarming to users with
        # debug logging enabled even though the underlying poll is just a
        # cheap directory listing on AEMO's public NEMWEB. The actual
        # dispatch arrival is still logged at INFO ("AEMO: New dispatch -
        # next boundary X" / "NEMWEB dispatch: ... -> N regions") which is
        # the line that matters for users debugging tariff sync.
        if secs > self._PRE_ACTIVE_WINDOW:
            # WAIT mode - too early to expect a new file
            if self._polling_mode != "wait":
                self._polling_mode = "wait"
                _LOGGER.debug(
                    "AEMO: WAIT mode - next boundary %s in %ds",
                    self._next_boundary.strftime("%H:%M:%S"),
                    int(secs),
                )
            self.update_interval = timedelta(seconds=self._WAIT_INTERVAL)
            return False

        if secs > -self._ACTIVE_WINDOW:
            # PRE-ACTIVE mode - gently start checking
            if self._polling_mode != "pre-active":
                self._polling_mode = "pre-active"
                _LOGGER.debug("AEMO: PRE-ACTIVE mode (5 s intervals)")
            self.update_interval = timedelta(seconds=self._PRE_ACTIVE_INTERVAL)
            return True

        # ACTIVE mode - new file could appear any second
        if self._polling_mode != "active":
            self._polling_mode = "active"
            _LOGGER.debug("AEMO: ACTIVE mode (1 s intervals)")
        self.update_interval = timedelta(seconds=self._ACTIVE_INTERVAL)
        return True

    # ------------------------------------------------------------------
    # Main update loop
    # ------------------------------------------------------------------

    def _retail_prices(
        self,
        current: list[dict[str, Any]],
        forecast: list[dict[str, Any]],
        dispatch: dict[str, Any] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return the rows to publish; subclasses apply a retail plan here."""
        return current, forecast

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from AEMO API using adaptive polling.

        Polling strategy:
        - After receiving a new dispatch file: enter WAIT mode until just
          before the next 5-minute boundary (45 s check interval).
        - 10 s before the boundary: switch to PRE-ACTIVE (5 s interval).
        - 15 s after the boundary: switch to ACTIVE (1 s interval) and poll
          NEMWEB aggressively until a new file appears.
        - On new file: immediately return to WAIT mode.

        Returns:
            dict with 'current', 'forecast', and 'last_update' in Amber-compatible format
        """
        # Decide whether to hit NEMWEB this cycle
        should_fetch = self._adjust_poll_interval()

        if not should_fetch:
            # WAIT mode - return existing data unchanged
            if self.data:
                return self.data
            # No data yet - fall through to fetch
            should_fetch = True

        try:
            # Fetch current price (5-min dispatch price) with file metadata
            current_prices_all, is_new_dispatch, dispatch_file = (
                await self._client.get_current_prices_with_file()
            )

            current_price_data = None
            if current_prices_all:
                current_price_data = current_prices_all.get(self.region)

            # Handle adaptive boundary tracking
            if is_new_dispatch and current_price_data:
                timestamp = current_price_data.get("timestamp")
                if timestamp:
                    period_dt = self._parse_aemo_timestamp(timestamp)
                    if period_dt:
                        self._next_boundary = self._calc_next_boundary()
                        _LOGGER.info(
                            "AEMO: New dispatch - next boundary %s",
                            self._next_boundary.strftime("%H:%M:%S"),
                        )
            elif not is_new_dispatch and self._next_boundary is None and current_price_data:
                # First run - file already cached but we still need a boundary
                timestamp = current_price_data.get("timestamp")
                if timestamp:
                    period_dt = self._parse_aemo_timestamp(timestamp)
                    if period_dt:
                        candidate = self._calc_next_boundary()
                        secs_until = (candidate - datetime.now()).total_seconds()
                        if secs_until > -self._ACTIVE_WINDOW:
                            self._next_boundary = candidate
                            _LOGGER.info(
                                "AEMO: Boundary initialised from cached dispatch: "
                                "next=%s (in %.0fs)",
                                self._next_boundary.strftime("%H:%M:%S"),
                                secs_until,
                            )

            # Only fetch forecast when we got a new dispatch file (predispatch
            # updates every ~30 min, no point hammering it every second in ACTIVE)
            forecast = None
            if is_new_dispatch:
                forecast = await self._client.get_price_forecast(self.region, periods=96)

            # If no new forecast, preserve existing
            if forecast:
                self._wholesale_forecast = forecast
            else:
                forecast = getattr(self, "_wholesale_forecast", None)

            if not forecast:
                raise UpdateFailed(f"Failed to fetch AEMO forecast for {self.region}")

            # Get current price - prefer current dispatch price, fall back to first forecast
            if current_price_data:
                # Convert $/MWh to c/kWh: $/MWh / 10 = c/kWh
                current_price_cents = current_price_data["price"] / 10.0
                price_source = "dispatch"
            else:
                # Fall back to first forecast period
                current_price_cents = forecast[0]["perKwh"] if forecast else 0
                price_source = "forecast"
                _LOGGER.warning("Could not get current AEMO price, using forecast")

            # Create current price in Amber format
            current_prices = [
                {
                    "perKwh": current_price_cents,
                    "channelType": "general",
                    "type": "CurrentInterval",
                },
                {
                    "perKwh": -current_price_cents,
                    "channelType": "feedIn",
                    "type": "CurrentInterval",
                },
            ]

            if is_new_dispatch:
                _LOGGER.info(
                    "AEMO API data for %s: current=%.2fc/kWh (%s), forecast_periods=%d",
                    self.region, current_price_cents, price_source, len(forecast) // 2
                )
                async_dispatcher_send(
                    self.hass,
                    SIGNAL_AEMO_NEW_DISPATCH,
                    {
                        "region": self.region,
                        "file": dispatch_file,
                        "price_cents": current_price_cents,
                    },
                )

            current_prices, forecast = self._retail_prices(
                current_prices, forecast, current_price_data
            )
            return {
                "current": current_prices,
                "forecast": forecast,
                "last_update": dt_util.utcnow(),
                "source": "aemo_api",
                "dispatch_file": dispatch_file,
            }

        except Exception as err:
            raise UpdateFailed(f"Error fetching AEMO data: {err}") from err


class TeslaElectricPriceCoordinator(AEMOPriceCoordinator):
    """Tesla Electric Dynamic Plan prices built from the AEMO feed.

    Import comes from the plan's fixed time-of-use rates and export from a
    share of AEMO's price, so every consumer reads retail prices.
    """

    def __init__(self, hass: HomeAssistant, plan: Any, session: aiohttp.ClientSession) -> None:
        """Initialize for one owner's plan."""
        self.plan = plan
        super().__init__(hass, plan.region, session)

    def _retail_prices(self, current, forecast, dispatch):
        """Apply the plan to the wholesale rows."""
        price = end = None
        if dispatch:
            # AEMO stamps a dispatch price with the end of its interval, in AEST.
            end = datetime.strptime(
                dispatch["timestamp"], "%Y/%m/%d %H:%M:%S"
            ).replace(tzinfo=timezone(timedelta(hours=10)))
            price = dispatch["price"] / 10.0
        return self.plan.price_rows(price, end, forecast)


# Keep old name as alias for backwards compatibility
AEMOSensorCoordinator = AEMOPriceCoordinator


class FlowPowerKWatchPriceCoordinator(DataUpdateCoordinator):
    """Coordinator that fetches Flow Power KWatch API prices."""

    def __init__(
        self,
        hass: HomeAssistant,
        region: str,
        api_key: str,
        session: aiohttp.ClientSession,
    ) -> None:
        from .flow_power_api import FlowPowerAPIClient

        self.region = region
        self.api_region = FLOW_POWER_KWATCH_REGIONS.get(region, region.lower())
        self._client = FlowPowerAPIClient(api_key, session)
        self._aemo_fallback = AEMOPriceCoordinator(hass, region, session)
        self._using_fallback = False
        self._fallback_reason: str | None = None
        self._kwatch_last_attempt: datetime | None = None
        self._kwatch_last_success: datetime | None = None
        self._kwatch_consecutive_failures = 0

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_flow_power_kwatch",
            update_interval=timedelta(minutes=5),
        )

    @staticmethod
    def _format_update_time(value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.isoformat()

    @staticmethod
    def _fallback_reason_from_error(err: Exception) -> str | None:
        reason = str(err) or type(err).__name__
        if reason == "invalid_api_key":
            return None
        if reason.startswith("api_status_"):
            try:
                status = int(reason.rsplit("_", 1)[-1])
            except ValueError:
                return None
            return reason if status >= 500 else None
        if reason == "invalid_json":
            return reason
        if isinstance(err, (aiohttp.ClientError, asyncio.TimeoutError)):
            return type(err).__name__
        if isinstance(err, UpdateFailed) and "KWatch" in reason:
            return reason
        return None

    async def _fetch_kwatch_data(self) -> dict[str, Any]:
        """Fetch current and forecast prices from Flow Power's KWatch API."""
        from .flow_power_api import kwatch_prices_to_amber_format

        dispatch = await self._client.dispatch5mins(self.api_region, period=60)
        # Keep the first upcoming half-hour slot; period=2 skips it.
        forecast_30 = await self._client.predispatch30mins(self.api_region, period=1)
        forecast_5 = await self._client.predispatch5mins(self.api_region, period=60)

        if not dispatch:
            raise UpdateFailed(f"No KWatch dispatch prices returned for {self.region}")

        latest_dispatch = dispatch[-1:]
        current_prices = kwatch_prices_to_amber_format(
            latest_dispatch,
            interval_type="CurrentInterval",
            default_duration=5,
        )
        forecast = kwatch_prices_to_amber_format(
            forecast_30,
            interval_type="ForecastInterval",
            default_duration=30,
        )
        forecast_5min = kwatch_prices_to_amber_format(
            forecast_5,
            interval_type="ForecastInterval",
            default_duration=5,
        )

        forecast = _merge_kwatch_forecasts(forecast_5min, forecast)
        if not forecast:
            raise UpdateFailed(f"No KWatch forecast prices returned for {self.region}")

        latest_cents = latest_dispatch[0]["perKwh"]
        _LOGGER.info(
            "Flow Power KWatch data for %s: current=%.2fc/kWh, forecast_periods=%d",
            self.region,
            latest_cents,
            len(forecast) // 2,
        )

        return {
            "current": current_prices,
            "forecast": forecast,
            "forecast_5min": forecast_5min,
            "last_update": dt_util.utcnow(),
            "source": "flow_power_kwatch",
            "using_fallback": False,
        }

    async def _fetch_aemo_fallback_data(self, reason: str) -> dict[str, Any]:
        """Fetch AEMO Direct prices when KWatch is temporarily unavailable."""
        await self._aemo_fallback.async_request_refresh()
        fallback_data = dict(self._aemo_fallback.data or {})
        if not fallback_data.get("current") or not fallback_data.get("forecast"):
            raise UpdateFailed(
                f"Flow Power KWatch unavailable ({reason}); AEMO fallback unavailable"
            )

        if not self._using_fallback or self._fallback_reason != reason:
            _LOGGER.warning(
                "Flow Power KWatch unavailable for %s (%s); using AEMO Direct fallback",
                self.region,
                reason,
            )
        self._using_fallback = True
        self._fallback_reason = reason
        fallback_data.update(
            {
                "source": "flow_power_kwatch_fallback_aemo",
                "primary_source": "flow_power_kwatch",
                "fallback_source": "aemo_api",
                "using_fallback": True,
                "fallback_reason": reason,
                "kwatch_consecutive_failures": self._kwatch_consecutive_failures,
                "kwatch_last_attempt": self._format_update_time(
                    self._kwatch_last_attempt
                ),
                "kwatch_last_success": self._format_update_time(
                    self._kwatch_last_success
                ),
                "last_update": fallback_data.get("last_update") or dt_util.utcnow(),
            }
        )
        return fallback_data

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch KWatch prices, falling back to AEMO during transient outages."""
        self._kwatch_last_attempt = dt_util.utcnow()
        try:
            data = await self._fetch_kwatch_data()
        except Exception as err:
            self._kwatch_consecutive_failures += 1
            reason = self._fallback_reason_from_error(err)
            if reason is None:
                raise
            try:
                return await self._fetch_aemo_fallback_data(reason)
            except Exception as fallback_err:
                raise UpdateFailed(
                    f"Flow Power KWatch unavailable ({reason}); "
                    f"AEMO fallback failed: {fallback_err}"
                ) from fallback_err

        self._kwatch_last_success = data.get("last_update")
        self._kwatch_consecutive_failures = 0
        if self._using_fallback:
            _LOGGER.info(
                "Flow Power KWatch recovered for %s; returning to primary pricing",
                self.region,
            )
        self._using_fallback = False
        self._fallback_reason = None
        data.update(
            {
                "kwatch_consecutive_failures": 0,
                "kwatch_last_attempt": self._format_update_time(
                    self._kwatch_last_attempt
                ),
                "kwatch_last_success": self._format_update_time(
                    self._kwatch_last_success
                ),
            }
        )
        return data


class EPEXPriceCoordinator(DataUpdateCoordinator):
    """Coordinator that fetches EPEX day-ahead price data.

    Uses the EPEX Predictor API (epexpredictor.batzill.com) for European
    day-ahead electricity prices. Supports DE, AT, BE, NL, SE1-4, DK1-2.

    The API applies surcharges and taxes server-side, so returned prices
    are the final consumer price in ct/kWh.

    Data is converted to Amber-compatible format for the optimizer.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        region: str,
        session: aiohttp.ClientSession,
        surcharge: float = 0.0,
        tax_percent: float = 0.0,
        export_rate: float = 0.0,
        export_source: str | None = None,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            region: EPEX bidding zone code (DE, AT, BE, NL, SE1-4, DK1-2)
            session: aiohttp client session for API requests
            surcharge: Fixed surcharge in ct/kWh (network fees, levies)
            tax_percent: Tax percentage (e.g. 21 for Belgian VAT)
            export_rate: Fixed feed-in rate in ct/kWh (0 = unconfigured)
            export_source: Explicit export valuation source, if selected
        """
        from .epex_api import EPEXAPIClient

        self.region = region
        self._surcharge = surcharge
        self._tax_percent = tax_percent
        self._export_rate = export_rate
        self._export_source = export_source
        self._client = EPEXAPIClient(session)
        # Tracks whether we've already logged the "no export rate configured"
        # warning so it fires once per coordinator lifetime, not every poll.
        self._warned_export_rate_unset = False

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_epex",
            update_interval=timedelta(minutes=30),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from EPEX API and convert to Amber-compatible format.

        Returns:
            dict with 'current', 'forecast', and 'last_update' in Amber-compatible format
        """
        try:
            prices = await self._client.get_prices(
                region=self.region,
                surcharge=self._surcharge,
                tax_percent=self._tax_percent,
            )

            if not prices:
                raise UpdateFailed(f"No prices returned from EPEX API for {self.region}")

            raw_prices: list[dict[str, Any]] = []
            export_source = getattr(self, "_export_source", None)
            if export_source == "raw_wholesale":
                raw_prices = await self._client.get_prices(
                    region=self.region,
                    surcharge=0.0,
                    tax_percent=0.0,
                )

            now = dt_util.utcnow()
            current_prices = []
            forecast_prices = []

            parsed_prices: list[
                tuple[dict[str, Any], datetime, datetime | None]
            ] = []
            for entry in prices:
                starts_at_str = entry.get("startsAt", "")

                if not starts_at_str:
                    continue

                try:
                    starts_at = datetime.fromisoformat(starts_at_str)
                    if starts_at.tzinfo is None:
                        starts_at = starts_at.replace(tzinfo=dt_util.UTC)
                except (ValueError, TypeError):
                    continue

                explicit_end = None
                ends_at_str = entry.get("endsAt") or entry.get("endTime")
                if ends_at_str:
                    try:
                        explicit_end = datetime.fromisoformat(ends_at_str)
                        if explicit_end.tzinfo is None:
                            explicit_end = explicit_end.replace(tzinfo=dt_util.UTC)
                    except (ValueError, TypeError):
                        explicit_end = None
                parsed_prices.append((entry, starts_at, explicit_end))

            parsed_prices.sort(key=lambda item: item[1])
            raw_by_start: dict[datetime, float | None] = {}
            for raw_entry in raw_prices:
                try:
                    raw_start = datetime.fromisoformat(raw_entry.get("startsAt", ""))
                except (TypeError, ValueError):
                    continue
                if raw_start.tzinfo is None:
                    raw_start = raw_start.replace(tzinfo=dt_util.UTC)
                raw_total = _finite_float(raw_entry.get("total"))
                if raw_start in raw_by_start and raw_by_start[raw_start] != raw_total:
                    raw_total = None
                raw_by_start[raw_start] = raw_total
            default_duration = 15 if self.region.upper() == "BE" else 60

            for index, (entry, starts_at, explicit_end) in enumerate(parsed_prices):
                total_ct = _finite_float(entry.get("total"))
                next_start = (
                    parsed_prices[index + 1][1]
                    if index + 1 < len(parsed_prices)
                    else None
                )
                ends_at = explicit_end
                if ends_at is None and next_start is not None and next_start > starts_at:
                    ends_at = min(next_start, starts_at + timedelta(minutes=default_duration))
                if ends_at is None or ends_at <= starts_at:
                    ends_at = starts_at + timedelta(minutes=default_duration)
                duration_minutes = max(
                    1,
                    int(round((ends_at - starts_at).total_seconds() / 60)),
                )

                # Determine interval type
                if starts_at <= now < ends_at:
                    interval_type = "CurrentInterval"
                elif ends_at <= now:
                    interval_type = "ActualInterval"
                else:
                    interval_type = "ForecastInterval"

                # Import price entry (ct/kWh = Amber's perKwh format)
                import_entry = {
                    "startTime": starts_at.isoformat(),
                    "endTime": ends_at.isoformat(),
                    "nemTime": ends_at.isoformat(),
                    "perKwh": total_ct,
                    "channelType": "general",
                    "type": interval_type,
                    "duration": duration_minutes,
                }

                # Export price: use fixed rate if configured. The EPEX
                # Predictor API only returns "total" — the final consumer
                # price with surcharge/tax already applied server-side
                # (see class docstring) — it does not expose a separate
                # wholesale/spot component we could use for export
                # valuation. Previously this fell back to -total_ct, which
                # valued exports at the *retail* import rate (surcharge +
                # tax included) instead of wholesale, causing the optimizer
                # to export midday energy it should have held for the
                # evening peak. Default to 0 instead of guessing a price we
                # don't actually have.
                if export_source == "raw_wholesale":
                    # The second Predictor request is deliberately raw: it is
                    # EUR ct/kWh wholesale valuation, with no import surcharge,
                    # network charge, levy, or tax. Missing intervals fail
                    # closed rather than borrowing an import retail price.
                    raw_total = raw_by_start.get(starts_at)
                    export_ct = -raw_total if raw_total is not None else 0.0
                elif export_source == "custom_entity":
                    # The optimizer reads the selected sensor. Keep this native
                    # feed-in path at zero if the sensor is unavailable.
                    export_ct = 0.0
                elif self._export_rate > 0:
                    export_ct = -self._export_rate
                else:
                    export_ct = 0.0
                    if not self._warned_export_rate_unset:
                        _LOGGER.warning(
                            "EPEX export rate not configured for %s and no "
                            "wholesale/spot price is available from the API "
                            "(only the final consumer price is returned); "
                            "valuing exports at 0 ct/kWh so PowerSync never "
                            "assumes an export price it doesn't have. Set a "
                            "Fixed Export Rate (or export price entity) to "
                            "value exports correctly.",
                            self.region,
                        )
                        self._warned_export_rate_unset = True

                export_entry = {
                    "startTime": starts_at.isoformat(),
                    "endTime": ends_at.isoformat(),
                    "nemTime": ends_at.isoformat(),
                    "perKwh": export_ct,
                    "price_available": (
                        raw_by_start.get(starts_at) is not None if export_source == "raw_wholesale"
                        else export_source != "custom_entity" and self._export_rate > 0
                    ),
                    "channelType": "feedIn",
                    "type": interval_type,
                    "duration": duration_minutes,
                }

                target = current_prices if interval_type == "CurrentInterval" else forecast_prices
                if interval_type != "ActualInterval":
                    if total_ct is not None:
                        target.append(import_entry)
                    target.append(export_entry)

            _LOGGER.info(
                "EPEX API data for %s: %d current, %d forecast entries "
                "(surcharge=%.1f ct, tax=%.1f%%)",
                self.region,
                len(current_prices),
                len(forecast_prices),
                self._surcharge,
                self._tax_percent,
            )

            return {
                "current": current_prices,
                "forecast": forecast_prices,
                "last_update": dt_util.utcnow(),
                "source": "epex_api",
            }

        except Exception as err:
            raise UpdateFailed(f"Error fetching EPEX data: {err}") from err


class SigenergyEnergyCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Sigenergy energy data via Modbus.

    Polls the Sigenergy inverter system via Modbus TCP to get real-time
    power data (solar, battery, grid, load) and battery state of charge.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int = 502,
        slave_id: int = 1,
        entry_id: str = "",
        max_export_limit_kw: Optional[float] = None,
        configured_charge_rate_limit_kw: Optional[float] = None,
        configured_discharge_rate_limit_kw: Optional[float] = None,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            host: IP address of Sigenergy system
            port: Modbus TCP port (default: 502)
            slave_id: Modbus slave ID (default: 1)
            entry_id: Config entry ID for price lookups
            max_export_limit_kw: User-configured DNSP export limit in kW
            configured_charge_rate_limit_kw: User-configured normal charge cap in kW
            configured_discharge_rate_limit_kw: User-configured normal discharge cap in kW
        """
        from .inverters.sigenergy import SigenergyController

        self.host = host
        self.port = port
        self.slave_id = slave_id
        self._entry_id = entry_id
        self._controller = SigenergyController(
            host,
            port,
            slave_id,
            max_export_limit_kw=max_export_limit_kw,
            configured_charge_rate_limit_kw=configured_charge_rate_limit_kw,
            configured_discharge_rate_limit_kw=configured_discharge_rate_limit_kw,
        )
        self._energy_acc = EnergyAccumulator(hass, "sigenergy", entry_id)
        # Rated charge/discharge power in kW — cached after first successful
        # read from input registers 30079/30081. Static hardware spec so it
        # only needs to be fetched once.
        self._rated_charge_power_kw: Optional[float] = None
        self._rated_discharge_power_kw: Optional[float] = None

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_sigenergy_energy",
            update_interval=UPDATE_INTERVAL_ENERGY,
        )

    async def _async_read_evdc_charger_state(self):
        """Read EVDC charger state when the configured charger is DC-side."""
        try:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
        except Exception:
            entry = None
        if not entry:
            return None

        opts = {**entry.data, **entry.options}
        if not opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
            return None
        charger_type = str(
            opts.get(CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC)
        ).lower()
        if charger_type != SIGENERGY_CHARGER_EVDC:
            return None

        from .sigenergy_charger_config import resolve_sigenergy_charger_connection

        config = resolve_sigenergy_charger_connection(
            entry,
            hass=self.hass,
            fallback_host=self.host,
        )
        host = str(config["host"]).strip()
        if not host:
            return None

        from .sigenergy_charger import SigenergyEVChargerController

        controller = SigenergyEVChargerController(
            host=host,
            port=config["port"],
            slave_id=config["slave_id"],
            charger_type=SIGENERGY_CHARGER_EVDC,
        )
        try:
            state = await controller.read_state()
        except Exception as err:
            _LOGGER.debug("Sigenergy EVDC state read failed during energy update: %s", err)
            return None
        finally:
            await controller.disconnect()
        from .automations.generic_charger_soc import with_configured_ev_soc

        return with_configured_ev_soc(self.hass, opts, state)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Sigenergy system via Modbus."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()
        try:
            battery_observed_at = dt_util.utcnow()
            status = await self._controller.get_status()

            attrs = status.attributes or {}

            # If Modbus returned no battery data, keep previous readings
            # rather than reporting SOC=0% which causes optimizer issues.
            if "battery_soc" not in attrs:
                if self.data:
                    _LOGGER.warning(
                        "Sigenergy Modbus returned no battery data — keeping previous readings"
                    )
                    # Cached power readings must not retain an old grid state
                    # after a failed poll.
                    previous = {
                        **self.data,
                        "grid_status": None,
                        "on_off_grid_status": None,
                        "grid_sensor_connected": None,
                    }
                    if getattr(self, "_additional_solar_enabled", False) is True:
                        return self._energy_acc.invalidate_site_solar(previous)
                    return previous
                raise UpdateFailed("Sigenergy Modbus connection failed — no data available")

            # Map Sigenergy data to standard format (same as Tesla)
            # Power values in kW from Modbus, we keep them in kW for sensors
            dc_solar_kw = attrs.get("pv_power_kw", 0)
            ac_solar_kw = attrs.get("third_party_pv_power_kw", 0)  # AC-coupled via Smart Port
            solar_kw = dc_solar_kw + ac_solar_kw
            grid_kw = attrs.get("grid_power_kw", 0)  # Positive = importing, negative = exporting

            # Sigenergy battery sign convention is OPPOSITE to Tesla:
            # Sigenergy Modbus: Positive = charging (into battery), Negative = discharging (out of battery)
            # Tesla/PowerSync: Positive = discharging (out of battery), Negative = charging (into battery)
            # So we negate the value to match Tesla convention
            battery_kw_raw = attrs.get("battery_power_kw", 0)
            battery_kw = -battery_kw_raw  # Flip sign to match Tesla convention

            evdc_state = await self._async_read_evdc_charger_state()
            evdc_power_kw = (
                evdc_state.power_kw
                if evdc_state and evdc_state.power_kw is not None
                else 0.0
            )
            external_ev_power_kw = 0.0
            try:
                entry = self.hass.config_entries.async_get_entry(self._entry_id)
                if entry:
                    from . import _get_external_tesla_ev_power_kw

                    external_ev_power_kw = _get_external_tesla_ev_power_kw(
                        self.hass,
                        entry,
                    )
            except Exception as err:
                _LOGGER.debug(
                    "Sigenergy external Tesla power lookup failed: %s",
                    err,
                )

            # Normalize the balance with the same site-wide charger total used
            # by the HA sensors. The legacy EVDC/Tesla values remain a startup
            # fallback until the provider-neutral snapshot has polled.
            raw_load_kw = solar_kw + grid_kw + battery_kw
            if getattr(self, "_additional_solar_enabled", False) is True:
                solar_kw, raw_load_kw = self._energy_acc._site_solar_policy.prepare(
                    self._energy_acc, solar_kw, grid_kw, battery_kw, raw_load_kw,
                    already_included=False, load_basis="balance",
                    primary_valid=_finite_float(attrs.get("pv_power_kw")) is not None,
                )
            fallback_ev_power_kw = (
                evdc_power_kw + max(0.0, external_ev_power_kw)
            )
            observed_ev_power_kw, ev_load_complete = _fresh_site_ev_load(
                self.hass,
                self._entry_id,
                fallback_ev_power_kw,
            )
            load_kw = (
                max(0.0, raw_load_kw - observed_ev_power_kw)
                if ev_load_complete and raw_load_kw is not None
                else None
            )

            # Accumulate daily energy from power readings (with cost tracking)
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            # Keep metering grid, battery and cost while Home Load is withheld
            # for an uncertain EV (ticket #336); only the load is skipped.
            self._energy_acc.update(
                max(0, solar_kw), grid_kw, battery_kw, load_kw, buy, sell
            )

            # Rated charge/discharge power — hardware spec, static. Fetch once
            # from the ESS rated power registers via the controller's internal
            # read path, then cache for the lifetime of the coordinator.
            if self._rated_charge_power_kw is None or self._rated_discharge_power_kw is None:
                try:
                    rc_regs = await self._controller._read_input_registers(
                        self._controller.REG_ESS_RATED_CHARGE_POWER, 2
                    )
                    rd_regs = await self._controller._read_input_registers(
                        self._controller.REG_ESS_RATED_DISCHARGE_POWER, 2
                    )
                    if rc_regs and len(rc_regs) >= 2:
                        raw = self._controller._to_unsigned32(rc_regs[0], rc_regs[1])
                        if 0 < raw < 0xFFFFFFFE:
                            self._rated_charge_power_kw = raw / 1000.0
                    if rd_regs and len(rd_regs) >= 2:
                        raw = self._controller._to_unsigned32(rd_regs[0], rd_regs[1])
                        if 0 < raw < 0xFFFFFFFE:
                            self._rated_discharge_power_kw = raw / 1000.0
                except Exception as e:
                    _LOGGER.debug("Sigenergy rated power read failed (will retry): %s", e)

            energy_data = {
                "solar_power": solar_kw,  # kW (DC + AC-coupled)
                "grid_power": grid_kw,  # kW, positive = importing, negative = exporting
                "grid_status": attrs.get("grid_status"),
                "on_off_grid_status": attrs.get("on_off_grid_status"),
                "grid_sensor_connected": attrs.get("grid_sensor_connected"),
                "battery_power": battery_kw,  # kW, positive = discharging, negative = charging
                "load_power": load_kw,  # kW, calculated from energy balance
                "raw_home_load_power": raw_load_kw,
                "home_load_basis": (
                    "excludes_ev" if ev_load_complete else "unknown"
                ),
                "home_load_normalization_quality": (
                    "complete" if ev_load_complete else "incomplete"
                ),
                "site_load_power": max(0.0, raw_load_kw) if raw_load_kw is not None else None,
                "ev_power": observed_ev_power_kw,
                "ev_power_kw": observed_ev_power_kw,
                "ev_charger_type": evdc_state.charger_type if evdc_state else None,
                "ev_charger_status": evdc_state.status if evdc_state else None,
                "ev_charger_connected": evdc_state.is_connected if evdc_state else False,
                "ev_charger_charging": evdc_state.is_charging if evdc_state else False,
                "ev_charger_discharging": evdc_state.is_discharging if evdc_state else False,
                "ev_soc": evdc_state.vehicle_soc if evdc_state else None,
                "battery_level": attrs.get("battery_soc", 0),  # %
                "last_update": dt_util.utcnow(),
                "telemetry_observed_at": {
                    "battery_level": battery_observed_at,
                    "battery_power": (
                        battery_observed_at if attrs.get("battery_power_kw") is not None else None
                    ),
                },
                # Extra Sigenergy-specific data
                "active_power_kw": attrs.get("active_power_kw", 0),
                "export_limit_kw": attrs.get("export_limit_kw"),
                "ems_work_mode": attrs.get("ems_work_mode"),
                "is_curtailed": status.is_curtailed,
                "third_party_pv_power_kw": ac_solar_kw,  # AC-coupled solar via Smart Port
                # Battery health data
                "battery_soh": attrs.get("battery_soh"),  # % State of Health
                "battery_capacity_kwh": attrs.get("battery_capacity_kwh"),  # kWh rated capacity
                # Rated BMS power for the mobile force-mode picker's "Max" chip
                "battery_max_charge_power": self._rated_charge_power_kw,
                "battery_max_discharge_power": self._rated_discharge_power_kw,
                "battery_max_charge_power_w": (
                    int(self._rated_charge_power_kw * 1000)
                    if self._rated_charge_power_kw else None
                ),
                "battery_max_discharge_power_w": (
                    int(self._rated_discharge_power_kw * 1000)
                    if self._rated_discharge_power_kw else None
                ),
                "energy_summary": self._energy_acc.as_dict(),
            }

            _LOGGER.debug(
                "Sigenergy data: solar=%.2f kW (dc=%.2f, ac=%.2f), grid=%.2f kW, battery=%.2f kW (%.0f%%), evdc=%.2f kW, load=%s kW, curtailed=%s",
                energy_data["solar_power"],
                dc_solar_kw,
                ac_solar_kw,
                energy_data["grid_power"],
                energy_data["battery_power"],
                energy_data["battery_level"],
                energy_data["ev_power"],
                energy_data["load_power"],
                energy_data["is_curtailed"],
            )

            if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
                return self._energy_acc.publish_site_solar(energy_data)
            return energy_data

        except Exception as err:
            raise UpdateFailed(f"Error fetching Sigenergy energy data: {err}") from err

    async def set_backup_mode(self) -> bool:
        """Set Sigenergy to STANDBY for IDLE (prevents all charge/discharge)."""
        async with self._controller:
            return await self._controller.set_standby_mode()

    async def set_no_discharge_mode(self) -> bool:
        """Block Sigenergy battery discharge while still allowing battery charge."""
        async with self._controller:
            mode_ok = await self._controller.set_self_consumption_mode()
            limit_ok = await self._controller.set_discharge_rate_limit(0)
            return bool(mode_ok and limit_ok)

    async def restore_no_discharge_mode(self) -> bool:
        """Restore Sigenergy discharge capacity after no-discharge preserve mode."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        preserve_export_limit = (
            entry_data.get("sigenergy_curtailment_state") == "curtailed"
        )
        async with self._controller:
            return await self._controller.restore_normal(
                preserve_export_limit=preserve_export_limit,
            )

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore self-consumption mode after IDLE."""
        async with self._controller:
            return await self._controller.restore_from_standby()

    def solar_export_hold_capability(self) -> dict[str, Any]:
        """Describe whether direct-solar export can be enforced safely."""
        raw_limit = (self.data or {}).get("export_limit_kw")
        try:
            limit_kw = float(raw_limit)
        except (TypeError, ValueError):
            return {"supported": False, "reason": "finite_export_limit_unknown"}
        if not math.isfinite(limit_kw) or limit_kw <= 0:
            return {"supported": False, "reason": "finite_export_limit_required"}
        return {
            "supported": True,
            "reason": "supported",
            "adapter": "sigenergy",
            "export_limit_kw": limit_kw,
        }

    async def enter_solar_export_hold(self, owner_id: str) -> bool:
        """Hold charging at zero after verifying a live finite export cap."""
        del owner_id
        async with self._controller:
            export_limit_kw = await self._controller.get_grid_export_limit_kw()
            if export_limit_kw is None:
                _LOGGER.warning(
                    "Sigenergy solar-export hold refused: no live finite export limit"
                )
                return False
            if not await self._controller.set_charge_rate_limit(0.0):
                return False
            active_limit_kw = await self._controller.get_charge_rate_limit_kw()
            return active_limit_kw is not None and active_limit_kw <= 0.001

    async def exit_solar_export_hold(self, owner_id: str | None = None) -> bool:
        """Restore normal Sigenergy operation after a solar-export hold."""
        del owner_id
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        preserve_export_limit = (
            entry_data.get("sigenergy_curtailment_state") == "curtailed"
        )
        async with self._controller:
            restored = await self._controller.restore_normal(
                preserve_export_limit=preserve_export_limit,
            )
            if not restored:
                return False
            active_limit_kw = await self._controller.get_charge_rate_limit_kw()
            return active_limit_kw is not None and active_limit_kw > 0.001

    async def async_shutdown(self) -> None:
        """Disconnect from Sigenergy system on shutdown."""
        await self._controller.disconnect()


class AlphaESSEnergyCoordinator(DataUpdateCoordinator):
    """Fetch AlphaESS data via Modbus/cloud fallback or cloud-only monitoring.

    AlphaESS hybrid inverter-battery systems (SMILE / Storion) expose a rich
    Modbus TCP register map (slave ID 0x55 by default). Cloud can be a fallback
    when Modbus is unreachable or the sole read-only telemetry source.

    Sign conventions (unlike Sigenergy):
      - Battery power (reg 0126H): NEGATIVE = charging, POSITIVE = discharging
        → already matches PowerSync convention, no flip needed.
      - Grid power (reg 0021H): POSITIVE = importing, NEGATIVE = exporting
        (standard grid-meter convention).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int = 502,
        slave_id: int = 85,
        entry_id: str = "",
        max_export_limit_kw: Optional[float] = None,
        cloud_client: Optional[Any] = None,
        connection_type: str = "modbus_cloud",
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance.
            host: IP address of AlphaESS inverter.
            port: Modbus TCP port (default 502).
            slave_id: Modbus slave ID (default 85 = 0x55).
            entry_id: Config entry ID for price lookups.
            max_export_limit_kw: User-configured DNSP export safety cap.
            cloud_client: Optional AlphaESSCloudClient for telemetry fallback.
            connection_type: ``modbus_cloud`` or monitoring-only ``cloud_only``.
        """
        self.host = host
        self.port = port
        self.slave_id = slave_id
        self._entry_id = entry_id
        self.connection_type = connection_type
        self.supports_dispatch = connection_type != "cloud_only" and bool(host)
        self._controller = None
        if self.supports_dispatch:
            from .inverters.alphaess import AlphaESSController

            self._controller = AlphaESSController(
                host, port, slave_id, max_export_limit_kw=max_export_limit_kw
            )
        self._energy_acc = EnergyAccumulator(hass, "alphaess", entry_id)
        self._cloud = cloud_client
        self._modbus_failures = 0  # Consecutive failures → cloud fallback

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_alphaess_energy",
            update_interval=UPDATE_INTERVAL_ENERGY,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch AlphaESS data, preferring Modbus and falling back to cloud."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        attrs: dict[str, Any] = {}
        is_curtailed = False
        source = "modbus" if self._controller is not None else "cloud"

        if self._controller is None:
            if self._cloud is None:
                raise UpdateFailed("AlphaESS cloud-only mode has no cloud client")
            try:
                attrs = _normalize_alphaess_cloud_data(
                    await self._cloud.get_last_power_data()
                )
                if "battery_soc" not in attrs:
                    raise UpdateFailed("AlphaESS cloud returned no battery data")
            except Exception as cloud_err:
                if self.data:
                    if getattr(self, "_additional_solar_enabled", False) is True:
                        return self._energy_acc.invalidate_site_solar(self.data)
                    return self.data
                raise UpdateFailed(
                    f"AlphaESS cloud telemetry failed: {cloud_err}"
                ) from cloud_err
        else:
            try:
                status = await self._controller.get_status()
                attrs = status.attributes or {}
                is_curtailed = status.is_curtailed

                if "battery_soc" not in attrs:
                    raise UpdateFailed("AlphaESS Modbus returned no battery data")

                self._modbus_failures = 0

            except Exception as modbus_err:
                self._modbus_failures += 1
                _LOGGER.warning(
                    "AlphaESS Modbus read failed (%d consecutive): %s",
                    self._modbus_failures,
                    modbus_err,
                )

                # Try cloud fallback if configured
                if self._cloud is not None:
                    try:
                        cloud_data = await self._cloud.get_last_power_data()
                        attrs = _normalize_alphaess_cloud_data(cloud_data)
                        source = "cloud"
                        _LOGGER.info("AlphaESS fell back to cloud telemetry")
                    except Exception as cloud_err:
                        _LOGGER.error("AlphaESS cloud fallback also failed: %s", cloud_err)
                        if self.data:
                            if getattr(self, "_additional_solar_enabled", False) is True:
                                return self._energy_acc.invalidate_site_solar(self.data)
                            return self.data
                        raise UpdateFailed(
                            f"AlphaESS Modbus and cloud both failed: "
                            f"modbus={modbus_err}; cloud={cloud_err}"
                        ) from modbus_err
                else:
                    if self.data:
                        if getattr(self, "_additional_solar_enabled", False) is True:
                            return self._energy_acc.invalidate_site_solar(self.data)
                        return self.data
                    raise UpdateFailed(
                        f"AlphaESS Modbus failed: {modbus_err}"
                    ) from modbus_err

        solar_kw = attrs.get("pv_power_kw", 0) or 0
        grid_kw = attrs.get("grid_power_kw", 0) or 0  # + import, − export
        # AlphaESS battery sign already matches PowerSync: + = discharge, − = charge
        battery_kw = attrs.get("battery_power_kw", 0) or 0

        # Load from balance: solar + grid + battery (with sign conventions above)
        load_kw = solar_kw + grid_kw + battery_kw
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False, load_basis="balance",
                primary_valid=_finite_float(attrs.get("pv_power_kw")) is not None,
            )

        buy, sell = _get_current_prices(self.hass, self._entry_id)
        _update_energy_accumulator_with_ev_load(
            self._energy_acc,
            self.hass,
            self._entry_id,
            max(0, solar_kw),
            grid_kw,
            battery_kw,
            load_kw,
            buy,
            sell,
        )

        # BMS-reported power limits (W) — used to default force-mode power and
        # to cap the mobile app slider so users can't request more than the
        # battery can deliver.
        max_charge_w = attrs.get("battery_max_charge_power_w")
        max_discharge_w = attrs.get("battery_max_discharge_power_w")

        observed_at = dt_util.utcnow()
        observed_soc = _finite_float(attrs.get("battery_soc"))
        observed_power = _finite_float(attrs.get("battery_power_kw"))
        energy_data = {
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": attrs.get("battery_soc", 0),
            "battery_soh": attrs.get("battery_soh"),
            "battery_capacity_kwh": attrs.get("battery_capacity_kwh"),
            # Expose BMS limits in both W (raw) and kW (display-friendly)
            "battery_max_charge_power_w": max_charge_w,
            "battery_max_discharge_power_w": max_discharge_w,
            "battery_max_charge_power": (max_charge_w / 1000.0) if max_charge_w else None,
            "battery_max_discharge_power": (max_discharge_w / 1000.0) if max_discharge_w else None,
            "export_limit_percent": attrs.get("export_limit_percent"),
            "is_curtailed": is_curtailed,
            "work_mode_raw": attrs.get("work_mode_raw"),
            "data_source": source,
            "connection_type": self.connection_type,
            "supports_dispatch": self.supports_dispatch,
            "last_update": observed_at,
            "telemetry_observed_at": {
                "battery_level": observed_at if observed_soc is not None else None,
                "battery_power": observed_at if observed_power is not None else None,
            },
            "energy_summary": self._energy_acc.as_dict(),
        }

        _LOGGER.debug(
            "AlphaESS (%s): solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%.1f%%), "
            "load=%s kW, curtailed=%s",
            source,
            energy_data["solar_power"],
            energy_data["grid_power"],
            energy_data["battery_power"],
            energy_data["battery_level"],
            energy_data["load_power"],
            energy_data["is_curtailed"],
        )
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(energy_data)
        return energy_data

    async def set_backup_mode(self) -> bool:
        """IDLE hold — release dispatch but write zero-power dispatch if needed."""
        if not self.supports_dispatch or self._controller is None:
            return False
        async with self._controller:
            return await self._controller.set_standby_mode()

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore self-consumption after IDLE hold."""
        if not self.supports_dispatch or self._controller is None:
            return False
        async with self._controller:
            return await self._controller.restore_from_standby()

    # Safety floor when no BMS reading is available (e.g. first poll hasn't
    # completed). SMILE5 rated power, well inside every supported model's
    # BMS limit. The controller further clamps against 0x012C/0x012D.
    _DEFAULT_FORCE_POWER_W = 5000.0

    def _resolve_force_power_w(self, requested_w: float, direction: str) -> float:
        """Pick the force-mode power to actually write.

        - If the caller passed a positive value, use it (controller clamps to BMS max).
        - Otherwise, read the last BMS-reported max from self.data
          (battery_max_charge_power_w / battery_max_discharge_power_w).
        - If the BMS value isn't available yet, fall back to _DEFAULT_FORCE_POWER_W.

        Args:
            requested_w: Power from the caller (mobile app / service call).
            direction: "charge" or "discharge" — selects which BMS field to read.
        """
        if requested_w and requested_w > 0:
            return float(requested_w)

        field = (
            "battery_max_charge_power_w"
            if direction == "charge"
            else "battery_max_discharge_power_w"
        )
        bms_w = (self.data or {}).get(field)
        if bms_w and bms_w > 0:
            _LOGGER.info(
                "AlphaESS: caller passed power_w<=0, auto-defaulting to BMS %s max = %.0f W",
                direction, bms_w,
            )
            return float(bms_w)

        _LOGGER.warning(
            "AlphaESS: no BMS %s power reading available yet — using safety default %.0f W",
            direction, self._DEFAULT_FORCE_POWER_W,
        )
        return self._DEFAULT_FORCE_POWER_W

    async def force_charge(self, duration_min: int = 30, power_w: float = 0.0) -> bool:
        """Force-charge the battery via the Note29 dispatch block.

        Args:
            duration_min: Force-mode duration in minutes. Passed down to Para6
                as seconds — the inverter auto-stops when the timer elapses.
                HA also runs its own expiry timer as a belt-and-braces fallback.
            power_w: Charge power in watts (positive). 0 or negative falls back
                to the BMS-reported max charge power, then to a 5 kW safety
                default if the BMS reading isn't available yet.
        """
        if not self.supports_dispatch or self._controller is None:
            return False
        power_w = self._resolve_force_power_w(power_w, "charge")
        duration_seconds = max(60, int(duration_min) * 60)
        _LOGGER.info(
            "AlphaESS coordinator: force_charge(power_w=%.0f, duration=%dm/%ds)",
            power_w, duration_min, duration_seconds,
        )
        async with self._controller:
            return await self._controller.force_charge(
                power_kw=power_w / 1000.0,
                duration_seconds=duration_seconds,
            )

    async def force_discharge(self, duration_min: int = 30, power_w: float = 0.0) -> bool:
        """Force-discharge the battery via the Note29 dispatch block.

        Same fallback chain as force_charge — see its docstring.
        """
        if not self.supports_dispatch or self._controller is None:
            return False
        power_w = self._resolve_force_power_w(power_w, "discharge")
        duration_seconds = max(60, int(duration_min) * 60)
        _LOGGER.info(
            "AlphaESS coordinator: force_discharge(power_w=%.0f, duration=%dm/%ds)",
            power_w, duration_min, duration_seconds,
        )
        async with self._controller:
            return await self._controller.force_discharge(
                power_kw=power_w / 1000.0,
                duration_seconds=duration_seconds,
            )

    async def restore_normal(self) -> bool:
        """Release dispatch and restore export limit to normal."""
        if not self.supports_dispatch or self._controller is None:
            return False
        _LOGGER.info("AlphaESS coordinator: restore_normal")
        async with self._controller:
            return await self._controller.restore_normal()

    async def async_shutdown(self) -> None:
        """Release dispatch and disconnect on shutdown.

        AlphaESS has no auto-revert: if we leave 0722H=1, the battery stays
        locked in forced mode. We must release dispatch before dropping the
        connection (disconnect itself is intentionally pure — see the
        controller's disconnect() docstring for why).
        """
        if self._controller is not None:
            try:
                await self._controller.release_dispatch()
            except Exception as e:
                _LOGGER.warning("AlphaESS release_dispatch on shutdown failed: %s", e)
            await self._controller.disconnect()
        if self._cloud is not None:
            try:
                await self._cloud.close()
            except Exception:
                pass


def _normalize_alphaess_cloud_data(cloud_data: dict) -> dict:
    """Translate AlphaESS cloud getLastPowerData response to Modbus-shaped attrs.

    Cloud fields (per AlphaESS Open API):
      - ppv:   PV power (W, positive)
      - pgrid: grid power (W, + import)
      - pbat:  battery power (W) — cloud convention has been observed as
               + discharge / − charge (same as Modbus 0126H); kept without flip.
      - soc:   battery state of charge (%)
    """
    attrs: dict[str, Any] = {}
    if not isinstance(cloud_data, dict):
        return attrs

    ppv = cloud_data.get("ppv")
    if isinstance(ppv, (int, float)):
        attrs["pv_power_w"] = ppv
        attrs["pv_power_kw"] = round(ppv / 1000.0, 3)

    pgrid = cloud_data.get("pgrid")
    if isinstance(pgrid, (int, float)):
        attrs["grid_power_w"] = pgrid
        attrs["grid_power_kw"] = round(pgrid / 1000.0, 3)

    pbat = cloud_data.get("pbat")
    if isinstance(pbat, (int, float)):
        attrs["battery_power_w"] = pbat
        attrs["battery_power_kw"] = round(pbat / 1000.0, 3)

    soc = cloud_data.get("soc")
    if isinstance(soc, (int, float)):
        attrs["battery_soc"] = round(float(soc), 1)

    return attrs


class SungrowEnergyCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Sungrow SH-series battery system data via Modbus.

    Polls the Sungrow hybrid inverter via Modbus TCP to get real-time
    power data (solar, battery, grid, load), battery SOC/SOH, and control settings.
    """

    _TEMPORARY_DISCHARGE_CAP_MAX_KW = 0.1
    _OPTIMIZATION_MAX_DISCHARGE_W_KEY = "optimization_max_discharge_w"
    _BLOCKED_DISCHARGE_IMPORT_KW = 0.15
    _BLOCKED_DISCHARGE_LOAD_KW = 0.15
    _BLOCKED_DISCHARGE_GRID_LOAD_RATIO = 0.6
    _BLOCKED_DISCHARGE_BATTERY_KW = 0.1
    _BLOCKED_DISCHARGE_RESERVE_MARGIN = 2.0
    _EXPORT_CONTROL_STORAGE_VERSION = 1
    _AC_INVERTER_ENERGY_STORAGE_VERSION = 1
    _DAILY_ENERGY_BASELINE_STORAGE_VERSION = 1
    _ZERO_CAP_REJECTION_STORAGE_VERSION = 1
    _INVALID_U32_ENERGY_KWH = 0xFFFFFFFF * 0.1

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int = 502,
        slave_id: int = 1,
        entry_id: str = "",
        ac_inverter_source_id: str | None = None,
        telemetry_only: bool = False,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            host: IP address of Sungrow inverter
            port: Modbus TCP port (default: 502)
            slave_id: Modbus slave ID (default: 1)
            entry_id: Config entry ID for price lookups
        """
        from .inverters.sungrow_sh import SungrowSHController

        self.host = host
        self.port = port
        self.slave_id = slave_id
        self._entry_id = entry_id
        self._ac_inverter_source_id = ac_inverter_source_id
        self._telemetry_only = bool(telemetry_only)
        self._controller = SungrowSHController(host, port, slave_id)
        self._energy_acc = EnergyAccumulator(hass, "sungrow", entry_id)
        self._daily_energy_baseline_store = (
            Store(
                hass,
                self._DAILY_ENERGY_BASELINE_STORAGE_VERSION,
                f"{DOMAIN}.sungrow_daily_energy_baseline.{entry_id}",
            )
            if entry_id
            else None
        )
        self._daily_energy_baselines_restored = False
        self._daily_energy_baselines_dirty = False
        self._export_control_store = (
            Store(
                hass,
                self._EXPORT_CONTROL_STORAGE_VERSION,
                f"{DOMAIN}.sungrow_export_control.{entry_id}",
            )
            if entry_id
            else None
        )
        self._ac_inverter_energy_store = (
            Store(
                hass,
                self._AC_INVERTER_ENERGY_STORAGE_VERSION,
                f"{DOMAIN}.sungrow_ac_inverter_energy.{entry_id}",
            )
            if entry_id and ac_inverter_source_id
            else None
        )
        self._ac_inverter_daily_energy_restored = False
        self._ac_inverter_daily_energy_kwh: float | None = None
        self._ac_inverter_daily_energy_date: str | None = None
        # Sungrow/WiNet Modbus is sensitive to overlapping TCP operations.
        # Keep each coordinator poll or control command as one serialized
        # transaction so a refresh cannot close/reopen the shared client in the
        # middle of a force charge/discharge sequence.
        self._modbus_lock = asyncio.Lock()

        # Midnight baselines for computing daily import/export from total registers
        # Used when daily registers (13035/13044) read 0 (e.g. SH10RS + SBH)
        self._total_import_baseline: float | None = None
        self._total_export_baseline: float | None = None
        self._baseline_date: str | None = None  # ISO date string
        self._pre_control_charge_limit_kw: float | None = None
        self._pre_control_discharge_limit_kw: float | None = None
        self._zero_discharge_cap_rejected = False
        self._zero_charge_cap_rejected = False
        # Remember a demonstrated 0 W cap rejection across restarts so the
        # first hold after each restart does not repeat the rejected write.
        self._zero_cap_rejection_store = (
            Store(
                hass,
                self._ZERO_CAP_REJECTION_STORAGE_VERSION,
                f"{DOMAIN}.sungrow_zero_cap_rejection.{entry_id}",
            )
            if entry_id
            else None
        )
        self._zero_cap_rejections_loaded = False
        self._pre_control_export_limit_w: int | None = None
        self._pre_control_export_limit_captured = False
        # Which subsystem owns the captured export-limit baseline.  Solar
        # curtailment must survive an optimizer self-consumption/force-window
        # restore, otherwise the restore disables the limit mid-curtailment.
        self._export_limit_capture_source: str | None = None
        self._optimizer_restore_retry_pending = False
        self._persisted_export_control_recovery_pending = not self._telemetry_only

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_sungrow_energy",
            update_interval=UPDATE_INTERVAL_ENERGY,
        )

    def _native_control_allowed(self, operation: str) -> bool:
        """Return whether this connection may write Sungrow registers."""
        if not getattr(self, "_telemetry_only", False):
            return True
        _LOGGER.warning(
            "%s blocked: Sungrow iHomeManager forwarding is telemetry-only",
            operation,
        )
        return False

    def _monitoring_mode_active(self) -> bool:
        """Return whether this entry is configured for read-only monitoring."""
        if not getattr(self, "_entry_id", None):
            return False
        config_entries = getattr(getattr(self, "hass", None), "config_entries", None)
        get_entry = getattr(config_entries, "async_get_entry", None)
        if not callable(get_entry):
            return False
        entry = get_entry(self._entry_id)
        if entry is None:
            return False
        return bool(
            entry.options.get(
                CONF_MONITORING_MODE,
                entry.data.get(CONF_MONITORING_MODE, False),
            )
        )

    def startup_control_ready(self) -> bool:
        """Return True only after a complete, current Modbus snapshot."""
        data = getattr(self, "data", None)
        if (
            getattr(self, "last_update_success", False) is not True
            or not isinstance(data, dict)
            or data.get("telemetry_ready") is not True
        ):
            return False
        for key in (
            "solar_power",
            "grid_power",
            "battery_power",
            "load_power",
            "battery_level",
        ):
            value = data.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                return False
        return 0 <= float(data["battery_level"]) <= 100

    @property
    def pending_optimizer_export_restore(self) -> bool:
        """Return whether an optimizer-owned export limit still needs restoring.

        This is an ownership marker, not a telemetry inference.  It remains set
        after a failed or partial restore so the optimizer can retry the captured
        baseline and normal mode on a later self-consumption cycle, including
        Sungrow models that do not expose readable export-limit registers.

        A limit held by solar curtailment is not outstanding optimizer work:
        restore_normal deliberately keeps it until curtailment ends.
        """
        return bool(
            (
                getattr(self, "_pre_control_export_limit_captured", False)
                and not self.curtailment_export_limit_owned
            )
            or getattr(self, "_optimizer_restore_retry_pending", False)
        )

    @staticmethod
    def _valid_daily_total(value: Any) -> float | None:
        """Return a finite non-negative lifetime energy total."""
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if (
            not math.isfinite(parsed)
            or parsed < 0
            or parsed == SungrowEnergyCoordinator._INVALID_U32_ENERGY_KWH
        ):
            return None
        return parsed

    async def _async_restore_daily_energy_baselines(self) -> None:
        """Restore today's lifetime-counter baselines before the first poll."""
        if getattr(self, "_daily_energy_baselines_restored", False):
            return
        store = getattr(self, "_daily_energy_baseline_store", None)
        if store is None:
            self._daily_energy_baselines_restored = True
            return
        try:
            stored = await store.async_load()
        except Exception as exc:
            _LOGGER.debug(
                "Could not restore Sungrow daily energy baselines: %s",
                exc,
            )
            return
        self._daily_energy_baselines_restored = True
        today = dt_util.now().date().isoformat()
        if not isinstance(stored, dict) or stored.get("date") != today:
            return
        self._baseline_date = today
        self._total_import_baseline = self._valid_daily_total(
            stored.get("import_baseline_kwh")
        )
        self._total_export_baseline = self._valid_daily_total(
            stored.get("export_baseline_kwh")
        )

    async def _async_save_daily_energy_baselines(self) -> None:
        """Persist lifetime-counter baselines after initialization or rollover."""
        if not getattr(self, "_daily_energy_baselines_dirty", False):
            return
        store = getattr(self, "_daily_energy_baseline_store", None)
        if store is None:
            self._daily_energy_baselines_dirty = False
            return
        try:
            await store.async_save(
                {
                    "date": self._baseline_date,
                    "import_baseline_kwh": self._total_import_baseline,
                    "export_baseline_kwh": self._total_export_baseline,
                }
            )
        except Exception as exc:
            _LOGGER.debug(
                "Could not save Sungrow daily energy baselines: %s",
                exc,
            )
            return
        self._daily_energy_baselines_dirty = False

    def _update_total_baselines(self, data: dict) -> None:
        """Track midnight baselines for total import/export registers.

        Some Sungrow systems (e.g. SH10RS + SBH) have no working daily
        import/export registers — they permanently read 0.  We derive
        daily values from the total (lifetime) registers by subtracting a
        persisted baseline captured at midnight (or on the first read of the
        day). Persisting that baseline prevents a mid-day reload from treating
        the current lifetime counter as midnight and resetting daily energy.
        """
        if (
            getattr(self, "_daily_energy_baseline_store", None) is not None
            and not getattr(self, "_daily_energy_baselines_restored", False)
        ):
            # A transient Store load failure must not let this poll replace a
            # valid same-day baseline with the current lifetime counter.
            return
        today = dt_util.now().date().isoformat()
        total_import = self._valid_daily_total(data.get("total_import"))
        total_export = self._valid_daily_total(data.get("total_export"))
        changed = False

        if self._baseline_date != today:
            # New day — discard yesterday's baselines before initializing each
            # available lifetime counter independently.
            self._total_import_baseline = None
            self._total_export_baseline = None
            self._baseline_date = today
            changed = True

        if self._total_import_baseline is None and total_import is not None:
            self._total_import_baseline = total_import
            changed = True
        if self._total_export_baseline is None and total_export is not None:
            self._total_export_baseline = total_export
            changed = True

        if changed:
            self._daily_energy_baselines_dirty = True
            _LOGGER.info(
                "Sungrow daily baseline reset: import=%.1f export=%.1f kWh (total)",
                self._total_import_baseline or 0, self._total_export_baseline or 0,
            )

    def _build_energy_summary(self, data: dict) -> dict:
        """Build energy summary using Sungrow register-based daily values.

        The inverter tracks daily energy counters in hardware, which are more
        reliable than the software accumulator (immune to transient bad reads
        from firmware that returns garbage for S32 power registers).

        Falls back to the accumulator for any values the registers don't provide
        (e.g. cost tracking).
        """
        summary = self._energy_acc.as_dict()

        # Override kWh counters with register-based values when available.
        # Some Sungrow systems have no external energy meter paired, so the
        # daily import/export registers (13035/13044) permanently read 0.
        # Detect this by checking whether the register reads 0 while the
        # software accumulator has already recorded energy — if so, try
        # deriving daily values from the total (lifetime) registers.
        daily_pv = data.get("daily_pv_generation")
        ac_inverter_daily_pv = data.get("ac_inverter_daily_pv_generation")
        site_daily_pv = daily_pv
        if daily_pv is not None and ac_inverter_daily_pv is not None:
            site_daily_pv = round(
                max(0.0, float(daily_pv))
                + max(0.0, float(ac_inverter_daily_pv)),
                2,
            )
        daily_import = data.get("daily_import")
        daily_export = data.get("daily_export")
        daily_discharge = data.get("daily_battery_discharge")
        daily_charge = data.get("daily_battery_charge")

        # Update midnight baselines for total register delta method
        self._update_total_baselines(data)

        if site_daily_pv is not None:
            summary["pv_today_kwh"] = site_daily_pv
        else:
            # No daily PV register (e.g. FoxESS) — use energy accumulator
            summary["pv_today_kwh"] = self._energy_acc.solar_kwh
        # For import/export: prefer daily register → total delta → accumulator
        import_source = "power_accumulator"
        export_source = "power_accumulator"
        if daily_import is not None and daily_import > 0:
            summary["grid_import_today_kwh"] = daily_import
            import_source = "sungrow_daily_register"
        else:
            # Daily register missing or 0 — derive from total register delta
            total_import = self._valid_daily_total(data.get("total_import"))
            if total_import is not None and self._total_import_baseline is not None:
                derived = round(total_import - self._total_import_baseline, 2)
                if derived >= 0:
                    summary["grid_import_today_kwh"] = derived
                    import_source = "sungrow_lifetime_delta"
            # else: keep accumulator value (already in summary)

        if daily_export is not None and daily_export > 0:
            summary["grid_export_today_kwh"] = daily_export
            export_source = "sungrow_daily_register"
        else:
            # Daily register missing or 0 — derive from total register delta
            total_export = self._valid_daily_total(data.get("total_export"))
            if total_export is not None and self._total_export_baseline is not None:
                derived = round(total_export - self._total_export_baseline, 2)
                if derived >= 0:
                    summary["grid_export_today_kwh"] = derived
                    export_source = "sungrow_lifetime_delta"
            # else: keep accumulator value (already in summary)
        if daily_discharge is not None:
            summary["discharge_today_kwh"] = daily_discharge
        if daily_charge is not None:
            summary["charge_today_kwh"] = daily_charge

        # Use the final (possibly corrected) import/export values for load calc
        final_import = summary.get("grid_import_today_kwh", 0)
        final_export = summary.get("grid_export_today_kwh", 0)
        summary["grid_import_today_source"] = import_source
        summary["grid_export_today_source"] = export_source

        # A trusted hardware total can expose current-day energy the sampled
        # accumulator never observed.  The daily register cross-check below
        # already fails those costs closed; retain that same known gap in the
        # accumulator's MTD coverage denominator so the Month average cannot
        # become a false complete value (and so a restart/rollover preserves
        # the evidence).  Test doubles and non-Sungrow accumulators may not
        # provide this optional reconciliation hook.
        reconcile_hardware_coverage = getattr(
            self._energy_acc,
            "reconcile_hardware_daily_coverage",
            None,
        )
        if callable(reconcile_hardware_coverage):
            reconcile_hardware_coverage(
                final_import if import_source != "power_accumulator" else None,
                final_export if export_source != "power_accumulator" else None,
            )
            reconciled_summary = self._energy_acc.as_dict()
            for key in (
                "mtd_import_cost",
                "mtd_export_earnings",
                "mtd_load_kwh",
                "avg_cost_per_kwh_mtd",
            ):
                summary[key] = reconciled_summary[key]

        # Grid costs are accumulated from priced power samples.  Do not pair a
        # partial accumulator value with a full-day Sungrow hardware counter:
        # that can present an exact $0.00 beside substantial exported energy
        # after an incomplete EV-load snapshot or a mid-day startup.
        #
        # Only *under*-coverage means the accumulator missed priced intervals.
        # Priced energy at or above the hardware counter means every metered
        # kWh carried a price; the residual is ordinary disagreement between
        # integrated power samples and the inverter's own daily register, and
        # on a small counter it easily exceeds the 0.05 kWh absolute floor.
        # Treating that as a coverage gap suppressed the cost totals — and the
        # average-price sensors derived from them — for the whole day.
        #
        # This re-check runs against the hardware register and can only ever
        # downgrade a value to None.  It shares EnergyAccumulator's predicate
        # so it cannot be stricter than the gate that produced the value.
        _priced_coverage_is_partial = EnergyAccumulator._priced_coverage_is_partial

        import_covered = summary.get("import_cost_covered_kwh")
        if import_covered is not None and _priced_coverage_is_partial(
            import_covered,
            final_import,
        ):
            summary["import_cost_today"] = None
            summary["import_cost_coverage"] = "partial"
        export_covered = summary.get("export_earnings_covered_kwh")
        if export_covered is not None and _priced_coverage_is_partial(
            export_covered,
            final_export,
        ):
            summary["export_earnings_today"] = None
            summary["export_earnings_coverage"] = "partial"

        # Calculate daily load from energy balance (no register for this)
        if all(
            v is not None
            for v in (site_daily_pv, daily_discharge, daily_charge)
        ):
            summary["load_today_kwh"] = round(max(0,
                site_daily_pv + final_import + (daily_discharge or 0)
                - final_export - (daily_charge or 0)
            ), 2)

        # Recompute daily avg using possibly-overridden load from hardware registers
        load_kwh = summary.get("load_today_kwh", 0.0) or 0.0
        import_cost = summary.get("import_cost_today")
        export_earn = summary.get("export_earnings_today")
        summary["net_cost_today"] = (
            round(import_cost - export_earn + summary.get("daily_supply_charge", 0.0), 4)
            if import_cost is not None and export_earn is not None else None
        )
        if load_kwh > 0 and import_cost is not None and export_earn is not None:
            summary["avg_cost_per_kwh_today"] = round(summary["net_cost_today"] / load_kwh, 4)
        else:
            summary["avg_cost_per_kwh_today"] = None

        return summary

    async def _async_restore_ac_inverter_daily_energy(self) -> None:
        """Restore today's separate Sungrow generation before first refresh."""
        if self._ac_inverter_daily_energy_restored:
            return
        self._ac_inverter_daily_energy_restored = True
        store = self._ac_inverter_energy_store
        if store is None:
            return
        try:
            payload = await store.async_load()
        except Exception as exc:
            _LOGGER.debug(
                "Could not restore separate Sungrow daily generation: %s", exc
            )
            return
        if not isinstance(payload, dict):
            return
        today = dt_util.now().date().isoformat()
        if (
            payload.get("date") != today
            or payload.get("source_id") != self._ac_inverter_source_id
        ):
            return
        try:
            value = float(payload.get("daily_pv_generation"))
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        self._ac_inverter_daily_energy_kwh = max(0.0, value)
        self._ac_inverter_daily_energy_date = today

    async def _async_resolve_ac_inverter_daily_energy(
        self, current_value: float | None
    ) -> float | None:
        """Return today's current or persisted separate Sungrow generation."""
        today = dt_util.now().date().isoformat()
        if current_value is None:
            if self._ac_inverter_daily_energy_date == today:
                return self._ac_inverter_daily_energy_kwh
            return None

        value = max(0.0, float(current_value))
        if (
            self._ac_inverter_daily_energy_date == today
            and self._ac_inverter_daily_energy_kwh is not None
        ):
            value = max(value, self._ac_inverter_daily_energy_kwh)
        changed = (
            self._ac_inverter_daily_energy_date != today
            or self._ac_inverter_daily_energy_kwh != value
        )
        self._ac_inverter_daily_energy_kwh = value
        self._ac_inverter_daily_energy_date = today
        if changed and self._ac_inverter_energy_store is not None:
            try:
                await self._ac_inverter_energy_store.async_save(
                    {
                        "source_id": self._ac_inverter_source_id,
                        "date": today,
                        "daily_pv_generation": value,
                    }
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Could not persist separate Sungrow daily generation: %s",
                    exc,
                )
        return value

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Sungrow system via Modbus."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()
        await self._async_restore_daily_energy_baselines()
        await self._async_restore_ac_inverter_daily_energy()
        try:
            async with self._modbus_lock:
                data = await self._controller.get_battery_data()

            # If Modbus returned no battery data, keep previous readings
            # rather than reporting SOC=0% which causes the optimizer to
            # incorrectly schedule IDLE (thinking the battery is empty).
            if "battery_soc" not in data:
                if self.data:
                    _LOGGER.warning(
                        "Sungrow Modbus returned no battery data — keeping previous readings"
                    )
                    stale_data = dict(self.data)
                    stale_data["telemetry_ready"] = False
                    if getattr(self, "_additional_solar_enabled", False) is True:
                        return self._energy_acc.invalidate_site_solar(stale_data)
                    return stale_data
                raise UpdateFailed("Sungrow Modbus connection failed — no data available")

            recovery_failed = False
            if getattr(
                self,
                "_persisted_export_control_recovery_pending",
                False,
            ):
                if self._monitoring_mode_active():
                    _LOGGER.info(
                        "Sungrow interrupted export-control recovery is deferred "
                        "while Monitoring Mode is active"
                    )
                else:
                    export_control_restored = (
                        await self.async_restore_persisted_export_control()
                    )
                    self._persisted_export_control_recovery_pending = (
                        not export_control_restored
                    )
                    if export_control_restored:
                        async with self._modbus_lock:
                            data = await self._controller.get_battery_data()
                        if "battery_soc" not in data:
                            if self.data:
                                _LOGGER.warning(
                                    "Sungrow Modbus returned no battery data after "
                                    "export-control recovery — keeping previous readings"
                                )
                                stale_data = dict(self.data)
                                stale_data["telemetry_ready"] = False
                                if getattr(self, "_additional_solar_enabled", False) is True:
                                    return self._energy_acc.invalidate_site_solar(stale_data)
                                return stale_data
                            raise UpdateFailed(
                                "Sungrow Modbus connection failed after export-control "
                                "recovery — no data available"
                            )
                    else:
                        recovery_failed = True

            # Map Sungrow data to standard format
            battery_power_w = data.get("battery_power", 0)  # Signed: positive = discharging
            export_power_w = data.get("export_power", 0)  # Signed: positive = exporting
            meter_power_w = data.get("meter_power")  # Signed: positive = importing, negative = exporting
            load_power_w = data.get("load_power")
            pv_power_w = data.get("pv_power")  # Direct PV DC power from register 5017-5018

            # Convert to kW for consistency with other coordinators
            battery_kw = battery_power_w / 1000
            if meter_power_w is not None:
                grid_kw = meter_power_w / 1000
            else:
                grid_kw = -export_power_w / 1000  # Invert: positive = importing, negative = exporting
            load_kw = (load_power_w or 0) / 1000

            # Use direct hybrid PV reading if available; otherwise calculate
            # site-total solar from the energy balance.
            has_direct_hybrid_pv = pv_power_w is not None
            if has_direct_hybrid_pv:
                solar_kw = max(0, pv_power_w / 1000)
                # Derive load from energy balance: Load = Solar + Grid_Import + Battery_Discharge
                # (more reliable than the load register on some firmware)
                calc_load_kw = max(0.0, solar_kw + grid_kw + battery_kw)
                no_pv_load_kw = max(0.0, grid_kw + battery_kw)
                pv_tracks_battery_discharge = (
                    _is_night_for_solar_telemetry(self.hass)
                    and solar_kw > 0.05
                    and battery_kw > 0.05
                    and abs(solar_kw - battery_kw) <= max(0.1, battery_kw * 0.1)
                )
                if pv_tracks_battery_discharge:
                    aliased_solar_kw = solar_kw
                    _LOGGER.debug(
                        "Sungrow SH PV register appears to be reporting battery discharge power "
                        "at night (pv=%.2fkW battery=%.2fkW grid=%.2fkW load=%.2fkW); "
                        "using zero solar and inferred home load %.2fkW",
                        solar_kw,
                        battery_kw,
                        grid_kw,
                        load_kw,
                        no_pv_load_kw,
                    )
                    solar_kw = 0.0
                    inflated_load_floor = no_pv_load_kw + max(
                        0.1, aliased_solar_kw * 0.5
                    )
                    if (
                        load_power_w is None
                        or load_kw <= 0.01
                        or load_kw > inflated_load_floor
                    ):
                        load_kw = no_pv_load_kw
                    calc_load_kw = no_pv_load_kw
                if abs(load_kw) > 100:
                    # Load register is garbage, use calculated value
                    load_kw = calc_load_kw
                elif load_power_w is None or (load_kw <= 0.01 and calc_load_kw > 0.05):
                    # Some Sungrow firmware reports the load register as 0 W
                    # while PV/grid/battery registers still describe real load.
                    load_kw = calc_load_kw
            else:
                # Fallback: estimate solar from energy balance
                solar_kw = max(0, load_kw - grid_kw - battery_kw)

            battery_inverter_solar_kw = solar_kw
            ac_inverter_kw = (
                _configured_ac_inverter_power_kw(
                    self.hass,
                    self._entry_id,
                    self._ac_inverter_source_id,
                )
                if self._ac_inverter_source_id
                else 0.0
            )
            if has_direct_hybrid_pv:
                site_solar_kw = battery_inverter_solar_kw + ac_inverter_kw
            else:
                # The fallback uses site load, site grid and battery power, so
                # it already includes separately coupled solar.
                site_solar_kw = solar_kw
                battery_inverter_solar_kw = max(
                    0.0, site_solar_kw - ac_inverter_kw
                )
            if has_direct_hybrid_pv and ac_inverter_kw > 0:
                combined_load_kw = max(
                    0.0, site_solar_kw + grid_kw + battery_kw
                )
                if combined_load_kw > load_kw:
                    load_kw = combined_load_kw

            if getattr(self, "_additional_solar_enabled", False) is True:
                site_solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                    self._energy_acc, site_solar_kw, grid_kw, battery_kw, load_kw,
                    already_included=not has_direct_hybrid_pv or bool(self._ac_inverter_source_id),
                    primary_valid=_finite_float(pv_power_w) is not None,
                )
            # Accumulate daily energy from power readings (with cost tracking)
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0, site_solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )
            current_ac_inverter_daily_pv = (
                _configured_ac_inverter_daily_energy_kwh(
                    self.hass,
                    self._entry_id,
                    self._ac_inverter_source_id,
                )
                if self._ac_inverter_source_id
                else None
            )
            ac_inverter_daily_pv = (
                await self._async_resolve_ac_inverter_daily_energy(
                    current_ac_inverter_daily_pv
                )
            )
            if ac_inverter_daily_pv is not None:
                data["ac_inverter_daily_pv_generation"] = ac_inverter_daily_pv

            # Sanity-check SOC — 0xFFFF (6553.5%) means Modbus returned invalid data
            raw_soc = data.get("battery_soc", 0)
            if raw_soc > 100:
                _LOGGER.warning(
                    "Sungrow returned invalid SOC=%.1f%% (possible Modbus conflict). "
                    "Check for other integrations using port 502.",
                    raw_soc,
                )
                raw_soc = 0

            energy_data = {
                "telemetry_ready": True,
                "solar_power": max(0, site_solar_kw),  # kW, total configured site solar
                "battery_inverter_solar_power": max(
                    0, battery_inverter_solar_kw
                ),
                "grid_power": grid_kw,  # kW, positive = importing, negative = exporting
                "battery_power": battery_kw,  # kW, positive = discharging, negative = charging
                "load_power": load_kw,  # kW
                "battery_level": raw_soc,  # %
                "last_update": dt_util.utcnow(),
                "control_available": not getattr(self, "_telemetry_only", False),
                "telemetry_source": (
                    "sungrow_ihomemanager"
                    if getattr(self, "_telemetry_only", False)
                    else "sungrow_direct"
                ),
                # Sungrow-specific data
                "battery_soh": data.get("battery_soh"),  # % State of Health
                "battery_voltage": data.get("battery_voltage"),
                "battery_current": data.get("battery_current"),
                "battery_temp": data.get("battery_temp"),
                "inverter_temperature": data.get("inverter_temperature"),
                "ems_mode": data.get("ems_mode"),
                "ems_mode_name": data.get("ems_mode_name"),
                "charge_cmd": data.get("charge_cmd"),
                "min_soc": data.get("min_soc"),
                "max_soc": data.get("max_soc"),
                "backup_reserve": data.get("backup_reserve"),
                "charge_rate_limit_kw": data.get("charge_rate_limit_kw"),
                "charge_rate_limit_source": data.get("charge_rate_limit_source"),
                "discharge_rate_limit_kw": data.get("discharge_rate_limit_kw"),
                "rate_limit_writable": data.get("rate_limit_writable"),
                "bms_max_discharge_current_a": data.get(
                    "bms_max_discharge_current_a"
                ),
                "discharge_rate_limit_source": data.get(
                    "discharge_rate_limit_source"
                ),
                "export_limit_w": data.get("export_limit_w"),
                "export_limit_enabled": data.get("export_limit_enabled"),
                "meter_power": meter_power_w,
                "ac_inverter_solar_power": ac_inverter_kw,
                # Aliases for the mobile force-mode picker's Max chip.
                # The *_rate_limit_kw values already reflect BMS-reported
                # current × voltage, so reuse them rather than duplicate.
                "battery_max_charge_power": data.get("charge_rate_limit_kw"),
                "battery_max_discharge_power": data.get("discharge_rate_limit_kw"),
                "battery_max_charge_power_w": (
                    int(data["charge_rate_limit_kw"] * 1000)
                    if data.get("charge_rate_limit_kw") else None
                ),
                "battery_max_discharge_power_w": (
                    int(data["discharge_rate_limit_kw"] * 1000)
                    if data.get("discharge_rate_limit_kw") else None
                ),
                "energy_summary": self._build_energy_summary(data),
            }
            await self._async_save_daily_energy_baselines()

            if recovery_failed:
                energy_data["telemetry_ready"] = False
                _LOGGER.warning(
                    "Sungrow interrupted export control could not be fully "
                    "restored; telemetry will remain control-blocked for retry"
                )

            es = energy_data["energy_summary"]
            _LOGGER.debug(
                "Sungrow data: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%.0f%%), load=%s kW | "
                "daily: pv=%.2f import=%.2f export=%.2f charge=%.2f discharge=%.2f load=%s kWh",
                energy_data["solar_power"],
                energy_data["grid_power"],
                energy_data["battery_power"],
                energy_data["battery_level"],
                energy_data["load_power"],
                es.get("pv_today_kwh", 0),
                es.get("grid_import_today_kwh", 0),
                es.get("grid_export_today_kwh", 0),
                es.get("charge_today_kwh", 0),
                es.get("discharge_today_kwh", 0),
                es.get("load_today_kwh", 0),
            )

            if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
                return self._energy_acc.publish_site_solar(energy_data)
            return energy_data

        except Exception as err:
            raise UpdateFailed(f"Error fetching Sungrow energy data: {err}") from err

    # Battery control methods - delegate to controller
    async def force_charge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Set Sungrow to forced charge mode.

        Args:
            duration_minutes: Duration in minutes (not used by Sungrow - charge until manually stopped)
            power_w: Target forced charge power in watts.

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow force charge"):
            return False
        async with self._modbus_lock, self._controller:
            target_power_w = power_w if power_w > 0 else 5000
            await self._release_stale_charge_hold_for_force_charge(target_power_w)
            return await self._controller.force_charge(power_w=target_power_w)

    async def _release_stale_charge_hold_for_force_charge(
        self, target_power_w: float
    ) -> None:
        """Lift a leftover 10 W/0 W charge hold before a forced charge.

        A solar-export or IDLE hold whose restore value was lost (restart or
        update) leaves Sungrow's max charge power (33046) at the hold value,
        which silently caps every later forced charge at ~0 W (ticket #364).
        A forced charge is an explicit request to charge, so it lifts the cap
        to the configured optimiser max charge, or to the commanded power.
        """
        reader = getattr(self._controller, "get_configured_charge_limit_kw", None)
        if not callable(reader):
            return
        try:
            current_kw = await reader()
        except Exception as err:
            _LOGGER.debug("Could not read Sungrow charge cap before force charge: %s", err)
            return
        if current_kw is None or current_kw > SUNGROW_CHARGE_HOLD_MAX_KW + 1e-9:
            return
        restore_kw = getattr(self, "_pre_control_charge_limit_kw", None)
        if restore_kw is None or restore_kw <= SUNGROW_CHARGE_HOLD_MAX_KW:
            restore_kw = self._configured_optimization_charge_limit_kw()
        if restore_kw is None or restore_kw <= SUNGROW_CHARGE_HOLD_MAX_KW:
            restore_kw = round(float(target_power_w) / 1000.0, 2)
        _LOGGER.warning(
            "Sungrow max charge power is %.2f kW (a leftover charge hold), which "
            "blocks forced charging; restoring it to %.2f kW",
            current_kw,
            restore_kw,
        )
        if await self._controller.set_charge_rate_limit(restore_kw):
            self._pre_control_charge_limit_kw = None
        else:
            _LOGGER.warning(
                "Could not lift the Sungrow %.2f kW charge cap before force charge",
                current_kw,
            )

    def _configured_optimization_charge_limit_kw(self) -> float | None:
        """Return configured optimiser max charge limit, if available."""
        hass = getattr(self, "hass", None)
        entry_id = getattr(self, "_entry_id", None)
        if not hass or not entry_id:
            return None
        try:
            entry = hass.config_entries.async_get_entry(entry_id)
        except Exception:
            return None
        if not entry:
            return None
        value = entry.options.get(
            "optimization_max_charge_w", entry.data.get("optimization_max_charge_w")
        )
        try:
            watts = float(value)
        except (TypeError, ValueError):
            return None
        return watts / 1000.0 if math.isfinite(watts) and watts > 0 else None

    async def force_discharge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Set Sungrow to forced discharge mode.

        Args:
            duration_minutes: Duration in minutes (not used by Sungrow - discharge until manually stopped)
            power_w: Target forced discharge power in watts.

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow force discharge"):
            return False
        async with self._modbus_lock, self._controller:
            target_power_w = power_w if power_w > 0 else 5000
            return await self._controller.force_discharge(power_w=target_power_w)

    async def force_grid_export(
        self,
        duration_minutes: int = 30,
        export_limit_w: float = 0,
    ) -> bool:
        """Force battery discharge while limiting grid export separately.

        Spread-export wants a target grid export rate, not a lower inverter
        discharge ceiling. Keep the battery discharge cap at the normal inverter
        limit so home load spikes can still be served by the battery, and use
        Sungrow's export-limit register to constrain export to grid.
        """
        if not self._native_control_allowed("Sungrow force grid export"):
            return False
        async with self._modbus_lock, self._controller:
            target_export_w = max(0, int(round(export_limit_w or 0)))

            await self._capture_export_limit_for_restore()
            await self._capture_discharge_limit_for_restore()

            normal_limit_kw = await self._resolve_normal_discharge_limit_kw()
            if normal_limit_kw is None or normal_limit_kw <= 0:
                normal_limit_kw = max(target_export_w / 1000.0, 5.0)
            configured_limit_kw = self._configured_optimization_discharge_limit_kw()
            if (
                configured_limit_kw is not None
                and configured_limit_kw > 0
                and normal_limit_kw > configured_limit_kw
            ):
                _LOGGER.info(
                    "Sungrow spread export: clamping discharge headroom from %.2fkW "
                    "to configured max %.2fkW",
                    normal_limit_kw,
                    configured_limit_kw,
                )
                normal_limit_kw = configured_limit_kw

            if not await self._persist_export_control_state(target_export_w):
                return False
            # This write replaces any curtailment limit, so the following
            # restore must not preserve the export target as curtailment.
            self._export_limit_capture_source = "force_grid_export"

            forced_power_w = int(round(normal_limit_kw * 1000))
            limit_changed = False
            export_limit_changed = False
            force_discharge_attempted = False
            try:
                if getattr(self._controller, "rate_limit_writable", None) is False:
                    self._pre_control_discharge_limit_kw = None
                    _LOGGER.debug(
                        "Sungrow spread export: discharge limit register already known "
                        "not writable; continuing with grid export limit only"
                    )
                else:
                    limit_changed = await self._controller.set_discharge_rate_limit(normal_limit_kw)
                    if not limit_changed:
                        if getattr(self._controller, "rate_limit_writable", None) is False:
                            self._pre_control_discharge_limit_kw = None
                            _LOGGER.warning(
                                "Sungrow spread export: discharge limit register is not writable; "
                                "continuing with grid export limit only"
                            )
                        else:
                            _LOGGER.warning(
                                "Sungrow spread export: failed to set discharge limit to %.2fkW",
                                normal_limit_kw,
                            )
                            await self._rollback_force_grid_export(
                                restore_discharge_limit=False,
                                restore_controller_mode=False,
                            )
                            return False

                export_limit_changed = await self._controller.set_export_limit(target_export_w)
                if not export_limit_changed:
                    _LOGGER.warning(
                        "Sungrow spread export: failed to set grid export limit to %dW",
                        target_export_w,
                    )
                    await self._rollback_force_grid_export(
                        restore_discharge_limit=limit_changed,
                        restore_controller_mode=False,
                    )
                    return False

                force_discharge_attempted = True
                result = await self._controller.force_discharge(power_w=forced_power_w)
            except Exception:
                await self._rollback_force_grid_export(
                    restore_discharge_limit=limit_changed,
                    restore_controller_mode=force_discharge_attempted,
                )
                raise

            if not result:
                await self._rollback_force_grid_export(
                    restore_discharge_limit=limit_changed,
                    restore_controller_mode=force_discharge_attempted,
                )

            return result

    async def _rollback_force_grid_export(
        self,
        *,
        restore_discharge_limit: bool,
        restore_controller_mode: bool,
    ) -> bool:
        """Rollback force-export writes without consuming partial ownership.

        This helper is called inside ``force_grid_export``'s Modbus/controller
        context, so it must not acquire either lock itself. Persisted export
        ownership is cleared only after normal mode and every control changed
        by this attempt have been restored.
        """
        controller_mode_ok = True
        if restore_controller_mode:
            try:
                controller_mode_ok = bool(await self._controller.restore_normal())
            except Exception as err:
                _LOGGER.warning(
                    "Sungrow force-export rollback could not restore normal mode: %s",
                    err,
                )
                controller_mode_ok = False

        export_limit_ok = await self._restore_captured_export_limit(
            clear_persisted=False
        )
        if restore_discharge_limit:
            discharge_limit_ok = await self._restore_captured_discharge_limit()
        else:
            # The discharge write never succeeded, so its captured baseline is
            # not an outstanding hardware restore.
            self._pre_control_discharge_limit_kw = None
            discharge_limit_ok = True

        rollback_ok = bool(
            controller_mode_ok and export_limit_ok and discharge_limit_ok
        )
        if rollback_ok:
            persisted_ok = await self._clear_persisted_export_control_state()
            rollback_ok = bool(rollback_ok and persisted_ok)
            if persisted_ok:
                self._pre_control_export_limit_w = None
                self._pre_control_export_limit_captured = False
                self._export_limit_capture_source = None
                self._optimizer_restore_retry_pending = False
        else:
            self._optimizer_restore_retry_pending = True
        return rollback_ok

    async def restore_normal(self) -> bool:
        """Restore Sungrow to self-consumption mode.

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow restore normal"):
            return False
        async with self._modbus_lock, self._controller:
            # Solar curtailment owns its own export-limit lifecycle.  Restoring
            # (i.e. disabling) that limit here left the site exporting at a
            # negative feed-in price while the curtailment state still read
            # "curtailed", which then latched because the handler saw no work
            # to do and the price-recovery restore had no ownership record.
            curtailment_owned = self.curtailment_export_limit_owned
            optimizer_restore_owned = bool(
                not curtailment_owned
                and (
                    getattr(self, "_pre_control_export_limit_captured", False)
                    or getattr(self, "_optimizer_restore_retry_pending", False)
                )
            )
            normal_ok = await self._controller.restore_normal()
            if curtailment_owned:
                _LOGGER.info(
                    "Sungrow restore normal preserving the active curtailment "
                    "export limit"
                )
                export_limit_ok = True
            else:
                export_limit_ok = await self._restore_captured_export_limit(
                    clear_persisted=False
                )
            charge_limit_ok = await self._restore_captured_charge_limit()
            limit_ok = await self._restore_captured_discharge_limit()
            restore_ok = bool(
                normal_ok and export_limit_ok and charge_limit_ok and limit_ok
            )
            if restore_ok and optimizer_restore_owned:
                persisted_ok = await self._clear_persisted_export_control_state()
                restore_ok = bool(restore_ok and persisted_ok)
                if persisted_ok:
                    self._pre_control_export_limit_w = None
                    self._pre_control_export_limit_captured = False
            if optimizer_restore_owned:
                self._optimizer_restore_retry_pending = not restore_ok
            return restore_ok

    async def set_max_soc(self, percent: int) -> bool:
        """Set maximum battery SOC percentage.

        Args:
            percent: Maximum SOC percentage (0-100)

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow set maximum SOC"):
            return False
        async with self._modbus_lock, self._controller:
            return await self._controller.set_max_soc(percent)

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set backup reserve percentage.

        Args:
            percent: Backup reserve SOC percentage (0-100)

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow set backup reserve"):
            return False
        async with self._modbus_lock, self._controller:
            return await self._controller.set_backup_reserve(percent)

    async def set_backup_mode(self) -> bool:
        """Block Sungrow discharge for IDLE while still allowing battery charge."""
        if not self._native_control_allowed("Sungrow set backup mode"):
            return False
        async with self._modbus_lock, self._controller:
            await self._capture_discharge_limit_for_restore()
            return await self._apply_near_zero_discharge_cap()

    async def set_no_discharge_mode(self) -> bool:
        """Block Sungrow battery discharge while still allowing battery charge."""
        if not self._native_control_allowed("Sungrow set no-discharge mode"):
            return False
        async with self._modbus_lock, self._controller:
            await self._capture_discharge_limit_for_restore()
            return await self._apply_near_zero_discharge_cap()

    async def _apply_near_zero_discharge_cap(self) -> bool:
        """Block Sungrow discharge with the lowest cap the firmware accepts.

        Some Sungrow firmware rejects a 0 W max-discharge write but accepts its
        10 W minimum. Holds are re-applied every optimiser cycle, so remember a
        demonstrated zero rejection instead of repeating the rejected write.
        """
        await self._ensure_zero_cap_rejections_loaded()
        if not getattr(self, "_zero_discharge_cap_rejected", False):
            if await self._controller.set_discharge_rate_limit(0):
                return True
            limit_ok = await self._controller.set_discharge_rate_limit(0.01)
            if limit_ok:
                self._zero_discharge_cap_rejected = True
                _LOGGER.info(
                    "Sungrow rejected a 0 W discharge cap but accepted 10 W; "
                    "later discharge holds will use 10 W directly"
                )
                await self._persist_zero_cap_rejections()
            return bool(limit_ok)
        return bool(await self._controller.set_discharge_rate_limit(0.01))

    def _zero_cap_rejection_device_key(self) -> str:
        return (
            f"{getattr(self, 'host', '')}:{getattr(self, 'port', '')}:"
            f"{getattr(self, 'slave_id', '')}"
        )

    async def _ensure_zero_cap_rejections_loaded(self) -> None:
        """Load 0 W cap rejections demonstrated before the last restart."""
        if getattr(self, "_zero_cap_rejections_loaded", False):
            return
        self._zero_cap_rejections_loaded = True
        store = getattr(self, "_zero_cap_rejection_store", None)
        if store is None:
            return
        try:
            state = await store.async_load()
        except Exception as err:
            _LOGGER.warning(
                "Could not load remembered Sungrow 0 W cap rejections: %s", err
            )
            return
        # Ignore a record saved for a different inverter address.
        if (
            not isinstance(state, dict)
            or state.get("device") != self._zero_cap_rejection_device_key()
        ):
            return
        if state.get("discharge") is True:
            self._zero_discharge_cap_rejected = True
        if state.get("charge") is True:
            self._zero_charge_cap_rejected = True

    async def _persist_zero_cap_rejections(self) -> None:
        """Save demonstrated 0 W cap rejections so a restart reuses 10 W."""
        store = getattr(self, "_zero_cap_rejection_store", None)
        if store is None:
            return
        try:
            await store.async_save(
                {
                    "device": self._zero_cap_rejection_device_key(),
                    "discharge": bool(
                        getattr(self, "_zero_discharge_cap_rejected", False)
                    ),
                    "charge": bool(getattr(self, "_zero_charge_cap_rejected", False)),
                }
            )
        except Exception as err:
            _LOGGER.warning(
                "Could not save remembered Sungrow 0 W cap rejection: %s", err
            )

    async def restore_no_discharge_mode(self) -> bool:
        """Restore Sungrow from scheduled EV no-discharge preserve mode."""
        if not self._native_control_allowed("Sungrow restore no-discharge mode"):
            return False
        async with self._modbus_lock, self._controller:
            normal_ok = await self._controller.restore_normal()
            limit_ok = await self._restore_captured_discharge_limit()
            return bool(normal_ok and limit_ok)

    async def _capture_discharge_limit_for_restore(self) -> None:
        """Save the normal Sungrow discharge limit before a temporary cap."""
        if getattr(self, "_pre_control_discharge_limit_kw", None) is not None:
            return

        try:
            current_limit_kw = await self._resolve_normal_discharge_limit_kw()
            if current_limit_kw is not None:
                self._pre_control_discharge_limit_kw = current_limit_kw
        except Exception as err:
            _LOGGER.debug(
                "Could not capture Sungrow discharge limit before temporary cap: %s",
                err,
            )

    async def _capture_export_limit_for_restore(self) -> None:
        """Save the current Sungrow export limit before a temporary target."""
        if getattr(self, "_pre_control_export_limit_captured", False):
            return

        export_limit_w: int | None = None
        export_limit_enabled: bool | None = None

        coord_data = getattr(self, "data", None) or {}
        if "export_limit_enabled" in coord_data:
            export_limit_enabled = bool(coord_data.get("export_limit_enabled"))
        if coord_data.get("export_limit_w") is not None:
            try:
                export_limit_w = int(float(coord_data.get("export_limit_w")))
            except (TypeError, ValueError):
                export_limit_w = None

        if export_limit_enabled is None or (export_limit_enabled and export_limit_w is None):
            try:
                live_data = await self._controller.get_battery_data()
            except Exception as err:
                _LOGGER.debug(
                    "Could not read live Sungrow export limit for restore target: %s",
                    err,
                )
            else:
                if "export_limit_enabled" in live_data:
                    export_limit_enabled = bool(live_data.get("export_limit_enabled"))
                if live_data.get("export_limit_w") is not None:
                    try:
                        export_limit_w = int(float(live_data.get("export_limit_w")))
                    except (TypeError, ValueError):
                        export_limit_w = None

        self._pre_control_export_limit_w = (
            export_limit_w if export_limit_enabled and export_limit_w is not None else None
        )
        self._pre_control_export_limit_captured = True

    async def _persist_export_control_state(
        self, target_export_w: int, *, source: str | None = None
    ) -> bool:
        """Persist temporary Sungrow export ownership before changing registers."""
        store = getattr(self, "_export_control_store", None)
        if store is None:
            return True

        baseline_limit_w = getattr(self, "_pre_control_export_limit_w", None)
        state = {
            "active": True,
            "baseline_enabled": baseline_limit_w is not None,
            "baseline_limit_w": baseline_limit_w,
            "target_export_w": int(target_export_w),
        }
        if source is not None:
            state["source"] = source
        try:
            await store.async_save(state)
        except Exception as err:
            _LOGGER.warning(
                "Could not persist Sungrow temporary export state; refusing control write: %s",
                err,
            )
            return False
        return True

    async def _clear_persisted_export_control_state(self) -> bool:
        """Clear temporary Sungrow export ownership after registers are restored."""
        store = getattr(self, "_export_control_store", None)
        if store is None:
            return True

        try:
            await store.async_save({"active": False})
        except Exception as err:
            _LOGGER.warning(
                "Could not clear persisted Sungrow temporary export state: %s",
                err,
            )
            return False
        return True

    async def async_restore_persisted_export_control(self) -> bool:
        """Recover an optimizer-owned Sungrow export limit after a reload."""
        if not self._native_control_allowed(
            "Sungrow restore persisted export control"
        ):
            return False
        store = getattr(self, "_export_control_store", None)
        if store is None:
            return True

        try:
            state = await store.async_load()
        except Exception as err:
            _LOGGER.warning("Could not load persisted Sungrow export state: %s", err)
            return False

        if not isinstance(state, dict) or not state.get("active"):
            return True

        baseline_limit_w: int | None = None
        if state.get("baseline_enabled"):
            try:
                baseline_limit_w = int(round(float(state.get("baseline_limit_w"))))
            except (TypeError, ValueError):
                _LOGGER.warning(
                    "Persisted Sungrow export state has an invalid enabled baseline; "
                    "leaving it intact for recovery"
                )
                return False
            if baseline_limit_w < 0:
                _LOGGER.warning(
                    "Persisted Sungrow export state has a negative baseline; "
                    "leaving it intact for recovery"
                )
                return False

        self._pre_control_export_limit_w = baseline_limit_w
        self._pre_control_export_limit_captured = True
        _LOGGER.warning(
            "Recovering interrupted Sungrow temporary export control (target=%sW, baseline=%s)",
            state.get("target_export_w"),
            f"{baseline_limit_w}W" if baseline_limit_w is not None else "disabled",
        )
        try:
            source = state.get("source")
            if source == "curtailment":
                restored = await self.restore_curtailment_export_limit()
            elif source in (None, "force_grid_export"):
                # Older persisted records predate the source field and were
                # created by force_grid_export, whose full restore is retained.
                restored = await self.restore_normal()
            else:
                _LOGGER.warning(
                    "Persisted Sungrow export state has an unknown source %r; "
                    "leaving it intact for recovery",
                    source,
                )
                return False
            return restored
        except Exception as err:
            _LOGGER.warning(
                "Could not restore interrupted Sungrow temporary export control; "
                "the persisted recovery state was retained: %s",
                err,
            )
            return False

    async def _resolve_normal_discharge_limit_kw(self) -> float | None:
        """Resolve the Sungrow discharge cap to restore for self-consumption.

        Sungrow's writable max-discharge register is both the current cap and the
        value we temporarily lower for manual force discharge. Prefer the highest
        known normal limit so self-consumption does not inherit a lower optimiser
        or manual cap.
        """
        candidates: list[float] = []

        def add_kw(value: Any) -> None:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return
            if parsed > self._TEMPORARY_DISCHARGE_CAP_MAX_KW:
                candidates.append(parsed)

        def add_w(value: Any) -> None:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                return
            if parsed / 1000.0 > self._TEMPORARY_DISCHARGE_CAP_MAX_KW:
                candidates.append(parsed / 1000.0)

        coord_data = getattr(self, "data", None) or {}
        add_kw(coord_data.get("battery_max_discharge_power"))
        add_w(coord_data.get("battery_max_discharge_power_w"))
        add_kw(coord_data.get("discharge_rate_limit_kw"))
        add_kw(coord_data.get("battery_max_charge_power"))
        add_w(coord_data.get("battery_max_charge_power_w"))
        add_kw(coord_data.get("charge_rate_limit_kw"))
        add_kw(self._configured_optimization_discharge_limit_kw())

        try:
            live_data = await self._controller.get_battery_data()
        except Exception as err:
            _LOGGER.debug("Could not read live Sungrow limits for restore target: %s", err)
        else:
            add_kw(live_data.get("discharge_rate_limit_kw"))
            add_kw(live_data.get("charge_rate_limit_kw"))

        return max(candidates) if candidates else None

    async def _capture_charge_limit_for_restore(self) -> None:
        """Save the current Sungrow charge limit before a temporary cap."""
        if getattr(self, "_pre_control_charge_limit_kw", None) is not None:
            return

        current_limit_kw = None
        coord_data = getattr(self, "data", None) or {}
        try:
            current_limit_kw = coord_data.get("battery_max_charge_power")
            charge_limit_w = coord_data.get("battery_max_charge_power_w")
            if current_limit_kw is None and charge_limit_w:
                current_limit_kw = float(charge_limit_w) / 1000.0
            if current_limit_kw is None:
                live_data = await self._controller.get_battery_data()
                current_limit_kw = live_data.get("charge_rate_limit_kw")
            if current_limit_kw is not None and float(current_limit_kw) > 0:
                self._pre_control_charge_limit_kw = float(current_limit_kw)
        except Exception as err:
            _LOGGER.debug(
                "Could not capture Sungrow charge limit before temporary cap: %s",
                err,
            )

    async def _restore_captured_charge_limit(self) -> bool:
        """Restore a Sungrow charge limit saved before temporary control."""
        restore_limit_kw = getattr(self, "_pre_control_charge_limit_kw", None)
        if restore_limit_kw is None or restore_limit_kw <= 0:
            return True

        limit_ok = await self._controller.set_charge_rate_limit(restore_limit_kw)
        if limit_ok:
            self._pre_control_charge_limit_kw = None
        return bool(limit_ok)

    async def _restore_captured_discharge_limit(self) -> bool:
        """Restore a Sungrow discharge limit saved before temporary control."""
        captured_limit_kw = getattr(self, "_pre_control_discharge_limit_kw", None)
        if captured_limit_kw is None:
            return await self._restore_stale_low_discharge_limit()

        if getattr(self._controller, "rate_limit_writable", None) is False:
            _LOGGER.debug(
                "Retrying Sungrow discharge limit restore despite a previous failed write"
            )

        restore_limit_kw = await self._resolve_normal_discharge_limit_kw()
        if restore_limit_kw is None:
            restore_limit_kw = captured_limit_kw
        else:
            restore_limit_kw = max(restore_limit_kw, captured_limit_kw)
        restore_limit_kw = self._clamp_discharge_restore_limit_kw(restore_limit_kw)
        if restore_limit_kw is None or restore_limit_kw <= 0:
            return True

        limit_ok = await self._controller.set_discharge_rate_limit(restore_limit_kw)
        if limit_ok:
            self._pre_control_discharge_limit_kw = None
        else:
            _LOGGER.warning(
                "Sungrow discharge limit restore to %.2fkW failed; keeping restore target for retry",
                restore_limit_kw,
            )
        return bool(limit_ok)

    async def _restore_stale_low_discharge_limit(self) -> bool:
        """Repair a stale near-zero Sungrow discharge cap after reload/restart."""
        current_limit_kw = await self._read_current_discharge_limit_kw()
        blocked_without_cap_read = (
            current_limit_kw is None and self._discharge_appears_blocked_after_restore()
        )
        if (
            (current_limit_kw is None and not blocked_without_cap_read)
            or (current_limit_kw is not None and current_limit_kw <= 0)
            or (
                current_limit_kw is not None
                and current_limit_kw > self._TEMPORARY_DISCHARGE_CAP_MAX_KW
            )
        ):
            return True

        restore_limit_kw = await self._resolve_normal_discharge_limit_kw()
        current_limit_label = (
            f"{current_limit_kw:.2f}kW"
            if current_limit_kw is not None
            else "unknown"
        )
        restore_source_label = (
            current_limit_label
            if current_limit_kw is not None
            else "from blocked telemetry"
        )
        if restore_limit_kw is None or restore_limit_kw <= self._TEMPORARY_DISCHARGE_CAP_MAX_KW:
            _LOGGER.warning(
                "Sungrow discharge limit is still %s after restore, "
                "but no safe normal discharge limit could be resolved",
                current_limit_label,
            )
            return True
        restore_limit_kw = self._clamp_discharge_restore_limit_kw(restore_limit_kw)
        if restore_limit_kw is None or restore_limit_kw <= self._TEMPORARY_DISCHARGE_CAP_MAX_KW:
            return True

        _LOGGER.info(
            "Restoring stale Sungrow discharge cap %s to %.2fkW",
            restore_source_label,
            restore_limit_kw,
        )
        self._pre_control_discharge_limit_kw = restore_limit_kw
        limit_ok = await self._controller.set_discharge_rate_limit(restore_limit_kw)
        if limit_ok:
            self._pre_control_discharge_limit_kw = None
        else:
            _LOGGER.warning(
                "Sungrow stale discharge cap repair to %.2fkW failed; keeping restore target for retry",
                restore_limit_kw,
            )
        return bool(limit_ok)

    def _clamp_discharge_restore_limit_kw(self, limit_kw: float | None) -> float | None:
        """Apply the configured Sungrow optimizer max to restore targets."""
        if limit_kw is None or limit_kw <= 0:
            return limit_kw

        configured_limit_kw = self._configured_optimization_discharge_limit_kw()
        if (
            configured_limit_kw is not None
            and configured_limit_kw > 0
            and limit_kw > configured_limit_kw
        ):
            _LOGGER.info(
                "Sungrow discharge limit restore: clamping target from %.2fkW "
                "to configured max %.2fkW",
                limit_kw,
                configured_limit_kw,
            )
            return configured_limit_kw
        return limit_kw

    def _discharge_appears_blocked_after_restore(self) -> bool:
        """Return True when self-consumption telemetry looks discharge-capped.

        Some SH10RS/SBH firmware does not expose the writable max-discharge
        register, so we cannot always read the stale 10 W cap directly.
        """
        coord_data = getattr(self, "data", None) or {}

        def read_float(*keys: str) -> float | None:
            for key in keys:
                try:
                    value = coord_data.get(key)
                    if value is None:
                        continue
                    return float(value)
                except (TypeError, ValueError):
                    continue
            return None

        battery_kw = read_float("battery_power", "battery_power_kw")
        grid_kw = read_float("grid_power", "grid_power_kw")
        load_kw = read_float("load_power", "home_load")
        soc = read_float("battery_level", "battery_soc")
        reserve = read_float("backup_reserve", "min_soc")
        bms_max_discharge_current_a = read_float("bms_max_discharge_current_a")

        if battery_kw is None or grid_kw is None or soc is None:
            return False
        if soc <= 0:
            return False
        configured_reserve = None
        if reserve is None:
            try:
                entry = self.hass.config_entries.async_get_entry(self._entry_id)
                raw_reserve = entry.options.get(
                    "hardware_backup_reserve",
                    entry.data.get("hardware_backup_reserve"),
                )
                configured_reserve = float(raw_reserve)
                if 0 <= configured_reserve <= 1:
                    configured_reserve *= 100
            except (AttributeError, TypeError, ValueError):
                configured_reserve = None

        effective_reserve = reserve if reserve is not None else configured_reserve
        if (
            effective_reserve is not None
            and soc <= effective_reserve + self._BLOCKED_DISCHARGE_RESERVE_MARGIN
        ):
            return False

        # A zero BMS discharge-current allowance is positive evidence that the
        # inverter is protecting the battery.  Do not infer the same thing from
        # SOC alone: some Sungrow installations normally expose and discharge
        # through a displayed 5% SOC before reaching their configured 0% floor.
        if (
            bms_max_discharge_current_a is not None
            and bms_max_discharge_current_a <= 0
        ):
            return False

        if abs(battery_kw) > self._BLOCKED_DISCHARGE_BATTERY_KW:
            return False
        if grid_kw < self._BLOCKED_DISCHARGE_IMPORT_KW:
            return False
        if load_kw is None:
            return True

        return (
            load_kw >= self._BLOCKED_DISCHARGE_LOAD_KW
            and grid_kw >= load_kw * self._BLOCKED_DISCHARGE_GRID_LOAD_RATIO
        )

    async def _read_current_discharge_limit_kw(self) -> float | None:
        """Return the current Sungrow discharge cap from coordinator or live data.

        A ``bms_current`` value is the battery's own rating, substituted when the
        writable cap could not be read. It says nothing about a leftover 10 W
        cap, so report the cap as unknown and let telemetry decide (#364).
        """
        coord_data = getattr(self, "data", None) or {}
        cached_values = (
            ()
            if coord_data.get("discharge_rate_limit_source") == "bms_current"
            else (
                coord_data.get("discharge_rate_limit_kw"),
                coord_data.get("battery_max_discharge_power"),
            )
        )
        for value in cached_values:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                return parsed

        try:
            live_data = await self._controller.get_battery_data()
        except Exception as err:
            _LOGGER.debug("Could not read live Sungrow discharge cap for restore: %s", err)
            return None

        if live_data.get("discharge_rate_limit_source") == "bms_current":
            return None
        try:
            parsed = float(live_data.get("discharge_rate_limit_kw"))
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    def _configured_optimization_discharge_limit_kw(self) -> float | None:
        """Return configured optimiser max discharge limit, if available."""
        hass = getattr(self, "hass", None)
        entry_id = getattr(self, "_entry_id", None)
        if not hass or not entry_id:
            return None

        try:
            entry = hass.config_entries.async_get_entry(entry_id)
        except Exception:
            return None
        if not entry:
            return None

        value = entry.options.get(
            self._OPTIMIZATION_MAX_DISCHARGE_W_KEY,
            entry.data.get(self._OPTIMIZATION_MAX_DISCHARGE_W_KEY),
        )
        try:
            watts = float(value)
        except (TypeError, ValueError):
            return None
        return watts / 1000.0 if watts > 0 else None

    async def _restore_captured_export_limit(
        self, *, clear_persisted: bool = True
    ) -> bool:
        """Restore a Sungrow export limit saved before temporary control."""
        if not getattr(self, "_pre_control_export_limit_captured", False):
            return True

        restore_limit_w = getattr(self, "_pre_control_export_limit_w", None)
        if restore_limit_w is None:
            limit_ok = await self._controller.set_export_limit(None)
        else:
            limit_ok = await self._controller.set_export_limit(int(restore_limit_w))

        persisted_ok = True
        if limit_ok and clear_persisted:
            persisted_ok = await self._clear_persisted_export_control_state()
        if limit_ok and persisted_ok:
            coord_data = getattr(self, "data", None)
            if isinstance(coord_data, dict):
                coord_data["export_limit_enabled"] = restore_limit_w is not None
                coord_data["export_limit_w"] = (
                    int(restore_limit_w) if restore_limit_w is not None else None
                )
            if clear_persisted:
                self._pre_control_export_limit_w = None
                self._pre_control_export_limit_captured = False
                self._export_limit_capture_source = None
        return bool(limit_ok and persisted_ok)

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore self-consumption mode and discharge limit after IDLE."""
        if not self._native_control_allowed("Sungrow restore from idle"):
            return False
        async with self._modbus_lock, self._controller:
            normal_ok = await self._controller.restore_normal()
            charge_limit_ok = await self._restore_captured_charge_limit()
            limit_ok = await self._restore_captured_discharge_limit()
            return bool(normal_ok and charge_limit_ok and limit_ok)

    async def get_configured_charge_limit_kw(self) -> float | None:
        """Read the Sungrow charge setting independently of the telemetry cache."""
        async with self._modbus_lock, self._controller:
            return await self._controller.get_configured_charge_limit_kw()

    async def clear_solar_export_charge_limit(self, baseline_kw: float | None) -> bool:
        """Release our zero limit without overwriting a later inverter setting."""
        async with self._modbus_lock, self._controller:
            current_kw = await self._controller.get_configured_charge_limit_kw()
            if current_kw is None:
                _LOGGER.debug("Sungrow solar-export cleanup is waiting for charge-limit register readback")
                return False
            if current_kw > SUNGROW_CHARGE_HOLD_MAX_KW:
                return True
            if baseline_kw is None:
                _LOGGER.debug("Sungrow charge limit is at its hold value and the saved hold has no verified restore value")
                return False
            if self._monitoring_mode_active() or not self._native_control_allowed(
                "Sungrow charge hold restore"
            ):
                return False
            if not await self._controller.set_charge_rate_limit(baseline_kw):
                return False
            return await self._controller.get_configured_charge_limit_kw() == baseline_kw

    async def set_charge_rate_limit(self, kw: float) -> bool:
        """Set maximum charge rate in kW.

        Args:
            kw: Maximum charge rate in kW

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow set charge rate limit"):
            return False
        async with self._modbus_lock, self._controller:
            return await self._controller.set_charge_rate_limit(kw)

    async def apply_solar_export_charge_hold(self) -> bool:
        """Hold Sungrow charging with the lowest cap the firmware accepts.

        Some Sungrow firmware rejects a 0 W max-charge write (33046, exception
        code 4) but accepts its 10 W minimum, as it does for the discharge cap.
        Remember a demonstrated zero rejection so later holds use 10 W directly.
        """
        if not self._native_control_allowed("Sungrow solar-export charge hold"):
            return False
        async with self._modbus_lock, self._controller:
            await self._ensure_zero_cap_rejections_loaded()
            if not getattr(self, "_zero_charge_cap_rejected", False):
                if await self._controller.set_charge_rate_limit(0.0):
                    return True
                limit_ok = await self._controller.set_charge_rate_limit(
                    SUNGROW_CHARGE_HOLD_MAX_KW
                )
                if limit_ok:
                    self._zero_charge_cap_rejected = True
                    _LOGGER.info(
                        "Sungrow rejected a 0 W charge cap but accepted 10 W; "
                        "later solar-export holds will use 10 W directly"
                    )
                    await self._persist_zero_cap_rejections()
                return bool(limit_ok)
            return bool(
                await self._controller.set_charge_rate_limit(SUNGROW_CHARGE_HOLD_MAX_KW)
            )

    async def set_discharge_rate_limit(self, kw: float) -> bool:
        """Set maximum discharge rate in kW.

        Args:
            kw: Maximum discharge rate in kW

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow set discharge rate limit"):
            return False
        async with self._modbus_lock, self._controller:
            return await self._controller.set_discharge_rate_limit(kw)

    async def set_export_limit(self, watts: int | None) -> bool:
        """Set export power limit in watts.

        Args:
            watts: Export limit in watts, or None to disable

        Returns:
            True if successful
        """
        if not self._native_control_allowed("Sungrow set export limit"):
            return False
        async with self._modbus_lock, self._controller:
            return await self._controller.set_export_limit(watts)

    @property
    def curtailment_export_limit_owned(self) -> bool:
        """Whether a curtailment-owned export limit is still held by PowerSync."""
        return bool(
            getattr(self, "_pre_control_export_limit_captured", False)
            and getattr(self, "_export_limit_capture_source", None) == "curtailment"
        )

    def curtailment_export_limit_contradicted(self, watts: int) -> bool:
        """Whether the latest poll shows a looser export limit than curtailment set.

        Missing registers are not a contradiction. Allow the controller's
        non-zero minimum for an enabled limit.
        """
        data = getattr(self, "data", None) or {}
        enabled = data.get("export_limit_enabled")
        if enabled is False:
            return True
        if enabled is not True:
            return False
        try:
            limit_w = float(data.get("export_limit_w"))
        except (TypeError, ValueError):
            return False
        return limit_w > max(watts, 0) + 100

    async def set_curtailment_export_limit(self, watts: int) -> bool:
        """Apply a temporary optimizer curtailment limit with recoverable ownership."""
        if not self._native_control_allowed("Sungrow curtailment export limit"):
            return False
        async with self._modbus_lock, self._controller:
            already_captured = bool(
                getattr(self, "_pre_control_export_limit_captured", False)
            )
            await self._capture_export_limit_for_restore()
            if not already_captured:
                # Only the capturing subsystem owns the baseline; never relabel
                # an optimizer-owned capture as curtailment-owned.
                self._export_limit_capture_source = "curtailment"
            if not await self._persist_export_control_state(
                watts, source="curtailment"
            ):
                return False
            return await self._controller.set_export_limit(watts)

    async def restore_curtailment_export_limit(self) -> bool:
        """Restore only a temporary curtailment limit owned by PowerSync."""
        if not self._native_control_allowed("Sungrow curtailment export restore"):
            return False
        if not getattr(self, "_pre_control_export_limit_captured", False):
            _LOGGER.warning(
                "Sungrow curtailment restore has no PowerSync ownership record; "
                "leaving the export limit unchanged"
            )
            return False
        async with self._modbus_lock, self._controller:
            return await self._restore_captured_export_limit()

    async def async_shutdown(self) -> None:
        """Stop polling and disconnect from Sungrow after active Modbus work."""
        self.update_interval = None
        await self._async_save_daily_energy_baselines()
        async with self._modbus_lock:
            await self._controller.disconnect()


class DualSungrowCoordinator(DataUpdateCoordinator):
    """Coordinator that aggregates two Sungrow SH inverters.

    Wraps two SungrowEnergyCoordinator instances (primary = grid-facing,
    secondary = on primary's backup port) and presents a single coordinator
    interface to the optimizer.  Power values are summed, SOC is
    capacity-weighted, and commands are split across both inverters.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coord1: SungrowEnergyCoordinator,
        coord2: SungrowEnergyCoordinator,
        soc_cap: int = 100,
        cap1_kwh: float = 25.6,
        cap2_kwh: float = 25.6,
    ) -> None:
        self._coord1 = coord1  # Primary (grid-facing)
        self._coord2 = coord2  # Secondary (on backup port)
        self._soc_cap = soc_cap  # Max SOC for grid-forming inverter (100 = disabled)
        self._cap1 = cap1_kwh
        self._cap2 = cap2_kwh
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_sungrow_dual",
            update_interval=timedelta(seconds=30),
        )

    def _children_control_ready(self) -> bool:
        """Return whether both child snapshots can form a fresh aggregate."""
        return (
            self._coord1.startup_control_ready()
            and self._coord2.startup_control_ready()
        )

    def startup_control_ready(self) -> bool:
        """Require a successful current aggregate built from both inverters."""
        data = getattr(self, "data", None)
        return (
            getattr(self, "last_update_success", False) is True
            and isinstance(data, dict)
            and data.get("telemetry_ready") is True
        )

    @property
    def pending_optimizer_export_restore(self) -> bool:
        """Return whether either inverter owns a pending export-limit restore."""
        return bool(
            getattr(self._coord1, "pending_optimizer_export_restore", False)
            or getattr(self._coord2, "pending_optimizer_export_restore", False)
        )

    # ------------------------------------------------------------------
    # SOC-proportional power splitting
    # ------------------------------------------------------------------

    async def _split_power(self, total_kw: float, prefer_lower_soc: bool) -> tuple[float, float]:
        """Split power between inverters proportionally to SOC.

        prefer_lower_soc=True for charging (fill the emptier one faster).
        prefer_lower_soc=False for discharging (drain the fuller one faster).
        Returns (power_kw_for_coord1, power_kw_for_coord2).
        """
        soc1 = (self._coord1.data or {}).get("battery_level", 50) or 50
        soc2 = (self._coord2.data or {}).get("battery_level", 50) or 50

        total_cap = self._cap1 + self._cap2

        if abs(soc1 - soc2) < 2:
            return total_kw * self._cap1 / total_cap, total_kw * self._cap2 / total_cap

        if prefer_lower_soc:
            w1 = max(1, 100 - soc1) * self._cap1
            w2 = max(1, 100 - soc2) * self._cap2
        else:
            w1 = max(1, soc1) * self._cap1
            w2 = max(1, soc2) * self._cap2

        total_w = w1 + w2
        p1 = total_kw * w1 / total_w
        p2 = total_kw * w2 / total_w
        _LOGGER.debug(
            "Split %.2f kW: inv1=%.2f kW (soc=%.0f%%, cap=%.1f), inv2=%.2f kW (soc=%.0f%%, cap=%.1f), prefer_lower=%s",
            total_kw, p1, soc1, self._cap1, p2, soc2, self._cap2, prefer_lower_soc,
        )
        return p1, p2

    @staticmethod
    def _power_limit_kw(data: dict[str, Any], direction: str) -> float | None:
        """Return a per-inverter force-mode power limit from coordinator data."""
        raw_w = data.get(f"battery_max_{direction}_power_w")
        if raw_w and raw_w > 0:
            return float(raw_w) / 1000.0

        raw_kw = data.get(f"battery_max_{direction}_power")
        if raw_kw and raw_kw > 0:
            return float(raw_kw)

        return None

    def _combined_power_limit_w(self, direction: str) -> int | None:
        limits_kw = [
            self._power_limit_kw(self._coord1.data or {}, direction),
            self._power_limit_kw(self._coord2.data or {}, direction),
        ]
        if any(limit is None or limit <= 0 for limit in limits_kw):
            return None
        return int(round(sum(float(limit) for limit in limits_kw) * 1000.0))

    def _max_split_kw(self, direction: str) -> tuple[float, float] | None:
        limit1 = self._power_limit_kw(self._coord1.data or {}, direction)
        limit2 = self._power_limit_kw(self._coord2.data or {}, direction)
        if not limit1 or not limit2:
            return None
        return limit1, limit2

    # ------------------------------------------------------------------
    # Data aggregation
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Aggregate data from both sub-coordinators."""
        d1 = self._coord1.data or {}
        d2 = self._coord2.data or {}

        if not d1 and not d2:
            raise UpdateFailed("No data from either Sungrow inverter")

        # Sum power values (kW)
        solar = (d1.get("solar_power", 0) or 0) + (d2.get("solar_power", 0) or 0)
        battery = (d1.get("battery_power", 0) or 0) + (d2.get("battery_power", 0) or 0)
        load = (d1.get("load_power", 0) or 0) + (d2.get("load_power", 0) or 0)
        if any(d.get("solar_power_valid") is False and d.get("load_power") is None
               for d in (d1, d2)):
            load = None
        # Grid: use primary only (it's the grid-facing inverter)
        grid = d1.get("grid_power", 0) or 0

        # Capacity-weighted SOC
        soc1 = d1.get("battery_level", 0) or 0
        soc2 = d2.get("battery_level", 0) or 0
        combined_soc = (soc1 * self._cap1 + soc2 * self._cap2) / (self._cap1 + self._cap2)

        # SOC divergence warning
        if abs(soc1 - soc2) > 5:
            _LOGGER.info(
                "Sungrow dual SOC divergence: inv1=%.1f%%, inv2=%.1f%% (delta=%.1f%%)",
                soc1, soc2, abs(soc1 - soc2),
            )

        # Enforce grid-forming inverter SOC cap
        if self._soc_cap < 100:
            max_soc1 = d1.get("max_soc")
            if max_soc1 is None or abs(max_soc1 - self._soc_cap) > 1:
                _LOGGER.info(
                    "Enforcing SOC cap: setting inv1 max_soc to %d%% (current register: %s)",
                    self._soc_cap, max_soc1,
                )
                await self._coord1.set_max_soc(self._soc_cap)

        # Combine energy summaries
        es1 = d1.get("energy_summary", {}) or {}
        es2 = d2.get("energy_summary", {}) or {}
        combined_energy = {}
        for key in (
            "pv_today_kwh",
            "charge_today_kwh",
            "discharge_today_kwh",
            "load_today_kwh",
            "mtd_load_kwh",
        ):
            combined_energy[key] = round(
                (es1.get(key, 0) or 0) + (es2.get(key, 0) or 0), 4
            )
        # Grid metering is primary-only because the secondary inverter sits on
        # the primary's backup port.  Preserve the primary's explicit partial
        # cost state instead of summing or coercing it to an authoritative 0.
        for key in (
            "grid_import_today_kwh",
            "grid_export_today_kwh",
            "import_cost_today",
            "export_earnings_today",
            "import_cost_covered_kwh",
            "export_earnings_covered_kwh",
            "import_cost_coverage",
            "export_earnings_coverage",
            "grid_import_today_source",
            "grid_export_today_source",
            "mtd_import_cost",
            "mtd_export_earnings",
            "daily_supply_charge",
            "mtd_supply_charge",
            "supply_charge_days",
            "export_bonus_today",
            "export_bonus_coverage",
            "export_bonus",
        ):
            if key in es1:
                combined_energy[key] = es1[key]
        load_today = combined_energy.get("load_today_kwh", 0) or 0
        import_cost = combined_energy.get("import_cost_today")
        export_earnings = combined_energy.get("export_earnings_today")
        combined_energy["avg_cost_per_kwh_today"] = (
            round((import_cost - export_earnings + combined_energy.get("daily_supply_charge", 0.0)) / load_today, 4)
            if (
                load_today > 0
                and import_cost is not None
                and export_earnings is not None
            )
            else None
        )
        mtd_load = combined_energy.get("mtd_load_kwh", 0) or 0
        mtd_import_cost = combined_energy.get("mtd_import_cost")
        mtd_export_earnings = combined_energy.get("mtd_export_earnings")
        combined_energy["avg_cost_per_kwh_mtd"] = (
            round((mtd_import_cost - mtd_export_earnings + combined_energy.get("mtd_supply_charge", 0.0)) / mtd_load, 4)
            if (
                mtd_load > 0
                and mtd_import_cost is not None
                and mtd_export_earnings is not None
            )
            else None
        )
        combined_energy["net_cost_today"] = (
            round(import_cost - export_earnings + combined_energy.get("daily_supply_charge", 0.0), 4)
            if import_cost is not None and export_earnings is not None else None
        )
        charge_limit_w = self._combined_power_limit_w("charge")
        discharge_limit_w = self._combined_power_limit_w("discharge")

        battery_observed_at = oldest_paired_report(
            [d1.get("last_update"), d2.get("last_update")]
        )
        return {
            "telemetry_ready": self._children_control_ready(),
            "solar_power": (
                None if d1.get("solar_power_valid") is False or d2.get("solar_power_valid") is False
                else max(0, solar)
            ),
            "solar_power_valid": d1.get("solar_power_valid") is not False and d2.get("solar_power_valid") is not False,
            "grid_power": grid,
            "battery_power": battery,
            "load_power": load,
            "battery_level": combined_soc,
            "last_update": dt_util.utcnow(),
            "telemetry_observed_at": {
                "battery_level": battery_observed_at,
                "battery_power": battery_observed_at,
            },
            # Use primary's Sungrow-specific fields
            "battery_soh": d1.get("battery_soh"),
            "battery_voltage": d1.get("battery_voltage"),
            "battery_current": d1.get("battery_current"),
            "battery_temp": d1.get("battery_temp"),
            "inverter_temperature": d1.get("inverter_temperature"),
            "ems_mode": d1.get("ems_mode"),
            "ems_mode_name": d1.get("ems_mode_name"),
            "charge_cmd": d1.get("charge_cmd"),
            "min_soc": d1.get("min_soc"),
            "max_soc": d1.get("max_soc"),
            "backup_reserve": d1.get("backup_reserve"),
            "charge_rate_limit_kw": d1.get("charge_rate_limit_kw"),
            "charge_rate_limit_source": d1.get("charge_rate_limit_source"),
            "discharge_rate_limit_kw": d1.get("discharge_rate_limit_kw"),
            "rate_limit_writable": d1.get("rate_limit_writable"),
            "export_limit_w": d1.get("export_limit_w"),
            "export_limit_enabled": d1.get("export_limit_enabled"),
            "battery_max_charge_power_w": charge_limit_w,
            "battery_max_discharge_power_w": discharge_limit_w,
            "battery_max_charge_power": (
                charge_limit_w / 1000.0
                if charge_limit_w
                else None
            ),
            "battery_max_discharge_power": (
                discharge_limit_w / 1000.0
                if discharge_limit_w
                else None
            ),
            "energy_summary": combined_energy,
            # Per-inverter SOC for monitoring
            "battery_level_1": soc1,
            "battery_level_2": soc2,
        }

    # ------------------------------------------------------------------
    # Command splitting — delegate to both sub-coordinators
    # ------------------------------------------------------------------

    async def force_charge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Force charge on both inverters with SOC-proportional power split."""
        if power_w > 0:
            p1, p2 = await self._split_power(power_w / 1000, prefer_lower_soc=True)
            r1 = await self._coord1.force_charge(duration_minutes, power_w=p1 * 1000)
            r2 = await self._coord2.force_charge(duration_minutes, power_w=p2 * 1000)
        else:
            r1 = await self._coord1.force_charge(duration_minutes)
            r2 = await self._coord2.force_charge(duration_minutes)
        return r1 and r2

    async def force_discharge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Force discharge on both inverters with SOC-proportional power split."""
        if power_w > 0:
            max_split = self._max_split_kw("discharge")
            if max_split and (power_w / 1000.0) >= sum(max_split):
                p1, p2 = max_split
            else:
                p1, p2 = await self._split_power(power_w / 1000, prefer_lower_soc=False)
            r1 = await self._coord1.force_discharge(duration_minutes, power_w=p1 * 1000)
            r2 = await self._coord2.force_discharge(duration_minutes, power_w=p2 * 1000)
        else:
            r1 = await self._coord1.force_discharge(duration_minutes)
            r2 = await self._coord2.force_discharge(duration_minutes)
        return r1 and r2

    async def force_grid_export(
        self,
        duration_minutes: int = 30,
        export_limit_w: float = 0,
    ) -> bool:
        """Force discharge both inverters while limiting site export on primary."""
        max_split = self._max_split_kw("discharge")
        if max_split:
            _p1, p2 = max_split
            r1 = await self._coord1.force_grid_export(
                duration_minutes,
                export_limit_w=export_limit_w,
            )
            if not r1:
                return False
            try:
                r2 = await self._coord2.force_discharge(
                    duration_minutes,
                    power_w=p2 * 1000,
                )
            except Exception:
                await self.restore_normal()
                raise
        else:
            r1 = await self._coord1.force_grid_export(
                duration_minutes,
                export_limit_w=export_limit_w,
            )
            if not r1:
                return False
            try:
                r2 = await self._coord2.force_discharge(duration_minutes)
            except Exception:
                await self.restore_normal()
                raise

        if not r2:
            await self.restore_normal()
        return r1 and r2

    async def restore_normal(self) -> bool:
        """Restore self-consumption on both inverters."""
        r1 = await self._coord1.restore_normal()
        r2 = await self._coord2.restore_normal()
        return r1 and r2

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set backup reserve on both inverters."""
        r1 = await self._coord1.set_backup_reserve(percent)
        r2 = await self._coord2.set_backup_reserve(percent)
        return r1 and r2

    async def set_backup_mode(self) -> bool:
        """Set idle/backup mode on both inverters."""
        r1 = await self._coord1.set_backup_mode()
        r2 = await self._coord2.set_backup_mode()
        return r1 and r2

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore work mode from idle on both inverters."""
        r1 = await self._coord1.restore_work_mode_from_idle()
        r2 = await self._coord2.restore_work_mode_from_idle()
        return r1 and r2

    async def set_charge_rate_limit(self, kw: float) -> bool:
        """Split charge rate proportionally between both inverters."""
        p1, p2 = await self._split_power(kw, prefer_lower_soc=True)
        r1 = await self._coord1.set_charge_rate_limit(p1)
        r2 = await self._coord2.set_charge_rate_limit(p2)
        return r1 and r2

    async def set_discharge_rate_limit(self, kw: float) -> bool:
        """Split discharge rate proportionally between both inverters."""
        p1, p2 = await self._split_power(kw, prefer_lower_soc=False)
        r1 = await self._coord1.set_discharge_rate_limit(p1)
        r2 = await self._coord2.set_discharge_rate_limit(p2)
        return r1 and r2

    async def set_max_soc(self, percent: int) -> bool:
        """Set max SOC on primary (grid-forming) inverter only."""
        return await self._coord1.set_max_soc(percent)

    async def set_export_limit(self, watts: int | None) -> bool:
        """Set export limit on primary only (it's grid-facing)."""
        return await self._coord1.set_export_limit(watts)

    @property
    def curtailment_export_limit_owned(self) -> bool:
        """Whether the grid-facing inverter still holds the curtailment limit."""
        return self._coord1.curtailment_export_limit_owned

    def curtailment_export_limit_contradicted(self, watts: int) -> bool:
        """Whether the grid-facing inverter reports a looser export limit."""
        return self._coord1.curtailment_export_limit_contradicted(watts)

    async def set_curtailment_export_limit(self, watts: int) -> bool:
        """Apply a recoverable curtailment limit on the grid-facing inverter."""
        return await self._coord1.set_curtailment_export_limit(watts)

    async def restore_curtailment_export_limit(self) -> bool:
        """Restore the grid-facing inverter's PowerSync-owned curtailment limit."""
        return await self._coord1.restore_curtailment_export_limit()

    async def async_shutdown(self) -> None:
        """Shutdown both sub-coordinators."""
        await self._coord1.async_shutdown()
        await self._coord2.async_shutdown()


class FoxESSEnergyCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch FoxESS battery system data via Modbus.

    Polls the FoxESS inverter via Modbus TCP or RS485 to get real-time
    power data (solar, battery, grid, load), battery SOC, and control settings.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int = 502,
        slave_id: int = 247,
        connection_type: str = "tcp",
        serial_port: str | None = None,
        baudrate: int = 9600,
        model_family: str | None = None,
        entry_id: str = "",
    ) -> None:
        """Initialize the coordinator."""
        from .inverters.foxess import FoxESSController

        self.host = host
        self.port = port
        self.slave_id = slave_id
        self._entry_id = entry_id
        self._controller = FoxESSController(
            host=host,
            port=port,
            slave_id=slave_id,
            connection_type=connection_type,
            serial_port=serial_port,
            baudrate=baudrate,
            model_family=model_family,
        )

        self._energy_acc = EnergyAccumulator(hass, "foxess", entry_id)

        # Serialise all Modbus access so that data polls (every 30s) can't
        # clobber an in-progress force charge/discharge. Without this, the
        # data poll's connect() closes the TCP connection that force charge
        # opened, causing the reg=46003 write to fail silently (the
        # _connected=False guard fires before the DEBUG log, so no WRITE or
        # verify log appears — just "write failed on attempt N/3").
        self._modbus_lock = asyncio.Lock()

        super().__init__(
            hass,
            _LOGGER,
            name="FoxESS Energy",
            update_interval=timedelta(seconds=30),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from FoxESS system via Modbus."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()
        try:
            async with self._modbus_lock, self._controller:
                status = await self._controller.get_status()
                energy_summary = await self._controller.get_energy_summary()
                await self._refresh_foxess_idle_hold()

            if not status.attributes:
                raise UpdateFailed("No data from FoxESS controller")

            attrs = status.attributes

            # Map to standard format (convention: positive = discharging, negative = charging)
            battery_kw = attrs.get("battery_power_kw", 0) or 0
            grid_kw, grid_power_valid = _foxess_direct_grid_power(
                attrs.get("grid_power_kw")
            )
            load_kw = attrs.get("load_power_kw", 0) or 0
            solar_kw = attrs.get("pv_power_kw", 0) or 0
            ct2_kw = attrs.get("ct2_power_kw", 0) or 0

            # Total solar = DC PV strings + AC-coupled CT2 meter
            total_solar_kw = solar_kw + max(0, ct2_kw)

            # Accumulate daily energy from power readings (with cost tracking)
            if getattr(self, "_additional_solar_enabled", False) is True:
                total_solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                    self._energy_acc, total_solar_kw, grid_kw, battery_kw, load_kw,
                    already_included=ct2_kw > 0,
                    primary_valid=_finite_float(attrs.get("pv_power_kw")) is not None,
                )
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                total_solar_kw,
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )

            # Merge Modbus energy registers (charge/discharge) with accumulated values
            acc = self._energy_acc.as_dict()
            if energy_summary:
                # Prefer Modbus registers for charge/discharge (more accurate)
                acc["charge_today_kwh"] = energy_summary.get("charge_today_kwh", acc["charge_today_kwh"])
                acc["discharge_today_kwh"] = energy_summary.get("discharge_today_kwh", acc["discharge_today_kwh"])

            observed_at = dt_util.utcnow()
            observed_soc = _finite_float(attrs.get("battery_soc"))
            observed_power = _finite_float(attrs.get("battery_power_kw"))
            energy_data = {
                "solar_power": max(0, total_solar_kw),
                "ct2_power": ct2_kw,
                "pv1_power": attrs.get("pv1_power_kw", 0) or 0,
                "pv2_power": attrs.get("pv2_power_kw", 0) or 0,
                "pv3_power": attrs.get("pv3_power_kw", 0) or 0,
                "pv4_power": attrs.get("pv4_power_kw", 0) or 0,
                "grid_power": grid_kw,
                "grid_power_valid": grid_power_valid,
                "battery_power": battery_kw,
                "load_power": load_kw,
                "battery_level": attrs.get("battery_soc", 0),
                "last_update": observed_at,
                "telemetry_observed_at": {
                    "battery_level": observed_at if observed_soc is not None else None,
                    "battery_power": observed_at if observed_power is not None else None,
                },
                # FoxESS-specific data
                "work_mode": attrs.get("work_mode"),
                "work_mode_name": attrs.get("work_mode_name"),
                "min_soc": attrs.get("min_soc"),
                "max_charge_current_a": attrs.get("max_charge_current_a"),
                "max_discharge_current_a": attrs.get("max_discharge_current_a"),
                "battery_voltage_v": attrs.get("battery_voltage_v"),
                "battery_temperature": attrs.get("battery_temperature"),
                "model_family": attrs.get("model_family"),
                "model_name": attrs.get("model_name"),
                "remote_idle_hold_active": attrs.get("remote_idle_hold_active"),
                # PQ1 current-limit registers are read-only: charge-limit
                # holds (Profit Max solar export) must not plan around them.
                "rate_limit_writable": attrs.get("settings_writable", True),
                "energy_summary": acc,
                "battery_soh": attrs.get("soh"),
                "nominal_power_w": attrs.get("nominal_power_w"),
                "nominal_energy_kwh": attrs.get("nominal_energy_kwh"),
                "total_charged_energy_kwh": attrs.get("total_charged_energy_kwh"),
            }

            # Max charge/discharge power is taken directly from nominal_power_w
            # (register 39053 on H3-Smart). Empirically this matches the inverter's
            # rated capacity and is more reliable than current×voltage arithmetic.
            _nominal_w = attrs.get("nominal_power_w")
            if _nominal_w and _nominal_w > 0:
                energy_data["battery_max_charge_power_w"] = int(_nominal_w)
                energy_data["battery_max_charge_power"] = round(_nominal_w / 1000.0, 2)
                energy_data["battery_max_discharge_power_w"] = int(_nominal_w)
                energy_data["battery_max_discharge_power"] = round(_nominal_w / 1000.0, 2)

            _LOGGER.debug(
                "FoxESS data: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%.0f%%), load=%s kW, mode=%s",
                energy_data["solar_power"],
                energy_data["grid_power"],
                energy_data["battery_power"],
                energy_data["battery_level"],
                energy_data["load_power"],
                energy_data.get("work_mode_name", "?"),
            )

            if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
                return self._energy_acc.publish_site_solar(energy_data)
            return energy_data

        except Exception as err:
            raise UpdateFailed(f"Error fetching FoxESS energy data: {err}") from err

    # Per-model fallback voltage for current→power conversion when the live
    # pack voltage read is missing. HV families (H3-Pro, H3-Smart) run around
    # 500 V nominal; LV families (H1, H3, KH) around 51.2 V. The previous
    # single 300 V fallback silently capped HV systems at 50 A × 300 V = 15 kW.
    _FALLBACK_PACK_VOLTAGE = {
        "H3-Pro": 500,
        "H3-Smart": 500,
        "PQ1": 200,
        "H1": 51.2,
        "H3": 51.2,
        "KH": 51.2,
    }

    def _resolve_pack_voltage_from_attrs(self, attrs: dict | None) -> float:
        """Pick the best pack voltage from an attrs dict, with model-aware fallback."""
        v = (attrs or {}).get("battery_voltage_v")
        if isinstance(v, (int, float)) and v > 100:
            return float(v)
        family = getattr(getattr(self, "_controller", None), "_model_family", None)
        family_str = family.value if family and hasattr(family, "value") else None
        return float(self._FALLBACK_PACK_VOLTAGE.get(family_str, 300))

    def _resolve_pack_voltage(self, for_logging: str = "") -> float:
        """Pick the best pack voltage we have, falling back by model family.

        Uses self.data (most recent coordinator refresh) as the source and
        logs when we fall back so a misbehaving voltage register is visible.
        """
        v = (self.data or {}).get("battery_voltage_v")
        if isinstance(v, (int, float)) and v > 100:
            return float(v)

        family = getattr(getattr(self, "_controller", None), "_model_family", None)
        family_str = family.value if family and hasattr(family, "value") else None
        fallback = self._FALLBACK_PACK_VOLTAGE.get(family_str, 300)
        _LOGGER.warning(
            "FoxESS%s: live battery voltage unavailable (got %r), "
            "falling back to %sV based on model family %s",
            f" {for_logging}" if for_logging else "",
            v,
            fallback,
            family_str or "UNKNOWN",
        )
        return float(fallback)

    async def force_charge(
        self,
        duration_minutes: int = 30,
        power_w: float = 0,
        min_timeout_seconds: int = 600,
    ) -> bool:
        """Set FoxESS to force charge mode.

        Args:
            duration_minutes: How long to charge
            power_w: Charge power in watts. If 0, reads max_charge_current from
                     the inverter and uses that (respects user's FoxESS app setting).
            min_timeout_seconds: Minimum hardware remote-control timeout.
        """
        async with self._modbus_lock, self._controller:
            if power_w <= 0 and self.data:
                # Use inverter's configured max charge current (set via FoxESS app)
                max_charge_a = self.data.get("max_charge_current_a")
                if max_charge_a and max_charge_a > 0:
                    voltage = self._resolve_pack_voltage("force_charge")
                    power_w = max_charge_a * voltage
                    _LOGGER.info(
                        "FoxESS force_charge using inverter max: %.0fA × %.0fV → %.0fW",
                        max_charge_a, voltage, power_w,
                    )
            if power_w <= 0:
                power_w = 5000  # Fallback default
            return await self._controller.force_charge(
                duration_minutes,
                power_w=power_w,
                min_timeout_seconds=min_timeout_seconds,
            )

    async def force_discharge(
        self,
        duration_minutes: int = 30,
        power_w: float = 0,
        min_timeout_seconds: int = 600,
    ) -> bool:
        """Set FoxESS to force discharge mode.

        Args:
            duration_minutes: How long to discharge
            power_w: Discharge power in watts. If 0, reads max_discharge_current from
                     the inverter and uses that (respects user's FoxESS app setting).
        """
        async with self._modbus_lock, self._controller:
            if power_w <= 0 and self.data:
                # Use inverter's configured max discharge current (set via FoxESS app)
                max_discharge_a = self.data.get("max_discharge_current_a")
                if max_discharge_a and max_discharge_a > 0:
                    voltage = self._resolve_pack_voltage("force_discharge")
                    power_w = max_discharge_a * voltage
                    _LOGGER.info(
                        "FoxESS force_discharge using inverter max: %.0fA × %.0fV → %.0fW",
                        max_discharge_a, voltage, power_w,
                    )
            if power_w <= 0:
                power_w = 5000  # Fallback default
            return await self._controller.force_discharge(
                duration_minutes,
                power_w=power_w,
                min_timeout_seconds=min_timeout_seconds,
            )

    async def restore_normal(self) -> bool:
        """Restore FoxESS to normal (Self Use) operation."""
        async with self._modbus_lock, self._controller:
            return await self._controller.restore_normal()

    def _abandon_foxess_idle_hold(self) -> None:
        abandon = getattr(self._controller, "abandon_remote_idle_hold", None)
        if callable(abandon):
            abandon()

    def _foxess_monitoring_mode_active(self) -> bool:
        """Return whether this entry is configured for read-only monitoring."""
        entry_id = getattr(self, "_entry_id", None)
        config_entries = getattr(getattr(self, "hass", None), "config_entries", None)
        get_entry = getattr(config_entries, "async_get_entry", None)
        if not entry_id or not callable(get_entry):
            return False
        entry = get_entry(entry_id)
        if entry is None:
            return False
        return bool(
            entry.options.get(
                CONF_MONITORING_MODE,
                entry.data.get(CONF_MONITORING_MODE, False),
            )
        )

    async def _refresh_foxess_idle_hold(self) -> None:
        """Keep a PQ1 IDLE hold alive before its inverter watchdog expires.

        Called with the Modbus lock held and the controller connected. A
        failed refresh stays pending and is retried on the next poll; the
        inverter watchdog bounds the previous command meanwhile.
        """
        refresh = getattr(self._controller, "refresh_remote_idle_hold", None)
        if refresh is None:
            return
        if self._foxess_monitoring_mode_active():
            # Monitoring Mode forbids battery writes: abandon the hold (no
            # write), including one displaced by curtailment, so the inverter
            # watchdog ends it and it is not renewed or resumed later.
            self._abandon_foxess_idle_hold()
            return
        due = getattr(self._controller, "remote_idle_hold_due", None)
        if callable(due) and not due():
            return
        try:
            result = await refresh()
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.warning("FoxESS IDLE hold refresh failed: %s", err)
            return
        if result is False:
            _LOGGER.warning("FoxESS IDLE hold refresh was not confirmed")

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set minimum SOC (backup reserve)."""
        async with self._modbus_lock, self._controller:
            return await self._controller.set_backup_reserve(percent)

    async def set_backup_mode(self) -> bool:
        """Set FoxESS to Backup mode (IDLE — prevents self-consumption discharge)."""
        async with self._modbus_lock, self._controller:
            return await self._controller.set_backup_mode()

    async def set_no_discharge_mode(self) -> bool:
        """Block FoxESS self-consumption discharge while still allowing charge."""
        async with self._modbus_lock, self._controller:
            return await self._controller.set_backup_mode()

    async def restore_no_discharge_mode(self) -> bool:
        """Restore FoxESS from scheduled EV no-discharge preserve mode."""
        async with self._modbus_lock, self._controller:
            return await self._controller.restore_work_mode_from_idle()

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore work mode to Self Use after IDLE Backup mode."""
        async with self._modbus_lock, self._controller:
            return await self._controller.restore_work_mode_from_idle()

    async def set_work_mode(self, mode: int) -> bool:
        """Set FoxESS work mode."""
        async with self._modbus_lock, self._controller:
            return await self._controller.set_work_mode(mode)

    async def set_charge_rate_limit(self, amps: float) -> bool:
        """Set maximum charge current in amps."""
        async with self._modbus_lock, self._controller:
            return await self._controller.set_charge_rate_limit(amps)

    async def set_discharge_rate_limit(self, amps: float) -> bool:
        """Set maximum discharge current in amps."""
        async with self._modbus_lock, self._controller:
            return await self._controller.set_discharge_rate_limit(amps)

    async def curtail(self, home_load_w: int | None = None) -> bool:
        """Apply FoxESS solar export curtailment via the shared Modbus session."""
        async with self._modbus_lock, self._controller:
            return await self._controller.curtail(home_load_w)

    async def restore_curtailment(self) -> bool:
        """Restore FoxESS solar export after curtailment via the shared Modbus session."""
        async with self._modbus_lock, self._controller:
            if self._foxess_monitoring_mode_active():
                # Never resume a displaced PQ1 IDLE hold in Monitoring Mode.
                self._abandon_foxess_idle_hold()
            return await self._controller.restore()

    async def async_shutdown(self) -> None:
        """Disconnect from FoxESS system on shutdown."""
        await self._controller.disconnect()


class CustomEntityEnergyCoordinator(DataUpdateCoordinator):
    """Expose custom external-controller telemetry through standard sensors."""

    def __init__(
        self,
        hass: HomeAssistant,
        source_entities: dict[str, str],
        entry_id: str,
        power_multipliers: dict[str, float] | None = None,
    ) -> None:
        self._entry_id = entry_id
        self._source_entities = {
            key: str(entity_id or "").strip()
            for key, entity_id in source_entities.items()
        }
        self._power_multipliers = dict(power_multipliers or {})
        self._energy_acc = EnergyAccumulator(hass, f"custom_{entry_id}", entry_id)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_custom_entity_energy",
            update_interval=UPDATE_INTERVAL_ENERGY,
        )

    def _read_numeric_state(self, key: str) -> tuple[float | None, str]:
        """Return one selected entity's numeric value and unit."""
        entity_id = self._source_entities.get(key, "")
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in (None, "", "unknown", "unavailable"):
            return None, entity_id
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None, entity_id
        if not math.isfinite(value):
            return None, entity_id
        unit = str((state.attributes or {}).get("unit_of_measurement") or "")
        return value, unit

    async def _async_update_data(self) -> dict[str, Any]:
        """Read and normalize the five configured custom telemetry entities."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        raw_values: dict[str, float] = {}
        units: dict[str, str] = {}
        missing: list[str] = []
        for key in (
            "battery_level",
            "battery_power",
            "grid_power",
            "solar_power",
            "load_power",
        ):
            value, unit_or_entity = self._read_numeric_state(key)
            if value is None:
                missing.append(unit_or_entity or key)
                continue
            raw_values[key] = value
            units[key] = unit_or_entity

        if missing:
            raise UpdateFailed("custom_missing_entities:" + ",".join(missing))

        solar_kw = normalize_custom_power_kw(
            raw_values["solar_power"], units["solar_power"]
        )
        grid_kw = normalize_custom_power_kw(
            raw_values["grid_power"], units["grid_power"]
        )
        battery_kw = normalize_custom_power_kw(
            raw_values["battery_power"], units["battery_power"]
        )
        load_kw = normalize_custom_power_kw(
            raw_values["load_power"], units["load_power"]
        )
        if None in (solar_kw, grid_kw, battery_kw, load_kw):
            raise UpdateFailed("custom_invalid_power_value")
        solar_kw = max(0.0, solar_kw)
        load_kw = max(0.0, load_kw)
        grid_kw *= self._power_multipliers.get("grid_power", 1.0)
        battery_kw *= self._power_multipliers.get("battery_power", 1.0)
        battery_level = max(0.0, min(100.0, raw_values["battery_level"]))

        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=True,
            )
        buy, sell = _get_current_prices(self.hass, self._entry_id)
        _update_energy_accumulator_with_ev_load(
            self._energy_acc,
            self.hass,
            self._entry_id,
            solar_kw,
            grid_kw,
            battery_kw,
            load_kw,
            buy,
            sell,
        )
        data = {
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": battery_level,
            "telemetry_observed_at": {
                key: oldest_entity_report(self.hass, self._source_entities.get(key))
                for key in ("battery_level", "battery_power")
            },
            "source_entities": dict(self._source_entities),
            "energy_summary": self._energy_acc.as_dict(),
            "last_update": dt_util.utcnow(),
        }
        _LOGGER.debug(
            "Custom entity data: solar=%.2f kW, grid=%.2f kW, "
            "battery=%.2f kW (%.0f%%), load=%s kW",
            solar_kw,
            grid_kw,
            battery_kw,
            battery_level,
            load_kw,
        )
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(data)
        return data


class NativeBatteryIntegrationReadinessMixin:
    """Shared startup guard for battery paths owned by another HA integration."""

    uses_native_battery_integration = True

    def _native_integration_enabled(self) -> bool:
        """Return whether this coordinator is using an upstream HA integration."""
        return True

    def _native_live_telemetry_ready(self) -> bool:
        """Read the upstream entity surface again immediately before a write."""
        controller = getattr(self, "_controller", None)
        checker = getattr(controller, "telemetry_ready", None)
        return bool(checker()) if callable(checker) else True

    def _native_control_surface_ready(self) -> bool:
        """Return whether command entities are available, when separately known."""
        return True

    def startup_control_ready(self) -> bool:
        """Return True only after live native telemetry has completed startup."""
        if not self._native_integration_enabled():
            return True
        data = getattr(self, "data", None)
        if not isinstance(data, dict) or data.get("telemetry_ready") is not True:
            return False
        try:
            return (
                self._native_live_telemetry_ready()
                and self._native_control_surface_ready()
            )
        except Exception as exc:
            _LOGGER.debug(
                "Native battery readiness check is still unavailable: %s",
                exc,
            )
            return False

    def _native_control_allowed(self, operation: str) -> bool:
        """Refuse a write while the upstream integration is still restoring."""
        if self.startup_control_ready():
            return True
        _LOGGER.warning(
            "%s deferred — native Home Assistant battery integration "
            "telemetry/control is not ready",
            operation,
        )
        return False

    def _native_stale_data(self) -> dict[str, Any] | None:
        """Return stale display data marked unsafe for optimization/control."""
        data = getattr(self, "data", None)
        if not isinstance(data, dict):
            return None
        stale = dict(data)
        stale["telemetry_ready"] = False
        if "grid_power_valid" in stale:
            stale["grid_power_valid"] = False
        return stale


class DiscoveredEntityEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    CustomEntityEnergyCoordinator,
):
    """Monitoring-only normalized telemetry from a selected HA integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        source_entities: dict[str, str],
        entry_id: str,
        *,
        profile_id: str,
        power_multipliers: dict[str, float] | None = None,
    ) -> None:
        self.profile_id = profile_id
        super().__init__(
            hass,
            source_entities,
            entry_id,
            power_multipliers=power_multipliers,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        data = await super()._async_update_data()
        data["telemetry_ready"] = True
        data["connection_profile_id"] = self.profile_id
        data["monitoring_only"] = True
        return data

    def _unsupported_control(self, operation: str) -> bool:
        _LOGGER.warning(
            "%s is unavailable for monitoring-only battery profile %s",
            operation,
            self.profile_id,
        )
        return False

    async def force_charge(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("force_charge")

    async def force_discharge(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("force_discharge")

    async def restore_normal(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("restore_normal")

    async def set_backup_reserve(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("set_backup_reserve")

    async def set_backup_mode(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("set_backup_mode")

    async def restore_work_mode_from_idle(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("restore_work_mode_from_idle")

    async def set_work_mode(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("set_work_mode")

    async def set_charge_rate_limit(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("set_charge_rate_limit")

    async def set_discharge_rate_limit(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("set_discharge_rate_limit")

    async def curtail(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("curtail")

    async def restore_curtailment(self, *args: Any, **kwargs: Any) -> bool:
        return self._unsupported_control("restore_curtailment")

    async def async_shutdown(self) -> None:
        await self._energy_acc.async_flush()

    def async_start_teslemetry_stream(self) -> None:
        """Compatibility no-op for Tesla monitoring profiles."""


class SolplanetTelemetryCoordinator(DiscoveredEntityEnergyCoordinator):
    """Read Solplanet telemetry without enabling any battery writes."""

    @staticmethod
    def _power_unit_supported(unit: str) -> bool:
        return unit.strip().lower() in {
            "w", "watt", "watts", "kw", "kilowatt", "kilowatts",
            "mw", "megawatt", "megawatts",
        }

    def _set_load_source(self, source: str) -> None:
        if source == "solar_battery_estimate" and getattr(self, "_load_source", None) != source:
            _LOGGER.warning(
                "Solplanet inverter AC or grid power is unavailable or has an unsupported unit; "
                "estimating load from solar, grid and battery power"
            )
        self._load_source = source

    def _read_numeric_state(self, key: str) -> tuple[float | None, str]:
        value, unit = super()._read_numeric_state(key)
        if key != "load_power":
            return value, unit
        if value is not None:
            self._set_load_source("direct")
            return value, unit
        inverter, inverter_unit = super()._read_numeric_state("inverter_power")
        grid, grid_unit = super()._read_numeric_state("grid_power")
        if (
            inverter is not None
            and grid is not None
            and self._power_unit_supported(inverter_unit)
            and self._power_unit_supported(grid_unit)
        ):
            inverter_kw = normalize_custom_power_kw(inverter, inverter_unit)
            grid_kw = normalize_custom_power_kw(grid, grid_unit)
            if inverter_kw is not None and grid_kw is not None:
                self._set_load_source("inverter_grid")
                return max(0.0, inverter_kw + grid_kw), "kW"
        self._set_load_source("solar_battery_estimate")
        powers = []
        for role in ("solar_power", "grid_power", "battery_power"):
            raw, source_unit = super()._read_numeric_state(role)
            if raw is None:
                return None, unit
            power = normalize_custom_power_kw(raw, source_unit)
            if power is None:
                return None, unit
            powers.append(max(0.0, power) if role == "solar_power" else power)
        return max(0.0, sum(powers)), "kW"

    async def _async_update_data(self) -> dict[str, Any]:
        measured_load, _ = super()._read_numeric_state("load_power")
        data = await super()._async_update_data()
        data["load_power_estimated"] = measured_load is None
        data["solplanet_load_source"] = self._load_source
        data["raw_home_load_power"] = data["load_power"]
        data["site_load_power"] = data["load_power"]
        data["home_load_basis"] = "includes_ev"
        data["control_available"] = False
        data["battery_soh"], _ = super()._read_numeric_state("battery_soh")
        return data

    def startup_control_ready(self) -> bool:
        return False


class FoxESSEntityEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for FoxESS via nathanmarlor/foxess_modbus entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        foxess_entry_id: str | None = None,
        entity_prefix: str = "",
        entry_id: str = "",
    ) -> None:
        from .inverters.foxess_entity import FoxESSEntityController

        self._entry_id = entry_id
        self._controller = FoxESSEntityController(
            hass,
            foxess_entry_id=foxess_entry_id,
            entity_prefix=entity_prefix,
        )
        self._energy_acc = EnergyAccumulator(hass, "foxess_entity", entry_id)
        self._ct2_energy_acc = EnergyAccumulator(hass, "foxess_entity_ct2")
        self._validated = False

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_foxess_entity_energy",
            update_interval=timedelta(seconds=30),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Return FoxESS data assembled from foxess_modbus entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()
        if not self._ct2_energy_acc._last_update:
            await self._ct2_energy_acc.async_restore()

        try:
            if not self._validated:
                await self._controller.connect()
                self._validated = True
            status = self._controller.get_status()
        except Exception as exc:
            stale = self._native_stale_data()
            if stale:
                _LOGGER.warning(
                    "FoxESS entity bridge read failed, returning stale data: %s",
                    exc,
                )
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(f"FoxESS entity bridge read failed: {exc}") from exc

        telemetry_ready = status.get("telemetry_ready") is True
        solar_kw = status.get("solar_power", 0.0) or 0.0
        ct2_kw = _finite_float(status.get("ct2_power", 0.0)) or 0.0
        positive_ct2_kw = max(0.0, ct2_kw)
        grid_kw, grid_power_valid = _foxess_entity_grid_power_valid(
            telemetry_ready,
            status.get("grid_power"),
        )
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )
            self._ct2_energy_acc.update(
                positive_ct2_kw,
                0.0,
                0.0,
                0.0,
            )
        energy_summary = self._energy_acc.as_dict()
        ct2_energy_summary = self._ct2_energy_acc.as_dict()
        _merge_foxess_entity_daily_energy(
            energy_summary,
            status,
            ct2_energy_summary,
        )

        data = {
            "telemetry_ready": telemetry_ready,
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "grid_power_valid": grid_power_valid,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "telemetry_observed_at": status.get("telemetry_observed_at", {}),
            "last_update": dt_util.utcnow(),
            "ct2_power": ct2_kw,
            "battery_voltage_v": status.get("battery_voltage_v"),
            "battery_temperature": status.get("battery_temperature"),
            "battery_soh": status.get("battery_soh"),
            "backup_reserve": status.get("backup_reserve"),
            "min_soc": status.get("min_soc"),
            "mode": status.get("mode"),
            "work_mode": status.get("work_mode"),
            "work_mode_name": status.get("work_mode_name"),
            "max_charge_current_a": status.get("max_charge_current_a"),
            "max_discharge_current_a": status.get("max_discharge_current_a"),
            "energy_summary": energy_summary,
        }
        for key in (
            "battery_max_charge_power_w",
            "battery_max_charge_power",
            "battery_max_discharge_power_w",
            "battery_max_discharge_power",
        ):
            if status.get(key) is not None:
                data[key] = status[key]
        for idx in range(1, 7):
            for suffix in ("power", "voltage", "current"):
                key = f"pv{idx}_{suffix}"
                if status.get(key) is not None:
                    data[key] = status[key]

        _LOGGER.debug(
            "FoxESS entity data: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%.0f%%), load=%s kW, mode=%s",
            data["solar_power"],
            data["grid_power"],
            data["battery_power"],
            data["battery_level"],
            data["load_power"],
            data.get("work_mode_name", "?"),
        )

        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(data)
        return data

    async def force_charge(
        self,
        duration_minutes: int = 30,
        power_w: float = 0,
        min_timeout_seconds: float | None = None,
    ) -> bool:
        if not self._native_control_allowed("FoxESS force_charge"):
            return False
        return await self._controller.force_charge(duration_minutes, power_w)

    async def force_discharge(
        self,
        duration_minutes: int = 30,
        power_w: float = 0,
        min_timeout_seconds: float | None = None,
    ) -> bool:
        if not self._native_control_allowed("FoxESS force_discharge"):
            return False
        return await self._controller.force_discharge(duration_minutes, power_w)

    async def restore_normal(self) -> bool:
        if not self._native_control_allowed("FoxESS restore_normal"):
            return False
        return await self._controller.restore_normal()

    async def set_backup_reserve(self, percent: int) -> bool:
        if not self._native_control_allowed("FoxESS set_backup_reserve"):
            return False
        return await self._controller.set_backup_reserve(percent)

    async def get_backup_reserve(self) -> int | None:
        return await self._controller.get_backup_reserve()

    async def set_backup_mode(self) -> bool:
        if not self._native_control_allowed("FoxESS set_backup_mode"):
            return False
        return await self._controller.set_backup_mode()

    async def restore_work_mode_from_idle(self) -> bool:
        if not self._native_control_allowed("FoxESS restore_work_mode_from_idle"):
            return False
        return await self._controller.restore_work_mode_from_idle()

    async def set_work_mode(self, mode: int | str) -> bool:
        if not self._native_control_allowed("FoxESS set_work_mode"):
            return False
        return await self._controller.set_work_mode(mode)

    async def set_operation_mode(self, mode: str) -> bool:
        if not self._native_control_allowed("FoxESS set_operation_mode"):
            return False
        return await self._controller.set_operation_mode(mode)

    async def set_charge_rate_limit(self, amps: float) -> bool:
        if not self._native_control_allowed("FoxESS set_charge_rate_limit"):
            return False
        return await self._controller.set_charge_rate_limit(amps)

    async def set_discharge_rate_limit(self, amps: float) -> bool:
        if not self._native_control_allowed("FoxESS set_discharge_rate_limit"):
            return False
        return await self._controller.set_discharge_rate_limit(amps)

    async def curtail(self, home_load_w: int | None = None) -> bool:
        if not self._native_control_allowed("FoxESS curtail"):
            return False
        return await self._controller.curtail(home_load_w)

    async def restore_curtailment(self, *, owned_export_limit_only: bool = False) -> bool:
        if not self._native_control_allowed("FoxESS restore_curtailment"):
            return False
        return await self._controller.restore(owned_export_limit_only=owned_export_limit_only)

    async def async_shutdown(self) -> None:
        await self._energy_acc.async_flush()
        await self._ct2_energy_acc.async_flush()
        await self._controller.disconnect()


class FoxESSCloudEnergyCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch and control FoxESS systems through FoxESS Cloud."""

    # FoxESS allows about 1,440 Open API calls a day per inverter. Polling
    # every minute would spend all of them, leaving none for control writes.
    POLL_INTERVAL = timedelta(seconds=120)
    # Cloud curtailment is a saved schedule and export limit, not a Modbus
    # remote-control command with a 600s timeout, so it needs no timed re-apply.
    curtailment_expires = False

    def __init__(
        self,
        hass: HomeAssistant,
        api_key: str,
        device_sn: str,
        entry_id: str = "",
    ) -> None:
        """Initialize the cloud coordinator."""
        from .foxess_api import FoxESSCloudClient

        self._entry_id = entry_id
        self.device_sn = device_sn
        self._client = FoxESSCloudClient(
            api_key=api_key,
            device_sn=device_sn,
            session=async_get_clientsession(hass),
        )
        # Keep compatibility with older curtailment code paths that reached for
        # foxess_coordinator._controller.curtail()/restore().
        self._controller = self
        self._energy_acc = EnergyAccumulator(hass, "foxess_cloud", entry_id)
        self._store = Store(hass, 1, f"{DOMAIN}.foxess_cloud.{entry_id}") if entry_id else None
        self._stored_scheduler_groups: list[dict] | None = None
        self._last_backup_reserve = 10

        super().__init__(
            hass,
            _LOGGER,
            name="FoxESS Cloud Energy",
            update_interval=self.POLL_INTERVAL,
        )

    @staticmethod
    def _to_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _real_data_map(payload: Any) -> dict[str, Any]:
        """Flatten FoxESS realtime response variants into variable -> value."""
        if isinstance(payload, dict) and isinstance(payload.get("datas"), list):
            rows = payload["datas"]
        elif isinstance(payload, list) and payload:
            first = payload[0]
            rows = first.get("datas", []) if isinstance(first, dict) else []
        elif isinstance(payload, dict):
            result = payload.get("data") or payload.get("result")
            if isinstance(result, list) and result:
                rows = result[0].get("datas", []) if isinstance(result[0], dict) else []
            else:
                rows = []
        else:
            rows = []

        data = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            key = item.get("variable") or item.get("key") or item.get("name")
            if key:
                data[str(key)] = item.get("value")
        return data

    @staticmethod
    def _soc_from_values(values: dict[str, Any]) -> float | None:
        """Return battery SoC (%) from a flattened realtime map, or None if absent.

        FoxESS Cloud realtime can omit the SoC variable for a device (cloud lag,
        model variant, or a transient gap) or return it as null. Distinguish a
        missing reading from a genuine 0% so callers can keep the previous SOC
        instead of telling the optimizer the battery is empty.
        """
        raw = values.get("SoC")
        if raw is None:
            raw = values.get("soc")
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    async def _load_stored_scheduler(self) -> None:
        if self._stored_scheduler_groups is not None or not self._store:
            return
        try:
            stored = await self._store.async_load()
        except Exception as err:
            _LOGGER.debug("FoxESS Cloud: failed to load stored scheduler state: %s", err)
            stored = None
        self._stored_scheduler_groups = (stored or {}).get("scheduler_groups")

    async def _save_current_scheduler(self) -> None:
        """Persist current non-hidden scheduler groups before a temporary action."""
        if self._stored_scheduler_groups:
            return
        try:
            from .foxess_api import filter_public_scheduler_groups

            result = await self._client.get_scheduler()
            groups = []
            if isinstance(result, dict):
                groups = result.get("groups") or result.get("schedulerList") or []
            self._stored_scheduler_groups = filter_public_scheduler_groups(groups)
            if self._store:
                await self._store.async_save({"scheduler_groups": self._stored_scheduler_groups})
        except Exception as err:
            _LOGGER.warning("FoxESS Cloud: failed to snapshot scheduler before control action: %s", err)
            self._stored_scheduler_groups = []

    async def _restore_stored_scheduler(self) -> bool:
        await self._load_stored_scheduler()
        if self._stored_scheduler_groups is not None:
            await self._client.set_scheduler_v3(self._stored_scheduler_groups)
        if self._store:
            await self._store.async_save({"scheduler_groups": []})
        self._stored_scheduler_groups = []
        return True

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch FoxESS Cloud realtime data."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        try:
            raw = await self._client.get_real_data()
            values = self._real_data_map(raw)

            def _first_present(*keys: str) -> Any:
                for key in keys:
                    val = values.get(key)
                    if val is not None:
                        return val
                return None

            solar_kw = self._to_float(values.get("pvPower") or values.get("generationPower")) / 1000.0
            load_kw = self._to_float(values.get("loadsPower")) / 1000.0

            # Battery power: FoxESS exposes different variables per model. KH/K-series
            # report invBatPower (or split batChargePower/batDischargePower) rather than
            # batPower, so reading batPower alone yields 0 on those units. Prefer the
            # signed inverter-battery reading, then fall back to charge/discharge
            # magnitudes. Positive = discharging, matching the PowerSync convention.
            inv_bat = _first_present("invBatPower", "batPower")
            if inv_bat is not None:
                battery_kw = self._to_float(inv_bat) / 1000.0
                battery_power_measured = _finite_float(inv_bat) is not None
            else:
                charge = _first_present("batChargePower", "chargePower")
                discharge = _first_present("batDischargePower", "dischargePower")
                charge_kw = self._to_float(charge) / 1000.0
                discharge_kw = self._to_float(discharge) / 1000.0
                battery_kw = discharge_kw - charge_kw
                battery_power_measured = (
                    _finite_float(charge) is not None and _finite_float(discharge) is not None
                )

            # Grid power: prefer a finite meter reading; otherwise compute the
            # net value only when both finite import and feed-in readings exist.
            # Do not turn malformed/missing values into a valid zero.
            meter = _first_present("meterPower")
            grid_kw, grid_power_valid = _foxess_cloud_grid_power(
                meter,
                values.get("gridConsumptionPower"),
                values.get("feedinPower"),
            )

            # If FoxESS Cloud realtime returned no usable SoC, keep the previous
            # readings rather than reporting SOC=0% — a 0% reading makes the
            # optimizer think the battery is empty and schedule IDLE. This mirrors
            # the Sungrow/Sigenergy Modbus coordinators' missing-battery-data guard.
            soc = self._soc_from_values(values)
            if soc is None:
                if self.data:
                    _LOGGER.warning(
                        "FoxESS Cloud realtime returned no battery SoC — keeping previous readings"
                    )
                    stale_data = dict(self.data)
                    stale_data["telemetry_ready"] = False
                    stale_data["grid_power_valid"] = False
                    if getattr(self, "_additional_solar_enabled", False) is True:
                        return self._energy_acc.invalidate_site_solar(stale_data)
                    return stale_data
                raise UpdateFailed(
                    "FoxESS Cloud realtime returned no battery SoC — no data available"
                )

            if getattr(self, "_additional_solar_enabled", False) is True:
                solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                    self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                    already_included=False,
                    primary_valid=_finite_float(_first_present("pvPower", "generationPower")) is not None,
                )
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                solar_kw,
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )
            acc = self._energy_acc.as_dict()

            charge_total = self._to_float(values.get("chargeEnergyToTal"), acc["charge_today_kwh"])
            discharge_total = self._to_float(values.get("dischargeEnergyToTal"), acc["discharge_today_kwh"])
            acc["charge_today_kwh"] = charge_total
            acc["discharge_today_kwh"] = discharge_total

            observed_at = dt_util.utcnow()
            data = {
                "solar_power": max(0, solar_kw),
                "grid_power": grid_kw,
                "grid_power_valid": grid_power_valid,
                "battery_power": battery_kw,
                "load_power": load_kw,
                "battery_level": soc,
                "last_update": observed_at,
                "telemetry_observed_at": {
                    "battery_level": observed_at if 0 <= soc <= 100 else None,
                    "battery_power": observed_at if battery_power_measured else None,
                },
                "work_mode": values.get("workMode"),
                "work_mode_name": values.get("workMode"),
                "energy_summary": acc,
                "cloud_backend": True,
            }
            _LOGGER.debug(
                "FoxESS Cloud data: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW, load=%s kW, soc=%.0f%%",
                data["solar_power"], data["grid_power"], data["battery_power"],
                data["load_power"], data["battery_level"],
            )
            if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
                return self._energy_acc.publish_site_solar(data)
            return data
        except Exception as err:
            raise UpdateFailed(f"Error fetching FoxESS Cloud energy data: {err}") from err

    async def force_charge(
        self,
        duration_minutes: int = 30,
        power_w: float = 0,
        min_timeout_seconds: int = 600,
    ) -> bool:
        """Set FoxESS to force charge mode through Scheduler V3."""
        await self._save_current_scheduler()
        await self._client.force_charge(
            duration_minutes,
            power_w=power_w,
            target_soc=100,
            min_soc=self._last_backup_reserve,
        )
        return True

    async def force_discharge(
        self,
        duration_minutes: int = 30,
        power_w: float = 0,
        min_timeout_seconds: int = 600,
    ) -> bool:
        """Set FoxESS to force discharge mode through Scheduler V3."""
        await self._save_current_scheduler()
        await self._client.force_discharge(
            duration_minutes,
            power_w=power_w,
            target_soc=self._last_backup_reserve,
            min_soc=self._last_backup_reserve,
        )
        return True

    async def restore_normal(self) -> bool:
        """Restore scheduler state and set SelfUse mode."""
        await self._restore_stored_scheduler()
        await self._client.set_work_mode("SelfUse")
        return True

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set minimum SOC through FoxESS Cloud."""
        value = int(max(0, min(100, percent)))
        self._last_backup_reserve = value
        await self._client.set_battery_soc(value, value)
        return True

    async def set_backup_mode(self) -> bool:
        """Set FoxESS Backup mode through cloud settings."""
        await self._client.set_work_mode("Backup")
        return True

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore work mode to SelfUse after idle hold."""
        return await self.restore_normal()

    async def set_work_mode(self, mode: int | str) -> bool:
        """Set FoxESS work mode through cloud settings."""
        mode_map = {0: "SelfUse", 1: "FeedIn", 2: "Backup"}
        cloud_mode = mode_map.get(mode, mode)
        await self._client.set_work_mode(cloud_mode)
        return True

    async def set_charge_rate_limit(self, amps: float) -> bool:
        """Set maximum charge current in amps."""
        await self._client.set_device_setting("MaxSetChargeCurrent", float(amps))
        return True

    async def set_discharge_rate_limit(self, amps: float) -> bool:
        """Set maximum discharge current in amps."""
        await self._client.set_device_setting("MaxSetDischargeCurrent", float(amps))
        return True

    async def curtail(self, home_load_w: int | None = None) -> bool:
        """Curtail export through FoxESS Cloud export limit settings.

        On FoxESS the ``ExportLimit`` key is the export ceiling in watts (not a
        0/1 enable). ``ExportLimitPower``/``ActivePowerLimit`` are best-effort —
        not every model exposes them — so writes that report the key unsupported
        are tolerated rather than aborting the curtailment.
        """
        await self._save_current_scheduler()
        limit = max(0, float(home_load_w or 0))
        await self._client.set_device_setting("ExportLimit", limit)
        await self._client.set_device_setting_optional("ExportLimitPower", limit)
        await self._client.set_device_setting_optional("ActivePowerLimit", limit)
        await self._client.set_scheduler_v3(
            [
                {
                    "startHour": 0,
                    "startMinute": 0,
                    "endHour": 23,
                    "endMinute": 59,
                    "workMode": "SelfUse",
                    "exportLimit": limit,
                    "pvLimit": limit,
                    "minSocOnGrid": self._last_backup_reserve,
                }
            ]
        )
        return True

    async def restore(self) -> bool:
        """Compatibility alias for curtailment restore."""
        return await self.restore_curtailment()

    async def restore_curtailment(self) -> bool:
        """Restore export limit after cloud curtailment."""
        await self._restore_stored_scheduler()
        await self._client.set_device_setting("ExportLimit", 30000)
        await self._client.set_device_setting_optional("ExportLimitPower", 30000)
        await self._client.set_device_setting_optional("ActivePowerLimit", 30000)
        return True

    async def async_shutdown(self) -> None:
        """Shutdown cloud coordinator."""
        await self._energy_acc.async_flush()
        await self._client.close()


class GoodWeEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Coordinator to fetch GoodWe battery system data via goodwe library.

    Polls the GoodWe inverter to get real-time power data (solar, battery,
    grid, load), battery SOC, and provides battery control.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int = 8899,
        comm_addr: int = 0,
        entry_id: str = "",
        ems_entity_prefix: str | None = None,
        entity_telemetry_prefix: str | None = None,
        solar_override_entity: str | None = None,
        curtailment_method: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.host = host
        self.port = port
        self._entry_id = entry_id
        # Optional whole-site solar sensor.  The GoodWe only measures the panels
        # wired to it, so an AC-coupled array (e.g. Enphase) is invisible and
        # load is under-reported by the same amount.  See inverters/entity_override.py.
        self._solar_override_entity = (solar_override_entity or "").strip()
        # When ems_entity_prefix is set (e.g. "goodwe"), control commands are
        # relayed through the community GoodWe HA integration's EMS entities
        # (select.<prefix>_ems_mode, number.<prefix>_ems_power_limit) instead of
        # opening a direct UDP connection.  This is necessary when the inverter is
        # only reachable via a Modbus TCP gateway — the EMS mode registers accept
        # Modbus TCP writes whereas the standard operation-mode registers do not.
        self._ems_prefix = ems_entity_prefix
        self._entity_telemetry_prefix = (entity_telemetry_prefix or "").strip()
        self._using_entity_telemetry = bool(self._entity_telemetry_prefix)
        self._controller = None
        self._telemetry_controller = None
        if self._using_entity_telemetry:
            from .inverters.goodwe_entity import GoodWeEntityTelemetryController

            self._telemetry_controller = GoodWeEntityTelemetryController(
                hass,
                entity_prefix=self._entity_telemetry_prefix,
            )
            if self._ems_prefix:
                from .inverters.goodwe_shared import GoodWeSharedController

                self._controller = GoodWeSharedController(
                    hass, self._ems_prefix, self._telemetry_controller,
                    curtailment_method=curtailment_method or "export_limit",
                    entry_id=entry_id,
                    control_allowed=lambda: self._native_control_allowed("GoodWe shared control"),
                )
        else:
            from .inverters.goodwe_battery import GoodWeBatteryController

            self._controller = GoodWeBatteryController(
                host=host,
                port=port,
                comm_addr=comm_addr,
                curtailment_method=curtailment_method or "export_limit",
                battery_hold_store=(
                    Store(hass, 1, f"{DOMAIN}.goodwe_battery_hold.{entry_id}")
                    if entry_id and not self._ems_prefix
                    else None
                ),
            )
            self._telemetry_controller = self._controller
        self._connected = False
        self._telemetry_validated = False
        self._entity_telemetry_rated_power_w: int | None = None
        self._entity_telemetry_rated_power_probe_attempted = False
        self._energy_acc = EnergyAccumulator(hass, "goodwe", entry_id)
        self._discharge_floor_pct: int = 10  # updated by set_backup_reserve

        super().__init__(
            hass,
            _LOGGER,
            name="GoodWe Energy",
            update_interval=timedelta(seconds=30),
        )

    def _native_integration_enabled(self) -> bool:
        return self._using_entity_telemetry or bool(self._ems_prefix)

    def _native_live_telemetry_ready(self) -> bool:
        if not self._using_entity_telemetry:
            return True
        checker = getattr(self._telemetry_controller, "telemetry_ready", None)
        return bool(checker()) if callable(checker) else False

    def _native_control_surface_ready(self) -> bool:
        if not self._ems_prefix:
            return True
        checker = getattr(getattr(self, "_controller", None), "control_surface_ready", None)
        if callable(checker) and not checker():
            return False
        unavailable = {"", "unknown", "unavailable", "none"}
        for entity_id in (
            f"select.{self._ems_prefix}_ems_mode",
            f"number.{self._ems_prefix}_ems_power_limit",
        ):
            state = self.hass.states.get(entity_id)
            if state is None or str(state.state).strip().lower() in unavailable:
                return False
        return True

    async def _probe_entity_telemetry_rated_power(self) -> int | None:
        """Best-effort one-time direct probe for GoodWe nameplate power."""
        if self._controller is None:
            return None
        if self._entity_telemetry_rated_power_probe_attempted:
            return self._entity_telemetry_rated_power_w

        self._entity_telemetry_rated_power_probe_attempted = True
        try:
            await asyncio.wait_for(self._controller.connect(), timeout=5.0)
            direct_data = await asyncio.wait_for(
                self._controller.get_runtime_data(),
                timeout=5.0,
            )
            rated_power_w = direct_data.get("rated_power_w")
            value = int(round(float(rated_power_w)))
            if value <= 0:
                raise ValueError("rated_power_w missing")
        except Exception as exc:
            if getattr(self._controller, "entity_ems_control", False):
                # Shared-client discovery is metadata-only. Retry after late
                # upstream entities/runtime arrive; never open another client.
                self._entity_telemetry_rated_power_probe_attempted = False
            _LOGGER.debug(
                "GoodWe entity telemetry rated-power probe failed; "
                "continuing without direct physical discharge limit: %s",
                exc,
            )
            return None

        self._entity_telemetry_rated_power_w = value
        _LOGGER.info(
            "GoodWe entity telemetry cached rated_power_w=%dW from its control client",
            value,
        )
        return value

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from GoodWe inverter."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()
        try:
            if self._using_entity_telemetry:
                if not self._telemetry_validated:
                    await self._telemetry_controller.connect()
                    self._telemetry_validated = True
                data = self._telemetry_controller.get_runtime_data()
                if not data.get("rated_power_w"):
                    rated_power_w = await self._probe_entity_telemetry_rated_power()
                    if rated_power_w:
                        data["rated_power_w"] = rated_power_w
            else:
                if not self._connected:
                    await self._controller.connect()
                    self._connected = True

                data = await self._controller.get_runtime_data()
                if not self._ems_prefix:
                    await self._recover_direct_battery_hold()

            solar_kw = data["solar_power"]
            grid_kw = data["grid_power"]
            battery_kw = data["battery_power"]
            load_kw = data["load_power"]
            telemetry_ready = (
                data.get("telemetry_ready") is True
                if self._using_entity_telemetry
                else True
            )

            # Optional whole-site solar override.  Never fall back silently to the
            # GoodWe-only figure: it would make the optimiser believe production
            # is low (nowcast derate / forecast learner), so an unreadable
            # override marks the sample invalid instead.
            solar_power_valid = True
            if self._solar_override_entity:
                from .inverters.entity_override import (
                    apply_site_solar_override,
                    read_power_entity_kw,
                )

                solar_kw, load_kw, solar_power_valid = apply_site_solar_override(
                    solar_kw,
                    load_kw,
                    read_power_entity_kw(self.hass, self._solar_override_entity),
                    grid_kw,
                    battery_kw,
                )

            if getattr(self, "_additional_solar_enabled", False) is True:
                solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                    self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                    already_included=False,
                    primary_valid=telemetry_ready and solar_power_valid and data.get("solar_power_valid") is not False,
                )
            # Accumulate daily energy from power readings (with cost tracking)
            if telemetry_ready and solar_power_valid:
                buy, sell = _get_current_prices(self.hass, self._entry_id)
                _update_energy_accumulator_with_ev_load(
                    self._energy_acc,
                    self.hass,
                    self._entry_id,
                    max(0, solar_kw),
                    grid_kw,
                    battery_kw,
                    load_kw,
                    buy,
                    sell,
                )

            energy_data = {
                "solar_power": solar_kw,
                "grid_power": grid_kw,
                "battery_power": battery_kw,
                "load_power": load_kw,
                "battery_level": data["battery_level"],
                "last_update": dt_util.utcnow(),
                # GoodWe-specific
                "battery_temperature": data.get("battery_temperature"),
                "battery_soh": data.get("battery_soh"),
                "model_name": data.get("model_name"),
                "serial_number": data.get("serial_number"),
                "rated_power_w": data.get("rated_power_w"),
                # Inverter nameplate rating as the BMS ceiling — GoodWe ET/EH
                # hybrid inverters match their battery's charge/discharge rate
                # to rated_power_w in practice, so reuse it as the force-mode
                # picker's Max value. Symmetric for charge + discharge.
                "battery_max_charge_power_w": data.get("rated_power_w"),
                "battery_max_discharge_power_w": data.get("rated_power_w"),
                "battery_max_charge_power": (
                    round(data["rated_power_w"] / 1000.0, 2)
                    if data.get("rated_power_w") else None
                ),
                "battery_max_discharge_power": (
                    round(data["rated_power_w"] / 1000.0, 2)
                    if data.get("rated_power_w") else None
                ),
                "energy_summary": self._energy_acc.as_dict(),
            }
            if self._native_integration_enabled():
                energy_data["telemetry_ready"] = telemetry_ready
            if self._solar_override_entity:
                # Same flag the Fronius coordinator uses; the optimiser skips
                # its solar nowcast derate and forecast learner when False.
                energy_data["solar_power_valid"] = solar_power_valid
            if data.get("work_mode") is not None:
                energy_data["work_mode"] = data.get("work_mode")
                energy_data["work_mode_name"] = data.get("work_mode_name")
            if data.get("entity_telemetry"):
                energy_data["entity_telemetry"] = True
            if "telemetry_observed_at" in data:
                energy_data["telemetry_observed_at"] = data["telemetry_observed_at"]
            for status_key, summary_key in (
                ("daily_solar_energy_kwh", "pv_today_kwh"),
                ("daily_grid_import_kwh", "grid_import_today_kwh"),
                ("daily_grid_export_kwh", "grid_export_today_kwh"),
                ("daily_battery_charge_kwh", "charge_today_kwh"),
                ("daily_battery_discharge_kwh", "discharge_today_kwh"),
            ):
                value = data.get(status_key)
                if isinstance(value, (int, float)) and value >= 0:
                    energy_data["energy_summary"][summary_key] = round(float(value), 3)

            _LOGGER.debug(
                "GoodWe data%s: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%.0f%%), load=%s kW",
                " (entity telemetry)" if self._using_entity_telemetry else "",
                energy_data["solar_power"],
                energy_data["grid_power"],
                energy_data["battery_power"],
                energy_data["battery_level"],
                energy_data["load_power"],
            )

            if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
                return self._energy_acc.publish_site_solar(energy_data)
            return energy_data

        except Exception as err:
            stale = (
                self._native_stale_data()
                if self._native_integration_enabled()
                else None
            )
            if self._using_entity_telemetry and stale:
                _LOGGER.warning(
                    "GoodWe entity telemetry read failed, returning stale data: %s",
                    err,
                )
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            if self._using_entity_telemetry:
                self._telemetry_validated = False
            else:
                self._connected = False
            raise UpdateFailed(f"Error fetching GoodWe data: {err}") from err

    def _goodwe_ems_mode_attempts(
        self,
        mode_entity: str,
        preferred_option: str,
        fallback_option: str | None = None,
    ) -> list[str]:
        """Return supported GoodWe EMS mode attempts in preference order."""
        attempts = [preferred_option]
        if fallback_option and fallback_option != preferred_option:
            attempts.append(fallback_option)

        state = self.hass.states.get(mode_entity)
        raw_options = state.attributes.get("options") if state else None
        if not isinstance(raw_options, (list, tuple, set)):
            return attempts

        options = {str(option) for option in raw_options}
        if preferred_option in options:
            return [preferred_option]
        if fallback_option and fallback_option in options:
            _LOGGER.warning(
                "GoodWe EMS mode %s is not exposed by %s; falling back to %s",
                preferred_option,
                mode_entity,
                fallback_option,
            )
            return [fallback_option]

        _LOGGER.warning(
            "GoodWe EMS modes %s are not exposed by %s (available: %s); trying %s",
            attempts,
            mode_entity,
            sorted(options),
            preferred_option,
        )
        return [preferred_option]

    async def _ems_set_mode(
        self,
        ems_option: str,
        power_w: float,
        fallback_option: str | None = None,
        reset_power_limit: bool = False,
        restore_operation_mode: bool = False,
    ) -> bool:
        """Control via the community GoodWe HA integration's EMS entities.

        Uses select.<prefix>_ems_mode and number.<prefix>_ems_power_limit.
        These registers accept Modbus TCP writes, unlike the standard
        operation-mode / work-mode registers which require UDP.
        """
        controller = getattr(self, "_controller", None)
        if getattr(controller, "entity_ems_control", False):
            return await controller.set_ems_mode(
                ems_option, power_w, fallback_option=fallback_option,
                reset_power_limit=reset_power_limit,
            )
        p = self._ems_prefix
        mode_entity = f"select.{p}_ems_mode"
        power_entity = f"number.{p}_ems_power_limit"

        # GoodWe EMS power limit register is 16-bit unsigned, max 32768 W
        GOODWE_EMS_MAX_W = 32768
        try:
            power_limit_log: int | str = "unchanged"
            expected_power_limit: int | None = None
            if power_w > 0:
                capped_w = min(int(power_w), GOODWE_EMS_MAX_W)
                await self.hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": power_entity, "value": capped_w},
                    blocking=True,
                )
                power_limit_log = capped_w
                expected_power_limit = capped_w
            elif reset_power_limit:
                state = self.hass.states.get(power_entity)
                rated_power_w = (self.data or {}).get("rated_power_w")
                try:
                    restore_limit = int(float(rated_power_w))
                    if restore_limit <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raw_max = state.attributes.get("max") if state else None
                    try:
                        restore_limit = int(float(raw_max))
                    except (TypeError, ValueError):
                        restore_limit = GOODWE_EMS_MAX_W
                restore_limit = max(1, min(restore_limit, GOODWE_EMS_MAX_W))
                try:
                    await self.hass.services.async_call(
                        "number", "set_value",
                        {"entity_id": power_entity, "value": restore_limit},
                        blocking=True,
                    )
                    power_limit_log = restore_limit
                    expected_power_limit = restore_limit
                except Exception as reset_exc:
                    _LOGGER.warning(
                        "GoodWe EMS control could not reset %s power limit to %dW: %s",
                        power_entity,
                        restore_limit,
                        reset_exc,
                    )
                    return False

            attempts = self._goodwe_ems_mode_attempts(
                mode_entity,
                ems_option,
                fallback_option,
            )
            last_exc: Exception | None = None
            for option in attempts:
                try:
                    await self.hass.services.async_call(
                        "select",
                        "select_option",
                        {"entity_id": mode_entity, "option": option},
                        blocking=True,
                    )
                    # A completed HA service call is only transport
                    # acknowledgement. Require the selected EMS mode and any
                    # written power limit to appear in the entity state before
                    # reporting this command successful.
                    readback_confirmed = False
                    # Entity state changes from the upstream GoodWe integration
                    # are asynchronous. A completed service call is only a
                    # transport acknowledgement, but a fixed 200 ms sampling
                    # window rejects an entity update that arrives shortly
                    # afterwards. Keep the command fail-closed while allowing
                    # a bounded, realistic state propagation interval.
                    readback_deadline = asyncio.get_running_loop().time() + 2.0
                    while True:
                        mode_state = self.hass.states.get(mode_entity)
                        actual_mode = (
                            str(mode_state.state).strip().casefold()
                            if mode_state is not None
                            else ""
                        )
                        expected_mode = str(option).strip().casefold()
                        power_confirmed = True
                        if expected_power_limit is not None:
                            power_state = self.hass.states.get(power_entity)
                            try:
                                power_confirmed = int(
                                    round(float(power_state.state))
                                ) == expected_power_limit
                            except (AttributeError, TypeError, ValueError):
                                power_confirmed = False
                        if actual_mode == expected_mode and power_confirmed:
                            readback_confirmed = True
                            break
                        remaining = (
                            readback_deadline
                            - asyncio.get_running_loop().time()
                        )
                        if remaining <= 0:
                            break
                        await asyncio.sleep(min(0.1, remaining))

                    if not readback_confirmed:
                        _LOGGER.warning(
                            "GoodWe EMS control readback did not confirm %s=%s power_limit=%sW",
                            mode_entity,
                            option,
                            power_limit_log,
                        )
                        continue
                    _LOGGER.info(
                        "GoodWe EMS control: set %s=%s power_limit=%sW",
                        mode_entity,
                        option,
                        power_limit_log,
                    )
                    if restore_operation_mode:
                        await self._ems_restore_operation_mode()
                    return True
                except Exception as select_exc:
                    last_exc = select_exc
                    if option != attempts[-1]:
                        _LOGGER.warning(
                            "GoodWe EMS control failed for %s=%s; trying %s: %s",
                            mode_entity,
                            option,
                            attempts[-1],
                            select_exc,
                        )

            if last_exc:
                raise last_exc
            return False
        except Exception as exc:
            _LOGGER.error("GoodWe EMS control failed (%s=%s): %s", mode_entity, ems_option, exc)
            return False

    async def _ems_restore_operation_mode(self) -> None:
        """Best-effort restore of the companion GoodWe operation-mode select."""
        p = self._ems_prefix
        operation_entity = f"select.{p}_inverter_operation_mode"
        state = self.hass.states.get(operation_entity)
        if state is None:
            return

        raw_options = state.attributes.get("options")
        options = raw_options if isinstance(raw_options, (list, tuple, set)) else []
        option_lookup = {
            str(option).strip().lower().replace(" ", "_"): str(option)
            for option in options
        }
        selected_option = (
            option_lookup.get("general")
            or option_lookup.get("general_mode")
            or "general"
        )

        try:
            await self.hass.services.async_call(
                "select",
                "select_option",
                {"entity_id": operation_entity, "option": selected_option},
                blocking=True,
            )
            _LOGGER.info(
                "GoodWe EMS control: restored %s=%s",
                operation_entity,
                selected_option,
            )
        except Exception as exc:
            _LOGGER.warning(
                "GoodWe EMS control could not restore %s to general mode: %s",
                operation_entity,
                exc,
            )

    async def force_charge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Set GoodWe to force charge mode."""
        if not self._native_control_allowed("GoodWe force_charge"):
            return False
        if self._ems_prefix:
            if power_w <= 0:
                power_w = (self.data or {}).get("rated_power_w", 5000)
            return await self._ems_set_mode("charge_pv", power_w, fallback_option="charge_battery")
        if self._controller is None:
            return False
        if not self._connected:
            await self._controller.connect()
            self._connected = True
        rated = (self.data or {}).get("rated_power_w", 5000)
        pct = min(100, max(10, int((power_w / rated) * 100))) if power_w > 0 else 100
        return await self._controller.force_charge(power_pct=pct)

    async def force_discharge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Set GoodWe to force discharge mode."""
        if not self._native_control_allowed("GoodWe force_discharge"):
            return False
        if self._ems_prefix:
            if power_w <= 0:
                power_w = (self.data or {}).get("rated_power_w", 5000)
            # PowerSync discharge power is the grid-export target. sell_power
            # regulates grid export, so the battery also covers house load;
            # discharge_battery fixes battery output and imports the rest.
            return await self._ems_set_mode("sell_power", power_w, fallback_option="discharge_battery")
        if self._controller is None:
            return False
        if not self._connected:
            await self._controller.connect()
            self._connected = True
        rated = (self.data or {}).get("rated_power_w", 5000)
        pct = min(100, max(10, int((power_w / rated) * 100))) if power_w > 0 else 100
        return await self._controller.force_discharge(power_pct=pct, soc_floor=self._discharge_floor_pct)

    async def set_backup_mode(self) -> bool:
        """Hold on-grid discharge with GoodWe EMS Conserve."""
        if not self._native_control_allowed("GoodWe set_backup_mode"):
            return False
        if self._ems_prefix:
            return await self._ems_set_mode("conserve", 0)
        if self._controller is None:
            return False
        if not self._connected:
            await self._controller.connect()
            self._connected = True
        return await self._controller.set_backup_mode()

    @property
    def direct_battery_hold_pending(self) -> bool:
        """Return whether Direct IP may still have a Conserve hold to release."""
        return not self._ems_prefix and bool(
            getattr(self._controller, "battery_hold_pending", False)
        )

    async def _recover_direct_battery_hold(self) -> None:
        """Retry interrupted hold cleanup once setup has established ownership."""
        runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        if "hold_soc_state" not in runtime or runtime.get("_monitoring_handoff_active"):
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.options.get(
            CONF_MONITORING_MODE, entry.data.get(CONF_MONITORING_MODE, False)
        ):
            return
        optimizer = runtime.get("optimization_coordinator")
        if optimizer is not None and optimizer._monitoring_mode_active():
            return
        if any(
            runtime.get(key, {}).get("active")
            for key in ("hold_soc_state", "force_charge_state", "force_discharge_state")
        ):
            return
        await self._controller.recover_interrupted_battery_hold()

    async def restore_normal(self) -> bool:
        """Restore GoodWe to normal operation."""
        if not self._native_control_allowed("GoodWe restore_normal"):
            return False
        try:
            if self._ems_prefix:
                return await self._ems_set_mode(
                    "auto",
                    0,
                    reset_power_limit=True,
                    restore_operation_mode=True,
                )
            if self._controller is None:
                return False
            if not self._connected:
                await self._controller.connect()
                self._connected = True
            return await self._controller.restore_normal()
        finally:
            # EMS Auto replaces a load-following curtailment hold, even when
            # the command is not confirmed. Let curtailment apply it again.
            runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id)
            if isinstance(runtime, dict):
                runtime["_goodwe_load_following_replaced"] = True

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set minimum SOC (backup reserve) via DOD."""
        if not self._native_control_allowed("GoodWe set_backup_reserve"):
            return False
        if self._controller is None:
            _LOGGER.warning(
                "GoodWe backup reserve is unsupported by the selected entity-only profile"
            )
            return False
        if not self._connected:
            await self._controller.connect()
            self._connected = True
        self._discharge_floor_pct = max(10, percent)
        return await self._controller.set_backup_reserve(percent)

    async def async_shutdown(self) -> None:
        """Disconnect from GoodWe system on shutdown."""
        if self._using_entity_telemetry:
            await self._telemetry_controller.disconnect()
        if self._controller is not None:
            await self._controller.disconnect()
        self._connected = False


class SolaxBatteryEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for Solax Hybrid via the wills106/homeassistant-solax-modbus integration.

    Reads entity states published by the solax_modbus integration and assembles
    the standard PowerSync data dict. Control (force_charge, restore_normal, etc.)
    is delegated to SolaxBatteryController which writes via HA service calls.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        solax_entry_id: str | None = None,
        entity_prefix: str = "solax",
        battery_nominal_v: float = 51.2,
        max_charge_current_a: float = 25.0,
        max_discharge_current_a: float = 25.0,
        entry_id: str = "",
    ) -> None:
        from .inverters.solax_battery import SolaxBatteryController

        self._entry_id = entry_id
        self._controller = SolaxBatteryController(
            hass,
            solax_entry_id=solax_entry_id,
            entity_prefix=entity_prefix,
            battery_nominal_v=battery_nominal_v,
            max_charge_current_a=max_charge_current_a,
            max_discharge_current_a=max_discharge_current_a,
        )
        self._energy_acc = EnergyAccumulator(hass, "solax", entry_id)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_solax_energy",
            update_interval=timedelta(seconds=30),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Return Solax data assembled from HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        try:
            status = self._controller.get_status()
        except Exception as exc:
            stale = self._native_stale_data()
            if stale:
                _LOGGER.warning("Solax entity read failed, returning stale data: %s", exc)
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(f"Solax entity read failed: {exc}") from exc

        telemetry_ready = status.get("telemetry_ready") is True
        solar_kw = status.get("solar_power", 0.0) or 0.0
        grid_kw = status.get("grid_power", 0.0) or 0.0
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )
        energy_summary = self._energy_acc.as_dict()
        for status_key, summary_key in (
            ("daily_solar_energy_kwh", "pv_today_kwh"),
            ("daily_grid_import_kwh", "grid_import_today_kwh"),
            ("daily_grid_export_kwh", "grid_export_today_kwh"),
            ("daily_battery_charge_kwh", "charge_today_kwh"),
            ("daily_battery_discharge_kwh", "discharge_today_kwh"),
        ):
            value = status.get(status_key)
            if isinstance(value, (int, float)) and value >= 0:
                energy_summary[summary_key] = round(float(value), 3)

        site_solar_data = {
            "telemetry_ready": telemetry_ready,
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "telemetry_observed_at": status.get("telemetry_observed_at", {}),
            "battery_temperature": status.get("battery_temperature"),
            "pv1_power": status.get("pv1_power"),
            "pv2_power": status.get("pv2_power"),
            "pv3_power": status.get("pv3_power"),
            "pv1_voltage": status.get("pv1_voltage"),
            "pv2_voltage": status.get("pv2_voltage"),
            "pv3_voltage": status.get("pv3_voltage"),
            "pv1_current": status.get("pv1_current"),
            "pv2_current": status.get("pv2_current"),
            "pv3_current": status.get("pv3_current"),
            "mode": status.get("mode"),
            "backup_reserve": status.get("backup_reserve"),
            "min_soc": status.get("min_soc"),
            "energy_summary": energy_summary,
        }
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(site_solar_data)
        return site_solar_data

    async def force_charge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("SolaX force_charge"):
            return False
        return await self._controller.force_charge(duration_minutes, power_w)

    async def force_discharge(
        self,
        duration_minutes: int,
        power_w: int,
        battery_discharge_w: int | None = None,
    ) -> bool:
        if not self._native_control_allowed("SolaX force_discharge"):
            return False
        return await self._controller.force_discharge(
            duration_minutes,
            power_w,
            battery_discharge_w=battery_discharge_w,
        )

    async def restore_normal(self) -> bool:
        if not self._native_control_allowed("SolaX restore_normal"):
            return False
        return await self._controller.restore_normal()

    def get_force_restore_state(self) -> dict[str, str]:
        """Return SolaX pre-force values for integration-state persistence."""
        return self._controller.get_force_restore_state()

    def set_force_restore_state(self, state: dict[str, Any] | None) -> None:
        """Restore SolaX pre-force values before a post-restart reissue."""
        self._controller.set_force_restore_state(state)

    async def set_backup_reserve(self, percent: int) -> bool:
        if not self._native_control_allowed("SolaX set_backup_reserve"):
            return False
        return await self._controller.set_backup_reserve(percent)

    async def set_operation_mode(self, mode: str) -> bool:
        if not self._native_control_allowed("SolaX set_operation_mode"):
            return False
        return await self._controller.set_operation_mode(mode)

    async def curtail(self, home_load_w: int | None = None) -> bool:
        if not self._native_control_allowed("SolaX curtail"):
            return False
        return await self._controller.curtail(home_load_w)

    async def restore_curtailment(self) -> bool:
        if not self._native_control_allowed("SolaX restore_curtailment"):
            return False
        return await self._controller.restore()

    async def async_shutdown(self) -> None:
        await self._controller.disconnect()


class SolarEdgeEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for SolarEdge Home battery telemetry via HA entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entity_prefix: str = "solaredge",
        solaredge_entry_id: str | None = None,
        entry_id: str = "",
    ) -> None:
        from .inverters.solaredge import SolarEdgeEnergyController

        self._entry_id = entry_id
        self._controller = SolarEdgeEnergyController(
            hass,
            entity_prefix=entity_prefix,
            solaredge_entry_id=solaredge_entry_id,
        )
        self._energy_acc = EnergyAccumulator(hass, "solaredge", entry_id)
        self._daily_total_store = Store(
            hass,
            SOLAREDGE_DAILY_TOTALS_STORE_VERSION,
            f"power_sync.solaredge_daily_totals.{entry_id or entity_prefix or 'default'}",
        )
        self._daily_total_baselines_restored = False
        self._daily_total_baseline_date: str | None = None
        self._daily_total_import_baseline: float | None = None
        self._daily_total_export_baseline: float | None = None
        self._daily_total_recorder_baselines_checked = False
        self._validated = False

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_solaredge_energy",
            update_interval=timedelta(seconds=30),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Return SolarEdge data assembled from HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        try:
            if not self._validated:
                await self._controller.connect()
                self._validated = True
            status = self._controller.get_status()
        except Exception as exc:
            stale = self._native_stale_data()
            if stale:
                _LOGGER.warning(
                    "SolarEdge entity bridge read failed, returning stale data: %s",
                    exc,
                )
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(f"SolarEdge entity bridge read failed: {exc}") from exc

        telemetry_ready = status.get("telemetry_ready") is True
        solar_kw = status.get("solar_power", 0.0) or 0.0
        grid_kw = status.get("grid_power", 0.0) or 0.0
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")
        ev_power_kw = status.get("ev_power")

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )
        energy_summary = self._energy_acc.as_dict()
        if telemetry_ready:
            await self._apply_daily_total_deltas(status, energy_summary)
        for status_key, summary_key in (
            ("daily_solar_energy_kwh", "pv_today_kwh"),
            ("daily_grid_import_kwh", "grid_import_today_kwh"),
            ("daily_grid_export_kwh", "grid_export_today_kwh"),
            ("daily_battery_charge_kwh", "charge_today_kwh"),
            ("daily_battery_discharge_kwh", "discharge_today_kwh"),
        ):
            value = status.get(status_key)
            if isinstance(value, (int, float)) and value >= 0:
                energy_summary[summary_key] = round(float(value), 3)

        data = {
            "telemetry_ready": telemetry_ready,
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "ev_power": ev_power_kw,
            "ev_power_kw": ev_power_kw,
            "ev_charger_type": "solaredge" if ev_power_kw is not None else None,
            "ev_charger_connected": ev_power_kw is not None and ev_power_kw > 0.05,
            "ev_charger_charging": ev_power_kw is not None and ev_power_kw > 0.05,
            "ev_charger_discharging": False,
            "last_update": status.get("last_update"),
            "battery_temperature": status.get("battery_temperature"),
            "battery_soh": status.get("battery_soh"),
            "backup_reserve": status.get("backup_reserve"),
            "min_soc": status.get("min_soc"),
            "control_available": status.get("control_available", False),
            "control_health": status.get("control_health", "reconciliation_required"),
            "last_mutation": status.get("last_mutation"),
            "last_reconciliation": status.get("last_reconciliation"),
            "mutation_active": status.get("mutation_active", False),
            "missing_control_entities": status.get("missing_control_entities", []),
            "control_entities": status.get("control_entities", {}),
            "energy_summary": energy_summary,
        }
        for idx in range(1, 5):
            key = f"pv{idx}_power"
            if status.get(key) is not None:
                data[key] = status[key]

        _LOGGER.debug(
            "SolarEdge entity data: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%s%%), load=%s kW",
            data["solar_power"],
            data["grid_power"],
            data["battery_power"],
            data["battery_level"],
            data["load_power"],
        )

        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(data)
        return data

    async def _restore_daily_total_baselines(self) -> None:
        """Restore SolarEdge lifetime-counter baselines for the current day."""
        if self._daily_total_baselines_restored:
            return
        self._daily_total_baselines_restored = True
        try:
            stored = await self._daily_total_store.async_load()
        except Exception as exc:
            _LOGGER.debug("Failed to restore SolarEdge daily total baselines: %s", exc)
            return
        if not isinstance(stored, dict):
            return
        today = dt_util.now().date().isoformat()
        if stored.get("date") != today:
            return
        self._daily_total_baseline_date = today
        self._daily_total_import_baseline = self._float_or_none(stored.get("import_baseline_kwh"))
        self._daily_total_export_baseline = self._float_or_none(stored.get("export_baseline_kwh"))

    async def _save_daily_total_baselines(self) -> None:
        """Persist SolarEdge lifetime-counter baselines."""
        try:
            await self._daily_total_store.async_save(
                {
                    "date": self._daily_total_baseline_date,
                    "import_baseline_kwh": self._daily_total_import_baseline,
                    "export_baseline_kwh": self._daily_total_export_baseline,
                }
            )
        except Exception as exc:
            _LOGGER.debug("Failed to save SolarEdge daily total baselines: %s", exc)

    async def _apply_daily_total_deltas(self, status: dict[str, Any], energy_summary: dict[str, Any]) -> None:
        """Convert SolarEdge M1 lifetime counters into current-day deltas."""
        await self._restore_daily_total_baselines()
        today = dt_util.now().date().isoformat()
        total_import = self._float_or_none(status.get("total_grid_import_kwh"))
        total_export = self._float_or_none(status.get("total_grid_export_kwh"))
        changed = False

        if self._daily_total_baseline_date != today:
            self._daily_total_baseline_date = today
            self._daily_total_recorder_baselines_checked = False
            self._daily_total_import_baseline = await self._recorder_daily_total_baseline(
                status.get("total_grid_import_entity_id"),
                total_import,
            )
            self._daily_total_export_baseline = await self._recorder_daily_total_baseline(
                status.get("total_grid_export_entity_id"),
                total_export,
            )
            if self._daily_total_import_baseline is None:
                self._daily_total_import_baseline = total_import
            if self._daily_total_export_baseline is None:
                self._daily_total_export_baseline = total_export
            self._daily_total_recorder_baselines_checked = True
            changed = total_import is not None or total_export is not None
            if changed:
                _LOGGER.info(
                    "SolarEdge daily import/export baseline reset: import=%.3f export=%.3f kWh",
                    total_import or 0.0,
                    total_export or 0.0,
                )
        else:
            if self._daily_total_import_baseline is None and total_import is not None:
                self._daily_total_import_baseline = await self._recorder_daily_total_baseline(
                    status.get("total_grid_import_entity_id"),
                    total_import,
                )
                if self._daily_total_import_baseline is None:
                    self._daily_total_import_baseline = total_import
                changed = True
            if self._daily_total_export_baseline is None and total_export is not None:
                self._daily_total_export_baseline = await self._recorder_daily_total_baseline(
                    status.get("total_grid_export_entity_id"),
                    total_export,
                )
                if self._daily_total_export_baseline is None:
                    self._daily_total_export_baseline = total_export
                changed = True

        if not self._daily_total_recorder_baselines_checked:
            changed = await self._improve_daily_total_baselines_from_recorder(
                status,
                total_import,
                total_export,
            ) or changed
            self._daily_total_recorder_baselines_checked = True

        import_delta, import_changed = self._daily_total_delta(
            total_import,
            "_daily_total_import_baseline",
        )
        export_delta, export_changed = self._daily_total_delta(
            total_export,
            "_daily_total_export_baseline",
        )
        changed = changed or import_changed or export_changed

        if import_delta is not None:
            energy_summary["grid_import_today_kwh"] = import_delta
        if export_delta is not None:
            energy_summary["grid_export_today_kwh"] = export_delta
        if changed:
            await self._save_daily_total_baselines()

    async def _improve_daily_total_baselines_from_recorder(
        self,
        status: dict[str, Any],
        total_import: float | None,
        total_export: float | None,
    ) -> bool:
        """Lower same-day baselines when recorder has a closer midnight value."""
        changed = False
        if self._daily_total_import_baseline is not None:
            baseline = await self._recorder_daily_total_baseline(
                status.get("total_grid_import_entity_id"),
                total_import,
            )
            if baseline is not None and baseline < self._daily_total_import_baseline:
                self._daily_total_import_baseline = baseline
                changed = True
        if self._daily_total_export_baseline is not None:
            baseline = await self._recorder_daily_total_baseline(
                status.get("total_grid_export_entity_id"),
                total_export,
            )
            if baseline is not None and baseline < self._daily_total_export_baseline:
                self._daily_total_export_baseline = baseline
                changed = True
        return changed

    async def _recorder_daily_total_baseline(
        self,
        entity_id: Any,
        current_total: float | None,
    ) -> float | None:
        """Return the lifetime counter value at local midnight from recorder history."""
        if not entity_id or current_total is None:
            return None
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.history import get_significant_states

            recorder = get_instance(self.hass)
            if recorder is None:
                return None

            now = dt_util.now()
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            history_start = day_start - timedelta(days=1)
            entity_id = str(entity_id)
            history = await recorder.async_add_executor_job(
                get_significant_states,
                self.hass,
                history_start,
                now,
                [entity_id],
            )
            states = sorted(
                (history or {}).get(entity_id, []) or [],
                key=lambda state: getattr(state, "last_changed", None) or getattr(state, "last_updated", None) or day_start,
            )
            if not states:
                return None

            last_before_midnight = None
            first_after_midnight = None
            for state in states:
                state_time = getattr(state, "last_changed", None) or getattr(state, "last_updated", None)
                value = self._history_energy_kwh(state)
                if state_time is None or value is None:
                    continue
                if self._datetime_lte(state_time, day_start):
                    last_before_midnight = value
                elif first_after_midnight is None:
                    first_after_midnight = value

            baseline = last_before_midnight if last_before_midnight is not None else first_after_midnight
            if baseline is None:
                return None
            if baseline > current_total:
                return None
            _LOGGER.debug(
                "SolarEdge recorder baseline for %s: %.3f kWh (current %.3f kWh)",
                entity_id,
                baseline,
                current_total,
            )
            return baseline
        except Exception as exc:
            _LOGGER.debug("Failed to derive SolarEdge daily baseline from recorder: %s", exc)
            return None

    def _daily_total_delta(self, total: float | None, baseline_attr: str) -> tuple[float | None, bool]:
        """Return daily delta from a lifetime total, resetting if the total rolls back."""
        if total is None:
            return (None, False)
        baseline = getattr(self, baseline_attr)
        if baseline is None:
            setattr(self, baseline_attr, total)
            return (0.0, True)
        if total < baseline:
            setattr(self, baseline_attr, total)
            return (0.0, True)
        return (round(total - baseline, 3), False)

    @staticmethod
    def _history_energy_kwh(state: Any) -> float | None:
        state_value = getattr(state, "state", None)
        if state_value in ("unavailable", "unknown", None, ""):
            return None
        try:
            value = float(state_value)
        except (TypeError, ValueError):
            return None
        unit = str((getattr(state, "attributes", {}) or {}).get("unit_of_measurement", "")).lower()
        if unit == "wh":
            return value / 1000.0
        if unit == "mwh":
            return value * 1000.0
        return value

    @staticmethod
    def _datetime_lte(left: Any, right: Any) -> bool:
        try:
            return left <= right
        except TypeError:
            left_tz = getattr(left, "tzinfo", None)
            right_tz = getattr(right, "tzinfo", None)
            if left_tz is not None and right_tz is None:
                right = right.replace(tzinfo=left_tz)
            elif left_tz is None and right_tz is not None:
                left = left.replace(tzinfo=right_tz)
            return left <= right

    @staticmethod
    def _float_or_none(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def async_shutdown(self) -> None:
        await self._controller.disconnect()

    @property
    def control_health(self) -> str:
        return self._controller.control_health

    @property
    def mutation_active(self) -> bool:
        return self._controller.mutation_active

    @property
    def generation(self) -> int:
        return self._controller.generation

    @property
    def intent_generation(self) -> int:
        return self._controller.intent_generation

    async def _control_result(self, operation) -> bool:
        """Publish control health even when the requested mutation fails."""
        try:
            return bool(await operation)
        finally:
            if self.data is not None:
                status = self._controller.get_status()
                self.async_set_updated_data({
                    **self.data,
                    "telemetry_ready": (
                        self.data.get("telemetry_ready") is True
                        and status.get("telemetry_ready") is True
                    ),
                    "control_health": status.get("control_health"),
                    "last_mutation": status.get("last_mutation"),
                    "last_reconciliation": status.get("last_reconciliation"),
                    "mutation_active": status.get("mutation_active", False),
                })

    async def force_charge(self, duration_minutes: int = 30, power_w: int = 0, *, automatic: bool = False) -> bool:
        if not self._native_control_allowed("SolarEdge force_charge"):
            return False
        return await self._control_result(self._controller.force_charge(duration_minutes, power_w, automatic=automatic))

    async def force_discharge(self, duration_minutes: int = 30, power_w: int = 0, *, automatic: bool = False) -> bool:
        if not self._native_control_allowed("SolarEdge force_discharge"):
            return False
        return await self._control_result(self._controller.force_discharge(duration_minutes, power_w, automatic=automatic))

    async def restore_normal(self, *, automatic: bool = False, expected_generation: int | None = None) -> bool:
        if not self._native_control_allowed("SolarEdge restore_normal"):
            return False
        return await self._control_result(self._controller.restore_normal(automatic=automatic, expected_generation=expected_generation))

    async def set_self_consumption(self, *, automatic: bool = False) -> bool:
        if not self._native_control_allowed("SolarEdge set_self_consumption"):
            return False
        return await self._control_result(
            self._controller.set_self_consumption(automatic=automatic)
        )

    async def set_backup_mode(self, *, automatic: bool = False) -> bool:
        if not self._native_control_allowed("SolarEdge set_backup_mode"):
            return False
        return await self._control_result(self._controller.set_backup_mode(automatic=automatic))

    async def restore_work_mode_from_idle(self, *, automatic: bool = False, expected_generation: int | None = None) -> bool:
        return await self.restore_normal(automatic=automatic, expected_generation=expected_generation)

    async def set_backup_reserve(self, percent: int, *, automatic: bool = False) -> bool:
        if not self._native_control_allowed("SolarEdge set_backup_reserve"):
            return False
        return await self._control_result(self._controller.set_backup_reserve(percent, automatic=automatic))

    async def read_external_control(self, operation, *, read_allowed=None):
        """Read a curtailment limit under the shared SolarEdge control lock."""
        if not self._native_control_allowed("SolarEdge curtailment readback"):
            return None
        return await self._controller.read_external_control(
            operation, read_allowed=read_allowed
        )

    async def run_external_mutation(
        self, operation, *, automatic: bool = False, write_allowed=None, determinate=None
    ) -> bool:
        if not self._native_control_allowed("SolarEdge curtailment"):
            return False
        return await self._control_result(
            self._controller.run_external_mutation(
                operation,
                automatic=automatic,
                write_allowed=write_allowed,
                determinate=determinate,
            )
        )

    async def reconcile(self) -> bool:
        return await self._control_result(self._controller.reconcile())

    async def reconcile_result(self) -> dict:
        """Forward reconciliation diagnostics and publish updated control health."""
        try:
            return await self._controller.reconcile_result()
        finally:
            if self.data is not None:
                status = self._controller.get_status()
                self.async_set_updated_data({
                    **self.data,
                    "telemetry_ready": (
                        self.data.get("telemetry_ready") is True
                        and status.get("telemetry_ready") is True
                    ),
                    "control_health": status.get("control_health"),
                    "last_mutation": status.get("last_mutation"),
                    "last_reconciliation": status.get("last_reconciliation"),
                    "mutation_active": status.get("mutation_active", False),
                })

    async def get_backup_reserve(self) -> int | None:
        return await self._controller.get_backup_reserve()

    async def set_operation_mode(self, mode: str) -> bool:
        if not self._native_control_allowed("SolarEdge set_operation_mode"):
            return False
        return await self._control_result(self._controller.set_operation_mode(mode))


class SajH2EnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for SAJ H2 / HS2 via the saj_h2_modbus integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        saj_entry_id: str,
        battery_capacity_kwh: float = 10.0,
        entry_id: str = "",
        min_soc_pct: float = 5.0,
        inverter_rated_kw: float = 10.0,
    ) -> None:
        from .inverters.saj_h2 import SajH2BatteryController

        self._entry_id = entry_id
        self._controller = SajH2BatteryController(
            hass,
            saj_entry_id=saj_entry_id,
            battery_capacity_kwh=battery_capacity_kwh,
            min_soc_pct=min_soc_pct,
            inverter_rated_kw=inverter_rated_kw,
        )
        self._energy_acc = EnergyAccumulator(hass, "saj_h2", entry_id)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_saj_h2_energy",
            update_interval=timedelta(seconds=30),
        )

    def set_min_soc_pct(self, min_soc_pct: float) -> None:
        """Propagate min_soc updates from the optimizer's backup_reserve setting."""
        self._controller.set_min_soc_pct(min_soc_pct)

    async def _async_update_data(self) -> dict[str, Any]:
        """Return SAJ data assembled from HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        if not self._controller._entity_map:
            self._controller._discover_entities()

        try:
            status = self._controller.get_status()
        except Exception as exc:
            stale = self._native_stale_data()
            if stale:
                _LOGGER.warning("SAJ H2 entity read failed, returning stale data: %s", exc)
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(f"SAJ H2 entity read failed: {exc}") from exc

        telemetry_ready = bool(status.get("telemetry_ready", True))
        solar_kw = status.get("solar_power", 0.0) or 0.0
        grid_kw = status.get("grid_power", 0.0) or 0.0
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )
        energy_summary = self._energy_acc.as_dict()
        for status_key, summary_key in (
            ("daily_solar_energy_kwh", "pv_today_kwh"),
            ("daily_grid_import_kwh", "grid_import_today_kwh"),
            ("daily_grid_export_kwh", "grid_export_today_kwh"),
        ):
            value = status.get(status_key)
            if isinstance(value, (int, float)) and value >= 0:
                energy_summary[summary_key] = round(float(value), 3)

        site_solar_data = {
            "telemetry_ready": telemetry_ready,
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "telemetry_observed_at": status.get("telemetry_observed_at", {}),
            "pv1_power": status.get("pv1_power"),
            "pv2_power": status.get("pv2_power"),
            "pv3_power": status.get("pv3_power"),
            "battery_temperature": status.get("battery_temperature"),
            "battery_soh": status.get("battery_soh"),
            "battery_capacity_kwh": status.get("battery_capacity_kwh"),
            "battery_max_charge_power_w": status.get("battery_max_charge_power_w"),
            "battery_max_discharge_power_w": status.get("battery_max_discharge_power_w"),
            "app_mode": status.get("app_mode"),
            "energy_summary": energy_summary,
        }
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(site_solar_data)
        return site_solar_data

    async def force_charge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("SAJ H2 force_charge"):
            return False
        return await self._controller.force_charge(duration_minutes, power_w)

    async def force_discharge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("SAJ H2 force_discharge"):
            return False
        return await self._controller.force_discharge(duration_minutes, power_w)

    async def restore_normal(self) -> bool:
        if not self._native_control_allowed("SAJ H2 restore_normal"):
            return False
        return await self._controller.restore_normal()

    async def set_backup_mode(self) -> bool:
        """IDLE hold — lock battery at current SOC, no discharge."""
        if not self._native_control_allowed("SAJ H2 set_backup_mode"):
            return False
        return await self._controller.set_idle()

    async def restore_work_mode_from_idle(self) -> bool:
        """Exit IDLE — restore full self-consumption."""
        if not self._native_control_allowed("SAJ H2 restore_work_mode_from_idle"):
            return False
        return await self._controller.restore_normal()

    async def async_shutdown(self) -> None:
        await self._controller.disconnect()


class FroniusReservaEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for Fronius GEN24 storage via the fronius_modbus integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        fronius_entry_id: str,
        battery_capacity_kwh: float = 9.6,
        entry_id: str = "",
        max_charge_kw: float = 5.0,
        max_discharge_kw: float = 5.0,
    ) -> None:
        from .inverters.fronius_reserva import FroniusReservaBatteryController

        self._entry_id = entry_id
        self._controller = FroniusReservaBatteryController(
            hass,
            fronius_entry_id=fronius_entry_id,
            battery_capacity_kwh=battery_capacity_kwh,
            max_charge_kw=max_charge_kw,
            max_discharge_kw=max_discharge_kw,
        )
        self._energy_acc = EnergyAccumulator(hass, "fronius_reserva", entry_id)
        self._last_upstream_outage: tuple[str, str] | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_fronius_reserva_energy",
            update_interval=timedelta(seconds=30),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Return Fronius GEN24 storage data assembled from HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        if not self._controller._entity_map:
            self._controller._discover_entities()

        upstream = self._controller.upstream_integration_status()
        if upstream["loaded"] is False:
            outage = (upstream["domain"], upstream["state"])
            if outage != self._last_upstream_outage:
                _LOGGER.warning(
                    "Fronius GEN24 storage unavailable: upstream %s config "
                    "entry is %s",
                    *outage,
                )
                self._last_upstream_outage = outage
            stale = self._native_stale_data()
            if stale:
                stale["upstream_integration"] = upstream
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(
                "Fronius GEN24 storage upstream integration is not loaded "
                f"({upstream['state']})"
            )
        self._last_upstream_outage = None

        try:
            status = self._controller.get_status()
        except Exception as exc:
            stale = self._native_stale_data()
            if stale:
                _LOGGER.warning("Fronius GEN24 storage entity read failed, returning stale data: %s", exc)
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(f"Fronius GEN24 storage entity read failed: {exc}") from exc

        telemetry_ready = status.get("telemetry_ready") is True
        solar_kw = status.get("solar_power", 0.0) or 0.0
        grid_kw = status.get("grid_power", 0.0) or 0.0
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")
        if soc is None and self.data:
            soc = self.data.get("battery_level")
            if soc is not None:
                _LOGGER.warning(
                    "Fronius GEN24 storage SOC unavailable; using previous %.1f%% reading",
                    soc,
                )

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )

        site_solar_data = {
            "telemetry_ready": telemetry_ready,
            "telemetry_observed_at": status.get("telemetry_observed_at", {}),
            "solar_power": solar_kw,
            "solar_power_valid": status.get("solar_power_valid", True),
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "battery_temperature": status.get("battery_temperature"),
            "battery_capacity_kwh": status.get("battery_capacity_kwh"),
            "battery_max_charge_power_w": status.get("battery_max_charge_power_w"),
            "battery_max_discharge_power_w": status.get("battery_max_discharge_power_w"),
            "battery_max_charge_power": (
                status.get("battery_max_charge_power_w") / 1000.0
                if status.get("battery_max_charge_power_w") else None
            ),
            "battery_max_discharge_power": (
                status.get("battery_max_discharge_power_w") / 1000.0
                if status.get("battery_max_discharge_power_w") else None
            ),
            "backup_reserve": status.get("backup_reserve"),
            "min_soc": status.get("min_soc"),
            "mode": status.get("mode"),
            # Present only when the inverter's Export Limit Control soft limit
            # is enabled and readable; None otherwise so the optimizer falls
            # back to the configured site cap instead of inventing one.
            "export_limit_kw": status.get("export_limit_kw"),
            "upstream_integration": status.get("upstream_integration", upstream),
            "energy_summary": self._energy_acc.as_dict(),
        }
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(site_solar_data)
        return site_solar_data

    def _native_control_surface_ready(self) -> bool:
        """Require the selected upstream config entry to remain loaded."""
        return self._controller.upstream_integration_status()["loaded"] is not False

    async def force_charge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("Fronius force_charge"):
            return False
        return await self._controller.force_charge(duration_minutes, power_w)

    async def force_discharge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("Fronius force_discharge"):
            return False
        return await self._controller.force_discharge(duration_minutes, power_w)

    async def restore_normal(self) -> bool:
        if not self._native_control_allowed("Fronius restore_normal"):
            return False
        return await self._controller.restore_normal()

    async def set_backup_reserve(self, percent: int) -> bool:
        if not self._native_control_allowed("Fronius set_backup_reserve"):
            return False
        return await self._controller.set_backup_reserve(percent)

    async def get_backup_reserve(self) -> int | None:
        return await self._controller.get_backup_reserve()

    async def set_backup_mode(self) -> bool:
        """IDLE hold — lock battery at current SOC, no charge or discharge."""
        if not self._native_control_allowed("Fronius set_backup_mode"):
            return False
        return await self._controller.set_idle()

    async def restore_work_mode_from_idle(self) -> bool:
        """Exit IDLE — restore automatic storage control."""
        if not self._native_control_allowed("Fronius restore_work_mode_from_idle"):
            return False
        return await self._controller.restore_normal()

    async def async_shutdown(self) -> None:
        await self._controller.disconnect()


class NeovoltEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for Neovolt / Bytewatt via the Neovolt Modbus integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        neovolt_entry_id: str | list[str],
        entry_id: str = "",
        max_charge_kw: float = 5.0,
        max_discharge_kw: float = 5.0,
        min_soc_pct: float = 10.0,
        surplus_balancer_mode: str = "auto",
        soc_balance_tolerance_pct: float = 5.0,
        battery_capacities_kwh: list[float | int | str | None] | None = None,
    ) -> None:
        from .inverters.neovolt import NeovoltFleetBatteryController

        self._entry_id = entry_id
        neovolt_entry_ids = (
            [neovolt_entry_id]
            if isinstance(neovolt_entry_id, str)
            else list(neovolt_entry_id)
        )
        self._controller = NeovoltFleetBatteryController(
            hass,
            neovolt_entry_ids=neovolt_entry_ids,
            max_charge_kw=max_charge_kw,
            max_discharge_kw=max_discharge_kw,
            min_soc_pct=min_soc_pct,
            surplus_balancer_mode=surplus_balancer_mode,
            soc_balance_tolerance_pct=soc_balance_tolerance_pct,
            battery_capacities_kwh=battery_capacities_kwh,
        )
        self._energy_acc = EnergyAccumulator(hass, "neovolt", entry_id)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_neovolt_energy",
            update_interval=timedelta(seconds=30),
        )

    def set_min_soc_pct(self, min_soc_pct: float) -> None:
        """Propagate min_soc updates from the optimizer backup reserve setting."""
        self._controller.set_min_soc_pct(min_soc_pct)

    async def _async_update_data(self) -> dict[str, Any]:
        """Return Neovolt data assembled from HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        if hasattr(self._controller, "_entity_map") and not self._controller._entity_map:
            self._controller._discover_entities()

        try:
            status = self._controller.get_status()
        except Exception as exc:
            stale = self._native_stale_data()
            if stale:
                _LOGGER.warning("Neovolt entity read failed, returning stale data: %s", exc)
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(stale)
                return stale
            raise UpdateFailed(f"Neovolt entity read failed: {exc}") from exc

        telemetry_ready = status.get("telemetry_ready") is True
        if telemetry_ready:
            try:
                surplus_balancer = await self._controller.balance_solar_surplus(status)
            except Exception as exc:
                _LOGGER.warning("Neovolt surplus balancer skipped: %s", exc)
                surplus_balancer = status.get("surplus_balancer", {})
        else:
            surplus_balancer = status.get("surplus_balancer", {})

        solar_kw = status.get("solar_power", 0.0) or 0.0
        grid_kw = status.get("grid_power", 0.0) or 0.0
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )

        site_solar_data = {
            "telemetry_ready": telemetry_ready,
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "telemetry_observed_at": status.get("telemetry_observed_at", {}),
            "battery_capacity_kwh": status.get("battery_capacity_kwh"),
            "battery_soh": status.get("battery_soh"),
            "battery_max_charge_power_w": status.get("battery_max_charge_power_w"),
            "battery_max_discharge_power_w": status.get("battery_max_discharge_power_w"),
            "neovolt_surplus_balancer": surplus_balancer,
            "energy_summary": self._energy_acc.as_dict(),
        }
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(site_solar_data)
        return site_solar_data

    async def force_charge(
        self,
        duration_minutes: int,
        power_w: int,
        *,
        preserve_restore_modes: bool = False,
    ) -> bool:
        if not self._native_control_allowed("Neovolt force_charge"):
            return False
        return await self._controller.force_charge(
            duration_minutes,
            power_w,
            preserve_restore_modes=preserve_restore_modes,
        )

    async def force_discharge(
        self,
        duration_minutes: int,
        power_w: int,
        *,
        preserve_restore_modes: bool = False,
    ) -> bool:
        if not self._native_control_allowed("Neovolt force_discharge"):
            return False
        return await self._controller.force_discharge(
            duration_minutes,
            power_w,
            preserve_restore_modes=preserve_restore_modes,
        )

    async def restore_normal(self) -> bool:
        if not self._native_control_allowed("Neovolt restore_normal"):
            return False
        return await self._controller.restore_normal()

    async def set_backup_reserve(self, percent: int) -> bool:
        if not self._native_control_allowed("Neovolt set_backup_reserve"):
            return False
        return await self._controller.set_backup_reserve(percent)

    async def set_backup_mode(self) -> bool:
        if not self._native_control_allowed("Neovolt set_backup_mode"):
            return False
        return await self._controller.set_idle()

    async def restore_work_mode_from_idle(self) -> bool:
        if not self._native_control_allowed("Neovolt restore_work_mode_from_idle"):
            return False
        return await self._controller.restore_normal()

    async def async_shutdown(self) -> None:
        await self._controller.disconnect()


class SolplanetEnergyCoordinator(SolplanetTelemetryCoordinator):
    """Bridge Solplanet battery telemetry and schedule controls through HA."""

    def __init__(
        self,
        hass: HomeAssistant,
        solplanet_entry_id: str,
        source_entities: dict[str, str],
        battery_capacity_kwh: float = 51.2,
        max_charge_kw: float = 5.0,
        max_discharge_kw: float = 5.0,
        inverter_ac_limit_kw: float = 10.0,
        inverter_efficiency_percent: float = 94.0,
        entry_id: str = "",
        dynamic_export_adjustment: bool = True,
    ) -> None:
        from .inverters.solplanet import SolplanetBatteryController
        from .inverters.solplanet_feedback import SolplanetExportFeedback

        self._dynamic_export_adjustment = dynamic_export_adjustment
        self._controller = SolplanetBatteryController(
            hass,
            config_entry_id=solplanet_entry_id,
            battery_capacity_kwh=battery_capacity_kwh,
            max_charge_kw=max_charge_kw,
            max_discharge_kw=max_discharge_kw,
            inverter_ac_limit_kw=inverter_ac_limit_kw,
            inverter_efficiency_percent=inverter_efficiency_percent,
        )
        self._validated = False
        self._export_request: tuple[int, float] | None = None
        self._export_feedback: SolplanetExportFeedback | None = None
        self._export_telemetry_stale = False
        self._control_lock = asyncio.Lock()

        super().__init__(
            hass,
            source_entities,
            entry_id,
            profile_id="solplanet_control",
        )
        self.update_interval = timedelta(seconds=30)
        self._energy_acc = EnergyAccumulator(hass, "solplanet", entry_id)

    async def _async_update_data(self) -> dict[str, Any]:
        if not self._validated:
            try:
                await self._controller.connect()
            except ValueError as err:
                raise UpdateFailed(f"Solplanet control is not ready: {err}") from err
            self._validated = True
        data = await super()._async_update_data()
        await self._refresh_export_from_live_pv()
        data.update({
            "monitoring_only": False,
            "solar_power_valid": True,
            "battery_capacity_kwh": self._controller._battery_capacity_kwh,
            "battery_max_charge_power_w": self._controller._max_charge_w,
            "battery_max_discharge_power_w": self._controller._max_discharge_w,
            "battery_max_charge_power": self._controller._max_charge_w / 1000.0,
            "battery_max_discharge_power": self._controller._max_discharge_w / 1000.0,
            "control_available": self.startup_control_ready(),
            "mode": self._controller._current_mode(),
        })
        return data

    def startup_control_ready(self) -> bool:
        return (
            getattr(self, "last_update_success", True) is not False
            and NativeBatteryIntegrationReadinessMixin.startup_control_ready(self)
        )

    def _native_live_telemetry_ready(self) -> bool:
        for key in ("battery_level", "battery_power", "grid_power", "solar_power", "load_power"):
            value, unit = self._read_numeric_state(key)
            if value is None:
                return False
            if key != "battery_level" and not self._power_unit_supported(unit):
                return False
        return True

    def _native_control_surface_ready(self) -> bool:
        return self._validated

    def _export_sample(self, now: datetime) -> ExportSample | None:
        from .inverters.solplanet_feedback import ExportSample, MAX_SAMPLE_AGE_SECONDS

        solar, solar_unit = self._read_numeric_state("solar_power")
        battery, battery_unit = self._read_numeric_state("battery_power")
        if (
            solar is None or battery is None
            or not self._power_unit_supported(solar_unit)
            or not self._power_unit_supported(battery_unit)
        ):
            return None
        solar_kw = normalize_custom_power_kw(solar, solar_unit)
        battery_kw = normalize_custom_power_kw(battery, battery_unit)
        reported_at = oldest_entity_report(
            self.hass,
            self._source_entities.get("solar_power"),
            self._source_entities.get("battery_power"),
        )
        if solar_kw is None or solar_kw < 0 or battery_kw is None or reported_at is None:
            return None
        age = (now - reported_at).total_seconds()
        if age < 0 or age > MAX_SAMPLE_AGE_SECONDS:
            return None
        return ExportSample(solar_kw * 1000, battery_kw * 1000, reported_at)

    async def force_charge(
        self, duration_minutes: int, power_w: int, *, bounded: bool = False,
    ) -> bool:
        async with self._control_lock:
            if not self._native_control_allowed("Solplanet force_charge"):
                return False
            self._export_request = None
            self._export_feedback = None
            return await self._controller.force_charge(
                duration_minutes, power_w, bounded=bounded
            )

    def _low_solar_export_allowed(self, sample: ExportSample | None) -> bool:
        """Bypass PV headroom only when both live PV and a fresh forecast are low."""
        from .inverters.solplanet_feedback import LOW_SOLAR_THRESHOLD_W

        if sample is None or not 0 <= sample.solar_w < LOW_SOLAR_THRESHOLD_W:
            return False
        runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        optimizer = runtime.get("optimization_coordinator")
        get_forecast = getattr(optimizer, "get_current_solar_forecast_kw", None)
        forecast = get_forecast() if callable(get_forecast) else None
        return (
            not isinstance(forecast, bool)
            and isinstance(forecast, (int, float))
            and math.isfinite(forecast)
            and 0 <= forecast < LOW_SOLAR_THRESHOLD_W / 1000
        )

    async def force_discharge(
        self, duration_minutes: int, power_w: int, *, bounded: bool = False,
    ) -> bool:
        from .inverters.solplanet_feedback import INITIAL_RESERVE_W, SolplanetExportFeedback

        async with self._control_lock:
            if not self._native_control_allowed("Solplanet force_discharge"):
                return False
            requested_w = self._controller.discharge_power_limit_w(power_w)
            if not self._dynamic_export_adjustment:
                self._export_request = None
                self._export_feedback = None
                return await self._controller.force_discharge(
                    duration_minutes, requested_w, bounded=bounded
                )
            await self._controller._ensure_entities()
            now = dt_util.utcnow()
            sample = self._export_sample(now)
            bypass = self._low_solar_export_allowed(sample)
            previous = self._export_request
            feedback = self._export_feedback
            last_power_w = self._controller._last_discharge_power_w
            continuing = False
            if (
                previous is not None
                and time.monotonic() < previous[1]
                and feedback is not None
                and last_power_w is not None
            ):
                continuing = True
                initial_w = requested_w if bypass else min(requested_w, last_power_w)
            else:
                feedback = SolplanetExportFeedback(
                    self._controller._inverter_ac_limit_w,
                    self._controller._inverter_efficiency,
                )
                initial_w = feedback.initial_limit(requested_w, sample, bypass=bypass)
                if sample is None:
                    _LOGGER.warning(
                        "Solplanet export has no fresh PV and battery telemetry; starting with "
                        "only %d W reserved and holding until telemetry returns",
                        INITIAL_RESERVE_W,
                    )
            self._export_request = None
            self._export_feedback = None
            result = await self._controller.force_discharge(
                duration_minutes, initial_w, bounded=bounded,
            )
            _LOGGER.info(
                "Solplanet export initial decision: mode=%s, measured_pv=%s, "
                "inverter_capacity=%.0f W, initial_reserve=%d W, "
                "requested_export=%s W, battery_maximum=%.0f W, "
                "low_solar_bypass=%s, calculated_battery_limit=%d W, schedule_write=%s",
                "continuation" if continuing else "new",
                f"{sample.solar_w:.0f} W" if sample is not None else "unavailable",
                self._controller._inverter_ac_limit_w, INITIAL_RESERVE_W,
                power_w, self._controller._max_discharge_w, bypass, initial_w,
                "succeeded" if result else "failed",
            )
            if result:
                feedback.schedule_written(dt_util.utcnow())
                self._export_feedback = feedback
                self._export_telemetry_stale = sample is None
                lifetime_seconds = duration_minutes * 60
                if bounded:
                    from .inverters.solplanet_slots import solplanet_slot_end

                    local_now = dt_util.now()
                    lifetime_seconds = min(
                        lifetime_seconds,
                        max(0, (solplanet_slot_end(local_now) - local_now).total_seconds()),
                    )
                self._export_request = (
                    int(requested_w),
                    time.monotonic() + lifetime_seconds,
                )
            return result

    async def _refresh_export_from_live_pv(self) -> None:
        """Adjust a PowerSync-owned export using fresh PV and battery readings."""
        from .inverters.solplanet_feedback import PV_MARGIN_W

        request = self._export_request
        feedback = self._export_feedback
        if request is None or feedback is None:
            return
        power_w, deadline = request
        if time.monotonic() >= deadline:
            return
        now = dt_util.utcnow()
        sample = self._export_sample(now)
        if sample is None:
            if not self._export_telemetry_stale:
                _LOGGER.warning(
                    "Solplanet live export telemetry is stale or unavailable; "
                    "holding the last discharge limit"
                )
                self._export_telemetry_stale = True
            return
        if self._export_telemetry_stale:
            _LOGGER.info("Solplanet live export telemetry recovered")
            self._export_telemetry_stale = False
        current_w = self._controller._last_discharge_power_w
        if current_w is None:
            return
        eligible_sample = (
            (feedback.last_sample_at is None or sample.reported_at > feedback.last_sample_at)
            and (feedback.settle_after is None or sample.reported_at >= feedback.settle_after)
        )
        baseline = feedback.probe_baseline
        effective_pv_w = max(sample.solar_w, baseline.solar_w) if baseline else sample.solar_w
        pv_headroom_w = max(0, int(feedback.dc_capacity_w - effective_pv_w - PV_MARGIN_W))
        ceiling_w = min(power_w, pv_headroom_w)
        bypass = self._low_solar_export_allowed(sample)
        proposal = feedback.propose(sample, now, current_w, power_w, bypass=bypass)
        if eligible_sample:
            _LOGGER.info(
                "Solplanet export decision: measured_pv=%.0f W, effective_pv=%.0f W, "
                "measured_battery=%.0f W, inverter_capacity=%.0f W, buffer=%d W, "
                "pv_headroom=%d W, requested_export=%d W, headroom_ceiling=%d W, "
                "previous_battery_limit=%d W, low_solar_bypass=%s, "
                "decision=%s, proposed_battery_limit=%d W",
                sample.solar_w, effective_pv_w, sample.battery_w,
                feedback.inverter_limit_w, PV_MARGIN_W, pv_headroom_w,
                power_w, ceiling_w, current_w, bypass,
                proposal[1] if proposal else "hold",
                proposal[0] if proposal else current_w,
            )
        if proposal is None:
            return
        target_w, kind = proposal
        if kind != "low_solar" and not self._controller.discharge_power_changed(target_w):
            feedback.applied(sample, now, kind, wrote=False)
            return

        runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        guard = runtime.get("network_export_guard")
        # Dropping the discharge limit to zero cannot add export, but the
        # guard refuses every zero request while it is active (zero is the
        # "device maximum" sentinel for other adapters). Write it directly so
        # PV that fills the inverter can still take the battery's headroom.
        if target_w <= 0:
            guard = None

        async def write(guarded_w: float) -> bool:
            async with self._control_lock:
                if (
                    self._export_request is not request
                    or self._export_feedback is not feedback
                    or time.monotonic() >= deadline
                    or not self._native_control_allowed("Solplanet discharge refresh")
                ):
                    return False

                async def apply(authorized_w: float) -> bool:
                    latest = self._export_sample(dt_util.utcnow())
                    if (
                        latest is None
                        or latest.reported_at != sample.reported_at
                        or (kind == "low_solar" and not self._low_solar_export_allowed(latest))
                    ):
                        _LOGGER.warning(
                            "Solplanet export refresh skipped because its telemetry changed or expired"
                        )
                        return False
                    wrote = (
                        self._controller.discharge_power_limit_w(authorized_w) != current_w
                        if kind == "low_solar"
                        else self._controller.discharge_power_changed(authorized_w)
                    )
                    if wrote and not await self._controller.update_discharge_power(authorized_w):
                        return False
                    applied_kind = kind if authorized_w == target_w else "adjust"
                    feedback.applied(sample, dt_util.utcnow(), applied_kind, wrote=wrote)
                    _LOGGER.info(
                        "Solplanet export result: decision=%s, proposed_battery_limit=%d W, "
                        "guard_authorized=%.0f W, applied_battery_limit=%d W, schedule_write=%s",
                        kind, target_w, authorized_w, self._controller._last_discharge_power_w,
                        "succeeded" if wrote else "not needed",
                    )
                    return True

                # The guard may have changed while waiting for the control lock.
                # Do not invoke its stop callback while holding that lock.
                if guard is not None:
                    return await guard.async_guard_write(
                        guarded_w, apply, stop_on_fault=False,
                    )
                return await apply(guarded_w)

        try:
            success = (
                await guard.async_guard_write(target_w, write)
                if guard is not None
                else await write(target_w)
            )
            if not success:
                _LOGGER.warning("Solplanet live export refresh was not applied")
        except Exception as exc:
            _LOGGER.warning("Solplanet live export refresh failed: %s", exc)

    async def restore_normal(self) -> bool:
        async with self._control_lock:
            if not self._native_control_allowed("Solplanet restore_normal"):
                return False
            self._export_request = None
            self._export_feedback = None
            domain_data = self.hass.data.get(DOMAIN, {})
            runtime = (
                domain_data.get(self._entry_id, {})
                if isinstance(domain_data, dict)
                else {}
            )
            force_state = (
                runtime.get("force_mode_state")
                if isinstance(runtime, dict)
                else None
            )
            clear_owned_schedule = (
                isinstance(force_state, dict)
                and force_state.get("mode") in {"charge", "discharge"}
            )
            return await self._controller.restore_normal(
                clear_owned_schedule=clear_owned_schedule
            )

    async def set_backup_mode(self) -> bool:
        async with self._control_lock:
            if not self._native_control_allowed("Solplanet set_backup_mode"):
                return False
            self._export_request = None
            self._export_feedback = None
            return await self._controller.set_backup_mode()

    async def restore_work_mode_from_idle(self) -> bool:
        async with self._control_lock:
            if not self._native_control_allowed("Solplanet restore_work_mode_from_idle"):
                return False
            self._export_request = None
            self._export_feedback = None
            return await self._controller.restore_work_mode_from_idle()

    async def set_backup_reserve(self, percent: int) -> bool:
        if not self._native_control_allowed("Solplanet set_backup_reserve"):
            return False
        return await self._controller.set_backup_reserve(percent)

    async def get_backup_reserve(self) -> int | None:
        return await self._controller.get_backup_reserve()

    async def async_shutdown(self) -> None:
        await self._energy_acc.async_flush()


class AnkerSolixEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Coordinator for Anker Solix direct Modbus or HA entity bridge."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str = "",
        connection_type: str = "modbus",
        host: str | None = None,
        port: int = 502,
        slave_id: int = 1,
        integration_domain: str = "anker_solix_official",
        anker_entry_id: str | None = None,
        entity_prefix: str | None = None,
        battery_capacity_kwh: float | None = None,
        max_charge_kw: float = 5.0,
        max_discharge_kw: float = 5.0,
    ) -> None:
        from .const import ANKER_SOLIX_CONNECTION_MODBUS
        from .inverters.anker_solix import (
            AnkerSolixEntityController,
            AnkerSolixX1ModbusController,
        )

        self._entry_id = entry_id
        self.connection_type = connection_type
        if connection_type == ANKER_SOLIX_CONNECTION_MODBUS:
            self._controller = AnkerSolixX1ModbusController(
                host=host or "",
                port=port,
                slave_id=slave_id,
                battery_capacity_kwh=battery_capacity_kwh,
                max_charge_kw=max_charge_kw,
                max_discharge_kw=max_discharge_kw,
            )
        else:
            self._controller = AnkerSolixEntityController(
                hass,
                integration_domain=integration_domain,
                config_entry_id=anker_entry_id,
                entity_prefix=entity_prefix,
                battery_capacity_kwh=battery_capacity_kwh,
                max_charge_kw=max_charge_kw,
                max_discharge_kw=max_discharge_kw,
            )
        self._energy_acc = EnergyAccumulator(hass, "anker_solix", entry_id)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_anker_solix_energy",
            update_interval=timedelta(seconds=30),
        )

    def _native_integration_enabled(self) -> bool:
        from .const import ANKER_SOLIX_CONNECTION_MODBUS

        return self.connection_type != ANKER_SOLIX_CONNECTION_MODBUS

    async def _async_update_data(self) -> dict[str, Any]:
        """Return Anker Solix data from direct Modbus or HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        try:
            status = await self._controller.get_status() if asyncio.iscoroutinefunction(self._controller.get_status) else self._controller.get_status()
        except Exception as exc:
            if self.data:
                _LOGGER.warning("Anker Solix read failed, returning stale data: %s", exc)
                if self._native_integration_enabled():
                    if getattr(self, "_additional_solar_enabled", False) is True:
                        return self._energy_acc.invalidate_site_solar(self._native_stale_data() or self.data)
                    return self._native_stale_data() or self.data
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(self.data)
                return self.data
            raise UpdateFailed(f"Anker Solix read failed: {exc}") from exc

        telemetry_ready = (
            status.get("telemetry_ready") is True
            if self._native_integration_enabled()
            else True
        )
        solar_kw = status.get("solar_power", 0.0) or 0.0
        grid_kw = status.get("grid_power", 0.0) or 0.0
        battery_kw = status.get("battery_power", 0.0) or 0.0
        load_kw = status.get("load_power", 0.0) or 0.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=telemetry_ready and status.get("solar_power_valid") is not False,
            )
        soc = status.get("battery_level")

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )

        data = {
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": soc,
            "last_update": status.get("last_update"),
            "telemetry_observed_at": status.get("telemetry_observed_at", {}),
            "battery_capacity_kwh": status.get("battery_capacity_kwh"),
            "battery_max_charge_power_w": status.get("battery_max_charge_power_w"),
            "battery_max_discharge_power_w": status.get("battery_max_discharge_power_w"),
            "battery_status": status.get("battery_status"),
            "operating_mode": status.get("operating_mode") or status.get("mode"),
            "control_path": status.get("control_path"),
            "dispatch_supported": status.get("dispatch_supported", True),
            "energy_summary": self._energy_acc.as_dict(),
        }
        if self._native_integration_enabled():
            data["telemetry_ready"] = telemetry_ready
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(data)
        return data

    async def force_charge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("Anker Solix force_charge"):
            return False
        return await self._controller.force_charge(duration_minutes, power_w)

    async def force_discharge(self, duration_minutes: int, power_w: int) -> bool:
        if not self._native_control_allowed("Anker Solix force_discharge"):
            return False
        return await self._controller.force_discharge(duration_minutes, power_w)

    async def restore_normal(self) -> bool:
        if not self._native_control_allowed("Anker Solix restore_normal"):
            return False
        return await self._controller.restore_normal()

    async def set_self_consumption_mode(self) -> bool:
        if not self._native_control_allowed("Anker Solix set_self_consumption_mode"):
            return False
        if hasattr(self._controller, "set_self_consumption_mode"):
            return await self._controller.set_self_consumption_mode()
        return await self.restore_normal()

    async def set_backup_mode(self) -> bool:
        if not self._native_control_allowed("Anker Solix set_backup_mode"):
            return False
        if hasattr(self._controller, "set_backup_mode"):
            return await self._controller.set_backup_mode()
        return False

    async def restore_work_mode_from_idle(self) -> bool:
        if not self._native_control_allowed("Anker Solix restore_work_mode_from_idle"):
            return False
        if hasattr(self._controller, "restore_work_mode_from_idle"):
            return await self._controller.restore_work_mode_from_idle()
        return await self.restore_normal()

    async def set_backup_reserve(self, percent: int) -> bool:
        if not self._native_control_allowed("Anker Solix set_backup_reserve"):
            return False
        if hasattr(self._controller, "set_backup_reserve"):
            return await self._controller.set_backup_reserve(percent)
        return False

    async def get_backup_reserve(self) -> int | None:
        if hasattr(self._controller, "get_backup_reserve"):
            return await self._controller.get_backup_reserve()
        return None

    async def async_shutdown(self) -> None:
        await self._controller.disconnect()


class ESYSunhomeEnergyCoordinator(
    NativeBatteryIntegrationReadinessMixin,
    DataUpdateCoordinator,
):
    """Bridge coordinator for ESY Sunhome via the upstream esy_sunhome integration.

    Reads entity states published by the esy_sunhome integration (which handles the
    ESY cloud MQTT connection) and assembles the standard PowerSync data dict.
    Control commands are sent via HA's select.select_option service on the ESY
    mode-select entity (Regular Mode / Emergency Mode / Electricity Sell Mode).

    W-level charge/discharge setpoints are not supported by ESY Sunhome hardware;
    force_charge/force_discharge map to coarse mode switches only.
    """

    ESY_DOMAIN = "esy_sunhome"

    # Maps ESY sensor translation_key → internal slot name
    _SENSOR_KEYS = {
        "batterySoc": "battery_soc",
        "pvPower": "pv_w",
        "gridPower": "grid_w",
        "loadPower": "load_w",
        "batteryImport": "battery_import_w",
        "batteryExport": "battery_export_w",
        "batteryPower": "battery_abs_w",
        "ratedPower": "rated_w",
        "inverterTemp": "inv_temp",
        "dailyPowerGeneration": "daily_gen_kwh",
        "dailyPowerConsumption": "daily_load_kwh",
        "dailyBattCharge": "daily_charge_kwh",
        "dailyBattDischarge": "daily_discharge_kwh",
        "batteryStatusText": "battery_status_text",
        "batterySoh": "battery_soh",
    }
    _MODE_SELECT_KEY = "code"

    def __init__(
        self,
        hass: HomeAssistant,
        esy_entry_id: str,
        entry_id: str = "",
    ) -> None:
        self._esy_entry_id = esy_entry_id
        self._entry_id = entry_id
        self._entity_map: dict[str, str] = {}   # esy_key → ha entity_id
        self._mode_select_entity_id: str | None = None
        self._energy_acc = EnergyAccumulator(hass, "esy_sunhome", entry_id)

        super().__init__(
            hass,
            _LOGGER,
            name="ESY Sunhome Energy",
            update_interval=timedelta(seconds=30),
        )

    def _discover_entities(self) -> None:
        """Discover esy_sunhome entities from the HA entity registry once."""
        from homeassistant.helpers import entity_registry as er

        esy_entry = self.hass.config_entries.async_get_entry(self._esy_entry_id)
        if not esy_entry:
            _LOGGER.warning("ESY Sunhome config entry %s not found", self._esy_entry_id)
            return

        # device_id in ESY config entry is the numeric cloud device ID, used as
        # the unique_id prefix: "{device_id}_{translation_key}"
        device_id = esy_entry.data.get("device_id", "")
        if not device_id:
            _LOGGER.warning("ESY Sunhome config entry missing device_id")
            return

        registry = er.async_get(self.hass)
        uid_to_eid: dict[str, str] = {
            reg_entry.unique_id: reg_entry.entity_id
            for reg_entry in er.async_entries_for_config_entry(registry, self._esy_entry_id)
            if reg_entry.unique_id
        }

        for esy_key in self._SENSOR_KEYS:
            uid = f"{device_id}_{esy_key}"
            if uid in uid_to_eid:
                self._entity_map[esy_key] = uid_to_eid[uid]

        mode_uid = f"{device_id}_{self._MODE_SELECT_KEY}"
        self._mode_select_entity_id = uid_to_eid.get(mode_uid)

        _LOGGER.info(
            "ESY Sunhome entity discovery: %d/%d sensors found, mode_select=%s",
            len(self._entity_map), len(self._SENSOR_KEYS), self._mode_select_entity_id,
        )

    def _state_float(self, esy_key: str, default: float | None = None) -> float | None:
        entity_id = self._entity_map.get(esy_key)
        if not entity_id:
            return default
        state = self.hass.states.get(entity_id)
        if not state or state.state in ("unavailable", "unknown", ""):
            return default
        try:
            value = float(state.state)
            return value if math.isfinite(value) else default
        except (ValueError, TypeError):
            return default

    def _native_live_telemetry_ready(self) -> bool:
        core_keys = ("batterySoc", "pvPower", "gridPower", "loadPower")
        has_battery_route = (
            "batteryPower" in self._entity_map
            or (
                "batteryImport" in self._entity_map
                and "batteryExport" in self._entity_map
            )
        )
        if (
            not all(key in self._entity_map for key in core_keys)
            or not has_battery_route
        ):
            self._discover_entities()
        core_ready = all(
            self._state_float(key) is not None
            for key in core_keys
        )
        split_battery_ready = (
            self._state_float("batteryImport") is not None
            and self._state_float("batteryExport") is not None
        )
        return core_ready and (
            split_battery_ready
            or self._state_float("batteryPower") is not None
        )

    def _native_control_surface_ready(self) -> bool:
        if not self._mode_select_entity_id:
            self._discover_entities()
        if not self._mode_select_entity_id:
            return False
        state = self.hass.states.get(self._mode_select_entity_id)
        return bool(
            state
            and str(state.state).strip().lower()
            not in ("", "unknown", "unavailable", "none")
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Return ESY Sunhome data assembled from HA entity states."""
        if not self._energy_acc._last_update:
            await self._energy_acc.async_restore()

        if not self._entity_map:
            self._discover_entities()

        if not self._entity_map:
            if self.data:
                _LOGGER.warning("ESY Sunhome: entity map empty, returning stale data")
                if getattr(self, "_additional_solar_enabled", False) is True:
                    return self._energy_acc.invalidate_site_solar(self.data)
                return self.data
            raise UpdateFailed("ESY Sunhome entities not yet available — is esy_sunhome integration running?")

        pv_w = self._state_float("pvPower", 0.0) or 0.0
        grid_w = self._state_float("gridPower", 0.0) or 0.0   # positive = import (already HA convention)
        load_w = self._state_float("loadPower", 0.0) or 0.0
        battery_import_w = self._state_float("batteryImport")
        battery_export_w = self._state_float("batteryExport")
        battery_abs_w = self._state_float("batteryPower", 0.0) or 0.0

        # Signed battery power: positive = discharging, negative = charging
        if battery_import_w is not None or battery_export_w is not None:
            battery_w = (battery_export_w or 0.0) - (battery_import_w or 0.0)
        else:
            battery_w = battery_abs_w  # unsigned fallback; direction unknown

        solar_kw = pv_w / 1000.0
        grid_kw = grid_w / 1000.0
        battery_kw = battery_w / 1000.0
        load_kw = load_w / 1000.0
        if getattr(self, "_additional_solar_enabled", False) is True:
            solar_kw, load_kw = self._energy_acc._site_solar_policy.prepare(
                self._energy_acc, solar_kw, grid_kw, battery_kw, load_kw,
                already_included=False,
                primary_valid=self._native_live_telemetry_ready(),
            )
        battery_level = self._state_float("batterySoc")
        telemetry_ready = self._native_live_telemetry_ready()

        rated_w = self._state_float("ratedPower", 5000.0) or 5000.0

        work_mode_name = None
        if self._mode_select_entity_id:
            ms = self.hass.states.get(self._mode_select_entity_id)
            if ms and ms.state not in ("unavailable", "unknown"):
                work_mode_name = ms.state

        if telemetry_ready:
            buy, sell = _get_current_prices(self.hass, self._entry_id)
            _update_energy_accumulator_with_ev_load(
                self._energy_acc,
                self.hass,
                self._entry_id,
                max(0.0, solar_kw),
                grid_kw,
                battery_kw,
                load_kw,
                buy,
                sell,
            )

        _LOGGER.debug(
            "ESY Sunhome data: solar=%.2f kW, grid=%.2f kW, battery=%.2f kW (%.0f%%), load=%s kW",
            solar_kw, grid_kw, battery_kw, battery_level or 0.0, load_kw,
        )

        site_solar_data = {
            "telemetry_ready": telemetry_ready,
            "solar_power": solar_kw,
            "grid_power": grid_kw,
            "battery_power": battery_kw,
            "load_power": load_kw,
            "battery_level": battery_level,
            "telemetry_observed_at": {
                "battery_level": oldest_entity_report(self.hass, self._entity_map.get("batterySoc")),
                # The magnitude-only fallback gives no charge/discharge direction.
                "battery_power": oldest_entity_report(
                    self.hass, self._entity_map.get("batteryImport"), self._entity_map.get("batteryExport"),
                ),
            },
            "last_update": dt_util.utcnow(),
            "work_mode": work_mode_name,
            "work_mode_name": work_mode_name,
            "battery_max_charge_power_w": rated_w,
            "battery_max_discharge_power_w": rated_w,
            "battery_max_charge_power": round(rated_w / 1000.0, 2),
            "battery_max_discharge_power": round(rated_w / 1000.0, 2),
            "inverter_temperature": self._state_float("inverterTemp"),
            "battery_status_text": (
                self.hass.states.get(self._entity_map["batteryStatusText"]).state
                if "batteryStatusText" in self._entity_map
                   and self.hass.states.get(self._entity_map["batteryStatusText"]) is not None
                   and self.hass.states.get(self._entity_map["batteryStatusText"]).state
                      not in ("unavailable", "unknown")
                else None
            ),
            "battery_soh": self._state_float("batterySoh"),
            "daily_generation_kwh": self._state_float("dailyPowerGeneration"),
            "daily_consumption_kwh": self._state_float("dailyPowerConsumption"),
            "daily_battery_charge_kwh": self._state_float("dailyBattCharge"),
            "daily_battery_discharge_kwh": self._state_float("dailyBattDischarge"),
            "energy_summary": self._energy_acc.as_dict(),
        }
        if getattr(self, "_additional_solar_enabled", False) is True or getattr(self._energy_acc, "_solar_segment_seen", False) is True:
            return self._energy_acc.publish_site_solar(site_solar_data)
        return site_solar_data

    async def _set_mode(self, option: str) -> bool:
        """Switch the ESY operating mode via its mode-select entity."""
        if not self._native_control_allowed(f"ESY Sunhome set mode {option}"):
            return False
        if not self._mode_select_entity_id:
            self._discover_entities()
        if not self._mode_select_entity_id:
            _LOGGER.error("ESY Sunhome: mode select entity not found — cannot change mode")
            return False
        try:
            await self.hass.services.async_call(
                "select", "select_option",
                {"entity_id": self._mode_select_entity_id, "option": option},
                blocking=True,
            )
            _LOGGER.info("ESY Sunhome: set mode → '%s'", option)
            return True
        except Exception as exc:
            _LOGGER.error("ESY Sunhome: failed to set mode '%s': %s", option, exc)
            return False

    async def force_charge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Force grid-charge via Emergency Mode (rate is inverter-decided)."""
        return await self._set_mode("Emergency Mode")

    async def force_discharge(self, duration_minutes: int = 30, power_w: float = 0) -> bool:
        """Force grid-export via Electricity Sell Mode (rate is inverter-decided)."""
        return await self._set_mode("Electricity Sell Mode")

    async def restore_normal(self) -> bool:
        """Return to Regular Mode (self-consumption)."""
        return await self._set_mode("Regular Mode")

    async def set_backup_reserve(self, percent: int) -> bool:
        _LOGGER.info("ESY Sunhome: set_backup_reserve not supported on this hardware")
        return True

    async def set_self_consumption_mode(self) -> bool:
        return await self._set_mode("Regular Mode")

    async def set_autonomous_mode(self) -> bool:
        return await self._set_mode("Regular Mode")

    async def set_work_mode(self, mode: str) -> bool:
        _mode_map = {
            "self_consumption": "Regular Mode",
            "regular": "Regular Mode",
            "feed_in": "Electricity Sell Mode",
            "electricity_sell": "Electricity Sell Mode",
            "backup": "Emergency Mode",
            "emergency": "Emergency Mode",
        }
        return await self._set_mode(_mode_map.get(mode.lower(), "Regular Mode"))

    async def restore_work_mode_from_idle(self) -> bool:
        return await self._set_mode("Regular Mode")

    async def set_charge_rate_limit(self, amps: float) -> bool:
        _LOGGER.info("ESY Sunhome: set_charge_rate_limit not supported on this hardware")
        return True

    async def set_discharge_rate_limit(self, amps: float) -> bool:
        _LOGGER.info("ESY Sunhome: set_discharge_rate_limit not supported on this hardware")
        return True

    async def async_shutdown(self) -> None:
        pass


class SolcastForecastCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Solcast solar production forecasts.

    Fetches PV power forecasts from Solcast API and caches them locally.
    Dynamically adjusts update interval based on number of resource IDs to stay
    within Solcast's 10 calls/day hobbyist tier limit.

    Supports multiple resource IDs for split arrays (e.g., east/west facing panels).
    Provide comma-separated resource IDs and forecasts will be combined by summing values.
    """

    # Solcast API base URL
    SOLCAST_API_URL = "https://api.solcast.com.au"

    # Solcast hobbyist tier: 10 API calls per day
    DAILY_API_LIMIT = 10

    # Endpoint state. Class-level defaults keep partially constructed test
    # doubles (object.__new__) on the direct Solcast path.
    _base_url = SOLCAST_API_URL
    _custom_url = False
    _proxy_mode = False
    _proxy_checked = False
    _proxy_schedule = None
    _proxy_states: dict[str, Any] | None = None
    _proxy_sites: list[str] | None = None
    _endpoint_error: str | None = None
    _next_refresh_at: datetime | None = None
    _budget_interval = timedelta(hours=3)
    _startup_cache_checked = False
    _short_interval_active = False

    def __init__(
        self,
        hass: HomeAssistant,
        api_key: str,
        resource_id: str,
        capacity_kw: float | None = None,
        estimate_type: str = DEFAULT_SOLCAST_ESTIMATE_TYPE,
        api_url: str = "",
        verify_ssl: bool = True,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            api_key: Solcast API key
            resource_id: Rooftop site resource ID(s) - comma-separated for split arrays
            capacity_kw: System capacity in kW (optional, for validation)
            estimate_type: Solcast estimate to use: estimate, estimate10, or estimate90
            api_url: Optional Solcast-compatible endpoint (for example a
                caching proxy shared with the Solcast Solar integration).
                Empty means api.solcast.com.au.
            verify_ssl: Verify the endpoint's TLS certificate. Only a custom
                endpoint (a self-hosted proxy with a self-signed certificate)
                may turn this off.
        """
        self._api_key = api_key
        self._estimate_type = (
            estimate_type
            if estimate_type in _SOLCAST_ESTIMATE_FIELDS
            else DEFAULT_SOLCAST_ESTIMATE_TYPE
        )
        # Support comma-separated resource IDs for split arrays
        self._resource_ids = [rid.strip() for rid in resource_id.split(",") if rid.strip()]
        self._capacity_kw = capacity_kw
        try:
            custom_url = solcast_proxy.normalize_solcast_api_url(api_url)
        except solcast_proxy.SolcastUrlError as err:
            _LOGGER.error("Ignoring invalid Solcast API URL setting: %s", err)
            custom_url = ""
            self._endpoint_error = f"Invalid Solcast API URL: {err}"
        self._custom_url = bool(custom_url)
        self._base_url = custom_url or self.SOLCAST_API_URL
        self._proxy_states = {}
        # Certificate checks can only be relaxed for a custom endpoint.
        self._session = async_get_clientsession(
            hass, verify_ssl=not (self._custom_url and not verify_ssl)
        )

        # Cache for full-day forecast (stored on first fetch of the day)
        self._daily_forecast_date: str | None = None  # Date string (YYYY-MM-DD)
        self._daily_forecast_kwh: float | None = None  # Full day's forecast
        self._daily_forecast_peak_kw: float | None = None  # Peak for the day

        # Rate limiting tracking (persisted to survive restarts)
        self._rate_limited = False
        self._last_rate_limit_time: datetime | None = None
        self._api_calls_today = 0
        self._api_calls_date: str | None = None
        self._rate_limit_store = Store(hass, 1, f"{DOMAIN}_solcast_rate_limit")
        self._forecast_store = Store(hass, 1, f"{DOMAIN}_solcast_forecast_cache")

        # Calculate update interval based on number of resources
        # Each resource requires 1 API call per update
        # With 10 calls/day limit: interval = 24 / (10 / n_resources) hours
        n_resources = len(self._resource_ids)
        calls_per_update = n_resources  # We skip estimated_actuals to save calls
        max_updates_per_day = self.DAILY_API_LIMIT // calls_per_update
        # Leave some buffer - aim for 80% of max to avoid hitting limit
        safe_updates = max(1, int(max_updates_per_day * 0.8))
        update_hours = max(3, 24 // safe_updates)  # Minimum 3 hours

        # Kept apart from ``_update_interval``, which DataUpdateCoordinator
        # overwrites whenever ``update_interval`` is changed temporarily.
        self._budget_interval = timedelta(hours=update_hours)

        _LOGGER.info(
            f"Solcast coordinator: {n_resources} resource(s), "
            f"{calls_per_update} API call(s)/update, "
            f"update interval: {update_hours}h ({safe_updates} updates/day), "
            f"estimate_type={self._estimate_type}"
        )

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_solcast_forecast",
            update_interval=self._budget_interval,
        )

    def _get_pv_estimate(self, period: dict[str, Any]) -> float:
        """Return the configured Solcast estimate value for a forecast period."""
        for field in _SOLCAST_ESTIMATE_FIELDS[self._estimate_type]:
            value = period.get(field)
            if value is not None:
                try:
                    return float(value)
                except (TypeError, ValueError):
                    continue
        return 0.0

    def _find_solcast_sensor(self, patterns: list[str]) -> Any | None:
        """Find a Solcast sensor by trying multiple possible entity ID patterns."""
        for pattern in patterns:
            state = self.hass.states.get(pattern)
            if state and state.state not in ("unavailable", "unknown", None, ""):
                return state
        return None

    async def _try_read_from_solcast_integration(self) -> dict[str, Any] | None:
        """Try to read forecast data from the Solcast HA integration.

        If the Solcast integration is installed, we read from its sensors instead
        of making our own API calls. This avoids doubling API usage (10 calls/day limit).

        Supports multiple naming conventions:
        - sensor.solcast_pv_forecast_* (current Solcast integration)
        - sensor.solcast_forecast_* (alternative naming)
        - sensor.solcast_* (older versions)

        Returns:
            Forecast data dict if Solcast integration is available, None otherwise
        """
        try:
            # Try multiple possible sensor names for today's forecast
            today_patterns = [
                "sensor.solcast_pv_forecast_forecast_today",
                "sensor.solcast_forecast_today",
                "sensor.solcast_pv_forecast_today",
            ]
            today_state = self._find_solcast_sensor(today_patterns)
            if not today_state:
                return None

            # Get all the sensor values - try multiple naming patterns
            tomorrow_state = self._find_solcast_sensor([
                "sensor.solcast_pv_forecast_forecast_tomorrow",
                "sensor.solcast_forecast_tomorrow",
                "sensor.solcast_pv_forecast_tomorrow",
            ])
            remaining_state = self._find_solcast_sensor([
                "sensor.solcast_pv_forecast_forecast_remaining_today",
                "sensor.solcast_forecast_remaining_today",
                "sensor.solcast_pv_forecast_remaining_today",
            ])
            peak_today_state = self._find_solcast_sensor([
                "sensor.solcast_pv_forecast_peak_forecast_today",
                "sensor.solcast_peak_forecast_today",
                "sensor.solcast_pv_forecast_peak_today",
            ])
            peak_tomorrow_state = self._find_solcast_sensor([
                "sensor.solcast_pv_forecast_peak_forecast_tomorrow",
                "sensor.solcast_peak_forecast_tomorrow",
                "sensor.solcast_pv_forecast_peak_tomorrow",
            ])
            power_now_state = self._find_solcast_sensor([
                "sensor.solcast_pv_forecast_power_now",
                "sensor.solcast_power_now",
                "sensor.solcast_pv_forecast_now",
            ])

            # Parse values - these are already in kWh
            today_forecast = float(today_state.state) if today_state.state else 0
            tomorrow_forecast = float(tomorrow_state.state) if tomorrow_state and tomorrow_state.state not in ("unavailable", "unknown", None, "") else 0
            remaining = float(remaining_state.state) if remaining_state and remaining_state.state not in ("unavailable", "unknown", None, "") else today_forecast

            # Peak values are in W - convert to kW
            today_peak = None
            if peak_today_state and peak_today_state.state not in ("unavailable", "unknown", None, ""):
                today_peak = float(peak_today_state.state) / 1000.0  # W to kW

            tomorrow_peak = None
            if peak_tomorrow_state and peak_tomorrow_state.state not in ("unavailable", "unknown", None, ""):
                tomorrow_peak = float(peak_tomorrow_state.state) / 1000.0  # W to kW

            # Current power estimate is in W - convert to kW
            current_estimate = None
            if power_now_state and power_now_state.state not in ("unavailable", "unknown", None, ""):
                current_estimate = float(power_now_state.state) / 1000.0  # W to kW

            # Try to get detailed hourly forecast from sensor attributes
            # The Solcast HA integration stores this in various attribute names
            detailed_forecast = None
            if today_state.attributes:
                # Try common attribute names used by Solcast HA integration
                detailed_forecast = (
                    today_state.attributes.get("detailedForecast") or
                    today_state.attributes.get("forecast_today") or
                    today_state.attributes.get("detailedHourly") or
                    today_state.attributes.get("forecasts")
                )

            # Build hourly forecast data for chart overlay
            hourly_forecast = []
            if detailed_forecast and isinstance(detailed_forecast, list):
                now = dt_util.now()
                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                today_end = now.replace(hour=23, minute=59, second=59, microsecond=999999)

                for period in detailed_forecast:
                    try:
                        # Parse period end time and the configured estimate field.
                        period_end_str = period.get("period_end", "")
                        pv_estimate = self._get_pv_estimate(period)

                        if period_end_str:
                            period_end = datetime.fromisoformat(period_end_str.replace("Z", "+00:00"))
                            period_local = dt_util.as_local(period_end)

                            # Only include today's data for the chart
                            if today_start <= period_local <= today_end:
                                hourly_forecast.append({
                                    "time": period_local.strftime("%H:%M"),
                                    "hour": period_local.hour,
                                    "pv_estimate_kw": round(pv_estimate, 2),
                                })
                    except (ValueError, TypeError, KeyError):
                        continue

            # Try to also get tomorrow's detailed forecast for optimizer (48h horizon)
            # Check the tomorrow forecast sensor for detailed data
            tomorrow_detailed = None
            tomorrow_state_obj = self._find_solcast_sensor([
                "sensor.solcast_pv_forecast_forecast_tomorrow",
                "sensor.solcast_forecast_tomorrow",
                "sensor.solcast_pv_forecast_tomorrow",
            ])
            if tomorrow_state_obj and tomorrow_state_obj.attributes:
                tomorrow_detailed = (
                    tomorrow_state_obj.attributes.get("detailedForecast") or
                    tomorrow_state_obj.attributes.get("forecast_tomorrow") or
                    tomorrow_state_obj.attributes.get("detailedHourly") or
                    tomorrow_state_obj.attributes.get("forecasts")
                )

            # Combine today and tomorrow forecasts for optimizer
            full_forecasts = []
            if detailed_forecast and isinstance(detailed_forecast, list):
                full_forecasts.extend(detailed_forecast)
            if tomorrow_detailed and isinstance(tomorrow_detailed, list):
                full_forecasts.extend(tomorrow_detailed)

            if full_forecasts:
                selected_today = 0.0
                selected_remaining = 0.0
                selected_tomorrow = 0.0
                selected_today_peak = 0.0
                selected_tomorrow_peak = 0.0
                selected_current: float | None = None
                has_today_period = False
                has_tomorrow_period = False
                now = dt_util.now()
                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                today_end = now.replace(hour=23, minute=59, second=59, microsecond=999999)
                tomorrow_end = today_end + timedelta(days=1)
                period_hours = 0.5

                for period in full_forecasts:
                    if not isinstance(period, dict):
                        continue
                    period_end_str = period.get("period_end") or period.get("period")
                    period_start_str = period.get("period_start")
                    if not period_end_str and not period_start_str:
                        continue
                    try:
                        if period_end_str:
                            period_end = (
                                period_end_str
                                if isinstance(period_end_str, datetime)
                                else datetime.fromisoformat(period_end_str.replace("Z", "+00:00"))
                            )
                        else:
                            period_start = (
                                period_start_str
                                if isinstance(period_start_str, datetime)
                                else datetime.fromisoformat(period_start_str.replace("Z", "+00:00"))
                            )
                            period_end = period_start + timedelta(minutes=30)
                        period_local = dt_util.as_local(period_end)
                        pv_estimate = self._get_pv_estimate(period)

                        if selected_current is None and period_local >= now:
                            selected_current = pv_estimate
                        if today_start <= period_local <= today_end:
                            has_today_period = True
                            selected_today += pv_estimate * period_hours
                            selected_today_peak = max(selected_today_peak, pv_estimate)
                            if period_local >= now:
                                selected_remaining += pv_estimate * period_hours
                        elif today_end < period_local <= tomorrow_end:
                            has_tomorrow_period = True
                            selected_tomorrow += pv_estimate * period_hours
                            selected_tomorrow_peak = max(selected_tomorrow_peak, pv_estimate)
                    except (ValueError, TypeError, KeyError):
                        continue

                if has_today_period:
                    today_forecast = selected_today
                    remaining = selected_remaining
                    today_peak = selected_today_peak
                if has_tomorrow_period:
                    tomorrow_forecast = selected_tomorrow
                    tomorrow_peak = selected_tomorrow_peak
                if selected_current is not None:
                    current_estimate = selected_current

            _LOGGER.info(
                f"Solcast (from HA integration): Today={today_forecast:.1f}kWh, "
                f"remaining={remaining:.1f}kWh, Tomorrow={tomorrow_forecast:.1f}kWh, "
                f"hourly_points={len(hourly_forecast)}, raw_periods={len(full_forecasts)}, "
                f"estimate_type={self._estimate_type}"
            )

            return {
                "available": True,
                "today_forecast_kwh": round(today_forecast, 2),
                "today_remaining_kwh": round(remaining, 2),
                "today_total_kwh": round(today_forecast, 2),
                "tomorrow_total_kwh": round(tomorrow_forecast, 2),
                "today_peak_kw": round(today_peak, 2) if today_peak else None,
                "tomorrow_peak_kw": round(tomorrow_peak, 2) if tomorrow_peak else None,
                "current_estimate_kw": round(current_estimate, 2) if current_estimate else None,
                "hourly_forecast": hourly_forecast,  # For chart overlay
                "forecasts": full_forecasts if full_forecasts else None,  # Raw periods for optimizer
                "estimate_type": self._estimate_type,
                "forecast_periods": len(full_forecasts) if full_forecasts else len(hourly_forecast),
                "last_update": dt_util.utcnow(),
                "source": "solcast_integration",
                "resource_ids": list(self._resource_ids),
            }

        except (ValueError, TypeError, AttributeError) as e:
            _LOGGER.debug(f"Could not read from Solcast integration: {e}")
            return None

    async def _fetch_forecast_for_resource(self, resource_id: str) -> list[dict] | None:
        """Fetch forecast for a single resource ID.

        Args:
            resource_id: Solcast rooftop site resource ID

        Returns:
            List of forecast periods or None on error
        """
        url = f"{self._base_url}/rooftop_sites/{resource_id}/forecasts"
        headers, params = self._request_auth()
        params.update({"hours": 48, "format": "json"})

        async with self._session.get(url, headers=headers, params=params) as response:
            if response.status == 401:
                # Most common cause: user pasted a stale/rotated API key, or
                # the resource_id belongs to a different Solcast account than
                # the API key does. Surface key prefix + resource so the user
                # can at least tell that the right values reached the API.
                key_preview = (
                    f"{self._api_key[:4]}…{self._api_key[-4:]}"
                    if len(self._api_key) > 8 else "<short>"
                )
                raise UpdateFailed(
                    "Solcast API 401 Unauthorized — API key does not match an "
                    "active account, or resource_id belongs to a different "
                    "account. Verify both at toolkit.solcast.com.au → API "
                    f"Management. (key={key_preview}, resource={resource_id})"
                )
            if response.status == 429:
                self._rate_limited = True
                self._last_rate_limit_time = dt_util.now()
                # Trust the server — our counter may be wrong (e.g. calls from
                # another session or before counter was persisted)
                if self._api_calls_today < self.DAILY_API_LIMIT:
                    _LOGGER.warning(
                        f"Solcast 429 but counter shows {self._api_calls_today}/{self.DAILY_API_LIMIT} — "
                        f"syncing counter to server reality"
                    )
                    self._api_calls_today = self.DAILY_API_LIMIT
                    self.hass.async_create_task(
                        self._rate_limit_store.async_save({
                            "date": dt_util.utcnow().strftime("%Y-%m-%d"),
                            "calls": self._api_calls_today,
                        })
                    )
                _LOGGER.warning(
                    f"Solcast API rate limit hit for resource {resource_id[:8]}... "
                    f"(API calls today: {self._api_calls_today}/{self.DAILY_API_LIMIT}). "
                    f"Will use cached data until the allowance resets at 00:00 UTC."
                )
                return None
            if response.status != 200:
                _LOGGER.error(f"Solcast API error for resource {resource_id[:8]}: {response.status}")
                return None

            data = await response.json()
            return data.get("forecasts", [])

    async def _fetch_estimated_actuals_for_resource(self, resource_id: str) -> list[dict] | None:
        """Fetch estimated actuals (past production) for a single resource ID.

        Args:
            resource_id: Solcast rooftop site resource ID

        Returns:
            List of estimated actual periods or None on error
        """
        url = f"{self._base_url}/rooftop_sites/{resource_id}/estimated_actuals"
        headers, params = self._request_auth()
        # Get last 24 hours of estimated actuals (covers today's past production)
        params.update({"hours": 24, "format": "json"})

        try:
            async with self._session.get(url, headers=headers, params=params) as response:
                if response.status == 401:
                    _LOGGER.warning("Solcast estimated_actuals auth failed")
                    return None
                if response.status == 429:
                    _LOGGER.warning(f"Solcast API rate limit for estimated_actuals {resource_id[:8]}...")
                    return None
                if response.status != 200:
                    _LOGGER.debug(f"Solcast estimated_actuals error for {resource_id[:8]}: {response.status}")
                    return None

                data = await response.json()
                return data.get("estimated_actuals", [])
        except Exception as e:
            _LOGGER.debug(f"Error fetching estimated_actuals: {e}")
            return None

    # ------------------------------------------------------------------
    # Custom endpoint / caching proxy support
    # ------------------------------------------------------------------

    def _request_auth(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return request headers and query parameters carrying the API key.

        Solcast accepts a bearer token. Solcast-compatible proxies (including
        the reference Cloudflare proxy) read the key from the ``api_key``
        query parameter, which Solcast also accepts upstream. Never log the
        resulting URL.
        """
        headers = {"Accept": "application/json"}
        params: dict[str, str] = {}
        if self._custom_url:
            params["api_key"] = self._api_key
        else:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers, params

    @staticmethod
    def _utc_now() -> datetime:
        now = dt_util.utcnow()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now

    def _endpoint_host(self) -> str:
        return solcast_proxy.endpoint_host(self._base_url if self._custom_url else "")

    def _set_refresh_interval(self, interval: timedelta) -> None:
        """Change when the coordinator next refreshes."""
        self._next_refresh_at = self._utc_now() + interval
        self.update_interval = interval

    def _account_fingerprint(self) -> str:
        """Identify the endpoint and key a forecast came from, without the key."""
        return hashlib.sha256(
            f"{self._base_url}|{self._api_key}".encode()
        ).hexdigest()[:16]

    async def _reuse_forecast_after_restart(self) -> dict[str, Any] | None:
        """Return the saved forecast when a restart happened before it was due.

        Every restart or reload builds a new coordinator. Fetching each time
        spends the daily allowance on top of the normal schedule, so a forecast
        fetched directly within the current interval is kept and the next fetch
        stays at its original time.
        """
        try:
            cache = await self._forecast_store.async_load()
            if (
                not cache
                or cache.get("source") != "api"
                or cache.get("account") != self._account_fingerprint()
                or not cache.get("fetched_at")
            ):
                return None
            fetched_at = datetime.fromisoformat(cache["fetched_at"])
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            age = self._utc_now() - fetched_at
            if not timedelta(0) <= age < self._budget_interval:
                return None
            # Applies the same-day, resource and estimate-type checks.
            restored = await self._restore_forecast_cache()
        except Exception as err:  # A bad cache must never block a real fetch.
            _LOGGER.debug("Could not reuse saved Solcast forecast: %s", err)
            return None
        if not restored or not restored.get("forecasts"):
            return None

        result = self._publish_forecasts(restored["forecasts"], fetched_at=fetched_at)
        self._set_refresh_interval(
            max(self._budget_interval - age, timedelta(minutes=1))
        )
        self._short_interval_active = True
        _LOGGER.info(
            "Solcast: using the forecast saved before restart; next fetch in %s",
            self.update_interval,
        )
        return result

    async def _cached_forecast_or_none(self) -> dict[str, Any] | None:
        """Return the last complete forecast from memory, storage or HA state."""
        if self._has_complete_forecast(self.data):
            return self.data
        restored = await self._restore_forecast_cache()
        if restored:
            return restored
        return await self._restore_from_ha_state()

    async def _async_discover_endpoint(self) -> bool:
        """Discover the key's rooftop sites on a custom endpoint.

        Detects a caching proxy (``x-solcast-proxy: true``) and registers the
        key's sites with it, so the proxy schedules forecast collection for
        them. Repeated discovery is avoided because each one is forwarded to
        Solcast.

        Returns False after a transient failure (recorded in
        ``_endpoint_error``) and raises ``UpdateFailed`` when the endpoint
        rejects the API key.
        """
        host = self._endpoint_host()
        url = f"{self._base_url}/rooftop_sites"
        headers, params = self._request_auth()
        params["format"] = "json"
        payload: Any = None
        async with asyncio.timeout(30):
            async with self._session.get(url, headers=headers, params=params) as response:
                status = response.status
                response_headers = dict(response.headers)
                if status == 200:
                    try:
                        payload = await response.json(content_type=None)
                    except ValueError:
                        payload = None

        if status in (401, 403):
            raise UpdateFailed(
                f"Solcast endpoint {host} rejected the API key (HTTP {status}). "
                "Use the Solcast API key the proxy is configured for."
            )
        if status != 200:
            self._endpoint_error = (
                f"Solcast endpoint {host} returned HTTP {status} for rooftop site discovery"
            )
            return False

        self._proxy_checked = True
        self._proxy_mode = solcast_proxy.is_proxy_response(response_headers)
        if self._proxy_mode:
            self._proxy_schedule = solcast_proxy.parse_schedule_headers(
                response_headers, self._proxy_schedule
            )

        sites: list[str] = []
        if isinstance(payload, dict):
            for site in payload.get("sites") or []:
                if isinstance(site, dict) and site.get("resource_id"):
                    sites.append(str(site["resource_id"]))
        self._proxy_sites = sites
        missing = [rid for rid in self._resource_ids if sites and rid not in sites]
        self._endpoint_error = (
            "Resource ID(s) "
            + ", ".join(missing)
            + " are not rooftop sites of this Solcast API key"
            if missing
            else None
        )
        schedule = self._proxy_schedule
        _LOGGER.info(
            "Solcast endpoint %s: proxy=%s, sites=%d, mode=%s, version=%s",
            host,
            self._proxy_mode,
            len(sites),
            getattr(schedule, "forecast_mode", None) if self._proxy_mode else None,
            getattr(schedule, "version", None) if self._proxy_mode else None,
        )
        return True

    async def _fetch_proxy_resource(
        self, resource_id: str
    ) -> tuple[list[dict] | None, Any]:
        """Read one resource's cached forecast from a caching proxy."""
        url = f"{self._base_url}/rooftop_sites/{resource_id}/forecasts"
        headers, params = self._request_auth()
        params.update({"hours": 48, "format": "json"})
        payload: Any = None
        async with self._session.get(url, headers=headers, params=params) as response:
            status = response.status
            response_headers = dict(response.headers)
            if status == 200:
                try:
                    payload = await response.json(content_type=None)
                except ValueError:
                    payload = None

        if solcast_proxy.is_proxy_response(response_headers):
            # Resource responses repeat the schedule headers, which keeps the
            # follow schedule current across the proxy's UTC day rebuild.
            self._proxy_schedule = solcast_proxy.parse_schedule_headers(
                response_headers, self._proxy_schedule
            )
        state = solcast_proxy.parse_resource_headers(response_headers, status)
        forecasts = None
        if status == 200 and isinstance(payload, dict):
            rows = payload.get("forecasts")
            if isinstance(rows, list) and rows:
                forecasts = rows
        return forecasts, state

    async def _async_update_via_proxy(self) -> dict[str, Any] | None:
        """Read forecasts through a custom Solcast endpoint.

        Returns ``None`` when the endpoint is not a caching proxy, so a plain
        pass-through keeps PowerSync's direct-API daily budget.
        """
        host = self._endpoint_host()
        if not self._proxy_checked:
            try:
                discovered = await self._async_discover_endpoint()
            except UpdateFailed as err:
                # A rejected key needs the user to change settings; keep the
                # last forecast visible but report the failure.
                self._endpoint_error = str(err)
                self._set_refresh_interval(solcast_proxy.DISCOVERY_RETRY_INTERVAL)
                cached = await self._cached_forecast_or_none()
                if cached:
                    _LOGGER.warning("%s; using the cached solar forecast", err)
                    return cached
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError) as err:
                self._endpoint_error = (
                    f"Cannot reach Solcast endpoint {host}: {err or type(err).__name__}"
                )
                discovered = False
            if not discovered:
                # Transient: keep the coordinator alive and retry soon.
                self._set_refresh_interval(solcast_proxy.DISCOVERY_RETRY_INTERVAL)
                cached = await self._cached_forecast_or_none()
                _LOGGER.warning(
                    "%s; %s",
                    self._endpoint_error,
                    "using the cached solar forecast" if cached else "retrying in 5 minutes",
                )
                return cached or {"available": False}
            if not self._proxy_mode:
                _LOGGER.info(
                    "Solcast endpoint %s is not a caching proxy; keeping the "
                    "direct-API daily budget",
                    host,
                )
                self._set_refresh_interval(self._budget_interval)
                return None
        if not self._proxy_mode:
            return None

        now_utc = self._utc_now()
        # Proxy reads cost no Solcast quota; keep the day stamp current so
        # optimiser quota checks see the proxy's budget state for today.
        self._api_calls_date = now_utc.strftime("%Y-%m-%d")
        self._api_calls_today = 0
        states: dict[str, Any] = {}
        results: list[list[dict] | None] = []
        auth_state = None
        try:
            async with asyncio.timeout(60):
                for resource_id in self._resource_ids:
                    forecasts, state = await self._fetch_proxy_resource(resource_id)
                    states[resource_id] = state
                    if state.http_status in (401, 403):
                        auth_state = state
                        break
                    if state.http_status == 404:
                        # The proxy forgot or never knew this site; discover
                        # again on the next refresh.
                        self._proxy_checked = False
                    results.append(forecasts)
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            self._endpoint_error = (
                f"Cannot reach Solcast proxy {host}: {err or type(err).__name__}"
            )
            self._set_refresh_interval(solcast_proxy.DISCOVERY_RETRY_INTERVAL)
            cached = await self._cached_forecast_or_none()
            _LOGGER.warning(
                "%s; %s",
                self._endpoint_error,
                "using the cached solar forecast" if cached else "retrying in 5 minutes",
            )
            return cached or {"available": False}

        self._proxy_states = states
        state_list = list(states.values())
        self._rate_limited = any(state.budget_exhausted for state in state_list)
        worst = solcast_proxy.worst_state(state_list)
        self._endpoint_error = solcast_proxy.describe_state(worst)
        self._set_refresh_interval(
            solcast_proxy.next_poll_interval(self._proxy_schedule, state_list, now_utc)
        )

        if auth_state is not None:
            raise UpdateFailed(
                f"Solcast proxy {host} rejected the API key "
                f"(HTTP {auth_state.http_status}). Use the Solcast API key the "
                "proxy is configured for."
            )

        combined: list[dict] | None = None
        if results and len(results) == len(self._resource_ids) and all(results):
            combined = results[0]
            for additional in results[1:]:
                combined = self._combine_forecasts(combined, additional)
                if combined is None:
                    break

        if not combined:
            cached = await self._cached_forecast_or_none()
            _LOGGER.info(
                "Solcast proxy %s has no complete forecast yet (%s); %s",
                host,
                getattr(worst, "last_fetch_status", None) or getattr(worst, "http_status", None),
                "using the cached forecast" if cached else "no cached forecast",
            )
            return cached or {"available": False}

        result = self._publish_forecasts(combined, source="proxy")
        successes = [state.last_success_at for state in state_list if state.last_success_at]
        if successes:
            result["forecast_issued_at"] = min(successes).isoformat()
        _LOGGER.info(
            "Solcast proxy %s: forecast read (%s), next read in %s",
            host,
            getattr(worst, "last_fetch_status", None) or "ok",
            self.update_interval,
        )
        return result

    @property
    def endpoint_status(self) -> dict[str, Any]:
        """Describe where forecasts come from, for the app and diagnostics."""
        states = self._proxy_states or {}
        state_list = list(states.values())
        worst = solcast_proxy.worst_state(state_list)
        successes = [state.last_success_at for state in state_list if state.last_success_at]
        data = self.data if isinstance(getattr(self, "data", None), dict) else {}
        last_update = data.get("last_update")
        status: dict[str, Any] = {
            "endpoint": (
                "proxy" if self._proxy_mode else "custom" if self._custom_url else "solcast"
            ),
            "endpoint_host": self._endpoint_host(),
            "error": self._endpoint_error,
            "forecast_source": data.get("source"),
            "last_update": (
                last_update.isoformat() if isinstance(last_update, datetime) else last_update
            ),
            "forecast_issued_at": data.get("forecast_issued_at"),
            "next_refresh_at": (
                self._next_refresh_at.isoformat() if self._next_refresh_at else None
            ),
            "rate_limited": bool(getattr(self, "_rate_limited", False)),
            "api_calls_today": None if self._proxy_mode else getattr(self, "_api_calls_today", None),
            "api_daily_limit": None if self._proxy_mode else self.DAILY_API_LIMIT,
            "resource_count": len(getattr(self, "_resource_ids", []) or []),
        }
        if self._proxy_mode:
            status.update(
                {
                    "last_success_at": min(successes).isoformat() if successes else None,
                    "last_fetch_status": worst.last_fetch_status if worst else None,
                    "next_attempt_at": (
                        worst.next_attempt_at.isoformat()
                        if worst and worst.next_attempt_at
                        else None
                    ),
                    "halted": any(state.permanently_failed for state in state_list),
                }
            )
            if self._proxy_schedule is not None:
                status.update(self._proxy_schedule.as_dict())
        return status

    def _combine_forecasts(self, base: list[dict], additional: list[dict]) -> list[dict] | None:
        """Combine forecasts from multiple resources by summing pv_estimate values.

        Args:
            base: Base forecast list
            additional: Additional forecast list to add

        Returns:
            Combined forecast list with summed values, or ``None`` when the
            resource responses do not cover the same periods.
        """
        if not base or not additional:
            return None

        base_periods = [forecast.get("period_end") for forecast in base]
        additional_periods = [forecast.get("period_end") for forecast in additional]
        if (
            None in base_periods
            or None in additional_periods
            or len(set(base_periods)) != len(base_periods)
            or len(set(additional_periods)) != len(additional_periods)
            or set(base_periods) != set(additional_periods)
        ):
            _LOGGER.warning(
                "Solcast resource forecast periods do not match; "
                "discarding the incomplete multi-resource aggregate"
            )
            return None

        estimate_fields = _SOLCAST_ESTIMATE_FIELDS[self._estimate_type]
        if any(
            not any(forecast.get(field) is not None for field in estimate_fields)
            for forecast in (*base, *additional)
        ):
            _LOGGER.warning(
                "Solcast resource forecast is missing the configured estimate; "
                "discarding the incomplete multi-resource aggregate"
            )
            return None

        additional_lookup = {f.get("period_end"): f for f in additional}

        combined = []
        for forecast in base:
            period_end = forecast.get("period_end")
            result = dict(forecast)

            if period_end in additional_lookup:
                add_f = additional_lookup[period_end]
                if result.get("pv_estimate") is not None and add_f.get("pv_estimate") is not None:
                    result["pv_estimate"] = result["pv_estimate"] + add_f["pv_estimate"]
                if result.get("pv_estimate10") is not None and add_f.get("pv_estimate10") is not None:
                    result["pv_estimate10"] = result["pv_estimate10"] + add_f["pv_estimate10"]
                if result.get("pv_estimate90") is not None and add_f.get("pv_estimate90") is not None:
                    result["pv_estimate90"] = result["pv_estimate90"] + add_f["pv_estimate90"]

            combined.append(result)

        return combined

    def _has_complete_forecast(self, data: dict[str, Any] | None) -> bool:
        """Return whether cached data belongs to the configured resources.

        Multi-resource data written before completeness metadata existed cannot
        safely be distinguished from a single-site partial aggregate, so it is
        rejected as a fallback. Single-resource legacy caches remain usable.
        """
        if not data or not data.get("available"):
            return False
        cached_resource_ids = data.get("resource_ids")
        if cached_resource_ids is None:
            return len(self._resource_ids) == 1
        return cached_resource_ids == self._resource_ids

    async def _restore_rate_limit_state(self) -> None:
        """Restore API call counter from persistent storage."""
        try:
            data = await self._rate_limit_store.async_load()
            if data:
                # Solcast resets at UTC midnight
                today_str = dt_util.utcnow().strftime("%Y-%m-%d")
                if data.get("date") == today_str:
                    self._api_calls_today = data.get("calls", 0)
                    self._api_calls_date = today_str
                    if self._api_calls_today >= self.DAILY_API_LIMIT:
                        self._rate_limited = True
                    _LOGGER.info(
                        f"Restored Solcast API call counter: {self._api_calls_today}/{self.DAILY_API_LIMIT} "
                        f"(rate_limited={self._rate_limited})"
                    )
        except Exception:
            pass

    async def _save_forecast_cache(self, data: dict[str, Any]) -> None:
        """Persist last good forecast data to survive restarts."""
        try:
            cache = {
                "date": dt_util.now().strftime("%Y-%m-%d"),
                "today_forecast_kwh": data.get("today_forecast_kwh"),
                "today_remaining_kwh": data.get("today_remaining_kwh"),
                "today_total_kwh": data.get("today_total_kwh"),
                "tomorrow_total_kwh": data.get("tomorrow_total_kwh"),
                "today_peak_kw": data.get("today_peak_kw"),
                "tomorrow_peak_kw": data.get("tomorrow_peak_kw"),
                "source": data.get("source"),
                "fetched_at": (
                    data["last_update"].isoformat()
                    if isinstance(data.get("last_update"), datetime)
                    else None
                ),
                "account": self._account_fingerprint(),
                "estimate_type": data.get("estimate_type", self._estimate_type),
                "forecasts": data.get("forecasts"),
                # Also persist the in-memory full-day forecast cache so that
                # restarting mid-day doesn't reset it and force the coordinator
                # into the "today_remaining becomes today_forecast" fallback
                # that makes the forecast sensor show partial-day numbers.
                "_daily_forecast_date": self._daily_forecast_date,
                "_daily_forecast_kwh": self._daily_forecast_kwh,
                "_daily_forecast_peak_kw": self._daily_forecast_peak_kw,
                "resource_ids": data.get("resource_ids", list(self._resource_ids)),
            }
            await self._forecast_store.async_save(cache)
        except Exception:
            pass

    async def _restore_daily_forecast_cache(self) -> None:
        """Restore the in-memory _daily_forecast_* fields from disk.

        Ensures that a mid-day HA restart doesn't reset the cached full-day
        forecast back to None and then overwrite it with `today_remaining`
        on the next fetch (which would make the sensor show only the
        rest-of-day forecast as if it were the full day).
        """
        try:
            cache = await self._forecast_store.async_load()
            if not cache:
                return
            cached_resource_ids = cache.get("resource_ids")
            if cached_resource_ids is None:
                if len(self._resource_ids) != 1:
                    return
            elif cached_resource_ids != self._resource_ids:
                return
            cached_estimate_type = cache.get("estimate_type")
            if (
                cached_estimate_type != self._estimate_type
                and (cached_estimate_type is not None or self._estimate_type != DEFAULT_SOLCAST_ESTIMATE_TYPE)
            ):
                return
            cached_date = cache.get("_daily_forecast_date")
            if cached_date != dt_util.now().strftime("%Y-%m-%d"):
                return
            self._daily_forecast_date = cached_date
            # Prefer the explicit full-day cache if persisted; fall back to
            # today_forecast_kwh which older releases stored under that key.
            self._daily_forecast_kwh = (
                cache.get("_daily_forecast_kwh")
                if cache.get("_daily_forecast_kwh") is not None
                else cache.get("today_forecast_kwh")
            )
            self._daily_forecast_peak_kw = (
                cache.get("_daily_forecast_peak_kw")
                if cache.get("_daily_forecast_peak_kw") is not None
                else cache.get("today_peak_kw")
            )
            _LOGGER.info(
                "Solcast: restored full-day forecast cache for %s: %.1fkWh",
                self._daily_forecast_date, self._daily_forecast_kwh or 0,
            )
        except Exception:
            pass

    async def _restore_forecast_cache(self) -> dict[str, Any] | None:
        """Restore last good forecast data from persistent storage."""
        try:
            cache = await self._forecast_store.async_load()
            if cache and cache.get("date") == dt_util.now().strftime("%Y-%m-%d"):
                cached_resource_ids = cache.get("resource_ids")
                if cached_resource_ids is None:
                    if len(self._resource_ids) != 1:
                        return None
                elif cached_resource_ids != self._resource_ids:
                    return None
                cached_estimate_type = cache.get("estimate_type")
                if (
                    cached_estimate_type != self._estimate_type
                    and (cached_estimate_type is not None or self._estimate_type != DEFAULT_SOLCAST_ESTIMATE_TYPE)
                ):
                    return None
                forecasts = cache.get("forecasts")
                n_periods = len(forecasts) if forecasts else 0
                _LOGGER.info(
                    f"Restored cached solar forecast: "
                    f"today={cache.get('today_forecast_kwh')}kWh, "
                    f"{n_periods} forecast periods"
                )
                return {
                    "available": True,
                    "today_forecast_kwh": cache.get("today_forecast_kwh", 0),
                    "today_remaining_kwh": cache.get("today_remaining_kwh", 0),
                    "today_total_kwh": cache.get("today_total_kwh", 0),
                    "tomorrow_total_kwh": cache.get("tomorrow_total_kwh", 0),
                    "today_peak_kw": cache.get("today_peak_kw"),
                    "tomorrow_peak_kw": cache.get("tomorrow_peak_kw"),
                    "current_estimate_kw": None,
                    "forecasts": forecasts,
                    "estimate_type": cache.get("estimate_type", self._estimate_type),
                    "forecast_periods": n_periods,
                    "last_update": dt_util.utcnow(),
                    "source": f"{cache.get('source', 'cache')}_restored",
                    "resource_ids": list(self._resource_ids),
                }
            return None
        except Exception:
            return None

    async def _restore_from_ha_state(self) -> dict[str, Any] | None:
        """Restore forecast from HA's last known sensor state or recorder history.

        First checks hass.states for a non-zero value (restored from recorder on startup).
        If that's 0 (from a previous bug), queries the recorder for the last non-zero value
        from today's history.
        """
        # A scalar sensor state has no proof that all configured resources were
        # represented. Never use it as a multi-resource fallback.
        if len(self._resource_ids) > 1:
            return None

        entity_ids = [
            "sensor.power_sync_solcast_today_forecast",
            "sensor.power_sync_solar_forecast_today",
        ]

        def _make_result(today_kwh: float, source: str) -> dict[str, Any]:
            return {
                "available": True,
                "today_forecast_kwh": today_kwh,
                "today_remaining_kwh": 0,
                "today_total_kwh": today_kwh,
                "tomorrow_total_kwh": 0,
                "today_peak_kw": None,
                "tomorrow_peak_kw": None,
                "current_estimate_kw": None,
                "forecasts": None,
                "forecast_periods": 0,
                "last_update": dt_util.utcnow(),
                "source": source,
                "resource_ids": list(self._resource_ids),
            }

        try:
            # First: check current state (fast path)
            for entity_id in entity_ids:
                state = self.hass.states.get(entity_id)
                if state and state.state not in ("unavailable", "unknown", None, ""):
                    try:
                        today_kwh = float(state.state)
                        if today_kwh > 0:
                            _LOGGER.info(
                                f"Restored solar forecast from HA state: "
                                f"{entity_id}={today_kwh:.1f}kWh"
                            )
                            return _make_result(today_kwh, "ha_state_restored")
                    except (ValueError, TypeError):
                        continue

            # Second: query recorder history for last non-zero value today
            try:
                from homeassistant.components.recorder import get_instance
                from homeassistant.components.recorder.history import state_changes_during_period

                now = dt_util.now()
                start = now.replace(hour=0, minute=0, second=0, microsecond=0)

                for entity_id in entity_ids:
                    history = await get_instance(self.hass).async_add_executor_job(
                        state_changes_during_period,
                        self.hass,
                        start,
                        now,
                        entity_id,
                    )
                    states = history.get(entity_id, [])
                    # Walk backwards to find last non-zero value
                    for hist_state in reversed(states):
                        if hist_state.state in ("unavailable", "unknown", None, ""):
                            continue
                        try:
                            val = float(hist_state.state)
                            if val > 0:
                                _LOGGER.info(
                                    f"Restored solar forecast from recorder history: "
                                    f"{entity_id}={val:.1f}kWh (from {hist_state.last_changed})"
                                )
                                return _make_result(val, "recorder_restored")
                        except (ValueError, TypeError):
                            continue
            except Exception as ex:
                _LOGGER.debug(f"Could not query recorder for solar forecast: {ex}")

        except Exception:
            pass
        return None

    def _can_make_api_call(self) -> bool:
        """Check if we can make another API call without exceeding the daily limit."""
        # Solcast resets at UTC midnight, so use UTC date
        today_str = dt_util.utcnow().strftime("%Y-%m-%d")
        if self._api_calls_date != today_str:
            # New day — would be reset in _track_api_call
            return True
        return self._api_calls_today < self.DAILY_API_LIMIT

    def _track_api_call(self) -> None:
        """Track API call for rate limit awareness."""
        # Solcast resets at UTC midnight, so use UTC date
        today_str = dt_util.utcnow().strftime("%Y-%m-%d")
        if self._api_calls_date != today_str:
            # New UTC day - reset counter
            self._api_calls_date = today_str
            self._api_calls_today = 0
            self._rate_limited = False

        self._api_calls_today += 1

        if self._api_calls_today >= self.DAILY_API_LIMIT:
            self._rate_limited = True
            _LOGGER.warning(
                f"Solcast API daily limit reached ({self._api_calls_today}/{self.DAILY_API_LIMIT}). "
                f"Using cached data until the allowance resets at 00:00 UTC."
            )

        # Persist to survive restarts
        self.hass.async_create_task(
            self._rate_limit_store.async_save({
                "date": today_str,
                "calls": self._api_calls_today,
            })
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch forecast data from Solcast.

        First checks if the Solcast HA integration is installed - if so, reads from
        its sensors to avoid doubling API calls. Only makes direct API calls if the
        Solcast integration is not available.

        Supports multiple resource IDs - values are combined by summing.

        IMPORTANT: We skip estimated_actuals API calls to conserve API budget.
        The hobbyist tier only allows 10 calls/day, and with split arrays each
        resource requires its own call. Estimated actuals are optional - we use
        cached full-day forecasts instead.
        """
        # Restore rate limit state on first run (persisted across restarts)
        if self._api_calls_date is None:
            await self._restore_rate_limit_state()
            # Restore the full-day forecast cache too. Without this, restarting
            # mid-day leaves _daily_forecast_date == None and the fetch logic
            # below falls into the "new day → cache today_remaining" fallback
            # that makes the sensor display only the rest-of-day forecast.
            await self._restore_daily_forecast_cache()

        # Reset before any cached-data return or budget guard. Previously a
        # rate-limited client with a good cache could return forever without
        # reaching _track_api_call(), where the UTC-day reset also occurs.
        today_utc = dt_util.utcnow().strftime("%Y-%m-%d")
        if self._api_calls_date is not None and self._api_calls_date != today_utc:
            self._api_calls_date = today_utc
            self._api_calls_today = 0
            self._rate_limited = False
            self._rate_limit_verified = False

        # First, check if Solcast HA integration is installed and has data
        # This avoids doubling API calls if user has both integrations
        solcast_data = await self._try_read_from_solcast_integration()
        if solcast_data:
            # Guard: if the integration reports 0 but we have cached non-zero data,
            # the integration is likely rate-limited — use cached data instead.
            # Today's total forecast should never drop to 0 mid-day.
            new_kwh = solcast_data.get("today_forecast_kwh", 0)
            cached_kwh = self.data.get("today_forecast_kwh", 0) if self.data else 0
            if new_kwh == 0 and cached_kwh > 0 and self._has_complete_forecast(self.data):
                _LOGGER.info(
                    f"Solcast HA integration reported 0kWh but cached forecast is "
                    f"{cached_kwh:.1f}kWh — likely rate-limited, using cached data"
                )
                return self.data
            _LOGGER.debug("Using data from Solcast HA integration (no API calls needed)")
            # Persist good data so it survives restarts
            self.hass.async_create_task(self._save_forecast_cache(solcast_data))
            return solcast_data

        # A custom endpoint that identifies as a caching proxy owns the Solcast
        # quota and schedule; PowerSync follows it instead of its own budget.
        if self._custom_url:
            proxy_result = await self._async_update_via_proxy()
            if proxy_result is not None:
                return proxy_result

        # The interval shortened after a restart applies to one refresh only.
        if self._short_interval_active:
            self._short_interval_active = False
            self._set_refresh_interval(self._budget_interval)

        # A restart alone must not spend another call from the daily allowance.
        if self.data is None and not self._startup_cache_checked:
            self._startup_cache_checked = True
            reused = await self._reuse_forecast_after_restart()
            if reused:
                return reused

        # Check if we're rate limited — but verify with a real API call
        # on first update after restore (persisted counter may be stale)
        if self._rate_limited:
            if self._has_complete_forecast(self.data):
                _LOGGER.debug(
                    f"Solcast API rate limited - using cached forecast data. "
                    f"API calls today: {self._api_calls_today}/{self.DAILY_API_LIMIT}"
                )
                return self.data
            # No in-memory data — counter may be stale from a previous timezone
            # mismatch or old persisted state. Try one verification call.
            if not getattr(self, "_rate_limit_verified", False):
                self._rate_limit_verified = True
                _LOGGER.info(
                    "Solcast rate-limited from restore — verifying with one API call"
                )
                # Temporarily clear rate limit so the fetch logic runs
                self._rate_limited = False
                self._api_calls_today = 0
                # Fall through to the fetch logic below
            else:
                # Already verified, genuinely rate limited
                restored = await self._restore_forecast_cache()
                if restored:
                    _LOGGER.info(
                        f"Solcast API rate limited - restored forecast from storage. "
                        f"API calls today: {self._api_calls_today}/{self.DAILY_API_LIMIT}"
                    )
                    return restored
                restored = await self._restore_from_ha_state()
                if restored:
                    _LOGGER.info(
                        f"Solcast API rate limited - restored forecast from HA sensor state. "
                        f"API calls today: {self._api_calls_today}/{self.DAILY_API_LIMIT}"
                    )
                    return restored
                _LOGGER.warning(
                    f"Solcast API rate limited and no cached forecast available. "
                    f"API calls today: {self._api_calls_today}/{self.DAILY_API_LIMIT}"
                )
                return self.data if self._has_complete_forecast(self.data) else {"available": False}

        # Solcast integration not available - make our own API calls
        # Hard guard: refuse to make API calls if daily limit already reached
        n_resources = len(self._resource_ids)
        if self._api_calls_today + n_resources > self.DAILY_API_LIMIT:
            _LOGGER.warning(
                f"Solcast API: skipping fetch — would exceed daily limit "
                f"({self._api_calls_today} + {n_resources} > {self.DAILY_API_LIMIT}). "
                f"Using cached data."
            )
            self._rate_limited = True
            if self._has_complete_forecast(self.data):
                return self.data
            restored = await self._restore_forecast_cache()
            if restored:
                return restored
            restored = await self._restore_from_ha_state()
            if restored:
                return restored
            return self.data if self._has_complete_forecast(self.data) else {"available": False}

        try:
            async with asyncio.timeout(60):  # Longer timeout for multiple API calls
                _LOGGER.info(
                    f"Fetching Solcast forecast for {n_resources} resource(s). "
                    f"API calls today: {self._api_calls_today}/{self.DAILY_API_LIMIT}"
                )

                # Fetch forecasts from first resource
                self._track_api_call()
                forecasts = await self._fetch_forecast_for_resource(self._resource_ids[0])
                if not forecasts:
                    _LOGGER.warning("No forecasts from Solcast API")
                    if self._has_complete_forecast(self.data):
                        return self.data
                    # Try persistent cache (survives restarts)
                    restored = await self._restore_forecast_cache()
                    if restored:
                        _LOGGER.info("Restored solar forecast from persistent cache after API failure")
                        return restored
                    # Last resort: read last known sensor state from HA
                    restored = await self._restore_from_ha_state()
                    if restored:
                        _LOGGER.info("Restored solar forecast from HA sensor state after API failure")
                        return restored
                    return {"available": False}

                # NOTE: We intentionally skip estimated_actuals to save API calls
                # With 10 calls/day limit and split arrays, we need to conserve budget
                # The full-day forecast will be estimated from cached values instead
                estimated_actuals = None

                # If multiple resources, fetch and combine
                if len(self._resource_ids) > 1:
                    complete_aggregate = True
                    for resource_id in self._resource_ids[1:]:
                        if not self._can_make_api_call():
                            _LOGGER.warning(
                                f"Solcast API daily limit reached — skipping resource {resource_id[:8]}..."
                            )
                            complete_aggregate = False
                            break
                        self._track_api_call()
                        additional_forecasts = await self._fetch_forecast_for_resource(resource_id)
                        if not additional_forecasts:
                            _LOGGER.warning(f"Failed to fetch forecast from resource {resource_id[:8]}...")
                            complete_aggregate = False
                            break
                        combined_forecasts = self._combine_forecasts(forecasts, additional_forecasts)
                        if combined_forecasts is None:
                            complete_aggregate = False
                            break
                        forecasts = combined_forecasts

                    if not complete_aggregate:
                        _LOGGER.warning(
                            "Solcast multi-resource fetch was incomplete; "
                            "not publishing a partial aggregate"
                        )
                        if self._has_complete_forecast(self.data):
                            return self.data
                        restored = await self._restore_forecast_cache()
                        if restored:
                            return restored
                        restored = await self._restore_from_ha_state()
                        if restored:
                            return restored
                        return {"available": False}
                    _LOGGER.info(f"Combined data from {len(self._resource_ids)} Solcast sites")

            if not forecasts:
                return {"available": False}

            return self._publish_forecasts(forecasts)

        except asyncio.TimeoutError as err:
            raise UpdateFailed("Timeout fetching Solcast forecast") from err
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"Error fetching Solcast forecast: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error fetching Solcast forecast: {err}") from err

    def _publish_forecasts(
        self,
        forecasts: list[dict],
        source: str = "api",
        fetched_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Summarise raw Solcast forecast periods and persist the result."""
        # NOTE: estimated_actuals are skipped to save API calls; the full-day
        # forecast comes from the cached first fetch of the day instead.
        estimated_actuals = None
        # Calculate totals
        now = dt_util.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = now.replace(hour=23, minute=59, second=59, microsecond=999999)
        tomorrow_end = today_end + timedelta(days=1)

        today_past = 0.0  # Production that already happened today (from estimated_actuals)
        today_remaining = 0.0  # Future production today (from forecasts)
        tomorrow_total = 0.0
        today_peak = 0.0
        tomorrow_peak = 0.0
        current_estimate = None
        period_hours = 0.5  # 30-minute periods

        # Sum up past production from estimated_actuals (today only)
        if estimated_actuals:
            for actual in estimated_actuals:
                period_end_str = actual.get("period_end", "")
                pv_estimate = self._get_pv_estimate(actual)

                try:
                    period_end = datetime.fromisoformat(period_end_str.replace("Z", "+00:00"))
                    period_end_local = dt_util.as_local(period_end)

                    # Only count today's past production
                    if today_start <= period_end_local <= now:
                        today_past += pv_estimate * period_hours
                        today_peak = max(today_peak, pv_estimate)
                except (ValueError, TypeError):
                    pass

        # Sum up future production from forecasts
        for forecast in forecasts:
            period_end_str = forecast.get("period_end", "")
            pv_estimate = self._get_pv_estimate(forecast)

            try:
                period_end = datetime.fromisoformat(period_end_str.replace("Z", "+00:00"))
                period_end_local = dt_util.as_local(period_end)

                # A cached proxy response can include periods that have
                # already ended (even yesterday's). They are not remaining
                # production and must not become the current estimate. Fresh
                # direct responses start with the current period, so this
                # never drops a direct-API row.
                if period_end_local <= now:
                    continue

                # Set current estimate to first forecast period
                if current_estimate is None:
                    current_estimate = pv_estimate

                if period_end_local <= today_end:
                    today_remaining += pv_estimate * period_hours
                    today_peak = max(today_peak, pv_estimate)
                elif period_end_local <= tomorrow_end:
                    tomorrow_total += pv_estimate * period_hours
                    tomorrow_peak = max(tomorrow_peak, pv_estimate)

            except (ValueError, TypeError) as e:
                _LOGGER.debug(f"Error parsing forecast period: {e}")

        # Full day calculation
        today_str = now.strftime("%Y-%m-%d")

        if today_past > 0:
            # We have estimated actuals - use actual + remaining
            today_forecast = today_past + today_remaining
            # Update cache with this more accurate value
            self._daily_forecast_date = today_str
            self._daily_forecast_kwh = today_forecast
            self._daily_forecast_peak_kw = today_peak
            _LOGGER.info(
                f"Solcast forecast updated: Today total={today_forecast:.1f}kWh "
                f"(past={today_past:.1f}kWh + remaining={today_remaining:.1f}kWh), "
                f"peak={today_peak:.2f}kW, Tomorrow={tomorrow_total:.1f}kWh"
            )
        else:
            # No estimated actuals - use cached full-day or remaining as fallback
            if self._daily_forecast_date != today_str:
                # Cached date doesn't match today — either a genuine new day
                # (midnight rollover) or a restart where _restore_daily_forecast_cache
                # couldn't find a valid cache. In the genuine new-day case
                # `now` is early morning and `today_remaining` ≈ today_total,
                # so caching it is fine. In the restart-mid-day case the
                # value will be suspiciously low — log a hint so users can
                # tell the two apart.
                is_likely_partial_day = now.hour >= 10 and today_remaining < 5.0
                if is_likely_partial_day:
                    _LOGGER.warning(
                        "Solcast: caching partial-day remaining (%.1fkWh) as today's "
                        "forecast because no full-day cache was restored. "
                        "If this is a restart after %02d:00, the forecast will be "
                        "under-reported until the next UTC day rollover.",
                        today_remaining, now.hour,
                    )
                self._daily_forecast_date = today_str
                self._daily_forecast_kwh = today_remaining
                self._daily_forecast_peak_kw = today_peak
                today_forecast = today_remaining
                _LOGGER.info(
                    f"Solcast: New day, cached forecast for {today_str}: {today_remaining:.1f}kWh"
                )
            else:
                # Use cached value (from earlier fetch today or restored
                # full-day cache from persistent storage). Never downgrade
                # the cached full-day total to the current remaining — it's
                # always an under-estimate after mid-morning.
                today_forecast = self._daily_forecast_kwh or today_remaining
                today_peak = self._daily_forecast_peak_kw or today_peak
                _LOGGER.info(
                    f"Solcast forecast updated: Today={today_forecast:.1f}kWh (cached), "
                    f"remaining={today_remaining:.1f}kWh, Tomorrow={tomorrow_total:.1f}kWh"
                )

        result = {
            "available": True,
            "today_forecast_kwh": round(today_forecast, 2),  # Full day (actuals + forecast)
            "today_remaining_kwh": round(today_remaining, 2),  # Remaining from now
            "today_total_kwh": round(today_forecast, 2),  # Alias for backward compat
            "tomorrow_total_kwh": round(tomorrow_total, 2),
            "today_peak_kw": round(today_peak, 2),
            "tomorrow_peak_kw": round(tomorrow_peak, 2),
            "current_estimate_kw": round(current_estimate, 2) if current_estimate else None,
            "forecast_periods": len(forecasts),
            "forecasts": forecasts,  # Raw forecast periods for optimizer
            "estimate_type": self._estimate_type,
            "last_update": fetched_at or dt_util.utcnow(),
            "source": source,
            "resource_ids": list(self._resource_ids),
        }
        # Persist good forecast data so it survives restarts
        self.hass.async_create_task(self._save_forecast_cache(result))
        return result


class OctopusPriceCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch Octopus Energy UK price data.

    Fetches half-hourly import and export rates from the Octopus Energy API.
    Converts to Amber-compatible format for use with existing tariff conversion.

    Key differences from Amber:
    - Prices in pence/kWh (not cents)
    - Prices include VAT (5%)
    - 30-minute intervals
    - Prices published daily after 4pm UK time for next day
    - Can go negative (you get paid to use electricity)
    - Price cap at 100p/kWh
    """

    def __init__(
        self,
        hass: HomeAssistant,
        product_code: str,
        tariff_code: str,
        gsp_region: str,
        export_product_code: str | None = None,
        export_tariff_code: str | None = None,
        source_options: dict | None = None,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            product_code: Octopus product code (e.g., "AGILE-24-10-01")
            tariff_code: Full tariff code including region (e.g., "E-1R-AGILE-24-10-01-A")
            gsp_region: UK Grid Supply Point region code (e.g., "A")
            export_product_code: Optional export product code for Agile Outgoing/Flux
            export_tariff_code: Optional export tariff code
        """
        from .octopus_api import OctopusAPIClient

        self._source_options = source_options or {}
        self._update_bridge = None
        self.product_code = product_code
        self.tariff_code = tariff_code
        self.gsp_region = gsp_region
        self.export_product_code = export_product_code
        self.export_tariff_code = export_tariff_code
        self.session = async_get_clientsession(hass)
        self._client = OctopusAPIClient(self.session)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_octopus_prices",
            update_interval=timedelta(minutes=30),  # Octopus updates less frequently than Amber
        )

    @property
    def external_battery_control(self) -> bool:
        """Intelligent Flux retains Octopus battery ownership, also via REST."""
        tariff = (getattr(self, "data", None) or {}).get("tariff_code") or self.tariff_code
        return "INTELLI-FLUX" in str(tariff).upper()

    @staticmethod
    def _expand_to_half_hourly(rates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Expand block rates into individual 30-minute entries.

        Agile rates (already 30-min) pass through unchanged. Go rates (2 blocks/day)
        and Tracker rates (1 block/day) are split into 30-min chunks so the LP
        optimizer sees 48 price points instead of 1-2.

        Args:
            rates: List of rate dicts with valid_from, valid_to, and price fields

        Returns:
            List of rate dicts, each covering exactly 30 minutes
        """
        expanded: list[dict[str, Any]] = []

        for rate in rates:
            price = _finite_float(rate.get("value_inc_vat"))
            if price is None:
                continue
            rate = {**rate, "value_inc_vat": price}
            valid_from_str = rate.get("valid_from", "")
            valid_to_str = rate.get("valid_to", "")

            if not valid_from_str or not valid_to_str:
                expanded.append(rate)
                continue

            try:
                vf = datetime.fromisoformat(valid_from_str.replace("Z", "+00:00"))
                vt = datetime.fromisoformat(valid_to_str.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                expanded.append(rate)
                continue

            duration = vt - vf
            if duration <= timedelta(minutes=30):
                # Already 30-min or shorter — pass through
                expanded.append(rate)
                continue

            # Split into 30-min chunks
            chunk_start = vf
            while chunk_start < vt:
                chunk_end = min(chunk_start + timedelta(minutes=30), vt)
                chunk = dict(rate)
                chunk["valid_from"] = chunk_start.isoformat()
                chunk["valid_to"] = chunk_end.isoformat()
                expanded.append(chunk)
                chunk_start = chunk_end

        return expanded

    def _read_from_octopus_energy_integration(self) -> dict[str, Any] | None:
        """Read one bound source, retaining live rate corrections and provenance."""
        from .octopus_bridge import read_snapshot

        data = read_snapshot(
            self.hass, getattr(self, "_source_options", {}),
            event_rates=getattr(getattr(self, "_update_bridge", None), "event_rates", {}),
        )
        if data:
            self._source_options = getattr(self, "_source_options", {})
            self._source_options.setdefault("octopus_import_meter", data["octopus"]["binding"]["key"])
            self.tariff_code = data.get("tariff_code") or self.tariff_code
            self.product_code = data.get("product_code") or self.product_code
            data["tariff_code"] = self.tariff_code
            data["product_code"] = self.product_code
            data["gsp_region"] = self.gsp_region
        return data

    @staticmethod
    def _parse_octopus_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            dt_value = value
        elif isinstance(value, str) and value:
            try:
                dt_value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        if dt_value.tzinfo is None:
            from datetime import timezone
            dt_value = dt_value.replace(tzinfo=timezone.utc)
        return dt_value

    @staticmethod
    def _octopus_rate_to_pence(value: Any) -> float | None:
        """Normalize BottlecapDave public entity GBP rates or internal pence rates."""
        try:
            rate = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(rate):
            return None
        # Public current_rate entities are GBP/kWh (e.g. 0.245), while internal
        # coordinator/API rates are p/kWh (e.g. 24.5).
        return round(rate * 100 if abs(rate) <= 2 else rate, 6)

    def _octopus_state_entries(self, domain: str) -> list[Any]:
        states = getattr(self.hass, "states", None)
        if states is None:
            return []
        if hasattr(states, "async_all"):
            return list(states.async_all(domain))
        if isinstance(states, dict):
            return [
                state for entity_id, state in states.items()
                if str(entity_id).split(".", 1)[0] == domain
            ]
        return []

    def _build_octopus_amber_entry(
        self,
        start: Any,
        end: Any,
        rate_value: Any,
        channel: str,
        now: datetime,
    ) -> dict[str, Any] | None:
        start_dt = self._parse_octopus_datetime(start)
        end_dt = self._parse_octopus_datetime(end)
        rate_pence = self._octopus_rate_to_pence(rate_value)
        if start_dt is None or end_dt is None or rate_pence is None:
            return None

        if start_dt <= now < end_dt:
            interval_type = "CurrentInterval"
        elif end_dt <= now:
            interval_type = "ActualInterval"
        else:
            interval_type = "ForecastInterval"

        return {
            "nemTime": end_dt.isoformat(),
            "perKwh": -rate_pence if channel == "feedIn" else rate_pence,
            "channelType": channel,
            "type": interval_type,
            "duration": max(1, int((end_dt - start_dt).total_seconds() // 60)),
            "valid_from": start_dt.isoformat(),
            "valid_to": end_dt.isoformat(),
        }

    def _read_from_octopus_energy_entities(self) -> dict[str, Any] | None:
        """Read one bound source, retaining live rate corrections and provenance."""
        from .octopus_bridge import read_snapshot

        data = read_snapshot(
            self.hass, getattr(self, "_source_options", {}),
            event_rates=getattr(getattr(self, "_update_bridge", None), "event_rates", {}),
        )
        if data:
            self._source_options = getattr(self, "_source_options", {})
            self._source_options.setdefault("octopus_import_meter", data["octopus"]["binding"]["key"])
            self.tariff_code = data.get("tariff_code") or self.tariff_code
            self.product_code = data.get("product_code") or self.product_code
            data["tariff_code"] = self.tariff_code
            data["product_code"] = self.product_code
            data["gsp_region"] = self.gsp_region
        return data

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Octopus Energy integration or API, in Amber-compatible format.

        Prefers the octopus_energy integration (BottlecapDave) when installed
        to avoid double API calls and get the correct export tariff automatically.

        Returns:
            dict with 'current', 'forecast', 'export_rates', and 'last_update'
            in Amber-compatible format for use with tariff conversion.
        """
        try:
            # Try reading from octopus_energy integration first
            integration_data = self._read_from_octopus_energy_integration()
            if integration_data:
                return integration_data

            from datetime import timezone

            now = datetime.now(timezone.utc)

            # Fetch import rates for next 48 hours
            period_from = now - timedelta(hours=1)  # Include recent past
            period_to = now + timedelta(hours=48)

            import_rates = await self._client.get_current_rates(
                self.product_code,
                self.tariff_code,
                period_from=period_from,
                period_to=period_to,
                page_size=200,  # 48 hours = 96 periods, add buffer
            )

            # Expand block rates (Go/Tracker) into half-hourly entries
            import_rates = self._expand_to_half_hourly(import_rates)

            if not import_rates:
                raise UpdateFailed(
                    f"No import rates returned from Octopus API for {self.tariff_code}"
                )

            # Fetch export rates if configured
            export_rates = []
            if self.export_product_code and self.export_tariff_code:
                export_rates = await self._client.get_export_rates(
                    self.export_product_code,
                    self.export_tariff_code,
                    period_from=period_from,
                    period_to=period_to,
                    page_size=200,
                )
                export_rates = self._expand_to_half_hourly(export_rates)

            # Convert to Amber-compatible format
            current_prices = []
            forecast_prices = []

            for rate in import_rates:
                valid_from_str = rate.get("valid_from", "")
                valid_to_str = rate.get("valid_to", "")
                price_pence = rate.get("value_inc_vat", 0)

                if not valid_from_str or not valid_to_str:
                    continue

                # Parse timestamps
                try:
                    valid_from = datetime.fromisoformat(valid_from_str.replace("Z", "+00:00"))
                    valid_to = datetime.fromisoformat(valid_to_str.replace("Z", "+00:00"))
                except ValueError:
                    continue

                # Determine interval type based on timing
                # Octopus uses valid_to as the interval end time (same convention as Amber's nemTime)
                if valid_from <= now < valid_to:
                    interval_type = "CurrentInterval"
                elif valid_to <= now:
                    interval_type = "ActualInterval"
                else:
                    interval_type = "ForecastInterval"

                # Build Amber-compatible price entry
                # Note: price_pence is in pence/kWh, which maps directly to cents for Tesla
                # (Tesla doesn't care about currency, just the numeric value)
                amber_entry = {
                    "nemTime": valid_to.isoformat(),  # Amber uses interval END time
                    "perKwh": price_pence,  # pence/kWh (treated as cents)
                    "channelType": "general",
                    "type": interval_type,
                    "duration": 30,  # 30-minute intervals
                    "valid_from": valid_from.isoformat(),
                    "valid_to": valid_to.isoformat(),
                }

                if interval_type == "CurrentInterval":
                    current_prices.append(amber_entry)
                forecast_prices.append(amber_entry)

            # Process export rates if available
            export_forecast = []
            for rate in export_rates:
                valid_from_str = rate.get("valid_from", "")
                valid_to_str = rate.get("valid_to", "")
                price_pence = rate.get("value_inc_vat", 0)

                if not valid_from_str or not valid_to_str:
                    continue

                try:
                    valid_from = datetime.fromisoformat(valid_from_str.replace("Z", "+00:00"))
                    valid_to = datetime.fromisoformat(valid_to_str.replace("Z", "+00:00"))
                except ValueError:
                    continue

                if valid_from <= now < valid_to:
                    interval_type = "CurrentInterval"
                elif valid_to <= now:
                    interval_type = "ActualInterval"
                else:
                    interval_type = "ForecastInterval"

                # Export prices: Amber uses negative for "you get paid"
                # Octopus export rates are positive (payment to you)
                # Convert to Amber convention: negative = payment to you
                amber_entry = {
                    "nemTime": valid_to.isoformat(),
                    "perKwh": -price_pence,  # Negative = you get paid
                    "channelType": "feedIn",
                    "type": interval_type,
                    "duration": 30,
                    "valid_from": valid_from.isoformat(),
                    "valid_to": valid_to.isoformat(),
                }

                if interval_type == "CurrentInterval":
                    current_prices.append(amber_entry)
                export_forecast.append(amber_entry)

            # Unknown export has zero planning revenue, never a live tariff.
            if not export_rates:
                for rate in import_rates:
                    valid_from_str = rate.get("valid_from", "")
                    valid_to_str = rate.get("valid_to", "")

                    if not valid_from_str or not valid_to_str:
                        continue

                    try:
                        valid_from = datetime.fromisoformat(valid_from_str.replace("Z", "+00:00"))
                        valid_to = datetime.fromisoformat(valid_to_str.replace("Z", "+00:00"))
                    except ValueError:
                        continue

                    if valid_from <= now < valid_to:
                        interval_type = "CurrentInterval"
                    elif valid_to <= now:
                        interval_type = "ActualInterval"
                    else:
                        interval_type = "ForecastInterval"

                    default_export_pence = 0.0  # Unknown export: no assumed revenue

                    amber_entry = {
                        "nemTime": valid_to.isoformat(),
                        "perKwh": -default_export_pence,  # Negative = you get paid
                        "channelType": "feedIn",
                        "type": interval_type,
                        "duration": 30,
                        "valid_from": valid_from.isoformat(),
                        "valid_to": valid_to.isoformat(),
                        "source": "unknown_export",
                        "price_available": False,
                    }

                    export_forecast.append(amber_entry)

            # Combine import and export forecasts
            combined_forecast = forecast_prices + export_forecast

            # Log summary
            current_import = next(
                (p["perKwh"] for p in current_prices if p["channelType"] == "general"),
                None,
            )
            current_export = next(
                (p["perKwh"] for p in current_prices if p["channelType"] == "feedIn"),
                None,
            )

            _LOGGER.info(
                "Octopus API data for %s: current_import=%.2fp/kWh, current_export=%.2fp/kWh, "
                "forecast_periods=%d (import=%d, export=%d)",
                self.tariff_code,
                current_import or 0,
                -(current_export or 0),  # Un-negate for display
                len(combined_forecast),
                len(forecast_prices),
                len(export_forecast),
            )

            return {
                "current": current_prices,
                "forecast": combined_forecast,
                "export_rates": export_forecast,
                "last_update": dt_util.utcnow(),
                "source": "octopus_api",
                "octopus": {"health": "base_tariff", "export_status": "configured" if export_rates else "unknown",
                            "external_battery_control": self.external_battery_control},
                "product_code": self.product_code,
                "tariff_code": self.tariff_code,
                "gsp_region": self.gsp_region,
            }

        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Error fetching Octopus data: {err}") from err


class OctopusSavingSessionCoordinator(DataUpdateCoordinator):
    """Coordinator that polls for Octopus Saving Sessions.

    Supports two data sources:
    - Direct API: Uses OctopusSavingSessionsClient with GraphQL
    - Entity: Reads from Bottlecap Dave's Octopus integration event entity

    Polls every 15 minutes. Optionally auto-joins available sessions.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client=None,
        entity_id: str | None = None,
        auto_join: bool = False,
        octopoints_per_penny: int = 8,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            client: OctopusSavingSessionsClient (direct mode) or None
            entity_id: Bottlecap Dave event entity ID (entity mode) or None
            auto_join: Auto-join available sessions (direct API or Dave's integration)
            octopoints_per_penny: Conversion rate (default 8)
        """
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_octopus_saving_sessions",
            update_interval=timedelta(minutes=15),
        )
        self._client = client
        self._entity_id = entity_id
        self._auto_join = auto_join
        self._octopoints_per_penny = octopoints_per_penny

    async def _async_update_data(self) -> dict:
        """Fetch sessions from direct API or Bottlecap Dave entity."""
        from .octopus_sessions import (
            SavingSession,
            saving_session_from_octopus_energy_event,
        )

        sessions: list[SavingSession] = []

        if self._client:
            # Direct API mode
            try:
                raw = await self._client.get_sessions()
                if self._auto_join:
                    for s in raw:
                        if not s.joined and s.session_type == "saving":
                            joined = await self._client.join_session(s.code)
                            if joined:
                                s.joined = True
                                _LOGGER.info(
                                    "Auto-joined saving session: %s (%s - %s)",
                                    s.code, s.start, s.end,
                                )
                sessions = raw
            except Exception as err:
                _LOGGER.error("Error fetching saving sessions from API: %s", err)

        elif self._entity_id:
            # Bottlecap Dave entity mode — reads from octopus_energy event entity
            state = self.hass.states.get(self._entity_id)
            from .octopus_bridge import canonical_id, states as octopus_states
            if state is None:
                # Resolve the documented legacy -> Power Down rename within
                # the same account, including entities renamed by the user.
                wanted = self._entity_id.split(".", 1)[-1].replace("saving_session", "power_down").replace("saving_sessions", "power_down")
                state = next((item for item in octopus_states(self.hass, "event") if canonical_id(self.hass, item) == wanted.lower()), None)
                if state is not None:
                    self._entity_id = state.entity_id
            if state:
                sessions_by_key: dict[tuple[datetime, datetime], SavingSession] = {}

                def add_session(session: SavingSession | None) -> None:
                    if session is None:
                        return
                    sessions_by_key[(session.start, session.end)] = session

                # Auto-join available sessions via Dave's service
                pending = getattr(self, "_pending_joins", {})
                self._pending_joins = pending
                entity_name = canonical_id(self.hass, state)
                free_event = "power_up" in entity_name or "free_electricity" in entity_name
                if self._auto_join and not free_event:
                    available = state.attributes.get("available_events", [])
                    for ev in available:
                        try:
                            code = ev.get("code", "")
                            if not code or (code in pending and dt_util.utcnow() - pending[code] < timedelta(minutes=15)):
                                continue
                            _LOGGER.info(
                                "🐙 Auto-joining saving session via octopus_energy: %s "
                                "(octopoints=%s/kWh)",
                                code, ev.get("octopoints_per_kwh", "?"),
                            )
                            await self.hass.services.async_call(
                                "octopus_energy",
                                "join_octoplus_power_down_session_event" if "power_down" in entity_name else "join_octoplus_saving_session_event",
                                {"event_code": code},
                                target={"entity_id": self._entity_id},
                                blocking=True,
                            )
                            pending[code] = dt_util.utcnow()
                            _LOGGER.info("Octopus join accepted for %s; awaiting joined-state confirmation", code)
                        except Exception as err:
                            _LOGGER.error(
                                "Failed to auto-join saving session %s: %s", code, err,
                            )

                # Parse joined_events from entity attributes
                for ev in state.attributes.get("joined_events", []):
                    session = saving_session_from_octopus_energy_event(
                        ev,
                        joined=True,
                    )
                    if session is None:
                        _LOGGER.debug("Skipping malformed entity event: %s", ev)
                        continue
                    if free_event:
                        session.session_type = "free_electricity"
                        session.octopoints_per_kwh = 0
                    pending.pop(session.code, None)
                    add_session(session)

                sessions = sorted(sessions_by_key.values(), key=lambda s: s.start)
            else:
                _LOGGER.debug(
                    "Saving sessions entity %s not available", self._entity_id
                )

        sessions = sorted(sessions, key=lambda s: s.start)
        now = dt_util.utcnow()
        if getattr(now, "tzinfo", None) is None:
            now = now.replace(tzinfo=dt_util.UTC)
        else:
            now = now.astimezone(dt_util.UTC)
        return {
            "sessions": sessions,
            "active_session": next(
                (s for s in sessions if s.is_active() and s.joined), None
            ),
            "next_session": next(
                (s for s in sessions if s.start > now and s.joined), None
            ),
        }


class FlowPowerTWAPTracker:
    """Tracks wholesale prices and calculates rolling 30-day TWAP.

    The TWAP (Time Weighted Average Price) replaces the hardcoded 8.0 c/kWh
    market average in the PEA formula with an actual rolling 30-day average.

    Formula: PEA = wholesale - TWAP - 1.7 (benchmark)
    Fallback: PEA = wholesale - 8.0 - 1.7 when < 12 samples available
    """

    def __init__(
        self,
        hass: HomeAssistant,
        region: str,
        entry_id: str,
        billing_day: int = 1,
    ) -> None:
        self.hass = hass
        self.region = region
        # Day-of-month the billing period resets on. Clamped to 1-28 so the
        # anchor is valid in every month (short Februaries included).
        self.billing_day = max(1, min(int(billing_day or 1), 28))
        self._price_history: list[dict] = []
        self._store = Store(hass, 1, f"power_sync.flow_power_twap.{entry_id}")
        self._last_store_save: float | None = None
        self._twap: float | None = None
        self._loaded = False

    async def async_load(self) -> None:
        """Load price history from persistent storage."""
        stored = await self._store.async_load()
        if stored and isinstance(stored.get("price_history"), list):
            self._price_history = stored["price_history"]
            self._prune_history()
            self._twap = self._calculate_twap()
            _LOGGER.info(
                "Loaded TWAP history: %d samples over %.1f days, TWAP=%.2f c/kWh%s "
                "(billing-anchored day %d: mtd=%s, trailing=%s, progress=%.0f%%)",
                len(self._price_history),
                self.twap_days,
                self._twap if self._twap is not None else FLOW_POWER_MARKET_AVG,
                " (fallback)" if self.using_fallback else "",
                self.billing_day,
                f"{self.mtd_twap:.2f}" if self.mtd_twap is not None else "n/a",
                f"{self.trailing_twap:.2f}" if self.trailing_twap is not None else "n/a",
                self.period_progress * 100,
            )
        self._loaded = True

    def record_price(self, wholesale_cents: float) -> None:
        """Record a wholesale price sample with 4-minute deduplication."""
        now = time.time()
        if self._price_history:
            if now - self._price_history[-1]["ts"] < 240:
                return
        self._price_history.append({"ts": round(now), "price": round(wholesale_cents, 2)})
        self._prune_history()
        self._twap = self._calculate_twap()
        # Save periodically (every 10 minutes)
        if self._last_store_save is None or now - self._last_store_save > 600:
            self.hass.async_create_task(self._async_save())
            self._last_store_save = now

    def _billing_period_start_ts(self, now_ts: float | None = None) -> float:
        """Epoch of the current billing period's local-midnight start.

        The period starts on ``billing_day`` each month; if we're earlier in the
        month than that day, the current period began last month.
        """
        now = (
            dt_util.now()
            if now_ts is None
            else dt_util.as_local(dt_util.utc_from_timestamp(now_ts))
        )
        day = min(self.billing_day, 28)
        if now.day >= day:
            start = now.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
        else:
            first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            prev_month_last = first - timedelta(days=1)
            start = prev_month_last.replace(
                day=day, hour=0, minute=0, second=0, microsecond=0
            )
        return start.timestamp()

    def _mean_since(self, cutoff_ts: float) -> tuple[float | None, int]:
        """Mean price (c/kWh) and sample count for samples at/after ``cutoff_ts``."""
        prices = [e["price"] for e in self._price_history if e["ts"] >= cutoff_ts]
        if not prices:
            return None, 0
        return round(sum(prices) / len(prices), 2), len(prices)

    def _prune_history(self) -> None:
        """Drop samples we no longer need.

        Retain the whole billing-period-to-date plus a trailing window (the
        forward proxy for the remainder of the period), capped to bound storage.
        """
        now_ts = time.time()
        period_elapsed_days = (now_ts - self._billing_period_start_ts(now_ts)) / 86400
        retain_days = min(max(DEFAULT_TWAP_WINDOW_DAYS, period_elapsed_days) + 5, 45)
        cutoff = now_ts - retain_days * 86400
        self._price_history = [
            entry for entry in self._price_history if entry["ts"] > cutoff
        ]

    def _calculate_twap(self) -> float | None:
        """Billing-period-anchored TWAP reference.

        Flow Power settles PEA against the time-weighted average price over the
        billing period, not a flat trailing window. We blend billing-period-to-
        date actuals with the trailing-window mean (a zero-dependency proxy for
        the remainder of the period) weighted by how far through the period we
        are. Early in the period this ~= the old trailing-30d behaviour (no
        regression, stable); near period end it converges to the actual
        billing-period TWAP the customer is billed on. Returns None when there is
        not yet enough data to be meaningful.

        (Future: swap the trailing-mean forward proxy for the live KWatch/
        predispatch forecast mean over the remaining period.)
        """
        if len(self._price_history) < MIN_TWAP_SAMPLES:
            return None
        now_ts = time.time()
        period_start = self._billing_period_start_ts(now_ts)
        trailing_mean, _ = self._mean_since(0.0)
        if trailing_mean is None:
            return None
        mtd_mean, mtd_n = self._mean_since(period_start)
        if mtd_mean is None or mtd_n < MIN_TWAP_SAMPLES:
            # Too little billing-period data yet — lean on the trailing mean.
            return trailing_mean
        # Progress through the period, normalised to a nominal 30-day cycle.
        elapsed = max(now_ts - period_start, 0.0)
        w = min(elapsed / (DEFAULT_TWAP_WINDOW_DAYS * 86400), 1.0)
        return round(w * mtd_mean + (1.0 - w) * trailing_mean, 2)

    async def _async_save(self) -> None:
        """Save price history to persistent storage."""
        try:
            await self._store.async_save({
                "price_history": self._price_history,
                "region": self.region,
            })
        except Exception as err:
            _LOGGER.warning("Failed to save TWAP history: %s", err)

    async def async_save(self) -> None:
        """Public save for use on unload."""
        await self._async_save()

    @property
    def twap(self) -> float | None:
        """Return the current TWAP value, or None if insufficient data."""
        return self._twap

    @property
    def twap_days(self) -> float:
        """Return how many days of price data we have."""
        if not self._price_history:
            return 0.0
        oldest = self._price_history[0]["ts"]
        return round((time.time() - oldest) / 86400, 1)

    @property
    def sample_count(self) -> int:
        """Return the number of price samples."""
        return len(self._price_history)

    @property
    def using_fallback(self) -> bool:
        """Return True if we're using the hardcoded fallback instead of dynamic TWAP."""
        return self._twap is None

    @property
    def mtd_twap(self) -> float | None:
        """Billing-period-to-date time-weighted average price (c/kWh)."""
        mean, _ = self._mean_since(self._billing_period_start_ts())
        return mean

    @property
    def trailing_twap(self) -> float | None:
        """Trailing-window mean price (c/kWh) — the forward proxy / fallback."""
        mean, _ = self._mean_since(0.0)
        return mean

    @property
    def period_progress(self) -> float:
        """Fraction (0-1) through the current billing period, 30-day nominal."""
        elapsed = max(time.time() - self._billing_period_start_ts(), 0.0)
        return round(min(elapsed / (DEFAULT_TWAP_WINDOW_DAYS * 86400), 1.0), 3)
