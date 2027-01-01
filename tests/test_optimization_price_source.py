"""Regression tests for optimizer price source selection."""

from __future__ import annotations

import asyncio
import ast
import importlib
import inspect
import logging
import math
import sys
import textwrap
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


_SENTINEL = object()

_STUB_MODULE_NAMES = (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.storage",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.helpers.event",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.const",
    "power_sync.coordinator",
    "power_sync.flow_power_pricing",
    "power_sync.optimization",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.coordinator",
    "power_sync.optimization.ev_coordinator",
    "power_sync.optimization.executor",
    "power_sync.optimization.load_estimator",
    "power_sync.optimization.schedule_reader",
    "power_sync.optimization.solar_forecast_learning",
)


def _install_ha_stubs() -> None:
    ha_root = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_exceptions = types.ModuleType("homeassistant.exceptions")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_storage = types.ModuleType("homeassistant.helpers.storage")
    ha_update = types.ModuleType("homeassistant.helpers.update_coordinator")
    ha_event = types.ModuleType("homeassistant.helpers.event")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")

    class _Store:
        def __init__(self, *args, **kwargs) -> None:
            pass

    class _DataUpdateCoordinator:
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, hass, logger, name=None, update_interval=None) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data = None

    ha_core.HomeAssistant = type("HomeAssistant", (), {})
    def callback(func):
        func._hass_callback = True
        return func

    ha_core.callback = callback
    ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
    ha_storage.Store = _Store
    ha_update.DataUpdateCoordinator = _DataUpdateCoordinator
    ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
    ha_event.async_call_later = lambda *args, **kwargs: (lambda: None)
    ha_dt.now = lambda *args, **kwargs: datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    ha_dt.utcnow = lambda *args, **kwargs: datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    ha_dt.UTC = timezone.utc
    ha_helpers.storage = ha_storage
    ha_helpers.update_coordinator = ha_update
    ha_helpers.event = ha_event
    ha_util.dt = ha_dt
    ha_root.helpers = ha_helpers
    ha_root.util = ha_util

    sys.modules["homeassistant"] = ha_root
    sys.modules["homeassistant.core"] = ha_core
    sys.modules["homeassistant.exceptions"] = ha_exceptions
    sys.modules["homeassistant.helpers"] = ha_helpers
    sys.modules["homeassistant.helpers.storage"] = ha_storage
    sys.modules["homeassistant.helpers.update_coordinator"] = ha_update
    sys.modules["homeassistant.helpers.event"] = ha_event
    sys.modules["homeassistant.util"] = ha_util
    sys.modules["homeassistant.util.dt"] = ha_dt


def _install_power_sync_stubs() -> None:
    ps_module = types.ModuleType("power_sync")
    ps_module.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = ps_module

    optimization_module = types.ModuleType("power_sync.optimization")
    optimization_module.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync.optimization"] = optimization_module

    const_module = types.ModuleType("power_sync.const")
    const_module.DOMAIN = "power_sync"
    const_module.TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS = 30
    const_module.CONF_POWERWALL_LOCAL_PAIRED = "powerwall_local_paired"
    const_module.CONF_AMBER_FORECAST_TYPE = "amber_forecast_type"
    const_module.CONF_AMBER_FORECAST_CONFIDENCE_ENABLED = "amber_forecast_confidence_enabled"
    const_module.CONF_ELECTRICITY_PROVIDER = "electricity_provider"
    const_module.CONF_FLOW_POWER_BASE_RATE = "flow_power_base_rate"
    const_module.CONF_FLOW_POWER_EXPORT_RATE = "flow_power_export_rate"
    const_module.CONF_FLOW_POWER_HAPPY_HOUR_END = "flow_power_happy_hour_end"
    const_module.resolve_flow_power_happy_hour_end = lambda value=None: (
        value if value in {"19:30", "21:30"} else "19:30"
    )
    const_module.CONF_FLOW_POWER_STATE = "flow_power_state"
    const_module.CONF_FP_NETWORK = "fp_network"
    const_module.CONF_FP_TARIFF_CODE = "fp_tariff_code"
    const_module.CONF_FP_TWAP_OVERRIDE = "fp_twap_override"
    const_module.CONF_PEA_CUSTOM_VALUE = "pea_custom_value"
    const_module.CONF_PEA_ENABLED = "pea_enabled"
    const_module.CONF_SPIKE_PROTECTION_ENABLED = "spike_protection_enabled"
    const_module.CONF_DEMAND_CHARGE_ENABLED = "demand_charge_enabled"
    const_module.CONF_DEMAND_CHARGE_RATE = "demand_charge_rate"
    const_module.CONF_DEMAND_CHARGE_START_TIME = "demand_charge_start_time"
    const_module.CONF_DEMAND_CHARGE_END_TIME = "demand_charge_end_time"
    const_module.CONF_DEMAND_CHARGE_DAYS = "demand_charge_days"
    const_module.CONF_EPEX_IMPORT_PRICE_ENTITY = "epex_import_price_entity"
    const_module.CONF_EPEX_EXPORT_PRICE_ENTITY = "epex_export_price_entity"
    const_module.CONF_EPEX_EXPORT_SOURCE = "epex_export_source"
    const_module.EPEX_EXPORT_SOURCE_CUSTOM_ENTITY = "custom_entity"
    const_module.CONF_DISPLAY_CURRENCY = "display_currency"
    const_module.DISPLAY_CURRENCY_AUTOMATIC = "automatic"
    const_module.DISPLAY_CURRENCIES = ("automatic", "AUD", "EUR", "GBP", "NZD", "SEK")
    const_module.CONF_EXPORT_BOOST_ENABLED = "export_boost_enabled"
    const_module.CONF_EXPORT_PRICE_OFFSET = "export_price_offset"
    const_module.CONF_EXPORT_MIN_PRICE = "export_min_price"
    const_module.CONF_EXPORT_BOOST_START = "export_boost_start"
    const_module.CONF_EXPORT_BOOST_END = "export_boost_end"
    const_module.CONF_EXPORT_BOOST_THRESHOLD = "export_boost_threshold"
    const_module.DEFAULT_EXPORT_BOOST_START = "17:00"
    const_module.DEFAULT_EXPORT_BOOST_END = "21:00"
    const_module.DEFAULT_EXPORT_BOOST_THRESHOLD = 0.0
    const_module.CONF_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"
    const_module.CONF_OPTIMIZATION_BATTERY_CAPACITY_WH = "optimization_battery_capacity_wh"
    const_module.CONF_OPTIMIZATION_MAX_CHARGE_W = "optimization_max_charge_w"
    const_module.CONF_OPTIMIZATION_MAX_DISCHARGE_W = "optimization_max_discharge_w"
    const_module.CONF_OPTIMIZATION_BACKUP_RESERVE = "optimization_backup_reserve"
    const_module.CONF_OPTIMIZATION_EV_INTEGRATION = "optimization_ev_integration"
    const_module.CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA = "optimization_use_historical_ev_data"
    const_module.CONF_OPTIMIZATION_LOAD_ENTITY = "optimization_load_entity"
    const_module.CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY = "optimization_planned_ev_load_entity"
    const_module.CONF_OPTIMIZATION_MANUAL_RESERVE = "optimization_manual_reserve"
    const_module.CONF_OPTIMIZATION_MIN_EXPORT_PRICE = "optimization_min_export_price"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_WH = "optimization_backup_energy_wh"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W = (
        "optimization_backup_energy_max_power_w"
    )
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_START = "optimization_backup_energy_start"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_END = "optimization_backup_energy_end"
    const_module.CONF_GENERIC_CHARGER_POWER_ENTITY = "generic_charger_power_entity"
    const_module.DEFAULT_SOLAR_FORECAST_PROVIDER = "solcast"
    const_module.CONF_SOLAR_NOWCAST_ENABLED = "solar_nowcast_enabled"
    const_module.DEFAULT_SOLAR_NOWCAST_ENABLED = False
    const_module.DEFAULT_SOLCAST_ESTIMATE_TYPE = "estimate"
    const_module.SOLAR_FORECAST_PROVIDER_OPEN_METEO = "open_meteo"
    const_module.SOLAR_FORECAST_PROVIDER_SOLCAST = "solcast"
    const_module.SOLAR_FORECAST_PROVIDER_VOLCAST = "volcast"
    const_module.SOLAR_FORECAST_PROVIDERS = {
        "solcast": "Solcast",
        "open_meteo": "Open-Meteo",
        "volcast": "Volcast",
    }
    const_module.SOLCAST_ESTIMATE = "estimate"
    const_module.SOLCAST_ESTIMATE10 = "estimate10"
    const_module.SOLCAST_ESTIMATE90 = "estimate90"
    const_module.DEFAULT_OPTIMIZATION_INTERVAL = 5
    const_module.DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE = 0.0
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH = 0
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W = 3600
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START = "18:00"
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END = "06:00"
    const_module.normalize_grid_charge_blackout_windows = lambda value: []
    const_module.supports_no_idle_mode_provider = lambda provider: provider == "flow_power"
    const_module.FLOW_POWER_BENCHMARK = 1.7
    const_module.FLOW_POWER_DEFAULT_BASE_RATE = 34.0
    const_module.FLOW_POWER_EXPORT_RATES = {"NSW1": 0.45}
    const_module.FLOW_POWER_GST = 1.1
    const_module.FLOW_POWER_MARKET_AVG = 8.0
    const_module.NETWORK_API_NAME = {"Ausgrid": "ausgrid"}
    sys.modules["power_sync.const"] = const_module

    coordinator_module = types.ModuleType("power_sync.coordinator")

    def _normalize_custom_power_kw(value, unit=""):
        try:
            normalized = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(normalized):
            return None
        normalized_unit = str(unit or "").strip().lower()
        if normalized_unit in {"w", "watt", "watts"}:
            return normalized / 1000.0
        if normalized_unit in {"mw", "megawatt", "megawatts"}:
            return normalized * 1000.0
        if normalized_unit in {"kw", "kilowatt", "kilowatts"}:
            return normalized
        return normalized / 1000.0 if abs(normalized) > 100 else normalized

    coordinator_module.normalize_custom_power_kw = _normalize_custom_power_kw
    sys.modules["power_sync.coordinator"] = coordinator_module

    ev_module = types.ModuleType("power_sync.optimization.ev_coordinator")
    ev_module.EVCoordinator = type("EVCoordinator", (), {})
    ev_module.EVConfig = type("EVConfig", (), {})
    ev_module.EVChargingMode = type("EVChargingMode", (), {})
    sys.modules["power_sync.optimization.ev_coordinator"] = ev_module


@pytest.fixture()
def opt_module():
    saved_modules = {
        name: sys.modules.get(name, _SENTINEL)
        for name in _STUB_MODULE_NAMES
    }
    for name in _STUB_MODULE_NAMES:
        sys.modules.pop(name, None)

    _install_ha_stubs()
    _install_power_sync_stubs()
    module = importlib.import_module("power_sync.optimization.coordinator")
    try:
        yield module
    finally:
        for name in _STUB_MODULE_NAMES:
            if saved_modules[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_modules[name]


class AEMOPriceCoordinator:
    def __init__(self) -> None:
        self.data = {
            "current": [
                {
                    "channelType": "general",
                    "perKwh": 1.0,
                    "nemTime": "2026-05-03T08:30:00+00:00",
                    "duration": 30,
                },
                {
                    "channelType": "feedIn",
                    "perKwh": -1.0,
                    "nemTime": "2026-05-03T08:30:00+00:00",
                    "duration": 30,
                },
            ],
            "forecast": [],
        }
        self.listener_added = False

    def async_add_listener(self, callback):
        self.listener_added = True
        return lambda: None


class FlowPowerKWatchPriceCoordinator(AEMOPriceCoordinator):
    pass


class LocalvoltsPriceCoordinator(AEMOPriceCoordinator):
    pass


class TeslaElectricPriceCoordinator(AEMOPriceCoordinator):
    pass


def test_native_price_boundaries_are_preserved_for_optimizer_slots(opt_module):
    coordinator_class = opt_module.OptimizationCoordinator
    entry = {
        "startTime": "2026-07-08T10:15:00+02:00",
        "endTime": "2026-07-08T10:30:00+02:00",
        "nemTime": "2026-07-08T10:30:00+02:00",
        "duration": 15,
    }
    window = datetime(2026, 7, 8, 8, 0, tzinfo=timezone.utc)

    assert coordinator_class._get_entry_start_time(entry) == entry["startTime"]
    assert coordinator_class._get_entry_end_time(entry) == entry["endTime"]
    assert coordinator_class._entry_slot_bounds(
        entry,
        window,
        interval_minutes=5,
        n_steps=12,
    ) == (3, 6)


class _State:
    def __init__(
        self,
        entity_id: str,
        state: str,
        unit: str = "kW",
        friendly_name: str | None = None,
        attributes: dict | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = {
            "unit_of_measurement": unit,
            "friendly_name": friendly_name or entity_id,
        }
        if attributes:
            self.attributes.update(attributes)


class _States:
    def __init__(self, states: list[_State]) -> None:
        self._states = states
        self._by_id = {state.entity_id: state for state in states}

    def get(self, entity_id: str):
        return self._by_id.get(entity_id)

    def async_all(self, domain: str | None = None):
        if domain is None:
            return list(self._states)
        prefix = f"{domain}."
        return [state for state in self._states if state.entity_id.startswith(prefix)]


class _ConfigEntries:
    def __init__(self) -> None:
        self.updates: list[dict] = []

    def async_update_entry(self, entry, **kwargs) -> None:
        if "data" in kwargs:
            entry.data = kwargs["data"]
        if "options" in kwargs:
            entry.options = kwargs["options"]
        self.updates.append(kwargs)


class _Entry:
    entry_id = "entry-1"

    def __init__(self, data: dict | None = None, options: dict | None = None) -> None:
        self.data = data or {}
        self.options = options or {}


def _planned_ev_load_coordinator(opt_module, states: list[_State]):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(states=_States(states))
    coordinator.entry_id = "entry-1"
    coordinator._entry = None
    coordinator._config = opt_module.OptimizationConfig(horizon_hours=1)
    coordinator._enabled = False
    coordinator._configured_load_entity_id = None
    coordinator._planned_ev_load_entity_id = "sensor.planned_ev_load"
    coordinator._last_solar_forecast = None
    coordinator._last_solar_nowcast_ratio = None
    coordinator._last_load_forecast = None
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._current_schedule = None
    return coordinator


def test_planned_ev_load_window_sensor_maps_to_forecast_slots(opt_module):
    coordinator = _planned_ev_load_coordinator(
        opt_module,
        [
            _State(
                "sensor.planned_ev_load",
                "1",
                attributes={
                    "planned_load": [
                        {
                            "start": "2026-05-03T08:35:00+00:00",
                            "end": "2026-05-03T08:50:00+00:00",
                            "power_kw": 5.75,
                        }
                    ]
                },
            )
        ],
    )

    forecast = coordinator._get_planned_ev_load_forecast(6)

    assert forecast == [0.0, 5750.0, 5750.0, 5750.0, 0.0, 0.0]


def test_planned_ev_load_timestamped_watts_aligns_to_slots(opt_module):
    coordinator = _planned_ev_load_coordinator(
        opt_module,
        [
            _State(
                "sensor.planned_ev_load",
                "1",
                unit="W",
                attributes={
                    "planned_load": {
                        "2026-05-03T08:35:00+00:00": 2000,
                        "2026-05-03T08:45:00+00:00": 0,
                    }
                },
            )
        ],
    )

    forecast = coordinator._get_planned_ev_load_forecast(6)

    assert forecast == [0.0, 2000.0, 2000.0, 0.0, 0.0, 0.0]


def test_planned_ev_load_timestamped_values_align_timezone_offsets(opt_module):
    coordinator = _planned_ev_load_coordinator(
        opt_module,
        [
            _State(
                "sensor.planned_ev_load",
                "1",
                attributes={
                    "planned_load": {
                        "2026-05-03T18:35:00+10:00": 3.5,
                        "2026-05-03T18:45:00+10:00": 0,
                    }
                },
            )
        ],
    )

    forecast = coordinator._get_planned_ev_load_forecast(6)

    assert forecast == [0.0, 3500.0, 3500.0, 0.0, 0.0, 0.0]


def test_planned_ev_load_ignores_invalid_and_past_windows(opt_module):
    coordinator = _planned_ev_load_coordinator(
        opt_module,
        [
            _State(
                "sensor.planned_ev_load",
                "1",
                attributes={
                    "planned_load": [
                        {
                            "start": "2026-05-03T07:00:00+00:00",
                            "end": "2026-05-03T07:30:00+00:00",
                            "power_kw": 7,
                        },
                        {
                            "start": "not-a-time",
                            "end": "2026-05-03T09:00:00+00:00",
                            "power_kw": 7,
                        },
                        {
                            "start": "2026-05-03T08:40:00+00:00",
                            "end": "2026-05-03T08:45:00+00:00",
                            "power_kw": -2,
                        },
                    ]
                },
            )
        ],
    )

    assert coordinator._get_planned_ev_load_forecast(6) is None


def test_planned_ev_load_forecast_data_exposes_debug_fields(opt_module):
    coordinator = _planned_ev_load_coordinator(opt_module, [])
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._last_planned_ev_load_forecast_w = [0.0, 3000.0, 3000.0]
    coordinator._last_solar_nowcast_ratio = None
    coordinator._solar_nowcast_derate = 1.0
    coordinator._last_solar_forecast = []
    coordinator._last_load_forecast = None
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._current_schedule = None

    data = coordinator.get_forecast_data()

    assert data["planned_ev_load_forecast_w"] == [0.0, 3000.0, 3000.0]
    assert data["planned_ev_load_peak_kw"] == 3.0
    assert data["planned_ev_load_kwh"] == pytest.approx(0.5)


def test_forecast_data_publishes_provenance_atomically_without_changing_legacy(
    opt_module,
):
    coordinator = _planned_ev_load_coordinator(opt_module, [])
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._solar_nowcast_derate = 1.0
    coordinator._last_solar_forecast = [4.0, 2.0, 2.0]
    coordinator._last_raw_solar_forecast = [4.0, 4.0, 2.0]
    coordinator._last_planned_solar_forecast = [4.0, 1.5, 2.0]
    coordinator._last_solar_curtailment_forecast = [0.0, 1.5, 0.0]
    coordinator._last_planned_ev_load_forecast_w = None

    data = coordinator.get_forecast_data()

    assert data["solar_forecast"] == [4.0, 2.0, 2.0]
    assert data["raw_solar_forecast"] == [4.0, 4.0, 2.0]
    assert data["planned_solar_forecast"] == [4.0, 1.5, 2.0]
    assert data["solar_curtailment_forecast"] == [0.0, 1.5, 0.0]

    coordinator._last_solar_curtailment_forecast = None
    unavailable = coordinator.get_forecast_data()
    assert unavailable["solar_forecast"] == [4.0, 2.0, 2.0]
    assert "raw_solar_forecast" not in unavailable
    assert "planned_solar_forecast" not in unavailable
    assert "solar_curtailment_forecast" not in unavailable


def test_planned_ev_load_settings_write_and_clear_without_ev_integration(opt_module):
    entry = _Entry(
        data={"optimization_ev_integration": False},
        options={"optimization_ev_integration": False},
    )
    config_entries = _ConfigEntries()
    coordinator = _planned_ev_load_coordinator(opt_module, [])
    coordinator.hass = SimpleNamespace(
        states=_States([]),
        data={"power_sync": {"entry-1": {}}},
        config_entries=config_entries,
    )
    coordinator._entry = entry
    coordinator._planned_ev_load_entity_id = None

    result = asyncio.run(
        coordinator.set_settings(
            {"planned_ev_load_entity": " sensor.node_red_ev_forecast "}
        )
    )

    assert result["success"] is True
    assert coordinator._planned_ev_load_entity_id == "sensor.node_red_ev_forecast"
    assert entry.data["optimization_planned_ev_load_entity"] == "sensor.node_red_ev_forecast"
    assert entry.options["optimization_planned_ev_load_entity"] == "sensor.node_red_ev_forecast"
    assert entry.options["optimization_ev_integration"] is False
    assert coordinator.hass.data["power_sync"]["entry-1"]["_skip_reload"] is True
    assert "planned_ev_load_entity: sensor.node_red_ev_forecast" in result["changes"]

    result = asyncio.run(coordinator.set_settings({"planned_ev_load_entity": ""}))

    assert result["success"] is True
    assert coordinator._planned_ev_load_entity_id is None
    assert entry.data["optimization_planned_ev_load_entity"] is None
    assert entry.options["optimization_planned_ev_load_entity"] is None
    assert "planned_ev_load_entity: cleared" in result["changes"]
    assert len(config_entries.updates) == 2


def test_load_entity_setting_updates_estimator_without_reload(opt_module):
    entry = _Entry(data={}, options={})
    config_entries = _ConfigEntries()
    coordinator = _planned_ev_load_coordinator(
        opt_module,
        [
            _State("sensor.power_sync_home_load", "1.8"),
            _State("sensor.household_power_no_ev", "820", unit="W"),
        ],
    )
    coordinator.hass.data = {"power_sync": {"entry-1": {}}}
    coordinator.hass.config_entries = config_entries
    coordinator._entry = entry
    coordinator._configured_load_entity_id = None
    coordinator._load_estimator = SimpleNamespace(
        load_entity_id="sensor.power_sync_home_load",
        _history_cache={"stale": []},
        _cache_time=object(),
    )

    result = asyncio.run(
        coordinator.set_settings({"load_entity": " sensor.household_power_no_ev "})
    )

    assert result["success"] is True
    assert coordinator._configured_load_entity_id == "sensor.household_power_no_ev"
    assert coordinator._load_estimator.load_entity_id == "sensor.household_power_no_ev"
    assert coordinator._load_estimator._history_cache == {}
    assert coordinator._load_estimator._cache_time is None
    assert entry.data["optimization_load_entity"] == "sensor.household_power_no_ev"
    assert entry.options["optimization_load_entity"] == "sensor.household_power_no_ev"
    assert coordinator.hass.data["power_sync"]["entry-1"]["_skip_reload"] is True
    assert "load_entity: sensor.household_power_no_ev" in result["changes"]
    assert len(config_entries.updates) == 1


def _tariff_schedule() -> dict:
    return {
        "plan_name": "ZEROHERO",
        "tou_periods": {
            "SHOULDER": [
                {
                    "fromDayOfWeek": 0,
                    "toDayOfWeek": 6,
                    "fromHour": 0,
                    "toHour": 24,
                }
            ]
        },
        "buy_rates": {"SHOULDER": 0.33},
        "sell_rates": {"SHOULDER": 0.0},
    }


def _fresh_tariff_schedule() -> dict:
    return {
        "plan_name": "FOUR4FREE",
        "last_sync": "2026-05-03 08:31:00",
        "tou_periods": {
            "ON_PEAK": [
                {
                    "fromDayOfWeek": 0,
                    "toDayOfWeek": 6,
                    "fromHour": 0,
                    "toHour": 24,
                }
            ]
        },
        "buy_rates": {"ON_PEAK": 0.51},
        "sell_rates": {"ON_PEAK": 0.10},
    }


def _nested_free_tariff_schedule() -> dict:
    return {
        "plan_name": "FOUR4FREE",
        "tou_periods": {
            "PARTIAL_PEAK": {
                "periods": [
                    {
                        "fromDayOfWeek": 0,
                        "toDayOfWeek": 6,
                        "fromHour": 0,
                        "toHour": 24,
                    }
                ]
            },
            "WINDOW_2": {
                "periods": [
                    {
                        "fromDayOfWeek": 0,
                        "toDayOfWeek": 6,
                        "fromHour": 10,
                        "toHour": 14,
                    }
                ]
            },
        },
        "buy_rates": {"PARTIAL_PEAK": 0.31, "WINDOW_2": 0.0},
        "sell_rates": {"PARTIAL_PEAK": 0.0, "WINDOW_2": 0.0},
    }


def _coordinator_with_static_tou_provider(opt_coordinator):
    coordinator = object.__new__(opt_coordinator.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(
        data={},
        options={"electricity_provider": "globird"},
    )
    coordinator._tariff_schedule = _tariff_schedule()
    coordinator.price_coordinator = AEMOPriceCoordinator()
    coordinator._config = opt_coordinator.OptimizationConfig(horizon_hours=1)
    coordinator._saving_session_coordinator = None
    coordinator._is_dynamic_pricing = False
    coordinator._price_listener_unsub = None
    coordinator._octopus_gate_listener_unsub = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    return coordinator


def _coordinator_with_epex_provider(
    opt_coordinator,
    states: list[_State],
    provider: str = "epex",
    export_source: str | None = None,
    feed_in_price: float = -8.0,
):
    def price_entry(start: str, end: str, price: float, channel: str) -> dict:
        return {
            "valid_from": start,
            "valid_to": end,
            "duration": 60,
            "perKwh": price,
            "channelType": channel,
            "type": "CurrentInterval",
        }

    coordinator = object.__new__(opt_coordinator.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(
        states=_States(states),
        data={"power_sync": {"entry-1": {}}},
    )
    coordinator.entry_id = "entry-1"
    options = {
        "electricity_provider": provider,
        "epex_import_price_entity": "sensor.actual_import_price",
        "epex_export_price_entity": "sensor.actual_export_price",
    }
    if export_source is not None:
        options["epex_export_source"] = export_source
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options=options,
    )
    coordinator._config = opt_coordinator.OptimizationConfig(horizon_hours=1)
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                price_entry(
                    "2026-05-03T08:30:00+00:00",
                    "2026-05-03T09:30:00+00:00",
                    24.0,
                    "general",
                ),
                price_entry(
                    "2026-05-03T08:30:00+00:00",
                    "2026-05-03T09:30:00+00:00",
                    feed_in_price,
                    "feedIn",
                ),
            ],
            "forecast": [],
        }
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None, *, objective_export_prices=None: (
        [max(0.0, price) for price in (export if objective_export_prices is None else objective_export_prices)],
        [],
    )
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    coordinator._apply_confidence_decay = lambda imports, exports, **kwargs: (imports, exports)
    return coordinator


def _coordinator_with_dynamic_price_provider(
    opt_coordinator,
    provider: str,
    forecast: list[dict],
    current: list[dict] | None = None,
    amber_forecast_type: str | None = None,
    horizon_hours: float = 1,
):
    options = {"electricity_provider": provider}
    if amber_forecast_type is not None:
        options["amber_forecast_type"] = amber_forecast_type

    coordinator = object.__new__(opt_coordinator.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(entry_id="entry-1", data={}, options=options)
    coordinator._config = opt_coordinator.OptimizationConfig(horizon_hours=horizon_hours)
    coordinator.price_coordinator = SimpleNamespace(
        data={"current": current or [], "forecast": forecast}
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None, *, objective_export_prices=None: (
        [max(0.0, price) for price in (export if objective_export_prices is None else objective_export_prices)],
        [],
    )
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    coordinator._apply_confidence_decay = lambda imports, exports, **kwargs: (
        imports,
        exports,
    )
    return coordinator


def _dynamic_price_entry(
    start: datetime,
    import_cents: float,
    channel: str,
    *,
    interval_type: str = "ForecastInterval",
    advanced_price: dict | float | None = None,
) -> dict:
    end = start + timedelta(minutes=30)
    entry = {
        "valid_from": start.isoformat(),
        "valid_to": end.isoformat(),
        "nemTime": end.isoformat(),
        "duration": 30,
        "perKwh": -import_cents if channel == "feedIn" else import_cents,
        "channelType": channel,
        "type": interval_type,
    }
    if advanced_price is not None:
        entry["advancedPrice"] = advanced_price
    return entry


def test_ev_integration_defaults_to_initial_config_data(opt_module):
    entry = SimpleNamespace(
        data={"optimization_ev_integration": True},
        options={},
    )

    coordinator = opt_module.OptimizationCoordinator(
        hass=SimpleNamespace(),
        entry_id="entry-1",
        battery_system="tesla",
        battery_controller=SimpleNamespace(),
        entry=entry,
    )

    assert coordinator._ev_integration_enabled is True


def test_current_solar_forecast_is_provider_neutral_and_fresh(opt_module):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda: now
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._last_solar_forecast = [4.25, 2.0]
    coordinator._last_update_time = now
    coordinator._config = SimpleNamespace(interval_minutes=5)

    assert coordinator.get_current_solar_forecast_kw() == 4.25

    coordinator._last_update_time = now - timedelta(minutes=11)
    assert coordinator.get_current_solar_forecast_kw() is None

    coordinator._last_update_time = now
    coordinator._last_solar_forecast = [float("nan")]
    assert coordinator.get_current_solar_forecast_kw() is None


def test_ev_load_subtraction_uses_monitoring_only_generic_charger_entity(opt_module):
    entry = SimpleNamespace(
        data={},
        options={
            "optimization_ev_integration": True,
            "generic_charger_power_entity": "sensor.tesla_wall_connector_load",
        },
    )

    coordinator = opt_module.OptimizationCoordinator(
        hass=SimpleNamespace(),
        entry_id="entry-1",
        battery_system="sungrow",
        battery_controller=SimpleNamespace(),
        entry=entry,
    )

    assert coordinator._ev_load_subtraction_entities() == [
        "sensor.tesla_wall_connector_load"
    ]


def test_ev_load_subtraction_entry_fallback_respects_battery_skip_guard(opt_module):
    entry = SimpleNamespace(
        data={},
        options={
            "optimization_ev_integration": True,
            "generic_charger_power_entity": "sensor.tesla_wall_connector_load",
        },
    )

    coordinator = opt_module.OptimizationCoordinator(
        hass=SimpleNamespace(),
        entry_id="entry-1",
        battery_system="tesla",
        battery_controller=SimpleNamespace(),
        entry=entry,
    )

    assert coordinator._ev_load_subtraction_entities() == []


def test_load_sensor_auto_discovery_skips_generated_forecast_sensor(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._configured_load_entity_id = None
    coordinator.hass = SimpleNamespace(
        states=_States(
            [
                _State(
                    "sensor.powersync_home_load_forecast",
                    "0.0",
                    friendly_name="PowerSync Home Load Forecast",
                ),
                _State("sensor.house_load_power", "0.7"),
            ]
        )
    )

    assert coordinator._get_load_entity_id() == "sensor.house_load_power"


def test_configured_load_sensor_overrides_power_sync_home_load(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._configured_load_entity_id = "sensor.household_power_no_ev"
    coordinator.hass = SimpleNamespace(
        states=_States(
            [
                _State("sensor.power_sync_home_load", "1.8"),
                _State("sensor.household_power_no_ev", "820", unit="W"),
            ]
        )
    )

    assert coordinator._get_load_entity_id() == "sensor.household_power_no_ev"


def test_configured_generated_load_sensor_falls_back_to_auto_discovery(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._configured_load_entity_id = "sensor.household_power_forecast"
    coordinator.hass = SimpleNamespace(
        states=_States(
            [
                _State(
                    "sensor.household_power_forecast",
                    "600",
                    unit="W",
                    friendly_name="Household Power Forecast",
                ),
                _State("sensor.power_sync_home_load", "0.9"),
            ]
        )
    )

    assert coordinator._get_load_entity_id() == "sensor.power_sync_home_load"


def test_load_forecast_rediscovers_load_sensor_after_startup(opt_module):
    class _LoadEstimator:
        def __init__(self) -> None:
            self.load_entity_id = None
            self._history_cache = {"stale": []}
            self._cache_time = object()
            self.requested_horizon = None

        async def get_forecast(self, horizon_hours: int):
            self.requested_horizon = horizon_hours
            return [525.0]

    estimator = _LoadEstimator()
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(
        states=_States([_State("sensor.power_sync_home_load", "0.52")])
    )
    coordinator._configured_load_entity_id = None
    coordinator._load_estimator = estimator
    coordinator._config = SimpleNamespace(horizon_hours=48)

    forecast = asyncio.run(coordinator._get_load_forecast())

    assert forecast == [525.0]
    assert estimator.load_entity_id == "sensor.power_sync_home_load"
    assert estimator._history_cache == {}
    assert estimator._cache_time is None
    assert estimator.requested_horizon == 48


def test_static_tou_provider_uses_tariff_even_when_aemo_data_exists(opt_module):
    coordinator = _coordinator_with_static_tou_provider(opt_module)

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == [0.33] * 12
    assert export_prices == [0.0] * 12
    assert coordinator._last_display_import_prices == [0.33] * 12
    assert coordinator._last_display_export_prices == [0.0] * 12


def test_aemo_vpp_uses_tariff_schedule_for_normal_lp_prices(opt_module):
    coordinator = _coordinator_with_static_tou_provider(opt_module)
    coordinator._entry.options = {"electricity_provider": "aemo_vpp"}

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == [0.33] * 12
    assert export_prices == [0.0] * 12
    assert coordinator.price_coordinator.data is not None


def test_static_tou_provider_refreshes_stale_constructor_tariff(opt_module):
    """The tariff API can refresh hass.data after coordinator construction.

    The optimizer must use that shared schedule instead of a stale constructor
    copy, otherwise the LP can keep seeing a flat fallback tariff indefinitely.
    """
    coordinator = _coordinator_with_static_tou_provider(opt_module)
    fresh_tariff = _fresh_tariff_schedule()
    coordinator.hass.data["power_sync"]["entry-1"]["tariff_schedule"] = fresh_tariff

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == [0.51] * 12
    assert export_prices == [0.10] * 12
    assert coordinator._last_display_import_prices == [0.51] * 12
    assert coordinator._last_display_export_prices == [0.10] * 12
    assert coordinator._tariff_schedule is fresh_tariff


def test_static_tou_provider_matches_nested_tesla_periods(opt_module, monkeypatch):
    """Tesla tariff fetch can store periods as {"periods": [...]} mappings.

    The optimizer must match that same shape as the tariff sensor, otherwise
    free import windows fall back to the shoulder rate and stop showing charge.
    The free period name is arbitrary because Tesla behavior is rate-based.
    """
    coordinator = _coordinator_with_static_tou_provider(opt_module)
    coordinator._tariff_schedule = _nested_free_tariff_schedule()
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 5, 10, 11, 5, tzinfo=timezone.utc),
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == [1e-6] * 12
    assert export_prices == [0.0] * 12
    assert coordinator._last_display_import_prices == [0.0] * 12
    assert coordinator._last_display_export_prices == [0.0] * 12


def test_static_tou_provider_returns_none_when_tariff_missing(opt_module):
    """A static-TOU provider with no cached tariff must NOT fall through to a
    leftover AEMO coordinator's data. Returning None forces the LP to skip
    rather than silently optimize on stale wholesale prices."""
    coordinator = _coordinator_with_static_tou_provider(opt_module)
    coordinator._tariff_schedule = None  # not yet cached anywhere

    result = asyncio.run(coordinator._get_price_forecast())

    assert result is None
    # And the AEMO coordinator's data is present but explicitly ignored.
    assert coordinator.price_coordinator.data is not None


def test_epex_export_price_sensor_state_overrides_export_prices(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_export_price", "1.3", unit="ct/kWh")],
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == [0.24] * 12
    assert export_prices == pytest.approx([0.013] * 12)
    assert coordinator._last_display_export_prices == pytest.approx([0.013] * 12)


def test_epex_import_price_sensor_state_overrides_import_prices(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_import_price", "31.5", unit="ct/kWh")],
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == pytest.approx([0.315] * 12)
    assert export_prices == [0.08] * 12
    assert coordinator._last_display_import_prices == pytest.approx([0.315] * 12)


def test_epex_import_price_sensor_price_values_override_and_pad(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State(
                "sensor.actual_import_price",
                "0",
                unit="ct/kWh",
                attributes={"price_values": [25.0, 30.0, 35.0]},
            )
        ],
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices[:3] == [0.25, 0.30, 0.35]
    assert import_prices[3:] == [0.35] * 9
    # The LP can pad a finite custom input to its fixed horizon, but the
    # displayed/source-reference series must not represent that tail as input.
    assert coordinator._last_display_import_prices == [0.25, 0.30, 0.35]


@pytest.mark.parametrize("price_kind", ["import", "export"])
def test_epex_structured_forecast_attribute_falls_back_to_native_prices(
    opt_module,
    price_kind,
):
    entity_id = f"sensor.actual_{price_kind}_price"
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State(
                entity_id,
                "0.123456",
                unit="EUR/kWh",
                attributes={
                    "forecast": [
                        {"start": "2026-05-03T10:00:00+02:00", "end": "2026-05-03T10:15:00+02:00", "value": 0.20},
                        {"start": "2026-05-03T10:15:00+02:00", "end": "2026-05-03T10:30:00+02:00", "value": 0.05},
                    ]
                },
            )
        ],
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    if price_kind == "import":
        assert import_prices == [0.24] * 12
    else:
        assert export_prices == [0.08] * 12


def test_epex_import_price_sensor_timestamped_price_values_align_to_slots(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State(
                "sensor.actual_import_price",
                "0",
                unit="ct/kWh",
                attributes={
                    "price_values": {
                        "2026-05-03T10:00:00+02:00": 20.0,
                        "2026-05-03T11:00:00+02:00": 30.0,
                        "2026-05-03T12:00:00+02:00": 40.0,
                    }
                },
            )
        ],
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices[:6] == pytest.approx([0.20] * 6)
    assert import_prices[6:] == pytest.approx([0.30] * 6)
    assert coordinator._last_display_import_prices == pytest.approx(import_prices)


def test_epex_export_price_sensor_price_values_override_and_pad(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State(
                "sensor.actual_export_price",
                "0",
                unit="ct/kWh",
                attributes={"price_values": [1.0, 2.0, 3.0]},
            )
        ],
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == [0.24] * 12
    assert export_prices[:3] == [0.01, 0.02, 0.03]
    assert export_prices[3:] == [0.03] * 9
    assert coordinator._last_display_export_prices == [0.01, 0.02, 0.03]


def test_epex_export_price_sensor_timestamped_price_values_align_to_slots(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State(
                "sensor.actual_export_price",
                "0",
                unit="ct/kWh",
                attributes={
                    "price_values": {
                        "2026-05-03T10:00:00+02:00": 1.0,
                        "2026-05-03T11:00:00+02:00": 2.0,
                        "2026-05-03T12:00:00+02:00": 3.0,
                    }
                },
            )
        ],
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices[:6] == pytest.approx([0.01] * 6)
    assert export_prices[6:] == pytest.approx([0.02] * 6)
    assert coordinator._last_display_export_prices == pytest.approx(export_prices)


def test_epex_export_price_sensor_uses_direct_timestamp_attributes(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State(
                "sensor.actual_export_price",
                "0",
                unit="ct/kWh",
                attributes={
                    "2026-05-03T08:00:00+00:00": 1.0,
                    "2026-05-03T09:00:00+00:00": 2.0,
                    "2026-05-03T10:00:00+00:00": 3.0,
                },
            )
        ],
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices[:6] == pytest.approx([0.01] * 6)
    assert export_prices[6:] == pytest.approx([0.02] * 6)


def test_epex_export_price_sensor_supports_major_unit(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_export_price", "0.021", unit="EUR/kWh")],
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == [0.021] * 12
    assert coordinator._last_display_export_prices == [0.021] * 12


def test_epex_export_price_sensor_missing_falls_back_to_epex_export(opt_module):
    coordinator = _coordinator_with_epex_provider(opt_module, [])

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == [0.08] * 12
    assert coordinator._last_display_export_prices == [0.08] * 12


def test_epex_export_price_sensor_non_numeric_falls_back_to_epex_export(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_export_price", "not-a-price", unit="ct/kWh")],
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == [0.08] * 12
    assert coordinator._last_display_export_prices == [0.08] * 12


def test_explicit_epex_fixed_source_ignores_legacy_custom_entity(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_export_price", "1.3", unit="ct/kWh")],
        export_source="fixed_rate",
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == [0.08] * 12


def test_explicit_epex_custom_source_fails_closed_when_entity_is_unusable(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_export_price", "unavailable", unit="ct/kWh")],
        export_source="custom_entity",
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == [0.0] * 12
    assert coordinator._last_display_export_prices == [0.0] * 12


def test_epex_negative_wholesale_export_stays_visible_but_is_not_lp_revenue(opt_module):
    # A raw wholesale value of -5 ct/kWh is emitted as +5 feedIn ct/kWh:
    # the display shows -5 ct/kWh earnings while LP export revenue is zero.
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [],
        export_source="raw_wholesale",
        feed_in_price=5.0,
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == [0.0] * 12
    assert coordinator._last_display_export_prices == [-0.05] * 12


def test_epex_export_price_sensor_is_ignored_for_other_providers(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [
            _State("sensor.actual_import_price", "31.5", unit="ct/kWh"),
            _State("sensor.actual_export_price", "1.3", unit="ct/kWh"),
        ],
        provider="octopus",
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert _import_prices == [0.24] * 12
    assert export_prices == [0.08] * 12
    assert coordinator._last_display_export_prices == [0.08] * 12


def test_amber_dynamic_import_forecast_uses_advanced_price_predicted(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset, per_kwh, predicted in (
        (0, 33.0, 194.0),
        (30, 44.0, 244.0),
    ):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                per_kwh,
                "general",
                advanced_price={"predicted": predicted, "low": 150.0, "high": 280.0},
            )
        )
        forecast.append(_dynamic_price_entry(slot_start, 8.0, "feedIn"))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices[:6] == pytest.approx([1.94] * 6)
    assert import_prices[6:] == pytest.approx([2.44] * 6)
    assert coordinator._last_display_import_prices == pytest.approx(import_prices)


@pytest.mark.parametrize("status", ["spike", "potential"])
def test_amber_spike_protection_preserves_billable_prices_and_blocks_charge(
    opt_module, status,
):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    spike = _dynamic_price_entry(
        start, 2399.4, "general", advanced_price={"predicted": 381.58},
    )
    spike["spikeStatus"] = status
    normal = _dynamic_price_entry(start + timedelta(minutes=30), 20.0, "general", advanced_price={"predicted": 20.0})
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, "amber", [spike, normal], horizon_hours=2,
    )
    coordinator._entry.options["spike_protection_enabled"] = True
    imports, _ = asyncio.run(coordinator._get_price_forecast())

    assert imports[:6] == pytest.approx([3.8158] * 6)
    assert coordinator._last_display_import_prices[:6] == pytest.approx([3.8158] * 6)
    assert coordinator._last_settlement_import_prices[:6] == pytest.approx([3.8158] * 6)
    assert coordinator._grid_charge_cap_import_prices(imports)[:6] == pytest.approx([3.8158] * 6)
    allowed = coordinator._grid_charge_allowed_slots(imports, [0.0] * 24, [0.0] * 24, 0.2)
    assert allowed == [False] * 6 + [True] * 18


@pytest.mark.parametrize("provider,enabled", [("amber", False), ("octopus", True)])
def test_amber_spike_protection_respects_setting_and_provider(opt_module, provider, enabled):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    spike = _dynamic_price_entry(start, 200.0, "general", advanced_price={"predicted": 200.0})
    spike["spikeStatus"] = "spike"
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, provider, [spike])
    coordinator._entry.options["spike_protection_enabled"] = enabled
    imports, _ = asyncio.run(coordinator._get_price_forecast())
    assert imports[:6] == pytest.approx([2.0] * 6)
    assert coordinator._grid_charge_allowed_slots(imports, [], [], 0.2) == [True] * 12


def test_amber_spike_protection_clips_active_interval_and_does_not_pad_status(opt_module, monkeypatch):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    now = start + timedelta(minutes=20)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    spike = _dynamic_price_entry(start, 200.0, "general", interval_type="CurrentInterval")
    spike["spikeStatus"] = "potential"
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", [], current=[spike])
    coordinator._entry.options["spike_protection_enabled"] = True
    imports, _ = asyncio.run(coordinator._get_price_forecast())
    assert coordinator._grid_charge_allowed_slots(imports, [], [], 0.2) == [False] * 2 + [True] * 10


def test_amber_spike_protection_overrides_charge_deadline_in_real_solver(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    spike = _dynamic_price_entry(start, 107.32, "general", advanced_price={"predicted": 107.32})
    spike["spikeStatus"] = "spike"
    later = start + timedelta(minutes=30)
    forecast = [spike, _dynamic_price_entry(start, 0.0, "feedIn", advanced_price={"predicted": 0.0}),
                _dynamic_price_entry(later, 1000.0, "general", advanced_price={"predicted": 1000.0}),
                _dynamic_price_entry(later, 800.0, "feedIn", advanced_price={"predicted": -800.0})]
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", forecast)
    imports, exports = asyncio.run(coordinator._get_price_forecast())

    def solve(enabled, solar_kw=0.0):
        coordinator._entry.options["spike_protection_enabled"] = enabled
        optimizer = opt_module.BatteryOptimizer(
            capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
            backup_reserve=0.05, interval_minutes=5, horizon_hours=1, terminal_weight=0.0,
        )
        optimizer.pre_window_slot = 6
        optimizer.pre_window_soc_target = 0.3
        return optimizer.optimize(
            import_prices=imports, export_prices=exports,
            solar_forecast=[solar_kw] * 6 + [0.0] * 6, load_forecast=[0.0] * 12,
            current_soc=0.1, allow_grid_charge=True,
            grid_charge_allowed=coordinator._grid_charge_allowed_slots(imports, [], [], 0.1),
        )

    unprotected = solve(False)
    protected = solve(True)
    assert unprotected.feasible and protected.feasible
    assert max(a.battery_charge_w for a in unprotected.schedule.actions[:6]) > 1000
    assert max(a.battery_charge_w for a in protected.schedule.actions[:6]) < 1
    assert max(protected.grid_import_w[:6]) < 1
    solar_protected = solve(True, solar_kw=5.0)
    assert solar_protected.feasible
    assert max(a.battery_charge_w for a in solar_protected.schedule.actions[:6]) > 1000
    assert max(solar_protected.grid_import_w[:6]) < 1


def test_amber_dynamic_import_forecast_honors_configured_forecast_type(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset in (0, 30):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                12.0,
                "general",
                advanced_price={"predicted": 30.0, "low": 18.0, "high": 65.0},
            )
        )
        forecast.append(_dynamic_price_entry(slot_start, 8.0, "feedIn"))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
        amber_forecast_type="high",
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == pytest.approx([0.65] * 12)
    assert coordinator._last_display_import_prices == pytest.approx([0.65] * 12)


def test_amber_dynamic_import_current_without_advanced_price_uses_settled_retail(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current = [
        _dynamic_price_entry(
            start,
            4.0,
            "general",
            interval_type="CurrentInterval",
        ),
        _dynamic_price_entry(start, 8.0, "feedIn", interval_type="CurrentInterval"),
    ]
    forecast = [
        _dynamic_price_entry(
            start + timedelta(minutes=30),
            33.0,
            "general",
            advanced_price={"predicted": 30.0, "low": 20.0, "high": 40.0},
        ),
        _dynamic_price_entry(start + timedelta(minutes=30), 8.0, "feedIn"),
        _dynamic_price_entry(start + timedelta(minutes=60), 5.0, "general"),
        _dynamic_price_entry(start + timedelta(minutes=60), 8.0, "feedIn"),
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
        current=current,
        horizon_hours=1.5,
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == pytest.approx([0.04] * 6 + [0.30] * 12)
    # The LP pads the horizon, but the trailing forecast entry carried no
    # advancedPrice, so it is fill rather than forecast and is clipped out of
    # the published window (Discord #71).
    assert coordinator._last_display_import_prices == pytest.approx(
        [0.04] * 6 + [0.30] * 6
    )


def test_amber_dynamic_export_forecast_uses_advanced_price_predicted(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset, per_kwh, predicted in (
        (0, 33.0, -194.0),
        (30, 44.0, -244.0),
    ):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                30.0,
                "general",
                advanced_price={"predicted": 30.0},
            )
        )
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                per_kwh,
                "feedIn",
                advanced_price={"predicted": predicted, "low": -150.0, "high": -280.0},
            )
        )
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices[:6] == pytest.approx([1.94] * 6)
    assert export_prices[6:] == pytest.approx([2.44] * 6)
    assert coordinator._last_display_export_prices == pytest.approx(export_prices)


def test_amber_negative_export_cannot_become_export_boost_eligibility(
    opt_module,
    monkeypatch,
):
    """A signed negative Amber export rate must fail the boost threshold."""
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = [
        _dynamic_price_entry(
            start,
            27.8,
            "general",
            advanced_price={"predicted": 27.8},
        ),
        _dynamic_price_entry(
            start,
            -0.55,
            "feedIn",
            advanced_price={"predicted": 0.55},
        ),
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
    )
    coordinator._entry.options.update(
        {
            "export_boost_enabled": True,
            "export_price_offset": 5.0,
            "export_boost_start": "08:00",
            "export_boost_end": "09:00",
            "export_boost_threshold": 0.0,
        }
    )
    coordinator._apply_export_boost = (
        opt_module.OptimizationCoordinator._apply_export_boost.__get__(coordinator)
    )
    coordinator._saving_session_coordinator = None
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == pytest.approx([0.0] * 12)
    assert coordinator._last_display_export_prices == pytest.approx([-0.0055] * 6)
    assert coordinator._last_settlement_export_prices == pytest.approx(
        [-0.0055] * 12
    )
    assert coordinator._last_export_boost_allowed_slots == [False] * 12
    assert coordinator._battery_export_allowed_slots(12, export_prices) == [False] * 12


def test_amber_dynamic_export_forecast_honors_configured_forecast_type(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset in (0, 30):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                30.0,
                "general",
                advanced_price={"predicted": 30.0, "high": 30.0},
            )
        )
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                12.0,
                "feedIn",
                advanced_price={"predicted": -30.0, "low": -18.0, "high": -65.0},
            )
        )
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
        amber_forecast_type="high",
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == pytest.approx([0.65] * 12)
    assert coordinator._last_display_export_prices == pytest.approx([0.65] * 12)


def test_amber_dynamic_export_current_without_advanced_price_uses_settled_retail(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current = [
        _dynamic_price_entry(
            start,
            30.0,
            "general",
            interval_type="CurrentInterval",
            advanced_price={"predicted": 30.0},
        ),
        _dynamic_price_entry(
            start,
            4.0,
            "feedIn",
            interval_type="CurrentInterval",
        ),
    ]
    forecast = [
        _dynamic_price_entry(
            start + timedelta(minutes=30),
            30.0,
            "general",
            advanced_price={"predicted": 30.0},
        ),
        _dynamic_price_entry(
            start + timedelta(minutes=30),
            33.0,
            "feedIn",
            advanced_price={"predicted": -30.0, "low": -20.0, "high": -40.0},
        ),
        _dynamic_price_entry(
            start + timedelta(minutes=60),
            30.0,
            "general",
            advanced_price={"predicted": 30.0},
        ),
        _dynamic_price_entry(start + timedelta(minutes=60), 5.0, "feedIn"),
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
        current=current,
        horizon_hours=1.5,
    )

    _import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert export_prices == pytest.approx([0.04] * 6 + [0.30] * 12)
    assert coordinator._last_display_export_prices == pytest.approx(export_prices)


def test_amber_dynamic_export_current_settled_price_preserves_current_slot(opt_module):
    """Regression for ticket-24: do not forward-fill the next forecast."""
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current = [
        _dynamic_price_entry(
            start,
            30.0,
            "general",
            interval_type="CurrentInterval",
            advanced_price={"predicted": 30.0},
        ),
        _dynamic_price_entry(
            start,
            0.23485,
            "feedIn",
            interval_type="CurrentInterval",
        ),
    ]
    forecast = [
        _dynamic_price_entry(
            start + timedelta(minutes=30),
            30.0,
            "general",
            advanced_price={"predicted": 30.0},
        ),
        _dynamic_price_entry(
            start + timedelta(minutes=30),
            0.47,
            "feedIn",
            advanced_price={"predicted": -0.47},
        ),
        _dynamic_price_entry(
            start + timedelta(minutes=60),
            30.0,
            "general",
            advanced_price={"predicted": 30.0},
        ),
        _dynamic_price_entry(
            start + timedelta(minutes=60),
            0.41,
            "feedIn",
            advanced_price={"predicted": -0.41},
        ),
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
        current=current,
        horizon_hours=1.5,
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == pytest.approx([0.30] * 18)
    assert export_prices == pytest.approx(
        [0.0023485] * 6 + [0.0047] * 6 + [0.0041] * 6
    )
    assert coordinator._last_display_export_prices == pytest.approx(export_prices)


@pytest.mark.parametrize("forecast_type", ["low", "predicted", "high"])
@pytest.mark.parametrize(
    "current_duration,cached_duration,minute,cached_offset,cache_utc_z",
    [
        (5, 5, 0, 0, False),
        (5, 5, 10, 0, False),
        (5, 30, 0, 0, False),
        (5, 5, 0, 0, True),
        (30, 5, 10, 10, False),
    ],
)
def test_amber_fresh_current_overrides_only_overlapping_cached_prices(
    opt_module, monkeypatch, forecast_type, current_duration, cached_duration,
    minute, cached_offset, cache_utc_z,
):
    """Discord #120: cached snapshots must not replace fresh current prices."""
    now = datetime(2026, 10, 22, 14, minute, tzinfo=timezone.utc)
    current_start = now if current_duration == 5 else now.replace(minute=0)
    cached_start = current_start + timedelta(minutes=cached_offset)
    future_start = current_start + timedelta(minutes=30)

    def entry(start, duration, channel, prices, kind, utc_z=False):
        end = start + timedelta(minutes=duration)
        timestamp = lambda value: (
            value.isoformat().replace("+00:00", "Z")
            if utc_z else value.isoformat()
        )
        return {
            "startTime": timestamp(start),
            "endTime": timestamp(end),
            "nemTime": timestamp(end),
            "duration": duration,
            "channelType": channel,
            "type": kind,
            "perKwh": 99.0,
            "advancedPrice": prices,
        }

    current_import = {"low": 10.0, "predicted": 20.0, "high": 40.0}
    current_export = {"low": -1.0, "predicted": -5.0, "high": -12.0}
    current = [
        entry(current_start, current_duration, "general", current_import, "CurrentInterval"),
        entry(current_start, current_duration, "feedIn", current_export, "CurrentInterval"),
    ]
    forecast = [
        entry(cached_start, cached_duration, channel, prices, "CurrentInterval", cache_utc_z)
        for channel, prices in (
            ("general", dict.fromkeys(("low", "predicted", "high"), 90.0)),
            ("feedIn", dict.fromkeys(("low", "predicted", "high"), -80.0)),
        )
    ] + [
        entry(future_start, 30, channel, prices, "ForecastInterval")
        for channel, prices in (
            ("general", dict.fromkeys(("low", "predicted", "high"), 8.0)),
            ("feedIn", dict.fromkeys(("low", "predicted", "high"), 2.0)),
        )
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, "amber", forecast, current=current,
        amber_forecast_type=forecast_type,
    )
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)

    imports, exports = asyncio.run(coordinator._get_price_forecast())

    current_steps = int(
        (current_start + timedelta(minutes=current_duration) - now).total_seconds() / 300
    )
    expected_import = [current_import[forecast_type] / 100] * current_steps
    expected_export = [-current_export[forecast_type] / 100] * current_steps
    assert imports[:current_steps] == pytest.approx(expected_import)
    assert exports[:current_steps] == pytest.approx(expected_export)
    assert coordinator._last_display_import_prices[:current_steps] == pytest.approx(expected_import)
    assert coordinator._last_display_export_prices[:current_steps] == pytest.approx(expected_export)
    assert coordinator._last_settlement_import_prices[:current_steps] == pytest.approx(expected_import)
    assert coordinator._last_settlement_export_prices[:current_steps] == pytest.approx(expected_export)
    future_slot = int((future_start - now).total_seconds() / 300)
    assert imports[future_slot:future_slot + 6] == pytest.approx([0.08] * 6)
    assert exports[future_slot:future_slot + 6] == pytest.approx([0.0] * 6)
    assert coordinator._last_display_export_prices[future_slot:future_slot + 6] == pytest.approx([-0.02] * 6)


def test_amber_unusable_fresh_current_retains_usable_cached_price(opt_module, monkeypatch):
    start = datetime(2026, 10, 22, 14, tzinfo=timezone.utc)
    current = [
        _dynamic_price_entry(start, 0, channel, interval_type="CurrentInterval")
        for channel in ("general", "feedIn")
    ]
    for entry in current:
        entry["perKwh"] = None
    forecast = [
        _dynamic_price_entry(start, 0, "general", advanced_price={"predicted": 30.0}),
        _dynamic_price_entry(start, 0, "feedIn", advanced_price={"predicted": -5.0}),
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, "amber", forecast, current=current,
    )
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)

    imports, exports = asyncio.run(coordinator._get_price_forecast())

    assert imports[0] == pytest.approx(0.30)
    assert exports[0] == pytest.approx(0.05)


def _read_octopus_public_prices(opt_module, states, now):
    """Run the real standalone source adapter at the supplied event time."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("octopus_public_price_test", COMPONENT_ROOT / "octopus_bridge.py")
    source = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(source)
    hass = SimpleNamespace(data={}, states=SimpleNamespace(
        async_all=lambda domain=None: [s for s in states if domain is None or s.entity_id.startswith(domain + ".")],
    ))
    return source.read_snapshot(hass, now=now)


@pytest.mark.parametrize("live_pence,cached_pence", [(22.75, -6.28), (-6.28, 22.75), (0.0, 22.75)])
@pytest.mark.parametrize("cached_minutes,minute,cached_offset", [(30, 0, 0), (60, 10, -30)])
@pytest.mark.parametrize("live_export_pence", [13.43, -1.5])
def test_octopus_live_entities_override_cached_overlap_in_plan_and_display(
    opt_module, monkeypatch, live_pence, cached_pence, cached_minutes, minute, cached_offset,
    live_export_pence,
):
    """The live rate wins only in its interval, including wider cached blocks."""
    start = datetime(2026, 10, 24, 16, 30, tzinfo=timezone.utc)
    now = start + timedelta(minutes=minute)
    live_end = start + timedelta(minutes=30)
    cached_end = start + timedelta(minutes=cached_minutes)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    states = []
    for suffix, live, cached in (
        ("", live_pence, cached_pence),
        ("_export", live_export_pence, 8.0),
    ):
        is_export = bool(suffix)
        entity = f"octopus_energy_electricity_ABC_123{suffix}"
        states.extend([
            SimpleNamespace(
                entity_id=f"sensor.{entity}_current_rate", state=str(live / 100),
                attributes={"start": start.isoformat(), "end": live_end.isoformat(),
                            "is_export": is_export},
            ),
            SimpleNamespace(
                entity_id=f"event.{entity}_current_day_rates", state="ready",
                attributes={"is_export": is_export, "rates": [
                    {"start": (start + timedelta(minutes=cached_offset)).isoformat(),
                     "end": cached_end.isoformat(), "value_inc_vat": cached / 100},
                    {"start": cached_end.isoformat(),
                     "end": (cached_end + timedelta(minutes=30)).isoformat(),
                     "value_inc_vat": 0.08},
                ]},
            ),
        ])
    data = _read_octopus_public_prices(opt_module, states, now)
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, "octopus", data["forecast"], current=data["current"],
    )
    imports, exports = asyncio.run(coordinator._get_price_forecast())

    expected_imports = []
    expected_exports = []
    for idx in range(12):
        timestamp = now + timedelta(minutes=5 * idx)
        expected_imports.append((
            live_pence if timestamp < live_end else
            cached_pence if timestamp < cached_end else 8.0
        ) / 100)
        expected_exports.append((live_export_pence if timestamp < live_end else 8.0) / 100)
    assert imports == pytest.approx(expected_imports)
    assert coordinator._last_display_import_prices == pytest.approx(expected_imports)
    assert coordinator._last_settlement_import_prices == pytest.approx(expected_imports)
    assert coordinator._last_display_export_prices == pytest.approx(expected_exports)
    assert coordinator._last_settlement_export_prices == pytest.approx(expected_exports)
    assert exports == pytest.approx([max(0.0, price) for price in expected_exports])
    assert [e["perKwh"] for e in data["current"] if e["channelType"] == "general"] == [live_pence]
    # Preserve historical rates and both sides of a wider cached block.
    history = [e for e in data["forecast"] if e["type"] == "ActualInterval" and e["channelType"] == "general"]
    if cached_offset < 0:
        assert history and history[0]["perKwh"] == pytest.approx(cached_pence)

    if live_pence == 22.75:
        optimizer = opt_module.BatteryOptimizer(
            capacity_wh=10000, max_charge_w=4000, max_discharge_w=4000,
            backup_reserve=0.05, interval_minutes=5, horizon_hours=1, terminal_weight=0.0,
        )
        result = optimizer.optimize(
            import_prices=imports, export_prices=[0.0] * 12,
            solar_forecast=[0.0] * 12, load_forecast=[0.0] * 12,
            current_soc=0.5, allow_grid_charge=True,
        )
        assert result.feasible
        current_steps = int((live_end - now).total_seconds() / 300)
        assert max(result.grid_import_w[:current_steps]) < 1.0


@pytest.mark.parametrize("state,expired", [("unavailable", False), ("unknown", False), ("nan", False), ("inf", False), ("-0.0628", True)])
def test_octopus_unusable_live_entity_retains_cached_rate(opt_module, monkeypatch, state, expired):
    now = datetime(2026, 10, 24, 16, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    live_start = now - timedelta(minutes=30) if expired else now
    live_end = live_start + timedelta(minutes=30)
    entity = "octopus_energy_electricity_ABC_123"
    states = [
        SimpleNamespace(
            entity_id=f"sensor.{entity}_current_rate", state=state,
            attributes={"start": live_start.isoformat(), "end": live_end.isoformat()},
        ),
        SimpleNamespace(
            entity_id=f"event.{entity}_current_day_rates", state="ready",
            attributes={"rates": [{"start": now.isoformat(),
                                   "end": (now + timedelta(hours=1)).isoformat(),
                                   "value_inc_vat": 0.2275}]},
        ),
    ]
    data = _read_octopus_public_prices(opt_module, states, now)
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, "octopus", data["forecast"], current=data["current"],
    )
    imports, _ = asyncio.run(coordinator._get_price_forecast())
    assert all(math.isfinite(e["perKwh"]) for e in data["current"])
    assert imports == pytest.approx([0.2275] * 12)
    assert coordinator._last_display_import_prices == pytest.approx([0.2275] * 12)


@pytest.mark.parametrize("provider", ["octopus", "amber"])
@pytest.mark.parametrize("far_minutes", [48 * 60, 49 * 60])
def test_out_of_horizon_dynamic_prices_cannot_overwrite_current_interval(
    opt_module, monkeypatch, provider, far_minutes,
):
    """Ticket #126: a later price must never be rebased onto 'now'."""
    now = datetime(2026, 10, 24, 22, 5, tzinfo=timezone.utc)
    start = now.replace(minute=0)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    current = [
        _dynamic_price_entry(start, 22.75, "general", interval_type="CurrentInterval",
                             advanced_price={"predicted": 22.75}),
        _dynamic_price_entry(start, 13.43, "feedIn", interval_type="CurrentInterval",
                             advanced_price={"predicted": -13.43}),
    ]
    future_start = start + timedelta(minutes=30)
    far_start = now + timedelta(minutes=far_minutes)
    forecast = list(current) + [
        _dynamic_price_entry(future_start, 0.63, "general", advanced_price={"predicted": 0.63}),
        _dynamic_price_entry(future_start, 2.91, "feedIn", advanced_price={"predicted": -2.91}),
        _dynamic_price_entry(far_start, -6.28, "general", advanced_price={"predicted": -6.28}),
        _dynamic_price_entry(far_start, -1.5, "feedIn", advanced_price={"predicted": 1.5}),
    ]
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, provider, forecast, current=current, horizon_hours=48,
    )
    imports, exports = asyncio.run(coordinator._get_price_forecast())

    assert imports[:5] == pytest.approx([0.2275] * 5)
    assert imports[5:] == pytest.approx([0.0063] * 571)
    assert exports[:5] == pytest.approx([0.1343] * 5)
    assert exports[5:] == pytest.approx([0.0291] * 571)
    assert coordinator._last_display_import_prices == pytest.approx([0.2275] * 5 + [0.0063] * 6)
    assert coordinator._last_display_export_prices == pytest.approx([0.1343] * 5 + [0.0291] * 6)
    assert coordinator._last_settlement_import_prices == pytest.approx(imports)
    assert coordinator._last_settlement_export_prices == pytest.approx(exports)
    assert coordinator._last_optimizer_price_valid_slots == [True] * 11 + [False] * 565

    optimizer = opt_module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=4000, max_discharge_w=4000,
        backup_reserve=0.05, interval_minutes=5, horizon_hours=1, terminal_weight=0.0,
    )
    result = optimizer.optimize(
        import_prices=imports[:12], export_prices=[0.0] * 12,
        solar_forecast=[0.0] * 12, load_forecast=[0.0] * 12,
        current_soc=0.5, allow_grid_charge=True,
    )
    assert result.feasible
    assert max(result.grid_import_w) < 1.0


@pytest.mark.parametrize("offset_minutes,expected", [(55, (11, 12)), (60, (0, 0)), (65, (0, 0)), (-30, (0, 0))])
def test_timestamped_price_bounds_clip_or_skip_without_legacy_rebasing(opt_module, offset_minutes, expected):
    now = datetime(2026, 10, 24, 22, 5, tzinfo=timezone.utc)
    entry = _dynamic_price_entry(now + timedelta(minutes=offset_minutes), -6.28, "general")
    assert opt_module.OptimizationCoordinator._entry_slot_bounds(entry, now, 5, 12) == expected
    # Missing timestamps still take the supported legacy positional route.
    assert opt_module.OptimizationCoordinator._entry_slot_bounds({"perKwh": 12.0}, now, 5, 12) is None


def test_non_amber_dynamic_import_forecast_still_uses_per_kwh(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset in (0, 30):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                12.0,
                "general",
                advanced_price={"predicted": 99.0},
            )
        )
        forecast.append(_dynamic_price_entry(slot_start, 8.0, "feedIn"))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "octopus",
        forecast,
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == pytest.approx([0.12] * 12)
    assert coordinator._last_display_import_prices == pytest.approx([0.12] * 12)


def test_static_tou_provider_does_not_attach_dynamic_aemo_listener(opt_module):
    coordinator = _coordinator_with_static_tou_provider(opt_module)

    asyncio.run(coordinator._setup_price_listener())

    assert coordinator._is_dynamic_pricing is False
    assert coordinator.price_coordinator.listener_added is False


def test_flow_power_kwatch_attaches_dynamic_price_listener(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(
        data={},
        options={"electricity_provider": "flow_power"},
    )
    coordinator.price_coordinator = FlowPowerKWatchPriceCoordinator()
    coordinator._price_listener_unsub = None
    coordinator._octopus_gate_listener_unsub = None
    coordinator._is_dynamic_pricing = False

    asyncio.run(coordinator._setup_price_listener())

    assert coordinator._is_dynamic_pricing is True
    assert coordinator.price_coordinator.listener_added is True


def test_localvolts_attaches_dynamic_price_listener(opt_module):
    """A Localvolts price lands after the boundary solve; it must trigger a re-solve."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(
        data={},
        options={"electricity_provider": "localvolts"},
    )
    coordinator.price_coordinator = LocalvoltsPriceCoordinator()
    coordinator._price_listener_unsub = None
    coordinator._octopus_gate_listener_unsub = None
    coordinator._is_dynamic_pricing = False

    asyncio.run(coordinator._setup_price_listener())

    assert coordinator._is_dynamic_pricing is True
    assert coordinator.price_coordinator.listener_added is True
    assert coordinator._price_update_generation_key() == ("2026-05-03T08:30:00+00:00",)


def test_tesla_electric_plans_on_retail_prices_and_replans_on_new_ones(opt_module):
    """Import is the plan's fixed rate for the whole horizon; export is 90% of AEMO."""
    te = importlib.import_module("power_sync.tesla_electric")
    preset = te.NETWORKS["ausgrid"]
    plan = te.TeslaElectricPlan.from_config({
        te.CONF_NETWORK: "ausgrid",
        te.CONF_PEAK_RATE: preset.peak_rate,
        te.CONF_OFFPEAK_RATE: preset.offpeak_rate,
        te.CONF_MIDDAY_RATE: preset.midday_rate,
        te.CONF_PEAK_WINDOWS: preset.peak_windows,
        te.CONF_MIDDAY_WINDOWS: preset.midday_windows,
    })
    # The stubbed clock reads 08:30 UTC, which is 18:30 in Sydney.
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    wholesale = [
        {
            "channelType": "general",
            "perKwh": 10.0,
            "nemTime": (now + timedelta(minutes=30 * step)).isoformat(),
            "duration": 30,
        }
        for step in range(1, 9)
    ]
    current, forecast = plan.price_rows(40.0, now + timedelta(minutes=5), wholesale)
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, "tesla_electric", forecast, current=current, horizon_hours=4,
    )
    price_source = TeslaElectricPriceCoordinator()
    price_source.data = {"current": current, "forecast": forecast}
    coordinator.price_coordinator = price_source
    decay = []
    coordinator._apply_confidence_decay = lambda imports, exports, **kwargs: (
        decay.append(kwargs) or (imports, exports)
    )

    imports, exports = asyncio.run(coordinator._get_price_forecast())

    assert imports == pytest.approx([0.602] * 30 + [0.196] * 18)
    assert exports == pytest.approx([0.36] + [0.09] * 47)
    assert decay[0]["firm_import_steps"] == 48
    assert decay[0]["firm_export_steps"] == 0

    coordinator._price_listener_unsub = None
    coordinator._octopus_gate_listener_unsub = None
    coordinator._is_dynamic_pricing = False
    asyncio.run(coordinator._setup_price_listener())
    assert coordinator._is_dynamic_pricing is True
    assert price_source.listener_added is True


def test_flow_power_optimizer_uses_v2_pea_formula(opt_module, monkeypatch):
    async def _executor(fn, *args):
        return fn(*args)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(
        async_add_executor_job=_executor,
        data={
            "power_sync": {
                "entry-1": {
                    "fp_avg_daily_tariff": 5.0,
                    "flow_power_twap_tracker": SimpleNamespace(twap=8.0),
                }
            }
        },
    )
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "electricity_provider": "flow_power",
            "flow_power_state": "NSW1",
            "fp_network": "Ausgrid",
            "fp_tariff_code": "EA025",
        },
    )
    coordinator._config = opt_module.OptimizationConfig(horizon_hours=1)
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                {
                    "channelType": "general",
                    "wholesaleKWHPrice": 20.0,
                    "perKwh": 20.0,
                    "nemTime": "2026-05-03T08:35:00+00:00",
                    "duration": 5,
                },
                {
                    "channelType": "feedIn",
                    "perKwh": -1.0,
                    "nemTime": "2026-05-03T08:35:00+00:00",
                    "duration": 5,
                },
            ],
            "forecast": [],
        }
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    monkeypatch.setattr(
        opt_module,
        "_flow_power_network_tariff_rate",
        lambda when, network, tariff_code: 12.0,
    )

    import_prices, _ = asyncio.run(coordinator._get_price_forecast())

    # Base 34c + PEA (1.1*20c + 12c - 1.1*8c - 5c - 1.7c) = 52.5c/kWh.
    assert import_prices[0] == pytest.approx(0.525)
    assert coordinator._last_display_import_prices[0] == pytest.approx(0.525)


def test_flow_power_optimizer_uses_base_rate_from_entry_data(opt_module, monkeypatch):
    async def _executor(fn, *args):
        return fn(*args)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(
        async_add_executor_job=_executor,
        data={
            "power_sync": {
                "entry-1": {
                    "fp_avg_daily_tariff": 5.0,
                    "flow_power_twap_tracker": SimpleNamespace(twap=8.0),
                }
            }
        },
    )
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={
            "electricity_provider": "flow_power",
            "flow_power_base_rate": 35.93,
            "flow_power_state": "NSW1",
            "fp_network": "Ausgrid",
            "fp_tariff_code": "EA025",
        },
        options={},
    )
    coordinator._config = opt_module.OptimizationConfig(horizon_hours=1)
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                {
                    "channelType": "general",
                    "wholesaleKWHPrice": 20.0,
                    "perKwh": 20.0,
                    "nemTime": "2026-05-03T08:35:00+00:00",
                    "duration": 5,
                },
                {
                    "channelType": "feedIn",
                    "perKwh": -1.0,
                    "nemTime": "2026-05-03T08:35:00+00:00",
                    "duration": 5,
                },
            ],
            "forecast": [],
        }
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    monkeypatch.setattr(
        opt_module,
        "_flow_power_network_tariff_rate",
        lambda when, network, tariff_code: 12.0,
    )

    import_prices, _ = asyncio.run(coordinator._get_price_forecast())

    # Base 35.93c + PEA (1.1*20c + 12c - 1.1*8c - 5c - 1.7c) = 54.43c/kWh.
    assert import_prices[0] == pytest.approx(0.5443)
    assert coordinator._last_display_import_prices[0] == pytest.approx(0.5443)


def test_flow_power_optimizer_uses_raw_twap_with_account_pricing_inputs(opt_module, monkeypatch):
    async def _executor(fn, *args):
        return fn(*args)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(
        async_add_executor_job=_executor,
        data={
            "power_sync": {
                "entry-1": {
                    "fp_avg_daily_tariff": 5.0,
                    "flow_power_twap_tracker": SimpleNamespace(twap=8.0),
                    "flow_power_account_data": {
                        "twap": 10.0,
                        "bpea": 2.0,
                        "gst_multiplier": 1.2,
                    },
                }
            }
        },
    )
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "electricity_provider": "flow_power",
            "flow_power_state": "NSW1",
            "fp_network": "Ausgrid",
            "fp_tariff_code": "EA025",
        },
    )
    coordinator._config = opt_module.OptimizationConfig(horizon_hours=1)
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                {
                    "channelType": "general",
                    "wholesaleKWHPrice": 20.0,
                    "perKwh": 20.0,
                    "nemTime": "2026-05-03T08:35:00+00:00",
                    "duration": 5,
                },
                {
                    "channelType": "feedIn",
                    "perKwh": -1.0,
                    "nemTime": "2026-05-03T08:35:00+00:00",
                    "duration": 5,
                },
            ],
            "forecast": [],
        }
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    monkeypatch.setattr(
        opt_module,
        "_flow_power_network_tariff_rate",
        lambda when, network, tariff_code: 12.0,
    )

    import_prices, _ = asyncio.run(coordinator._get_price_forecast())

    # Base 34c + PEA (1.2*20c + 12c - 1.2*8c - 5c - 2c) = 53.4c/kWh.
    assert import_prices[0] == pytest.approx(0.534)
    assert coordinator._last_display_import_prices[0] == pytest.approx(0.534)


def test_flow_power_optimizer_uses_current_interval_for_active_tariff_slot(
    opt_module,
    monkeypatch,
):
    nem_tz = opt_module.timezone(opt_module.timedelta(hours=10))
    now = datetime(2026, 6, 23, 21, 5, tzinfo=nem_tz)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda *args, **kwargs: now)

    async def _executor(fn, *args):
        return fn(*args)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(
        async_add_executor_job=_executor,
        data={
            "power_sync": {
                "entry-1": {
                    "fp_avg_daily_tariff": 5.0,
                    "flow_power_account_data": {
                        "twap": 10.0,
                        "bpea": 2.0,
                        "gst_multiplier": 1.2,
                    },
                }
            }
        },
    )
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "electricity_provider": "flow_power",
            "flow_power_state": "NSW1",
            "fp_network": "Ausgrid",
            "fp_tariff_code": "EA025",
        },
    )
    coordinator._config = opt_module.OptimizationConfig(horizon_hours=1)
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    coordinator._apply_confidence_decay = lambda imports, exports, **kwargs: (
        imports,
        exports,
    )
    monkeypatch.setattr(
        opt_module,
        "_flow_power_network_tariff_rate",
        lambda when, network, tariff_code: 12.0,
    )

    def price_entry(end: datetime, import_cents: float, channel: str, duration: int) -> dict:
        return {
            "nemTime": end.isoformat(),
            "duration": duration,
            "perKwh": -1.0 if channel == "feedIn" else import_cents,
            "wholesaleKWHPrice": import_cents,
            "channelType": channel,
            "type": "CurrentInterval" if duration == 5 else "ForecastInterval",
        }

    current_end = datetime(2026, 6, 23, 21, 5, tzinfo=nem_tz)
    forecast_end = datetime(2026, 6, 23, 21, 30, tzinfo=nem_tz)
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                price_entry(current_end, 20.0, "general", 5),
                price_entry(current_end, 20.0, "feedIn", 5),
            ],
            "forecast": [
                price_entry(forecast_end, 60.0, "general", 30),
                price_entry(forecast_end, 60.0, "feedIn", 30),
            ],
        }
    )

    import_prices, _ = asyncio.run(coordinator._get_price_forecast())

    # The forecast for the active half-hour would produce 94c/kWh. The live
    # KWatch current interval must override that active tariff slot, matching
    # the canonical Flow Power tariff schedule/current-price sensor.
    assert import_prices[0] == pytest.approx(0.534)
    assert coordinator._last_display_import_prices[0] == pytest.approx(0.534)


def test_flow_power_decays_far_future_import_spikes_but_keeps_happy_hour_export(
    opt_module,
    monkeypatch,
):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda *args, **kwargs: now)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "electricity_provider": "flow_power",
            "flow_power_state": "NSW1",
        },
    )
    coordinator._config = opt_module.OptimizationConfig(
        horizon_hours=24,
        interval_minutes=5,
        profit_max_enabled=True,
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports

    def price_entry(start: datetime, import_cents: float, channel: str) -> dict:
        end = start + opt_module.timedelta(minutes=30)
        return {
            "valid_from": start.isoformat(),
            "valid_to": end.isoformat(),
            "nemTime": end.isoformat(),
            "duration": 30,
            "perKwh": -1.0 if channel == "feedIn" else import_cents,
            "channelType": channel,
            "type": "ForecastInterval",
        }

    forecast = []
    spike_start = now + opt_module.timedelta(hours=20)
    for slot in range(48):
        start = now + opt_module.timedelta(minutes=30 * slot)
        import_cents = 2000.0 if start == spike_start else 20.0
        forecast.append(price_entry(start, import_cents, "general"))
        forecast.append(price_entry(start, import_cents, "feedIn"))

    coordinator.price_coordinator = SimpleNamespace(
        data={"current": [], "forecast": forecast}
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    spike_slot = int((spike_start - now).total_seconds() // (5 * 60))
    happy_hour_slot = int(
        (
            now.replace(hour=17, minute=30)
            - now
        ).total_seconds()
        // (5 * 60)
    )

    # UI/display data preserves the raw forecast-derived price, but LP input
    # decays the far-future speculative import spike toward the median.
    assert coordinator._last_display_import_prices[spike_slot] == pytest.approx(
        20.243
    )
    assert import_prices[spike_slot] < coordinator._last_display_import_prices[
        spike_slot
    ]
    assert import_prices[spike_slot] > 0.443

    # Happy Hour export is contractual and must not decay with speculative import
    # forecasts, otherwise Profit Max can miss a valid fixed export window.
    assert export_prices[happy_hour_slot] == pytest.approx(0.45)


def test_flow_power_export_price_gate_keeps_forecast_origin_across_boundary(
    opt_module,
    monkeypatch,
):
    solve_time = datetime(2026, 5, 3, 17, 25, tzinfo=timezone.utc)
    clock = {"now": solve_time}
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: clock["now"],
    )

    forecast = []
    for offset in (0, 30):
        slot_start = solve_time + timedelta(minutes=offset)
        forecast.append(_dynamic_price_entry(slot_start, 20.0, "general"))
        forecast.append(_dynamic_price_entry(slot_start, 1.0, "feedIn"))

    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "flow_power",
        forecast,
    )
    coordinator._entry.options["flow_power_state"] = "NSW1"
    stale_origin = solve_time - timedelta(hours=1)
    stale_timestamps = [
        stale_origin + timedelta(minutes=5 * idx)
        for idx in range(12)
    ]
    coordinator._last_price_timestamps = stale_timestamps

    import_prices, export_prices = asyncio.run(
        coordinator._get_price_forecast()
    )

    boundary = solve_time + timedelta(minutes=5)
    assert export_prices[:2] == pytest.approx([0.0, 0.45])
    assert coordinator._last_price_timestamps == stale_timestamps
    assert coordinator._pending_price_timestamps[:2] == [solve_time, boundary]

    coordinator._commit_price_forecast_cache(import_prices, export_prices)

    assert coordinator._last_price_timestamps[:2] == [solve_time, boundary]

    action = opt_module.ScheduleAction(
        timestamp=boundary,
        action="export",
        power_w=4200.0,
    )
    clock["now"] = boundary

    assert (
        coordinator._current_export_price_for_action(export_prices, action)
        == pytest.approx(0.45)
    )


def test_failed_dynamic_replan_keeps_last_accepted_price_timestamp_pair(
    opt_module,
):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    accepted_origin = datetime(2026, 5, 3, 17, 20, tzinfo=timezone.utc)
    accepted_timestamps = [
        accepted_origin + timedelta(minutes=5 * idx)
        for idx in range(3)
    ]
    accepted_import_prices = [0.30, 0.31, 0.32]
    accepted_export_prices = [0.0, 0.0, 0.45]
    staged_timestamps = [
        accepted_origin + timedelta(minutes=5 * (idx + 1))
        for idx in range(3)
    ]

    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._battery_specs_source = "config"
    coordinator._ev_integration_enabled = False
    # __init__ always sets this (defaulting to None); object.__new__ skips it
    # and _energy_telemetry_ready reads self.energy_coordinator directly.
    coordinator.energy_coordinator = None
    coordinator._last_price_timestamps = accepted_timestamps
    coordinator._last_import_prices = accepted_import_prices
    coordinator._last_export_prices = accepted_export_prices
    coordinator._pending_price_timestamps = None

    async def no_restart_restore_pending():
        return False

    async def stage_new_prices():
        coordinator._pending_price_timestamps = staged_timestamps
        assert coordinator._price_timestamps(3) == staged_timestamps
        assert coordinator._last_price_timestamps == accepted_timestamps
        assert coordinator._last_export_prices == accepted_export_prices
        return [0.33, 0.34, 0.35], [0.0, 0.45, 0.45]

    async def fail_after_price_forecast():
        raise RuntimeError("downstream forecast failure")

    coordinator._wait_for_restart_force_restore = no_restart_restore_pending
    coordinator._get_price_forecast = stage_new_prices
    coordinator._get_solar_forecast = fail_after_price_forecast

    asyncio.run(coordinator._run_optimization())

    assert coordinator._last_price_timestamps == accepted_timestamps
    assert coordinator._last_import_prices == accepted_import_prices
    assert coordinator._last_export_prices == accepted_export_prices
    assert coordinator._pending_price_timestamps is None


def test_optional_second_pass_failure_keeps_previous_completed_schedule_price_pair(
    opt_module,
):
    """Run the actual publication/second-solve boundaries in source order.

    The first pass is provisional. A failed reserve solve must retain both the
    previous completed schedule and its matching price timestamps and values.
    """
    method = ast.parse(textwrap.dedent(inspect.getsource(
        opt_module.OptimizationCoordinator._run_optimization
    ))).body[0]
    planning = next(node.body for node in method.body if isinstance(node, ast.Try))
    boundaries = []
    for node in planning:
        if isinstance(node, ast.If) and any(
            isinstance(child, ast.BoolOp)
            and isinstance(child.op, ast.Or)
            and ast.unparse(child) == "proposed_reserve_floor is not None or used_reference_override"
            for child in ast.walk(node.test)
        ):
            # Keep the production guard and awaited solve. The injected
            # failure happens before overlays or plan publication can run.
            solve = next(
                child for child in node.body
                if any(isinstance(inner, ast.Await) for inner in ast.walk(child))
            )
            boundaries.append(ast.If(test=node.test, body=[solve], orelse=[]))
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Attribute) and target.attr in {
                "_current_schedule", "_last_optimizer_result"
            } for target in node.targets
        ):
            boundaries.append(node)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and (
            isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "_commit_price_forecast_cache"
        ):
            boundaries.append(node)
    assert sum(
        isinstance(node, ast.Assign) and isinstance(node.value, ast.Await)
        for boundary in boundaries for node in ast.walk(boundary)
    ) == 2  # one solve, with or without the overnight floor slots
    function = ast.parse(
        "async def publish(self, result, _run_optimizer_once, import_prices, export_prices):\n"
        "    proposed_reserve_floor = 0.3\n"
        "    home_load_floors = None\n"
        "    used_reference_override = False\n"
    ).body[0]
    function.body.extend(boundaries)
    namespace = {}
    exec(compile(ast.fix_missing_locations(ast.Module(
        body=[function], type_ignores=[]
    )), "<optimizer publication boundaries>", "exec"), namespace)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    old_origin = datetime(2026, 5, 3, 17, 20, tzinfo=timezone.utc)
    new_origin = old_origin + timedelta(minutes=5)
    old_schedule = SimpleNamespace(name="previous-completed")
    old_result = SimpleNamespace(schedule=old_schedule)
    first_result = SimpleNamespace(schedule=SimpleNamespace(name="provisional"))
    coordinator._current_schedule = old_schedule
    coordinator._last_optimizer_result = old_result
    coordinator._last_import_prices = [0.30, 0.31]
    coordinator._last_export_prices = [0.0, 0.45]
    old_timestamps = [old_origin, old_origin + timedelta(minutes=5)]
    coordinator._last_price_timestamps = old_timestamps
    coordinator._pending_price_timestamps = [
        new_origin, new_origin + timedelta(minutes=5)
    ]

    async def fail_second_solve(reserve_floor):
        assert reserve_floor == 0.3
        await asyncio.sleep(0)
        assert coordinator._current_schedule is old_schedule
        assert coordinator._last_optimizer_result is old_result
        assert coordinator._last_price_timestamps == old_timestamps
        assert coordinator._last_import_prices == [0.30, 0.31]
        assert coordinator._last_export_prices == [0.0, 0.45]
        raise RuntimeError("optional auto-reserve re-solve failed")

    with pytest.raises(RuntimeError, match="auto-reserve re-solve failed"):
        asyncio.run(namespace["publish"](
            coordinator, first_result, fail_second_solve,
            [0.32, 0.33], [0.45, 0.45],
        ))
    assert coordinator._current_schedule is old_schedule
    assert coordinator._last_optimizer_result is old_result
    assert coordinator._last_price_timestamps == old_timestamps
    assert coordinator._last_import_prices == [0.30, 0.31]
    assert coordinator._last_export_prices == [0.0, 0.45]


def test_dynamic_to_static_failed_replan_keeps_dynamic_price_timestamp_pair(
    opt_module,
    monkeypatch,
):
    static_origin = datetime(2026, 5, 3, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: static_origin,
    )
    coordinator = _coordinator_with_static_tou_provider(opt_module)
    dynamic_origin = static_origin - timedelta(minutes=5)
    dynamic_timestamps = [
        dynamic_origin + timedelta(minutes=5 * idx)
        for idx in range(12)
    ]
    dynamic_import_prices = [0.40] * 12
    dynamic_export_prices = [0.0] + [0.45] * 11

    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._battery_specs_source = "config"
    coordinator._ev_integration_enabled = False
    # __init__ always sets this (defaulting to None); object.__new__ skips it
    # and _energy_telemetry_ready reads self.energy_coordinator directly.
    coordinator.energy_coordinator = None
    coordinator._last_price_timestamps = dynamic_timestamps
    coordinator._last_import_prices = dynamic_import_prices
    coordinator._last_export_prices = dynamic_export_prices
    coordinator._pending_price_timestamps = None

    async def no_restart_restore_pending():
        return False

    async def fail_after_static_price_forecast():
        assert coordinator._price_timestamps(12)[0] == static_origin
        assert coordinator._last_price_timestamps == dynamic_timestamps
        assert coordinator._last_export_prices == dynamic_export_prices
        raise RuntimeError("downstream forecast failure")

    coordinator._wait_for_restart_force_restore = no_restart_restore_pending
    coordinator._get_solar_forecast = fail_after_static_price_forecast

    asyncio.run(coordinator._run_optimization())

    assert coordinator._last_price_timestamps == dynamic_timestamps
    assert coordinator._last_import_prices == dynamic_import_prices
    assert coordinator._last_export_prices == dynamic_export_prices
    assert coordinator._pending_price_timestamps is None


def test_flow_power_grid_charge_cap_uses_display_import_before_lp_decay(
    opt_module,
    monkeypatch,
):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda *args, **kwargs: now)

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "electricity_provider": "flow_power",
            "flow_power_state": "NSW1",
        },
    )
    coordinator._config = opt_module.OptimizationConfig(
        horizon_hours=24,
        interval_minutes=5,
        profit_max_enabled=True,
        max_grid_charge_price=0.30,
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._last_grid_charge_cap_import_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports

    def price_entry(start: datetime, import_cents: float, channel: str) -> dict:
        end = start + opt_module.timedelta(minutes=30)
        return {
            "valid_from": start.isoformat(),
            "valid_to": end.isoformat(),
            "nemTime": end.isoformat(),
            "duration": 30,
            "perKwh": -1.0 if channel == "feedIn" else import_cents,
            "channelType": channel,
            "type": "ForecastInterval",
        }

    forecast = []
    spike_start = now + opt_module.timedelta(hours=23)
    for slot in range(48):
        start = now + opt_module.timedelta(minutes=30 * slot)
        import_cents = 20.0 if start == spike_start else 0.0
        forecast.append(price_entry(start, import_cents, "general"))
        forecast.append(price_entry(start, import_cents, "feedIn"))

    coordinator.price_coordinator = SimpleNamespace(
        data={"current": [], "forecast": forecast}
    )

    import_prices, _ = asyncio.run(coordinator._get_price_forecast())
    spike_slot = int((spike_start - now).total_seconds() // (5 * 60))
    cap_prices = coordinator._grid_charge_cap_import_prices(import_prices)
    allowed = coordinator._grid_charge_allowed_slots(
        cap_prices,
        solar_forecast=[0.0] * len(import_prices),
        load_forecast=[0.0] * len(import_prices),
        current_soc=0.20,
    )

    assert coordinator._last_display_import_prices[spike_slot] > 0.30
    assert import_prices[spike_slot] < 0.30
    assert cap_prices[spike_slot] == pytest.approx(
        coordinator._last_display_import_prices[spike_slot]
    )
    assert allowed[spike_slot] is False


def test_dynamic_price_forecast_preserves_boundaries_after_leading_gap(
    opt_module,
    monkeypatch,
):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"electricity_provider": "octopus"},
    )
    coordinator._config = opt_module.OptimizationConfig(
        horizon_hours=10,
        interval_minutes=5,
    )
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._apply_export_boost = lambda export, import_prices=None: (export, [])
    coordinator._apply_saving_session_prices = lambda imports, exports: (imports, exports)
    coordinator._apply_chip_mode = lambda exports, *args: exports
    coordinator._apply_demand_charge_penalty = lambda imports: imports
    coordinator._apply_confidence_decay = lambda imports, exports, **kwargs: (imports, exports)
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 5, 23, 21, 5, tzinfo=timezone.utc),
    )

    def price_entry(start: str, end: str, price: float, channel: str) -> dict:
        return {
            "valid_from": start,
            "valid_to": end,
            "nemTime": end,
            "duration": 30,
            "perKwh": -price if channel == "feedIn" else price,
            "channelType": channel,
            "type": "ForecastInterval",
        }

    forecast = []
    for start, end, import_price in (
        ("2026-05-23T21:30:00+00:00", "2026-05-23T22:00:00+00:00", 6.9),
        ("2026-05-24T04:30:00+00:00", "2026-05-24T05:00:00+00:00", 6.9),
        ("2026-05-24T05:00:00+00:00", "2026-05-24T05:30:00+00:00", 6.9),
        ("2026-05-24T05:30:00+00:00", "2026-05-24T06:00:00+00:00", 28.56),
    ):
        forecast.append(price_entry(start, end, import_price, "general"))
        forecast.append(price_entry(start, end, 12.0, "feedIn"))
    coordinator.price_coordinator = SimpleNamespace(
        data={"current": [], "forecast": forecast}
    )

    import_prices, export_prices = asyncio.run(coordinator._get_price_forecast())

    # There is no 21:05-21:30 current interval in this fixture. The optimizer
    # must fill that leading gap without shifting the real 05:30 boundary to
    # 05:55.
    high_price_slot = int(
        (
            datetime(2026, 5, 24, 5, 30, tzinfo=timezone.utc)
            - datetime(2026, 5, 23, 21, 5, tzinfo=timezone.utc)
        ).total_seconds()
        // (5 * 60)
    )
    assert coordinator._last_display_import_prices[high_price_slot - 1] == pytest.approx(0.069)
    assert coordinator._last_display_import_prices[high_price_slot] == pytest.approx(0.2856)
    assert import_prices[high_price_slot] == pytest.approx(0.2856)
    assert export_prices[high_price_slot] == pytest.approx(0.12)


def test_schedule_polling_sleep_aligns_to_next_interval_boundary(opt_module, monkeypatch):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)

    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 5, 8, 17, 29, 50, tzinfo=timezone.utc),
    )
    assert coordinator._seconds_until_next_interval() == 10

    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 5, 8, 17, 30, 0, tzinfo=timezone.utc),
    )
    assert coordinator._seconds_until_next_interval() == 300

    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 5, 8, 17, 32, 30, tzinfo=timezone.utc),
    )
    assert coordinator._seconds_until_next_interval() == 150


def test_schedule_polling_executes_cached_action_before_reoptimizing(opt_module):
    source = inspect.getsource(opt_module.OptimizationCoordinator._schedule_polling_loop)

    cached_action_call = "await self._execute_cached_current_action_if_changed()"
    status_publish_call = "self.async_set_updated_data(self.get_api_data())"
    optimization_call = 'await self._run_optimization(execution_trigger="poll")'

    assert cached_action_call in source
    assert status_publish_call in source
    assert (
        source.index(cached_action_call)
        < source.index(status_publish_call)
        < source.index(optimization_call)
    )


def test_optimization_publishes_status_after_current_action_execution(opt_module):
    """The status sensor must include the hardware target just applied by a solve."""
    source = inspect.getsource(opt_module.OptimizationCoordinator._run_optimization)

    execute_and_publish_call = "await self._execute_current_action_and_publish("

    assert execute_and_publish_call in source


def test_current_action_execution_failure_still_publishes_new_plan(opt_module):
    """A hardware failure must not hide a successfully computed schedule."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._enabled = True
    coordinator._executor = object()
    coordinator._execute_lock = asyncio.Lock()
    published = []

    async def fail_execution(*args, **kwargs):
        raise RuntimeError("hardware write failed")

    coordinator._execute_optimizer_action = fail_execution
    coordinator.get_api_data = lambda: {"planned_current_power_w": 8347}
    coordinator.async_set_updated_data = published.append
    action = SimpleNamespace(action="charge", power_w=8347)

    with pytest.raises(RuntimeError, match="hardware write failed"):
        asyncio.run(
            coordinator._execute_current_action_and_publish(
                action,
                execution_trigger="poll",
            )
        )

    assert published == [{"planned_current_power_w": 8347}]


@pytest.mark.parametrize(
    "runtime_state",
    [
        "absent",
        "disabled",
        "economic_mode_changed",
        "calibration_drain_cost_neutral",
        "calibration_standard",
        "calibration_profit_max",
        "calibration_profit_max_cost_neutral",
        "overnight_loss",
    ],
)
def test_configured_optimizer_builds_and_publishes_without_solar_runtime(
    opt_module,
    monkeypatch,
    runtime_state,
):
    """A normal entry must reach the solver when optional solar control is off."""

    solar_module = types.ModuleType("power_sync.solar_production")
    solar_calls = []

    def planned_solar(solar, prices, *, enabled, demand_slots=None):
        assert demand_slots is None
        solar_calls.append(enabled)
        return list(solar)

    solar_module.planned_solar = planned_solar
    monkeypatch.setitem(sys.modules, "power_sync.solar_production", solar_module)
    for name in (
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED",
        "CONF_BATTERY_CURTAILMENT_ENABLED",
        "CONF_SIGENERGY_DC_CURTAILMENT_ENABLED",
    ):
        monkeypatch.setattr(sys.modules["power_sync.const"], name, name, raising=False)
    monkeypatch.setattr(
        opt_module,
        "build_manual_control_projection",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        opt_module,
        "derive_solar_forecast_provenance",
        lambda *args, **kwargs: None,
    )

    class Projection:
        expected_w = [0.0, 0.0, 0.0]
        expected_by_loadpoint = {}

        def with_suppressed_expected(self, **kwargs):
            return self

    class Learner:
        def ensure_topology(self, fingerprint):
            return False

        def resolved_parameters(self, **kwargs):
            return object()

        def planned_idle_loss_kw(self, parameters, **kwargs):
            assert kwargs["application_enabled"] is True
            return 0.2 if runtime_state == "overnight_loss" else 0.0

        def allowance_kwh(self, source):
            return 0.0

        def confidence(self, source):
            return 1.0

    class Schedule:
        def __init__(self):
            self.actions = [SimpleNamespace(action="idle")]

    class Result:
        feasible = True
        solver_used = "fake"
        solve_time_s = 0.0
        future_export_protection_floor_slots = []
        solar_curtailment_w = [0.0, 0.0, 0.0]
        reserve_recommendation = {}

        def __init__(self):
            self.schedule = Schedule()
            self.lp_stats = {}

    solve_calls = []

    class Optimizer:
        suppress_reserve_warning = False
        hardware_reserve = 0.2
        efficiency = 1.0
        pre_window_slot = None
        pre_window_soc_target = 0.0
        pre_window_solar_error_margin_kwh = 0.0
        pre_window_solar_learning_confidence = 1.0

        def apply_resolved_parameters(self, parameters):
            pass

        def set_quota_bonus_groups(self, **kwargs):
            pass

        def update_config(self, **kwargs):
            pass

        def optimize(self, *args):
            solve_calls.append(args)
            return Result()

        def reconcile_result_with_schedule(self, result, schedule, **kwargs):
            result.schedule = schedule
            return result

    entered = asyncio.Event()
    release = asyncio.Event()
    observed_planning = []

    async def executor_job(function, *args):
        result = function(*args)
        if runtime_state == "economic_mode_changed":
            observed_planning.append(coordinator._get_planning_status())
            if len(solve_calls) == 1:
                entered.set()
                await release.wait()
        return result

    entry_data = {}
    if runtime_state == "disabled":
        entry_data["solar_production_runtime"] = SimpleNamespace(
            can_project=lambda: False,
        )
    published = []
    errors = []
    monkeypatch.setattr(
        opt_module._LOGGER,
        "error",
        lambda *args, **kwargs: errors.append((args, kwargs)),
    )
    hass = SimpleNamespace(
        data={"power_sync": {"entry-1": entry_data}},
        async_add_executor_job=executor_job,
        async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name),
    )
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.hass = hass
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    coordinator._optimizer = Optimizer()
    coordinator._enabled = True
    coordinator._energy_telemetry_ready = lambda: True
    coordinator._wait_for_deferred_enable_restore = lambda: asyncio.sleep(
        0,
        result=True,
    )
    coordinator._wait_for_restart_force_restore = lambda: asyncio.sleep(
        0,
        result=False,
    )
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._battery_specs_source = "configured"
    coordinator._battery_efficiency_learner = Learner()
    coordinator._battery_efficiency_topology_fingerprint = lambda capacity: "test"
    coordinator._schedule_battery_efficiency_learning_save = lambda: None
    coordinator._ev_integration_enabled = False
    coordinator._config = opt_module.OptimizationConfig(
        horizon_hours=1,
        allow_grid_charge=False,
    )
    coordinator._cost_function = opt_module.CostFunction()
    coordinator._current_schedule = None
    coordinator._solar_forecaster = SimpleNamespace(last_forecast_source=None)
    coordinator._solar_forecast_learner = coordinator._battery_efficiency_learner
    coordinator._force_state_getter = None
    coordinator._planned_ev_load_entity_id = None
    coordinator._warned_dual_ev_overlay = False
    coordinator._actual_cost_today = 0.0
    coordinator._last_zerohero_bonus_prices = []
    coordinator._last_zerohero_bonus_cap_kwh = None
    coordinator._last_zerocharge_bonus_prices = []
    coordinator._last_zerocharge_bonus_cap_kwh = None
    coordinator._last_import_bonus_group_ids = []
    coordinator._last_import_bonus_caps_by_group = {}
    coordinator._last_export_bonus_group_ids = []
    coordinator._last_export_bonus_caps_by_group = {}
    coordinator._last_optimizer_price_valid_slots = None
    coordinator._last_acquisition_reference_import_prices = []
    coordinator._last_priced_import_mask = None
    coordinator._last_grid_charge_blackout_slots = []
    coordinator._grid_charge_blackout_status = {}
    coordinator._charge_by_time_blackout_diagnostic = None
    coordinator._last_update_time = None
    coordinator._last_solar_forecast = None
    coordinator._last_load_forecast = None

    async def projection_async(intervals):
        return Projection()

    async def result_async(result, **kwargs):
        return result

    async def _prices():
        return [0.20, 0.20, 0.20], [0.10, 0.10, 0.10]

    async def _solar():
        return [2000.0, 2000.0, 2000.0]

    async def _load():
        return [500.0, 500.0, 500.0]

    async def _battery():
        return 0.5, 13500.0

    coordinator._get_price_forecast = _prices
    coordinator._get_solar_forecast = _solar
    coordinator._get_load_forecast = _load
    coordinator._get_battery_state = _battery
    coordinator._get_energy_data = lambda: {"battery_level": 50.0}
    coordinator._provider_priced_reference_prices = lambda: [0.20, 0.20, 0.20]
    coordinator._acquisition_reference_prices_for_run = lambda values: values
    coordinator._acquisition_cost_for_run = lambda **kwargs: 0.20
    coordinator._reconcile_battery_provenance = lambda *args, **kwargs: None
    coordinator._observe_battery_efficiency = lambda *args, **kwargs: None
    coordinator._capture_provider_quota_measurements_before_plan = lambda: None
    coordinator._build_price_level_projection = (
        projection_async
    )
    coordinator._get_planned_ev_load_forecast = lambda intervals: [0.0] * intervals
    coordinator._merge_internal_ev_load_components = (
        lambda **kwargs: ([0.0] * kwargs["n_intervals"], [0.0] * kwargs["n_intervals"], [0.0] * kwargs["n_intervals"])
    )
    coordinator._price_level_projection_payload = lambda **kwargs: {}
    coordinator._observe_solar_forecast_accuracy = lambda *args, **kwargs: None
    coordinator._apply_solar_nowcast_derate = lambda solar, soc: solar
    coordinator._solar_error_margin_after_nowcast = lambda **kwargs: (
        kwargs["learned_margin_kwh"],
        0.0,
    )
    coordinator._cost_neutral_settlement_prices = lambda imports, exports: (
        imports,
        exports,
    )
    coordinator._apply_provider_quota_optimizer_inputs = lambda *args: None
    coordinator._battery_export_allowed_slots = lambda count, prices: [True] * count
    coordinator._battery_charge_blocked_slots = lambda count: [False] * count
    coordinator._grid_charge_cap_import_prices = lambda imports: imports
    coordinator._grid_charge_allowed_slots = lambda *args: [False, False, False]
    coordinator._apply_custom_tariff_quota_grid_charge_limit = lambda allowed, *args: allowed
    coordinator._coerce_optional_price = lambda value: value
    coordinator._soc_ratio = lambda value, default: default if value is None else value
    coordinator._reserve_ratio = lambda value, default: default if value is None else value
    coordinator._sync_grid_export_cap_to_optimizer = lambda: None
    coordinator._sync_optimizer_discharge_limits = lambda: None
    origin = datetime(2026, 10, 17, 23, 0, tzinfo=timezone.utc)
    coordinator._price_timestamps = lambda count: [
        origin + timedelta(minutes=5 * index) for index in range(count)
    ]
    coordinator._profit_max_solar_export_slots = lambda *args: [False, False, False]
    coordinator._priority_export_slots_for_run = lambda count, prices: [False] * count
    coordinator._spread_export_prices_for_run = lambda exports: exports
    coordinator._cost_neutral_solve_inputs = lambda **kwargs: (None, {})
    removed_losses = []
    if runtime_state == "overnight_loss":
        # Solar covers the home only in the first slot.
        async def evening_solar():
            return [2000.0, 0.0, 0.0]

        coordinator._get_solar_forecast = evening_solar
        monkeypatch.setattr(
            opt_module,
            "remove_idle_loss_from_result",
            lambda result, loss_kw: removed_losses.append(list(loss_kw)) or result,
        )
    calibration_run = runtime_state.startswith("calibration_")
    with_cost_neutral = runtime_state.endswith("cost_neutral")
    with_profit_max = "profit_max" in runtime_state
    if calibration_run:
        # Controlled Calibration in each battery goal (owner questions
        # 2026-12-02). Cost Neutral's hard earnings cap blocked the drain;
        # Profit Max solar-export holds block battery charging, which in the
        # refill window outranked the soft refill target.
        cost_neutral = sys.modules["power_sync.optimization.cost_neutral"]
        coordinator._config.profit_max_enabled = with_profit_max
        coordinator._config.cost_neutral_enabled = with_cost_neutral
        if with_cost_neutral:
            cost_neutral_plan = cost_neutral.CostNeutralPlan(
                day_ids=["2026-10-18"] * 3,
                earnings_caps_by_day={"2026-10-18": 0.0},
                forecast_import_costs_by_day={"2026-10-18": 0.0},
                fixed_cost_allowances_by_day={"2026-10-18": 0.0},
                current_day="2026-10-18",
            )
            coordinator._cost_neutral_solve_inputs = lambda **kwargs: (
                cost_neutral_plan,
                {"enabled": True, "effective_mode": "cost_neutral", "reason": "planned"},
            )
        if with_profit_max:
            coordinator._profit_max_solar_export_slots = lambda *args: [True] * 3
        drain_ceilings = [0.10, None, None]
        refill_floors = [None, None, 1.0]

        def calibration_targets(**kwargs):
            coordinator._last_controlled_calibration = {
                "phase": "draining", "reserve_override_active": False,
            }
            coordinator._calibration_reserve_override = 0.05
            return drain_ceilings, refill_floors

        coordinator._controlled_calibration_targets = calibration_targets
        # The energy below the normal reserve becomes exportable in this solve.
        coordinator._acquisition_cost_for_run = lambda **kwargs: (
            0.31 if coordinator._acquisition_reserve_ratio() <= 0.05 else 0.20
        )
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_apply_offgrid_overlay = lambda: False
    coordinator._reference_export_bridge_windows = lambda *args: []
    coordinator._merge_export_protection_floors = lambda *args: []
    coordinator._bridge_short_export_gaps = lambda schedule, *args, **kwargs: schedule
    coordinator._annotate_manual_control_schedule = lambda schedule, *args: schedule
    coordinator._restore_bridged_export_gap_provenance = lambda *args: None
    coordinator._set_forecast_bridge_reserve_recommendation = lambda *args: None
    coordinator._adopt_solved_ev_series = lambda *args: None
    coordinator._commit_price_forecast_cache = lambda *args: None
    coordinator._stage_auto_reserve_recommendation = lambda *args: None
    coordinator._apply_external_energy_plan = (
        result_async
    )
    coordinator._set_active_export_reserve_floor_slots = lambda *args: None
    coordinator._record_solar_forecast_availability = lambda *args: None
    coordinator._track_actual_cost = lambda *, force=False: None
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_current_action = lambda: None
    coordinator._executor = None
    coordinator.get_api_data = lambda: {"has_plan": coordinator._current_schedule is not None}
    coordinator.async_set_updated_data = published.append

    run_optimization = inspect.unwrap(
        opt_module.OptimizationCoordinator._run_optimization
    )
    if runtime_state == "economic_mode_changed":
        def update_entry(entry, **changes):
            for key, value in changes.items():
                setattr(entry, key, value)

        hass.config_entries = SimpleNamespace(async_update_entry=update_entry)
        coordinator._load_estimator = None
        dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
        dispatcher.async_dispatcher_send = lambda *args: None
        monkeypatch.setitem(sys.modules, dispatcher.__name__, dispatcher)
        monkeypatch.setattr(sys.modules["power_sync.const"], "CONF_PROFIT_MAX_ENABLED", "profit_max_enabled", raising=False)
        coordinator._last_ev_charge_by_vehicle_w = {"car": [1550.0]}
        coordinator._last_ev_charge_schedule_updated = origin
        coordinator._last_ev_source_by_vehicle_w = {"car": {"grid": [1550.0]}}
        source = ast.parse((COMPONENT_ROOT / "switch.py").read_text())
        profit_switch = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "ProfitMaxModeSwitch")
        turn_on = next(n for n in profit_switch.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_turn_on")
        namespace = {}
        exec(compile(ast.Module(body=[turn_on], type_ignores=[]), "<optimizer switch>", "exec"), namespace)
        switch = SimpleNamespace(_coordinator=coordinator, async_write_ha_state=lambda: None)

        async def change_modes():
            initial = asyncio.create_task(run_optimization(coordinator))
            await asyncio.wait_for(entered.wait(), timeout=1)
            assert observed_planning[0]["state"] == "solving"
            await namespace["async_turn_on"](switch)
            assert coordinator._get_planning_status() == {
                "state": "queued", "mode": "profit_max", "started_at": None,
            }
            pending = coordinator._settings_reoptimize_task
            await asyncio.sleep(0)
            response = await coordinator.set_settings({"cost_neutral_enabled": True})
            assert response["success"]
            assert coordinator._settings_reoptimize_task is pending
            assert coordinator._get_planning_status()["mode"] == "cost_neutral"
            assert coordinator._current_schedule is None
            assert coordinator._last_ev_charge_by_vehicle_w is None
            assert published == []
            release.set()
            assert await initial is False
            await asyncio.wait_for(pending, timeout=1)
            assert coordinator._get_planning_status() is None

        asyncio.run(change_modes())
        assert not errors
        assert len(solve_calls) == 2
        assert observed_planning[-1]["mode"] == "cost_neutral"
        assert observed_planning[-1]["state"] == "solving"
        assert published == [{"has_plan": True}]
        return

    result = asyncio.run(run_optimization(coordinator))
    assert result is True, errors
    assert len(solve_calls) == 1
    if runtime_state == "overnight_loss":
        # The solver plans for the loss; the published home forecast omits it.
        assert solve_calls[0][3] == pytest.approx([0.5, 0.7, 0.7])
        assert coordinator._last_load_forecast == [0.5, 0.5, 0.5]
        assert removed_losses == [[0.0, 0.2, 0.2]]
    if calibration_run:
        args = solve_calls[0]
        status = coordinator._last_controlled_calibration
        assert drain_ceilings in args and refill_floors in args
        assert args[6] == 0.31  # priced against the floor this solve uses
        # Cost Neutral is paused for the drain; the effective goal remains.
        assert not any(isinstance(arg, cost_neutral.CostNeutralPlan) for arg in args)
        assert status.get("cost_neutral_paused", False) is with_cost_neutral
        if with_cost_neutral:
            assert coordinator._cost_neutral_status["reason"] == (
                "paused_for_controlled_calibration"
            )
            assert coordinator._cost_neutral_status["effective_mode"] == (
                "profit_max" if with_profit_max else "standard"
            )
        # Profit Max holds stay outside the refill window, released inside it.
        if with_profit_max:
            # optimize(..., battery_export_allowed, charge_blocked, ...)
            assert args[7] == [True, True, True]
            assert args[8] == [True, False, False]
            assert status["profit_max_holds_released"] == 2
            assert coordinator._last_profit_max_solar_export_slots == [
                True, False, False,
            ]
        else:
            assert args[8] == [False, False, False]
            assert "profit_max_holds_released" not in status
    assert solar_calls == [False]
    assert coordinator._current_schedule is not None
    assert published == [{"has_plan": True}]


def test_flow_power_aemo_price_source_is_provider_gated():
    tree = ast.parse((COMPONENT_ROOT / "__init__.py").read_text())
    assignments = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "use_aemo_pricing" for target in node.targets)
    ]

    assert assignments
    assignment_source = ast.get_source_segment(
        (COMPONENT_ROOT / "__init__.py").read_text(),
        assignments[0],
    )
    assert 'electricity_provider == "flow_power"' in assignment_source
    assert 'flow_power_price_source in ("aemo_sensor", "aemo")' in assignment_source


def test_flow_power_kwatch_price_source_is_provider_gated():
    source = (COMPONENT_ROOT / "__init__.py").read_text()

    assert 'flow_power_price_source == "kwatch"' in source
    assert "FlowPowerKWatchPriceCoordinator" in source
    assert '"flow_power_kwatch_coordinator": flow_power_kwatch_coordinator' in source
    assert "or flow_power_kwatch_coordinator" in source


def test_solar_nowcast_derate_recovers_through_overnight_zero_forecast(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._entry = SimpleNamespace(data={}, options={"solar_nowcast_enabled": True})
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._solar_nowcast_derate = 0.35
    coordinator._last_solar_nowcast_ratio = None
    coordinator._last_logged_solar_nowcast_derate = None
    coordinator._get_energy_data = lambda: {"solar_power": 0}

    # Overnight: forecast is all zeros, so forecast_now_kw stays under the
    # 0.5 kW noise floor for every cycle.
    solar_forecast = [0.0] * 12

    coordinator._apply_solar_nowcast_derate(solar_forecast, soc=0.5)
    # A derate learned before sunset must not freeze through the zero-
    # forecast night — it should recover toward 1.0 each cycle, matching the
    # existing `ratio >= 0.9` recovery step, rather than only resuming once
    # the morning forecast crosses 0.5 kW again.
    assert coordinator._solar_nowcast_derate > 0.35

    for _ in range(20):
        coordinator._apply_solar_nowcast_derate(solar_forecast, soc=0.5)

    assert coordinator._solar_nowcast_derate == pytest.approx(1.0)


def test_solar_nowcast_ignores_explicitly_unavailable_live_telemetry(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._entry = SimpleNamespace(data={}, options={"solar_nowcast_enabled": True})
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._solar_nowcast_derate = 1.0
    coordinator._last_solar_nowcast_ratio = None
    coordinator._last_logged_solar_nowcast_derate = None
    coordinator._get_energy_data = lambda: {
        "solar_power": 0.0,
        "solar_power_valid": False,
    }
    solar_forecast = [8.8] * 12

    adjusted = coordinator._apply_solar_nowcast_derate(
        solar_forecast,
        soc=0.5,
    )

    assert adjusted == solar_forecast
    assert coordinator._solar_nowcast_derate == pytest.approx(1.0)
    assert coordinator._last_solar_nowcast_ratio is None


def test_solar_forecast_learning_observes_raw_provider_forecast(opt_module):
    calls = []

    class _Learner:
        def observe(self, **kwargs):
            calls.append(kwargs)
            return True

    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._solar_forecast_learner = _Learner()
    coordinator._solar_forecaster = SimpleNamespace(last_forecast_source="solcast")
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._last_executed_action = "self_consumption"
    coordinator.entry_id = "entry-1"
    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {"solaredge_curtailment_state": "normal"}}}
    )
    coordinator._get_energy_data = lambda: {
        "solar_power": 3.0,
        "solar_power_valid": True,
        "telemetry_ready": True,
    }
    saves = []
    coordinator._schedule_solar_forecast_learning_save = lambda: saves.append(True)

    coordinator._observe_solar_forecast_accuracy([4.0, 5.0, 6.0], soc=0.5)

    assert len(calls) == 1
    assert calls[0]["source"] == "solcast"
    assert calls[0]["forecast_kw"] == pytest.approx(4.0)
    assert calls[0]["actual_kw"] == pytest.approx(3.0)
    assert calls[0]["valid"] is True
    assert saves == [True]


def test_solar_forecast_learning_does_not_double_count_nowcast_derate(opt_module):
    residual, nowcast = opt_module.OptimizationCoordinator._solar_error_margin_after_nowcast(
        learned_margin_kwh=2.0,
        raw_solar_forecast=[4.0, 4.0, 4.0, 4.0],
        adjusted_solar_forecast=[2.0, 2.0, 4.0, 4.0],
        deadline_slot=4,
        interval_minutes=30,
    )

    assert nowcast == pytest.approx(2.0)
    assert residual == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("soc", "runtime", "energy", "action", "reason"),
    [
        (0.98, {}, {"solar_power": 3.0}, None, "near_full_soc"),
        (
            0.5,
            {"foxess_curtailment_state": "curtailed"},
            {"solar_power": 3.0},
            None,
            "curtailment",
        ),
        (0.5, {}, {"solar_power": 3.0, "telemetry_ready": False}, None, "stale_telemetry"),
        (0.5, {}, {"solar_power": 3.0}, "off_grid", "off_grid"),
    ],
)
def test_solar_forecast_learning_rejects_constrained_or_invalid_samples(
    opt_module,
    soc,
    runtime,
    energy,
    action,
    reason,
):
    calls = []
    learner = SimpleNamespace(observe=lambda **kwargs: calls.append(kwargs) or True)
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._solar_forecast_learner = learner
    coordinator._solar_forecaster = SimpleNamespace(last_forecast_source="volcast")
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._last_executed_action = action
    coordinator.entry_id = "entry-1"
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": runtime}})
    coordinator._get_energy_data = lambda: energy
    coordinator._schedule_solar_forecast_learning_save = lambda: None

    coordinator._observe_solar_forecast_accuracy([4.0, 4.0, 4.0], soc=soc)

    assert calls[0]["valid"] is False
    assert calls[0]["skip_reason"] == reason


def test_solar_nowcast_recovers_through_live_ratio_deadband(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._entry = SimpleNamespace(data={}, options={"solar_nowcast_enabled": True})
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._solar_nowcast_derate = 0.43
    coordinator._last_solar_nowcast_ratio = None
    coordinator._last_logged_solar_nowcast_derate = None
    coordinator._get_energy_data = lambda: {
        "solar_power": 7.76,
        "solar_power_valid": True,
    }
    solar_forecast = [8.8] * 12

    first_adjusted = coordinator._apply_solar_nowcast_derate(
        solar_forecast,
        soc=0.5,
    )

    assert coordinator._last_solar_nowcast_ratio == pytest.approx(7.76 / 8.8)
    assert coordinator._solar_nowcast_derate == pytest.approx(0.51)
    assert first_adjusted[0] == pytest.approx(8.8 * 0.51)

    for _ in range(10):
        coordinator._apply_solar_nowcast_derate(solar_forecast, soc=0.5)

    assert coordinator._solar_nowcast_derate == pytest.approx(
        min(1.0, (7.76 / 8.8) + 0.10)
    )


@pytest.mark.parametrize(
    "data,options",
    [({}, {}), ({}, {"solar_nowcast_enabled": False}),
     ({"solar_nowcast_enabled": True}, {"solar_nowcast_enabled": False}),
     ({}, {"solar_nowcast_enabled": "true"})],
)
def test_solar_nowcast_disabled_keeps_provider_forecast_and_clears_old_factor(
    opt_module, data, options,
):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._entry = SimpleNamespace(data=data, options=options)
    coordinator._solar_nowcast_derate = 0.35
    coordinator._last_solar_nowcast_ratio = 0.25
    coordinator._last_logged_solar_nowcast_derate = 0.35
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    reads = []
    coordinator._get_energy_data = lambda: reads.append(True) or {"solar_power": 2.0}
    forecast = [8.0] * 85

    adjusted = coordinator._apply_solar_nowcast_derate(forecast, soc=0.5)

    assert adjusted == forecast
    assert coordinator._solar_nowcast_derate == 1.0
    assert coordinator._last_solar_nowcast_ratio is None
    assert coordinator._last_logged_solar_nowcast_derate is None
    assert reads == []


@pytest.mark.parametrize("saved_in", ["data", "options"])
def test_solar_nowcast_opt_in_retains_correction_and_disable_resets_it(opt_module, saved_in):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._entry = SimpleNamespace(data={}, options={})
    getattr(coordinator._entry, saved_in)["solar_nowcast_enabled"] = True
    coordinator._solar_nowcast_derate = 1.0
    coordinator._last_solar_nowcast_ratio = None
    coordinator._last_logged_solar_nowcast_derate = None
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator._get_energy_data = lambda: {"solar_power": 2.0}
    forecast = [8.0] * 85

    adjusted = coordinator._apply_solar_nowcast_derate(forecast, soc=0.5)
    assert adjusted[0] == pytest.approx(4.62)
    assert adjusted[36] == pytest.approx(6.31)
    assert adjusted[72] == forecast[72]
    assert forecast == [8.0] * 85

    coordinator._entry.options["solar_nowcast_enabled"] = False
    assert coordinator._apply_solar_nowcast_derate(forecast, soc=0.5) == forecast
    coordinator._entry.options["solar_nowcast_enabled"] = True
    assert coordinator._apply_solar_nowcast_derate(forecast, soc=0.5)[0] == pytest.approx(4.62)


def test_solar_nowcast_without_entry_defaults_off_even_with_empty_forecast(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._solar_nowcast_derate = 0.35
    assert coordinator._apply_solar_nowcast_derate([], soc=0.5) == []
    assert coordinator._solar_nowcast_derate == 1.0


def _optimizer_with_ev_snapshot(opt_module, snapshot, coordinator_data):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._read_custom_energy_data = lambda: None
    coordinator.energy_coordinator = SimpleNamespace(data=coordinator_data)
    coordinator.hass = SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {"observed_ev_load_snapshot": snapshot}
            }
        }
    )
    coordinator._entry = SimpleNamespace(entry_id="entry-1")
    coordinator.battery_system = "tesla"
    return coordinator


def test_optimizer_energy_data_reconciles_direct_same_vehicle_edges(opt_module):
    """Ticket #204: optimizer input follows direct VIN-scoped stop/restart."""
    ev_load = importlib.import_module("power_sync.ev_load")
    observed_at = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    vehicle_key = "vehicle:5yjtest0000000001"

    for cached_power_kw, direct_power_kw, raw_load_kw, expected_home_load_kw in (
        (1.420654, 0.0, 1.395, 1.395),
        (0.0, 2.182647, 3.569, 1.386353),
    ):
        snapshot = ev_load.ObservedEvLoadSnapshot(
            power_kw=cached_power_kw,
            components=(
                ev_load.EvLoadObservation(
                    vehicle_key,
                    "cached_vehicle",
                    cached_power_kw,
                    observed_at,
                    cached_power_kw > 0.05,
                    ev_load.EvMeasurementKind.VEHICLE,
                ),
            ),
            observed_at=observed_at,
            quality=ev_load.EvLoadQuality.COMPLETE,
        )
        coordinator = _optimizer_with_ev_snapshot(
            opt_module,
            snapshot,
            {
                "load_power": expected_home_load_kw,
                "raw_home_load_power": raw_load_kw,
                "ev_power": direct_power_kw,
                "ev_power_fallback_by_physical_key": {
                    vehicle_key: direct_power_kw
                },
                "last_update": observed_at,
            },
        )

        result = coordinator._get_energy_data()

        assert result["observed_ev_power"] == direct_power_kw
        assert result["load_power"] == pytest.approx(expected_home_load_kw)
        assert result["home_load_normalization_quality"] == "complete"


@pytest.mark.parametrize("source", ["fleet", "v1r"])
@pytest.mark.parametrize(
    ("scenario", "expected_home_kw", "expected_quality"),
    [
        ("asleep", 3.0, "complete"),
        ("offline", 3.0, "complete"),
        ("stale_charging", None, "incomplete"),
    ],
)
def test_optimizer_home_load_ignores_asleep_or_offline_restored_charging_car(
    opt_module, source, scenario, expected_home_kw, expected_quality,
):
    """W3RT1E: the optimizer sees the same Home Load as the published sensor.

    Observation shapes match ``_get_ev_load_observations`` for each case
    (pinned in test_ev_vehicle_status.py); a second car is live at 7 kW.
    """
    ev_load = importlib.import_module("power_sync.ev_load")
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    w3rt1e = {
        "asleep": (0.0, now - timedelta(hours=5, minutes=34), False),
        "offline": (None, now, False),
        "stale_charging": (None, now - timedelta(seconds=120), True),
    }[scenario]
    snapshot = ev_load.aggregate_ev_load(
        [
            ev_load.EvLoadObservation(
                "vehicle:5yjtest0000000201", "5YJTEST0000000201", *w3rt1e,
                ev_load.EvMeasurementKind.VEHICLE,
            ),
            ev_load.EvLoadObservation(
                "vehicle:5yjtest0000000001", "5YJTEST0000000001", 7.0, now, True,
                ev_load.EvMeasurementKind.VEHICLE,
            ),
        ],
        at=now,
    )
    # Fleet live_status and the V1R local-gateway fallback publish the same
    # raw-load contract; the optimizer re-normalizes either with the snapshot.
    coordinator_data = {
        "fleet": {"load_power": 3.0, "raw_home_load_power": 10.0, "ev_power": 7.0},
        "v1r": {
            "solar_power": 0.0, "grid_power": 10.0, "battery_power": 0.0,
            "load_power": 3.0, "raw_home_load_power": 10.0, "ev_power": 7.0,
            "home_load_basis": "excludes_ev", "last_update": now,
        },
    }[source]
    coordinator = _optimizer_with_ev_snapshot(opt_module, snapshot, coordinator_data)

    result = coordinator._get_energy_data()

    assert result["load_power"] == expected_home_kw
    assert result["home_load_normalization_quality"] == expected_quality


def test_optimizer_newer_same_vehicle_snapshot_beats_stale_direct_meter(opt_module):
    """Ticket #204: an older direct sample must not be restamped as current."""
    ev_load = importlib.import_module("power_sync.ev_load")
    observed_at = datetime(2026, 5, 3, 8, 29, 55, tzinfo=timezone.utc)
    vehicle_key = "vehicle:5yjtest0000000001"
    snapshot = ev_load.ObservedEvLoadSnapshot(
        power_kw=0.0,
        components=(
            ev_load.EvLoadObservation(
                vehicle_key,
                "current_vehicle",
                0.0,
                observed_at,
                False,
                ev_load.EvMeasurementKind.VEHICLE,
            ),
        ),
        observed_at=observed_at,
        quality=ev_load.EvLoadQuality.COMPLETE,
    )
    coordinator = _optimizer_with_ev_snapshot(
        opt_module,
        snapshot,
        {
            "load_power": 0.0,
            "raw_home_load_power": 6.604,
            "ev_power": 11.0,
            "ev_power_fallback_by_physical_key": {vehicle_key: 11.0},
            "last_update": observed_at - timedelta(seconds=60),
        },
    )

    result = coordinator._get_energy_data()

    assert result["observed_ev_power"] == 0.0
    assert result["load_power"] == pytest.approx(6.604)
    assert result["home_load_normalization_quality"] == "complete"


def test_optimizer_direct_meter_keeps_distinct_missing_ev_incomplete(opt_module):
    """A direct Tesla meter must not make another missing EV solver-safe."""
    ev_load = importlib.import_module("power_sync.ev_load")
    observed_at = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    vehicle_key = "vehicle:5yjtest0000000001"
    snapshot = ev_load.ObservedEvLoadSnapshot(
        power_kw=10.8,
        components=(
            ev_load.EvLoadObservation(
                vehicle_key,
                "cached_vehicle",
                10.8,
                observed_at,
                True,
                ev_load.EvMeasurementKind.VEHICLE,
            ),
        ),
        observed_at=observed_at,
        quality=ev_load.EvLoadQuality.INCOMPLETE,
        unavailable_active_keys=("ocpp:garage:1",),
    )
    coordinator = _optimizer_with_ev_snapshot(
        opt_module,
        snapshot,
        {
            "load_power": None,
            "raw_home_load_power": 19.734,
            "ev_power": 10.8,
            "ev_power_fallback_by_physical_key": {vehicle_key: 10.8},
            "last_update": observed_at,
        },
    )

    result = coordinator._get_energy_data()

    assert result["observed_ev_power"] == 10.8
    assert result["load_power"] is None
    assert result["home_load_normalization_quality"] == "incomplete"


def test_unresolved_amber_forecast_tail_is_not_counted_as_real_forecast(opt_module):
    """Discord #71: carry-forward fill was published as real provider prices.

    A ForecastInterval whose advancedPrice is missing resolves to None, but the
    loop still advanced the "actual forecast length" past it.  _fill_price_gaps
    then back-filled those slots with the last resolved price, so the flat tail
    the display clip exists to remove was kept - and the acquisition reference
    window, documented as "real provider prices without synthetic LP tail
    padding", valued unknown carry-over energy from that padding.
    """
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset, advanced in (
        (0, {"predicted": 20.0, "low": 10.0, "high": 30.0}),
        (30, None),
    ):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                33.0,
                "general",
                advanced_price=advanced,
            )
        )
        forecast.append(_dynamic_price_entry(slot_start, 8.0, "feedIn"))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    # The LP still runs on a full padded horizon.
    assert import_prices == pytest.approx([0.20] * 12)
    # The published window stops at the last slot Amber actually priced.
    assert coordinator._last_display_import_prices == pytest.approx([0.20] * 6)


def test_resolved_amber_forecast_tail_still_counts_as_real_forecast(opt_module):
    """The trim must only drop intervals whose price never resolved."""
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    forecast = []
    for offset, predicted in ((0, 20.0), (30, 40.0)):
        slot_start = start + timedelta(minutes=offset)
        forecast.append(
            _dynamic_price_entry(
                slot_start,
                33.0,
                "general",
                advanced_price={"predicted": predicted, "low": 10.0, "high": 50.0},
            )
        )
        forecast.append(_dynamic_price_entry(slot_start, 8.0, "feedIn"))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
    )

    import_prices, _export_prices = asyncio.run(coordinator._get_price_forecast())

    assert import_prices == pytest.approx([0.20] * 6 + [0.40] * 6)
    assert coordinator._last_display_import_prices == pytest.approx(import_prices)


_T334_AEST = timezone(timedelta(hours=10))
_T334_NOW = datetime(2026, 9, 21, 15, 45, tzinfo=_T334_AEST)


def _amber_forecast_with_gaps(
    opt_module,
    monkeypatch,
    plan: list[float | None],
    omit: tuple[int, ...] = (),
):
    """Build a coordinator whose Amber forecast has priced and unpriced holes.

    Entries are anchored to a patched ``dt_util.now()`` so the production
    timestamped ``_entry_slot_bounds`` path runs rather than the legacy
    no-timestamp append fallback.  ``None`` in ``plan`` is an interval the
    provider returned with no usable ``advancedPrice``; an index in ``omit``
    is an interval the provider did not return at all.
    """
    monkeypatch.setattr(opt_module.dt_util, "now", lambda *args, **kwargs: _T334_NOW)
    forecast = []
    for index, cents in enumerate(plan):
        slot_start = _T334_NOW + timedelta(minutes=30 * index)
        if index not in omit:
            forecast.append(
                _dynamic_price_entry(
                    slot_start,
                    33.0,
                    "general",
                    advanced_price=(
                        {"predicted": cents, "low": cents, "high": cents}
                        if cents is not None
                        else None
                    ),
                )
            )
        forecast.append(_dynamic_price_entry(slot_start, 8.0, "feedIn"))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module,
        "amber",
        forecast,
        horizon_hours=len(plan) * 0.5,
    )
    lp_import_prices, _export = asyncio.run(coordinator._get_price_forecast())
    return coordinator, lp_import_prices


def _median(values: list[float]) -> float:
    return sorted(values)[len(values) // 2]


def test_interior_unpriced_interval_is_excluded_from_acquisition_reference(
    opt_module, monkeypatch
):
    """Discord #334: the trailing trim left interior gap fill contaminating it.

    v2.12.1324 stopped an unpriced interval extending the coverage boundary,
    but a later priced interval still carries that boundary past an interior
    hole.  _fill_price_gaps then copies the preceding price across the hole and
    the copies become indistinguishable from provider data, so they set the
    median that values unknown carry-over energy.  Here 12 copied slots at
    40 c/kWh would move the median from 10 c/kWh to 40 c/kWh.
    """
    coordinator, _lp = _amber_forecast_with_gaps(
        opt_module, monkeypatch, [10, 10, 40, None, None, 10]
    )

    # The chart keeps the contiguous filled series over the real horizon.
    assert len(coordinator._last_display_import_prices) == 36
    assert coordinator._last_display_import_prices[18:30] == pytest.approx([0.40] * 12)

    # The acquisition reference keeps only intervals Amber actually priced.
    reference = coordinator._provider_priced_reference_prices()
    assert reference == pytest.approx([0.10] * 12 + [0.40] * 6 + [0.10] * 6)
    assert _median(reference) == pytest.approx(0.10)


def test_absent_interior_interval_is_excluded_from_acquisition_reference(
    opt_module, monkeypatch
):
    """A hole the provider simply omitted contaminates identically."""
    coordinator, _lp = _amber_forecast_with_gaps(
        opt_module, monkeypatch, [10, 10, 40, None, None, 10], omit=(3, 4)
    )

    assert coordinator._last_display_import_prices[18:30] == pytest.approx([0.40] * 12)
    reference = coordinator._provider_priced_reference_prices()
    assert reference == pytest.approx([0.10] * 12 + [0.40] * 6 + [0.10] * 6)
    assert _median(reference) == pytest.approx(0.10)


def test_leading_unpriced_interval_is_excluded_from_acquisition_reference(
    opt_module, monkeypatch
):
    """_fill_price_gaps back-fills a leading hole from a *later* price."""
    coordinator, _lp = _amber_forecast_with_gaps(
        opt_module, monkeypatch, [None, 40, 10, 10, 10, 10]
    )

    assert coordinator._last_display_import_prices[:6] == pytest.approx([0.40] * 6)
    reference = coordinator._provider_priced_reference_prices()
    assert reference == pytest.approx([0.40] * 6 + [0.10] * 24)


def test_fully_priced_forecast_keeps_every_slot_in_acquisition_reference(
    opt_module, monkeypatch
):
    """The mask must not drop anything when the provider priced every slot."""
    coordinator, _lp = _amber_forecast_with_gaps(
        opt_module, monkeypatch, [10, 10, 40, 40, 10, 10]
    )

    reference = coordinator._provider_priced_reference_prices()
    assert reference == pytest.approx(coordinator._last_display_import_prices)
    assert all(coordinator._last_priced_import_mask)


def test_unpriced_trailing_tail_reference_is_unchanged_by_the_mask(
    opt_module, monkeypatch
):
    """The v2.12.1324 trailing trim keeps working; the mask adds nothing there."""
    coordinator, _lp = _amber_forecast_with_gaps(
        opt_module, monkeypatch, [10, 10, 40, None, None, None]
    )

    assert coordinator._last_display_import_prices == pytest.approx(
        [0.10] * 12 + [0.40] * 6
    )
    assert coordinator._provider_priced_reference_prices() == pytest.approx(
        coordinator._last_display_import_prices
    )
    assert coordinator._last_optimizer_price_valid_slots == (
        [True] * 18 + [False] * 18
    )


def test_stale_priced_mask_cannot_filter_a_later_display_series(opt_module):
    """A mask that does not describe the current series is ignored."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._last_display_import_prices = [0.10, 0.20, 0.30]
    coordinator._last_priced_import_mask = [True, False]

    assert coordinator._provider_priced_reference_prices() == pytest.approx(
        [0.10, 0.20, 0.30]
    )


def test_all_unpriced_mask_falls_back_to_the_display_series(opt_module):
    """An empty sample is not usable evidence about acquisition cost."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._last_display_import_prices = [0.10, 0.20]
    coordinator._last_priced_import_mask = [False, False]

    assert coordinator._provider_priced_reference_prices() == pytest.approx(
        [0.10, 0.20]
    )


def test_gap_filled_prices_do_not_reach_the_acquisition_cost(
    opt_module, monkeypatch
):
    """Discord #334: close the payload -> acquisition-cost seam.

    The trailing-trim tests assert only the published forecast length, and the
    acquisition-median test in tests/test_battery_export_allowed_slots.py
    pre-seeds a clean reference.  Neither joins a provider payload containing
    unpriced intervals to the resulting acquisition cost, which is the property
    the export floor actually consumes.
    """
    coordinator, lp_import_prices = _amber_forecast_with_gaps(
        opt_module, monkeypatch, [10, 10, 40, None, None, 10]
    )
    coordinator._full_day_battery_energy_summary = lambda: None
    coordinator._last_acquisition_reference_import_prices = (
        coordinator._provider_priced_reference_prices()
    )

    cost = coordinator._acquisition_cost_for_run(
        import_prices=coordinator._acquisition_reference_prices_for_run(
            lp_import_prices
        ),
        current_soc=0.8,
        capacity_wh=20000.0,
    )

    diagnostics = coordinator._last_acquisition_cost_diagnostics
    assert diagnostics["source"] == "median_reference_fallback"
    assert diagnostics["reference_price_slots"] == 24
    # 0.40 was the contaminated median; only Amber-priced slots count now.
    assert cost == pytest.approx(0.10)


def test_solve_captures_the_acquisition_reference_through_the_priced_mask(
    opt_module,
):
    """The solve must use the filtered helper, not the raw display series."""
    source = inspect.getsource(
        opt_module.OptimizationCoordinator._run_optimization
    )
    assert "_provider_priced_reference_prices()" in source
    # and the stale-mask clear that makes the capture safe across solves
    assert "self._last_priced_import_mask = None" in source


@pytest.mark.parametrize("profit_max", [False, True])
def test_amber_confidence_weights_source_intervals_before_overlays_and_gap_fill(opt_module, monkeypatch, profit_max):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    current = [
        _dynamic_price_entry(now, 30, "general", interval_type="CurrentInterval", advanced_price={"predicted": 30}),
        _dynamic_price_entry(now, 1000, "feedIn", interval_type="CurrentInterval", advanced_price={"predicted": -1000}),
    ]
    forecast = []
    for hours, cents in [(0.5, 5), (1.0, 5), (2.0, 2400)]:
        ts = now + timedelta(hours=hours)
        forecast += [_dynamic_price_entry(ts, 30, "general", advanced_price={"predicted": 30}),
                     _dynamic_price_entry(ts, cents, "feedIn", advanced_price={"predicted": -cents})]
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", forecast, current, horizon_hours=4)
    coordinator._config.amber_forecast_confidence_enabled = True
    coordinator._config.profit_max_enabled = profit_max
    before_boost = []
    coordinator._apply_export_boost = lambda exports, imports, *, objective_export_prices: (before_boost.extend(objective_export_prices) or [p + 2 for p in objective_export_prices], [])
    coordinator._apply_confidence_decay = lambda imports, exports, **kwargs: ([p * 0.5 for p in imports], [p * 0.5 for p in exports])
    imports, exports = asyncio.run(coordinator._get_price_forecast())
    expected = 0.15 + (24 - 0.15) * 2 ** (-2 / 1.5)
    assert before_boost[:6] == [10.0] * 6
    assert before_boost[24:] == pytest.approx([expected] * 24)
    assert exports[24:] == pytest.approx([expected + 2] * 24)
    assert imports == pytest.approx([0.15] * 48)
    assert coordinator._last_display_export_prices[24:30] == [24] * 6
    assert coordinator._last_settlement_export_prices[24:] == [24] * 24
    assert coordinator._last_optimizer_price_valid_slots[18:24] == [False] * 6
    assert coordinator._pending_amber_forecast_confidence["used"] is True
    coordinator._commit_price_forecast_cache(imports, exports)
    accepted = dict(coordinator._last_amber_forecast_confidence)
    coordinator._pending_amber_forecast_confidence = {"used": False}
    assert coordinator._last_amber_forecast_confidence == accepted


def test_confidence_weighted_boost_keeps_signed_settlement_eligibility(opt_module, monkeypatch):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", [])
    coordinator._entry.options.update({
        "export_boost_enabled": True,
        "export_price_offset": 5.0,
        "export_boost_start": "08:00",
        "export_boost_end": "09:00",
        "export_boost_threshold": 15.0,
    })
    settlement = [-0.01, 0.24]
    weighted = [0.0, 0.12]
    values, allowed = opt_module.OptimizationCoordinator._apply_export_boost(
        coordinator, settlement, [0.30, 0.30], objective_export_prices=weighted,
    )
    # A forecast discounted below the threshold remains eligible by its real
    # rate, but receives the boost on its weighted valuation. A negative rate
    # remains ineligible even though the objective is clamped to zero.
    assert allowed == [False, True]
    assert values == pytest.approx([0.0, 0.17])
    assert settlement == [-0.01, 0.24]
    assert weighted == [0.0, 0.12]


def test_amber_confidence_off_is_identical_to_absent_option_and_other_providers(opt_module, monkeypatch):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    forecast = []
    for hours, cents in [(0, 5), (0.5, 5), (1, 2400)]:
        forecast += [_dynamic_price_entry(now + timedelta(hours=hours), 30, "general", advanced_price={"predicted": 30}),
                     _dynamic_price_entry(now + timedelta(hours=hours), cents, "feedIn", advanced_price={"predicted": -cents})]
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", forecast, horizon_hours=2)
    coordinator._apply_confidence_decay = lambda imports, exports, **kw: (imports, [p * 0.7 for p in exports])
    absent = asyncio.run(coordinator._get_price_forecast())
    coordinator._config.amber_forecast_confidence_enabled = False
    assert asyncio.run(coordinator._get_price_forecast()) == absent
    coordinator._entry.options["electricity_provider"] = "localvolts"
    other_off = asyncio.run(coordinator._get_price_forecast())
    coordinator._config.amber_forecast_confidence_enabled = True
    assert asyncio.run(coordinator._get_price_forecast()) == other_off
    assert coordinator._pending_amber_forecast_confidence["reason"] == "provider_not_amber"


def test_amber_confidence_missing_metadata_uses_legacy_decay(opt_module, monkeypatch):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    forecast = [_dynamic_price_entry(now, 30, "general", advanced_price={"predicted": 30}),
                _dynamic_price_entry(now, 2400, "feedIn", advanced_price={"predicted": -2400})]
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", forecast)
    coordinator._config.amber_forecast_confidence_enabled = True
    coordinator._apply_confidence_decay = lambda imports, exports, **kw: (imports, [p * 0.5 for p in exports])
    _, exports = asyncio.run(coordinator._get_price_forecast())
    assert exports == [12] * 12
    assert coordinator._pending_amber_forecast_confidence["used"] is False


@pytest.mark.parametrize("forecast_type,price", [("low", 12.0), ("predicted", 24.0), ("high", 30.0)])
def test_amber_confidence_retains_selected_forecast_source(opt_module, monkeypatch, forecast_type, price):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    forecast = []
    for hours, values in [(0, {"low": -5, "predicted": -5, "high": -5}),
                          (0.5, {"low": -5, "predicted": -5, "high": -5}),
                          (2, {"low": -1200, "predicted": -2400, "high": -3000})]:
        ts = now + timedelta(hours=hours)
        forecast += [_dynamic_price_entry(ts, 30, "general", advanced_price={"low": 30, "predicted": 30, "high": 30}),
                     _dynamic_price_entry(ts, 5, "feedIn", advanced_price=values)]
    coordinator = _coordinator_with_dynamic_price_provider(opt_module, "amber", forecast, amber_forecast_type=forecast_type, horizon_hours=3)
    coordinator._config.amber_forecast_confidence_enabled = True
    _, exports = asyncio.run(coordinator._get_price_forecast())
    assert exports[24:30] == pytest.approx([0.15 + (price - 0.15) * 2 ** (-2 / 1.5)] * 6)
    assert coordinator._last_display_export_prices[24:30] == [price] * 6


def test_amber_confidence_settings_persist_true_false_and_replan_without_changing_goals(opt_module, monkeypatch):
    dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
    signals = []
    dispatcher.async_dispatcher_send = lambda *args: signals.append(args[1:])
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.dispatcher", dispatcher)
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    def persist(target, data=None, options=None):
        if data is not None:
            target.data = data
        if options is not None:
            target.options = options
    hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_update_entry=persist))
    coordinator = opt_module.OptimizationCoordinator(hass=hass, entry_id="entry-1", battery_system="tesla", battery_controller=SimpleNamespace(), entry=entry)
    coordinator._enabled = True
    coordinator._config.profit_max_enabled = True
    scheduled = []
    coordinator._schedule_settings_reoptimization = lambda: scheduled.append(True)
    coordinator.get_api_data = lambda: {"amber_forecast_confidence_enabled": coordinator.amber_forecast_confidence_enabled}
    coordinator.async_set_updated_data = lambda data: None
    assert coordinator.amber_forecast_confidence_enabled is False
    for value in (True, False):
        result = asyncio.run(coordinator.set_settings({"amber_forecast_confidence_enabled": value}))
        assert result["success"] is True
        assert entry.data["amber_forecast_confidence_enabled"] is value
        assert entry.options["amber_forecast_confidence_enabled"] is value
        assert coordinator.amber_forecast_confidence_enabled is value
        assert coordinator._config.profit_max_enabled is True
    assert len(scheduled) == 2
    assert signals == [("power_sync_entry-1_amber_forecast_confidence", True), ("power_sync_entry-1_amber_forecast_confidence", False)]
    assert coordinator.set_amber_forecast_confidence_enabled(False) is False
    before = dict(entry.options)
    result = asyncio.run(coordinator.set_settings({"amber_forecast_confidence_enabled": "false"}))
    assert result["success"] is False
    assert entry.options == before


@pytest.mark.parametrize('future', [True, False])
def test_historical_mode_honours_only_a_future_explicit_external_zero(opt_module, future):
    start = '2026-05-03T08:35:00+00:00' if future else '2026-05-03T07:00:00+00:00'
    end = '2026-05-03T08:45:00+00:00' if future else '2026-05-03T07:30:00+00:00'
    coordinator = _planned_ev_load_coordinator(opt_module, [_State('sensor.planned_ev_load', '1',
        attributes={'planned_load': [{'start': start, 'end': end, 'power_kw': 0}]})])
    coordinator._use_historical_ev_data = True
    forecast = coordinator._get_planned_ev_load_forecast(6)
    assert forecast == ([0.0] * 6 if future else None)


def test_history_alone_does_not_subtract_ev_without_replacement(opt_module):
    coordinator = opt_module.OptimizationCoordinator(
        hass=SimpleNamespace(), entry_id="entry-1", battery_system="sungrow",
        battery_controller=SimpleNamespace(), entry=SimpleNamespace(data={}, options={
            "optimization_ev_integration": False, "optimization_use_historical_ev_data": True,
            "generic_charger_power_entity": "sensor.ev_power"}))
    assert coordinator._ev_load_subtraction_entities() == []


@pytest.mark.parametrize("invalid_row", [None, {"perKwh": 0.0, "price_available": False}])
def test_epex_missing_current_import_cannot_borrow_a_future_free_rate(opt_module, invalid_row):
    coordinator = _coordinator_with_epex_provider(opt_module, [])
    data = coordinator.price_coordinator.data
    current, current_export = data["current"]
    future = {**current, "perKwh": 0.0, "type": "ForecastInterval", "valid_from": "2026-05-03T08:45:00+00:00"}
    data["current"] = [current_export]
    if invalid_row:
        data["current"].append({**current, **invalid_row})
    data["forecast"] = [future]
    assert asyncio.run(coordinator._get_price_forecast()) is None


def test_epex_selected_import_sensor_remains_available_with_missing_native_rate(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module, [_State("sensor.actual_import_price", "31.5", unit="ct/kWh")],
    )
    data = coordinator.price_coordinator.data
    data["current"] = [row for row in data["current"] if row["channelType"] == "feedIn"]
    imports, exports = asyncio.run(coordinator._get_price_forecast())
    assert imports == pytest.approx([0.315] * 12)
    assert exports == pytest.approx([0.08] * 12)


def test_epex_priced_mask_excludes_invalid_zero_and_preserves_genuine_zero(opt_module):
    coordinator = _coordinator_with_epex_provider(opt_module, [])
    data = coordinator.price_coordinator.data
    real, export = data["current"]
    def start(minute):
        return f"2026-05-03T08:{minute}:00+00:00"
    real.update(valid_from=start(30), valid_to=start(35))
    data["forecast"] = [
        {**real, "valid_from": start(35), "valid_to": start(40), "perKwh": 0.0, "price_available": False},
        {**real, "valid_from": start(40), "valid_to": start(45), "perKwh": 0.0},
    ]
    assert coordinator._dynamic_import_price_dollar(data["forecast"][0], "epex") is None
    assert coordinator._dynamic_import_price_dollar(data["forecast"][1], "epex") == 0.0
    for invalid in (None, "unavailable", True, float("nan"), float("inf")):
        assert coordinator._dynamic_import_price_dollar({"perKwh": invalid}, "epex") is None
    asyncio.run(coordinator._get_price_forecast())
    assert coordinator._last_priced_import_mask[:3] == [True, False, True]
    assert coordinator._last_optimizer_price_valid_slots[:3] == [True, False, True]
    assert coordinator._provider_priced_reference_prices() == [0.24, 0.0]


@pytest.mark.parametrize("rates", [
    {"price_values": {"2026-05-03T08:50:00+00:00": 0, "2026-05-03T08:55:00+00:00": 25}},
    {"2026-05-03T08:31:00+00:00": 0, "2026-05-03T08:36:00+00:00": 25},
    {"price_values": [None, 0, 25]},
    {"price_values": {"2026-05-03T08:25:00+00:00": 0, "2026-05-03T08:30:00+00:00": "unavailable",
                      "2026-05-03T08:35:00+00:00": 0}},
])
@pytest.mark.parametrize("native_current", [False, True])
def test_epex_selected_series_without_a_current_rate_cannot_authorize_import(opt_module, rates, native_current):
    coordinator = _coordinator_with_epex_provider(
        opt_module, [_State("sensor.actual_import_price", "0", unit="ct/kWh", attributes=rates)],
    )
    data = coordinator.price_coordinator.data
    if not native_current:
        data["current"] = [row for row in data["current"] if row["channelType"] == "feedIn"]
    assert asyncio.run(coordinator._get_price_forecast()) is None


def test_epex_native_export_display_uses_its_own_coverage_with_custom_import(opt_module):
    coordinator = _coordinator_with_epex_provider(
        opt_module, [_State("sensor.actual_import_price", "31.5", unit="ct/kWh")],
    )
    data = coordinator.price_coordinator.data
    feed = next(row for row in data["current"] if row["channelType"] == "feedIn")
    data["current"] = [{**feed, "valid_to": "2026-05-03T08:45:00+00:00"}]
    imports, exports = asyncio.run(coordinator._get_price_forecast())
    assert imports == pytest.approx([0.315] * 12)
    assert exports == pytest.approx([0.08] * 12)
    assert coordinator._last_display_export_prices == pytest.approx([0.08] * 3)


def test_epex_missing_raw_export_is_not_displayed_as_a_measured_zero(opt_module):
    coordinator = _coordinator_with_epex_provider(opt_module, [], export_source="raw_wholesale")
    data = coordinator.price_coordinator.data
    raw_export = next(row for row in data["current"] if row["channelType"] == "feedIn")
    raw_export.update(perKwh=0, price_available=False)
    imports, exports = asyncio.run(coordinator._get_price_forecast())
    assert imports and exports == [0] * 12
    assert coordinator._last_display_export_prices == []


def _t191_import_cents(slot_30: int) -> float:
    """Daily shape: 41c evening, 29c overnight, 43c morning, 10c midday."""
    hour = (22.5 + slot_30 / 2) % 24  # forecast starts at 22:30 local
    if 6 <= hour < 9:
        return 43.0
    if 9 <= hour < 16:
        return 10.0
    if 16 <= hour < 24:
        return 42.7
    return 29.0


@pytest.mark.parametrize("provider", ["amber", "octopus"])
def test_price_tail_past_forecast_repeats_previous_day(opt_module, monkeypatch, provider):
    """Ticket #191: unpublished hours must not all inherit the final peak price."""
    now = datetime(2026, 11, 26, 12, 20, tzinfo=timezone.utc)
    start = now.replace(minute=0)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    current = [
        _dynamic_price_entry(start, _t191_import_cents(0), "general", interval_type="CurrentInterval",
                             advanced_price={"predicted": _t191_import_cents(0)}),
        _dynamic_price_entry(start, 12.0, "feedIn", interval_type="CurrentInterval",
                             advanced_price={"predicted": -12.0}),
    ]
    forecast = list(current)
    for k in range(1, 49):  # 24.5 h of half-hour prices, ending on the evening peak
        slot_start = start + timedelta(minutes=30 * k)
        cents = _t191_import_cents(k)
        feed_in = 13.5 if cents > 40 else 5.0
        forecast.append(_dynamic_price_entry(slot_start, cents, "general", advanced_price={"predicted": cents}))
        forecast.append(_dynamic_price_entry(slot_start, feed_in, "feedIn", advanced_price={"predicted": -feed_in}))
    coordinator = _coordinator_with_dynamic_price_provider(
        opt_module, provider, forecast, current=current, horizon_hours=48,
    )
    imports, exports = asyncio.run(coordinator._get_price_forecast())

    assert len(imports) == len(exports) == 576
    valid = coordinator._last_optimizer_price_valid_slots
    real = sum(valid)
    assert 288 <= real < 576
    assert valid == [True] * real + [False] * (576 - real)
    # Every unpublished slot is the price from exactly one day earlier.
    for index in range(real, 576):
        assert imports[index] == pytest.approx(imports[index - 288])
        assert exports[index] == pytest.approx(exports[index - 288])
    tail = imports[real:]
    assert min(tail) == pytest.approx(0.10)
    assert max(tail) == pytest.approx(0.43)
    # The chart and settlement arrays keep only the real prices / same tail.
    assert len(coordinator._last_display_import_prices) == real
    assert coordinator._last_settlement_import_prices == pytest.approx(imports)


def test_price_tail_daily_fill_keeps_carry_for_short_forecasts(opt_module):
    fill = opt_module.OptimizationCoordinator._fill_price_gaps_daily_tail
    short = [0.3] * 100 + [None] * 476
    assert fill(short, 288) == pytest.approx([0.3] * 576)
    day = [0.1] * 144 + [0.4] * 150 + [None] * 282
    filled = fill(day, 288)
    assert filled[:294] == pytest.approx(day[:294])
    assert filled[294:] == pytest.approx(filled[6:288])
    assert fill([None] * 10, 288) == []


def test_amber_spike_labels_align_to_schedule_for_the_explainer(opt_module):
    """Amber's own spike/potential labels reach the plan explanation per slot."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._config = SimpleNamespace(interval_minutes=30)
    coordinator._electricity_provider = lambda: "amber"
    coordinator._entry = SimpleNamespace(options={"amber_forecast_type": "high"}, data={})
    coordinator.price_coordinator = SimpleNamespace(data={
        "current": [],
        "forecast": [
            {"channelType": "general", "spikeStatus": "potential",
             "startTime": "2026-12-04T08:00:00Z", "endTime": "2026-12-04T08:30:00Z"},
            {"channelType": "general", "spikeStatus": "none", "descriptor": "spike",
             "startTime": "2026-12-04T08:30:00Z", "endTime": "2026-12-04T09:00:00Z"},
            {"channelType": "feedIn", "spikeStatus": "spike",
             "startTime": "2026-12-04T08:30:00Z", "endTime": "2026-12-04T09:00:00Z"},
            {"channelType": "general", "spikeStatus": "none",
             "startTime": "2026-12-04T09:00:00Z", "endTime": "2026-12-04T09:30:00Z"},
        ],
    })
    timestamps = [
        "2026-12-04T18:00:00+10:00",
        "2026-12-04T18:30:00+10:00",
        "2026-12-04T19:00:00+10:00",
    ]
    labels = coordinator._amber_spike_labels(timestamps)
    assert labels == {
        "import": ["potential", "spike", None],
        "export": [None, "spike", None],
        "band": "high",
    }
    coordinator._electricity_provider = lambda: "octopus"
    assert coordinator._amber_spike_labels(timestamps) is None


@pytest.mark.parametrize(
    ("hour_utc", "month", "day", "hours"),
    [
        (7, 12, 6, 16),  # 08:00 CET: rest of today only
        (12, 12, 6, 11),  # 13:00 CET: tomorrow not assumed published yet
        (13, 12, 6, 34),  # 14:00 CET: through the end of tomorrow
        (13, 3, 28, 33),  # 14:00 CET; tomorrow is a 23-hour day
    ],
)
def test_day_ahead_firm_steps_follow_market_publication_ticket_477(
    opt_module, hour_utc, month, day, hours
):
    start = datetime(2026, month, day, hour_utc, tzinfo=timezone.utc)
    steps = opt_module.OptimizationCoordinator._day_ahead_firm_steps(start, 5)
    assert steps == hours * 12


@pytest.mark.parametrize("profit_max", [False, True])
def test_epex_published_evening_peak_is_not_decayed_ticket_477(
    opt_module, monkeypatch, profit_max
):
    """Seen at 05:00 CET, today's 18:00 peak is already a published price."""
    now = datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda *a, **k: now)
    values = {
        (now + timedelta(hours=h)).isoformat(): 50.0 if h in (13, 25) else 20.0
        for h in range(30)
    }
    coordinator = _coordinator_with_epex_provider(
        opt_module,
        [_State("sensor.actual_import_price", "20", unit="ct/kWh",
                attributes={"price_values": values})],
    )
    coordinator._config = opt_module.OptimizationConfig(horizon_hours=30)
    coordinator._config.profit_max_enabled = profit_max
    # The shared fixture stubs the decay; exercise the real one.
    coordinator.__dict__.pop("_apply_confidence_decay", None)

    imports, _ = asyncio.run(coordinator._get_price_forecast())

    assert imports[13 * 12] == pytest.approx(0.50)
    # Tomorrow's prices are not published at 05:00, so a prediction still decays.
    assert 0.20 < imports[25 * 12] < 0.50
