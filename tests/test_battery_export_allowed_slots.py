"""Regression tests for provider-scoped battery export permissions."""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import sys
import time
import types
from unittest import mock
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from test_goodwe_ems_load_following import battery_hold_module, direct_hold_controller, goodwe_module


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"

_SENTINEL = object()


def _registered_electricity_providers() -> list[str]:
    tree = ast.parse((COMPONENT_ROOT / "const.py").read_text())
    assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "ELECTRICITY_PROVIDERS"
            for target in node.targets
        )
    )
    providers = ast.literal_eval(assignment.value)
    return [*providers, "future_tariff"]

_STUB_MODULE_NAMES = (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.event",
    "homeassistant.helpers.storage",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.coordinator",
    "power_sync.const",
    "power_sync.optimization",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.coordinator",
    "power_sync.optimization.ev_coordinator",
    "power_sync.optimization.executor",
    "power_sync.optimization.export_policy",
    "power_sync.optimization.external_energy_resource",
    "power_sync.optimization.load_estimator",
    "power_sync.optimization.schedule_reader",
    "power_sync.optimization.solar_export",
)


def _install_ha_stubs() -> None:
    ha_root = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_exceptions = types.ModuleType("homeassistant.exceptions")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
    ha_event = types.ModuleType("homeassistant.helpers.event")
    ha_storage = types.ModuleType("homeassistant.helpers.storage")
    ha_update = types.ModuleType("homeassistant.helpers.update_coordinator")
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
    ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
    ha_storage.Store = _Store
    ha_update.DataUpdateCoordinator = _DataUpdateCoordinator
    ha_dispatcher.async_dispatcher_send = lambda *args, **kwargs: None
    ha_event.async_track_point_in_utc_time = (
        lambda hass, callback, when: getattr(hass, "scheduled", []).append((callback, when)) or (lambda: None)
    )
    ha_dt.now = lambda *args, **kwargs: datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    ha_dt.utcnow = lambda *args, **kwargs: datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    ha_dt.as_local = lambda value: value.astimezone(timezone.utc)
    ha_dt.UTC = timezone.utc
    ha_helpers.storage = ha_storage
    ha_helpers.dispatcher = ha_dispatcher
    ha_helpers.event = ha_event
    ha_helpers.update_coordinator = ha_update
    ha_util.dt = ha_dt
    ha_root.helpers = ha_helpers
    ha_root.util = ha_util

    sys.modules["homeassistant"] = ha_root
    sys.modules["homeassistant.core"] = ha_core
    sys.modules["homeassistant.exceptions"] = ha_exceptions
    sys.modules["homeassistant.helpers"] = ha_helpers
    sys.modules["homeassistant.helpers.dispatcher"] = ha_dispatcher
    sys.modules["homeassistant.helpers.event"] = ha_event
    sys.modules["homeassistant.helpers.storage"] = ha_storage
    sys.modules["homeassistant.helpers.update_coordinator"] = ha_update
    sys.modules["homeassistant.util"] = ha_util
    sys.modules["homeassistant.util.dt"] = ha_dt


def _install_power_sync_stubs() -> None:
    ps_module = types.ModuleType("power_sync")
    ps_module.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = ps_module

    coordinator_module = types.ModuleType("power_sync.coordinator")
    coordinator_module.normalize_custom_power_kw = lambda value: value
    sys.modules["power_sync.coordinator"] = coordinator_module

    optimization_module = types.ModuleType("power_sync.optimization")
    optimization_module.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync.optimization"] = optimization_module

    const_module = types.ModuleType("power_sync.const")
    const_module.DOMAIN = "power_sync"
    const_module.CONF_SOLAR_NOWCAST_ENABLED = "solar_nowcast_enabled"
    const_module.DEFAULT_SOLAR_NOWCAST_ENABLED = False
    const_module.TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS = 30
    const_module.CONF_POWERWALL_LOCAL_PAIRED = "powerwall_local_paired"
    const_module.CONF_ELECTRICITY_PROVIDER = "electricity_provider"
    const_module.CONF_DISPLAY_CURRENCY = "display_currency"
    const_module.DISPLAY_CURRENCIES = {"AUD", "EUR", "GBP", "NZD", "SEK"}
    const_module.DISPLAY_CURRENCY_AUTOMATIC = "automatic"
    const_module.CONF_MONITORING_MODE = "monitoring_mode"
    const_module.CONF_FLOW_POWER_STATE = "flow_power_state"
    const_module.CONF_FLOW_POWER_EXPORT_RATE = "flow_power_export_rate"
    const_module.CONF_FLOW_POWER_HAPPY_HOUR_END = "flow_power_happy_hour_end"
    const_module.DEFAULT_FLOW_POWER_HAPPY_HOUR_END = "19:30"
    const_module.resolve_flow_power_happy_hour_end = lambda value=None: (
        value if value in {"19:30", "21:30"} else "19:30"
    )
    const_module.CONF_FP_TWAP_OVERRIDE = "fp_twap_override"
    const_module.AGL_BATTERY_REWARDS_START_HOUR = 17
    const_module.AGL_BATTERY_REWARDS_END_HOUR = 21
    const_module.CONF_HARDWARE_BACKUP_RESERVE = "hardware_backup_reserve"
    const_module.CONF_OPTIMIZATION_ENABLED = "optimization_enabled"
    const_module.CONF_OPTIMIZATION_COST_FUNCTION = "optimization_cost_function"
    const_module.CONF_OPTIMIZATION_BACKUP_RESERVE = "optimization_backup_reserve"
    const_module.CONF_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"
    const_module.CONF_OPTIMIZATION_MANUAL_RESERVE = "optimization_manual_reserve"
    const_module.CONF_OPTIMIZATION_EV_INTEGRATION = "optimization_ev_integration"
    const_module.CONF_GENERIC_CHARGER_POWER_ENTITY = "generic_charger_power_entity"
    const_module.CONF_COVAU_PLAN_SNAPSHOT = "covau_plan_snapshot"
    const_module.CONF_COVAU_IMPORT_ENERGY_ENTITY = "covau_import_energy_entity"
    const_module.CONF_COVAU_EXPORT_ENERGY_ENTITY = "covau_export_energy_entity"
    const_module.CONF_OPTIMIZATION_HORIZON = "optimization_horizon"
    const_module.CONF_OPTIMIZATION_BATTERY_CAPACITY_WH = "battery_capacity_wh"
    const_module.CONF_OPTIMIZATION_ALLOW_GRID_CHARGE = "allow_grid_charge"
    const_module.CONF_OPTIMIZATION_BLOCK_BATTERY_EXPORT = "optimization_block_battery_export"
    const_module.CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED = "optimization_spread_export_enabled"
    const_module.CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED = "optimization_spread_import_enabled"
    const_module.CONF_OPTIMIZATION_DISABLE_IDLE = "optimization_disable_idle"
    const_module.NO_IDLE_MODE_PROVIDERS = frozenset({
        "flow_power",
        "globird",
        "covau",
        "aemo_vpp",
        "other",
        "tou_only",
        "nz",
    })
    const_module.supports_no_idle_mode_provider = (
        lambda provider: str(provider or "") in const_module.NO_IDLE_MODE_PROVIDERS
    )
    const_module.CONF_OPTIMIZATION_MAX_CHARGE_W = "max_charge_w"
    const_module.CONF_OPTIMIZATION_MAX_DISCHARGE_W = "max_discharge_w"
    const_module.CONF_OPTIMIZATION_MAX_GRID_IMPORT_W = "max_grid_import_w"
    const_module.CONF_OPTIMIZATION_MAX_GRID_EXPORT_W = "optimization_max_grid_export_w"
    const_module.CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE = "optimization_max_grid_charge_price"
    const_module.CONF_OPTIMIZATION_MIN_EXPORT_PRICE = "optimization_min_export_price"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_WH = "optimization_backup_energy_wh"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W = "optimization_backup_energy_max_power_w"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_START = "optimization_backup_energy_start"
    const_module.CONF_OPTIMIZATION_BACKUP_ENERGY_END = "optimization_backup_energy_end"
    const_module.DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE = 0.0
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH = 0
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W = 3600
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START = "18:00"
    const_module.DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END = "06:00"
    const_module.normalize_grid_charge_blackout_windows = lambda value: list(value or [])
    const_module.CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP = "optimization_grid_charge_soc_cap"
    const_module.CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS = "optimization_grid_charge_blackout_windows"
    const_module.CONF_CURTAILMENT_EXPORT_THRESHOLD_CENTS = "curtailment_export_threshold_cents"
    const_module.DEFAULT_CURTAILMENT_EXPORT_THRESHOLD_CENTS = 1.0
    const_module.CONF_BATTERY_CURTAILMENT_ENABLED = "battery_curtailment_enabled"
    const_module.CONF_BATTERY_SYSTEM = "battery_system"
    const_module.CONF_ALPHAESS_DC_CURTAILMENT_ENABLED = "alphaess_dc_curtailment_enabled"
    const_module.CONF_SIGENERGY_DC_CURTAILMENT_ENABLED = "sigenergy_dc_curtailment_enabled"
    const_module.CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED = "solaredge_dc_curtailment_enabled"
    const_module.CONF_SIGENERGY_EXPORT_LIMIT_KW = "sigenergy_export_limit_kw"
    const_module.CONF_ALPHAESS_EXPORT_LIMIT_KW = "alphaess_export_limit_kw"
    const_module.CONF_CHARGE_BY_TIME_ENABLED = "charge_by_time_enabled"
    const_module.CONF_CHARGE_BY_TIME_TARGET_TIME = "charge_by_time_target_time"
    const_module.CONF_CHARGE_BY_TIME_TARGET_SOC = "charge_by_time_target_soc"
    const_module.CONF_PROFIT_MAX_TARGET_TIME = "profit_max_target_time"
    const_module.CONF_PROFIT_MAX_TARGET_SOC = "profit_max_target_soc"
    const_module.CONF_PROFIT_MAX_ENABLED = "profit_max_enabled"
    const_module.CONF_DAILY_SUPPLY_CHARGE = "daily_supply_charge"
    const_module.CONF_MONTHLY_SUPPLY_CHARGE = "monthly_supply_charge"
    const_module.DEFAULT_CHARGE_BY_TIME_TARGET_TIME = "17:15"
    const_module.DEFAULT_CHARGE_BY_TIME_TARGET_SOC = 1.0
    const_module.DEFAULT_PROFIT_MAX_TARGET_TIME = "17:15"
    const_module.DEFAULT_PROFIT_MAX_TARGET_SOC = 1.0
    const_module.DEFAULT_OPTIMIZATION_INTERVAL = 5
    const_module.BATTERY_SYSTEM_ALPHAESS = "alphaess"
    const_module.BATTERY_SYSTEM_SIGENERGY = "sigenergy"
    const_module.BATTERY_SYSTEM_SUNGROW = "sungrow"
    const_module.BATTERY_SYSTEM_FOXESS = "foxess"
    const_module.BATTERY_SYSTEM_GOODWE = "goodwe"
    const_module.BATTERY_SYSTEM_ESY_SUNHOME = "esy_sunhome"
    const_module.BATTERY_SYSTEM_SOLAX = "solax"
    const_module.BATTERY_SYSTEM_SAJ_H2 = "saj_h2"
    const_module.BATTERY_SYSTEM_FRONIUS_RESERVA = "fronius_reserva"
    const_module.BATTERY_SYSTEM_NEOVOLT = "neovolt"
    const_module.BATTERY_SYSTEM_SOLAREDGE = "solaredge"
    const_module.BATTERY_SYSTEM_ANKER_SOLIX = "anker_solix"
    const_module.BATTERY_SYSTEM_CUSTOM = "custom"
    const_module.BATTERY_CAPACITY_DEFAULTS = {"tesla": 13500}
    const_module.BATTERY_POWER_DEFAULTS = {"tesla": 5000}
    const_module.FLOW_POWER_BENCHMARK = 1.7
    const_module.FLOW_POWER_EXPORT_RATES = {"NSW1": 0.45}
    const_module.FLOW_POWER_GST = 1.1
    const_module.FLOW_POWER_MARKET_AVG = 8.0
    const_module.CONF_EXPORT_BOOST_ENABLED = "export_boost_enabled"
    const_module.CONF_EXPORT_PRICE_OFFSET = "export_price_offset"
    const_module.CONF_EXPORT_MIN_PRICE = "export_min_price"
    const_module.CONF_EXPORT_BOOST_START = "export_boost_start"
    const_module.CONF_EXPORT_BOOST_END = "export_boost_end"
    const_module.CONF_EXPORT_BOOST_THRESHOLD = "export_boost_threshold"
    const_module.DEFAULT_EXPORT_BOOST_START = "17:00"
    const_module.DEFAULT_EXPORT_BOOST_END = "21:00"
    const_module.DEFAULT_EXPORT_BOOST_THRESHOLD = 0.0
    const_module.CONF_CHIP_MODE_ENABLED = "chip_mode_enabled"
    const_module.CONF_CHIP_MODE_START = "chip_mode_start"
    const_module.CONF_CHIP_MODE_END = "chip_mode_end"
    const_module.CONF_CHIP_MODE_THRESHOLD = "chip_mode_threshold"
    const_module.DEFAULT_CHIP_MODE_START = "22:00"
    const_module.DEFAULT_CHIP_MODE_END = "06:00"
    const_module.DEFAULT_CHIP_MODE_THRESHOLD = 30.0
    const_module.DISCHARGE_DURATIONS = [5, 10, 15, 30, 45, 60, 75, 90, 105, 120, 135, 150, 165, 180, 195, 210, 225, 240]
    const_module.TARGET_EXPORT_POWER_BATTERY_SYSTEMS = {
        "goodwe", "sigenergy", "sungrow", "foxess",
        "alphaess", "solax", "saj_h2", "fronius_reserva", "neovolt",
    }
    const_module.TARGET_CHARGE_POWER_BATTERY_SYSTEMS = {
        "goodwe", "sigenergy", "sungrow", "foxess",
        "alphaess", "solax", "fronius_reserva", "neovolt",
    }
    sys.modules["power_sync.const"] = const_module

    battery_module = types.ModuleType("power_sync.optimization.battery_optimizer")
    battery_module.RTE_ECONOMIC_HOLD_REASON = "rte_economic_hold"
    battery_module.ACTION_THRESHOLD_W = 100.0
    battery_module.FUTURE_HOME_USE_HOLD_REASON = "future_home_use_hold"
    battery_module.EV_GRID_BATTERY_HOLD_REASON = "ev_grid_battery_hold"
    battery_module.BatteryOptimizer = type("BatteryOptimizer", (), {})
    battery_module.OptimizerResult = type("OptimizerResult", (), {})
    sys.modules["power_sync.optimization.battery_optimizer"] = battery_module

    schedule_module = types.ModuleType("power_sync.optimization.schedule_reader")

    @dataclass
    class _ScheduleAction:
        timestamp: datetime
        action: str
        power_w: float
        soc: float | None = None
        battery_charge_w: float = 0.0
        battery_discharge_w: float = 0.0
        ev_charge_w: float = 0.0
        grid_import_target_w: float | None = None

    @dataclass
    class _OptimizationSchedule:
        actions: list
        predicted_cost: float
        predicted_savings: float
        last_updated: datetime | None = None

    schedule_module.ScheduleAction = _ScheduleAction
    schedule_module.OptimizationSchedule = _OptimizationSchedule
    sys.modules["power_sync.optimization.schedule_reader"] = schedule_module

    executor_module = types.ModuleType("power_sync.optimization.executor")
    executor_module.ScheduleExecutor = type("ScheduleExecutor", (), {})
    executor_module.ExecutionStatus = type("ExecutionStatus", (), {})
    executor_module.BatteryAction = type("BatteryAction", (), {})
    sys.modules["power_sync.optimization.executor"] = executor_module

    load_module = types.ModuleType("power_sync.optimization.load_estimator")
    load_module.LoadEstimator = type("LoadEstimator", (), {})
    load_module.SolcastForecaster = type("SolcastForecaster", (), {})
    sys.modules["power_sync.optimization.load_estimator"] = load_module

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


def _coordinator(
    opt_module,
    provider: str,
    profit_max: bool = False,
    charge_by_time: bool = False,
    **options,
):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._battery_specs_source_by_field = {}
    coordinator.battery_system = "tesla"
    base_options = {"electricity_provider": provider}
    base_options.update(options)
    coordinator._entry = SimpleNamespace(options=base_options, data={})
    coordinator.battery_system = "tesla"
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=5,
        horizon_hours=24,
        profit_max_enabled=profit_max,
        charge_by_time_enabled=charge_by_time,
        charge_by_time_target_time=base_options.get(
            "charge_by_time_target_time",
            base_options.get("profit_max_target_time", "17:15"),
        ),
        charge_by_time_target_soc=base_options.get(
            "charge_by_time_target_soc",
            base_options.get("profit_max_target_soc", 1.0),
        ),
    )
    coordinator._saving_session_coordinator = None
    coordinator._last_export_boost_allowed_slots = []
    coordinator._last_price_timestamps = None
    coordinator._last_zerohero_bonus_cap_kwh = None
    coordinator._last_zerohero_bonus_prices = None
    coordinator._last_zerocharge_bonus_cap_kwh = None
    coordinator._last_zerocharge_bonus_prices = None
    coordinator._covau_ledger = None
    coordinator._covau_snapshot_cache = None
    coordinator._covau_snapshot_hash = None
    coordinator._last_covau_config_warning = None
    coordinator._pending_covau_settlement = {"import": 0.0, "export": 0.0}
    coordinator._actual_zerohero_import_kwh_today = 0.0
    coordinator._actual_zerohero_export_kwh_today = 0.0
    coordinator._actual_zerohero_bonus_export_kwh_today = 0.0
    coordinator._actual_zerohero_base_export_earnings_today = 0.0
    coordinator._actual_zerohero_bonus_export_earnings_today = 0.0
    coordinator._actual_zerohero_credit_value_today = 0.0
    coordinator._actual_zerocharge_import_kwh_today = 0.0
    coordinator._actual_zerocharge_credit_value_today = 0.0
    coordinator._pre_idle_backup_reserve = None
    coordinator._idle_hold_reserve = None
    coordinator._optimizer = None
    coordinator.energy_coordinator = None
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._tariff_schedule = None
    coordinator._last_solar_forecast = None
    coordinator._last_load_forecast = None
    return coordinator


def _sigenergy_profit_max_coordinator(opt_module, *, export_limit_kw=5.0):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.battery_system = "sigenergy"
    coordinator._entry = SimpleNamespace(
        options={"monitoring_mode": False}, data={}
    )
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=60,
        horizon_hours=4,
        battery_capacity_wh=10000,
        max_charge_w=5000,
        max_grid_import_w=10000,
        allow_grid_charge=True,
        profit_max_enabled=True,
    )
    coordinator._optimizer = SimpleNamespace(
        efficiency=0.92,
        pre_window_slot=None,
    )
    coordinator.energy_coordinator = None
    coordinator._solar_export_hold = SimpleNamespace(
        capability=lambda: {
            "supported": export_limit_kw is not None,
            "reason": "supported" if export_limit_kw is not None else "unknown",
            "adapter": "sigenergy.modbus.charge_limit.v1",
            "export_limit_kw": export_limit_kw,
        }
    )
    return coordinator


def test_profit_max_solar_export_requires_cheaper_reachable_recharge(opt_module):
    coordinator = _sigenergy_profit_max_coordinator(opt_module)

    slots = coordinator._profit_max_solar_export_slots(
        import_prices=[0.40, 0.40, 0.00, 0.40],
        export_prices=[0.50, 0.20, 0.05, 0.20],
        solar=[5.0, 0.0, 0.0, 0.0],
        load=[1.0, 1.0, 1.0, 1.0],
        current_soc=0.5,
        hard_charge_blocks=[False] * 4,
        grid_charge_allowed=[True] * 4,
    )

    assert slots == [True, False, False, False]


def test_profit_max_solar_export_reports_current_slot_funding_for_reported_variant(
    opt_module,
):
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.interval_minutes = 5
    coordinator._solar_export_hold = SimpleNamespace(
        capability=lambda: {
            "supported": True,
            "reason": "supported",
            "adapter": "fronius_reserva.entity.block_charging.v1",
            "export_limit_kw": 5.0,
        }
    )

    slots = coordinator._profit_max_solar_export_slots(
        import_prices=[0.1836, 0.1836],
        export_prices=[0.0837, 0.03],
        solar=[1.10, 1.10],
        load=[0.18, 0.18],
        current_soc=0.599,
        hard_charge_blocks=[False, False],
        grid_charge_allowed=[False, False],
    )

    assert slots == [True, False]
    status = coordinator._solar_export_capability_status
    assert status["selected_slots"] == 1
    assert status["current_slot"]["selected"] is True
    assert status["current_slot"]["reason"] == "selected"
    assert status["current_slot"]["solar_surplus_kw"] == pytest.approx(0.92)
    assert status["current_slot"]["eligible_replenishment_kwh"] > 0

    slots = coordinator._profit_max_solar_export_slots(
        import_prices=[0.1836, 0.1836],
        export_prices=[0.0837, 0.03],
        solar=[1.10, 0.18],
        load=[0.18, 0.18],
        current_soc=0.599,
        hard_charge_blocks=[False, False],
        grid_charge_allowed=[False, False],
    )

    assert slots == [False, False]
    status = coordinator._solar_export_capability_status
    assert status["current_slot"]["selected"] is False
    assert (
        status["current_slot"]["reason"]
        == "insufficient_cheaper_replenishment"
    )
    assert status["current_slot"]["eligible_replenishment_kwh"] == 0
    assert status["rejection_counts"] == {
        "insufficient_cheaper_replenishment": 1
    }


def test_profit_max_live_surplus_anchors_current_slot_load(opt_module):
    """Ticket 191: forecast load hid a live surplus during an Amber spike."""
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._config.interval_minutes = 5
    coordinator.energy_coordinator = object()
    coordinator._get_energy_data = lambda: {
        "solar_power": 2.0,
        "load_power": 0.6,
    }
    solar = [1.71, 5.0, 5.0]
    load = [1.98, 1.0, 1.0]
    kwargs = dict(
        import_prices=[28.98, 0.30, 0.30],
        export_prices=[26.09, 0.04, 0.04],
        current_soc=0.20,
        hard_charge_blocks=[False] * 3,
        grid_charge_allowed=[True] * 3,
    )

    # The forecast alone shows a deficit, so no hold is possible.
    slots = coordinator._profit_max_solar_export_slots(
        solar=solar, load=load, **kwargs
    )
    assert slots[0] is False

    anchored = coordinator._anchor_current_load_to_live_surplus(solar, load)
    assert anchored[0] == pytest.approx(0.31)
    assert anchored[1:] == load[1:]
    assert load[0] == 1.98  # caller's list is not mutated

    slots = coordinator._profit_max_solar_export_slots(
        solar=solar, load=anchored, **kwargs
    )
    assert slots[0] is True
    status = coordinator._solar_export_capability_status
    assert status["current_slot"]["reason"] == "selected"
    assert status["current_slot"]["solar_surplus_kw"] == pytest.approx(1.4)


def test_profit_max_live_surplus_anchor_only_lowers_load(opt_module):
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    load = [1.0, 1.0]

    # No live telemetry: unchanged.
    assert coordinator._anchor_current_load_to_live_surplus([3.0, 3.0], load) is load

    coordinator.energy_coordinator = object()
    # Live shows less surplus than the forecast: never raise load.
    coordinator._get_energy_data = lambda: {"solar_power": 1.0, "load_power": 3.0}
    assert coordinator._anchor_current_load_to_live_surplus([3.0, 3.0], load) is load
    # Within the 0.1 kW deadband: unchanged.
    coordinator._get_energy_data = lambda: {"solar_power": 3.0, "load_power": 0.95}
    assert coordinator._anchor_current_load_to_live_surplus([3.0, 3.0], load) is load
    # Live surplus above forecast solar is capped at the forecast solar.
    coordinator._get_energy_data = lambda: {"solar_power": 6.0, "load_power": 0.2}
    assert coordinator._anchor_current_load_to_live_surplus([3.0, 3.0], load) == [
        0.0,
        1.0,
    ]
    # A fixed EV overlay in the forecast is kept: only house load is anchored.
    coordinator._fixed_ev_load_forecast_w = [7000.0, 0.0]
    coordinator._get_energy_data = lambda: {"solar_power": 3.0, "load_power": 1.0}
    assert coordinator._anchor_current_load_to_live_surplus(
        [3.0, 3.0], [9.0, 1.0]
    ) == [pytest.approx(8.0), 1.0]
    coordinator._fixed_ev_load_forecast_w = None
    # Gross site load (car included) is ignored; house-only load_power wins.
    coordinator._fixed_ev_load_forecast_w = [3000.0, 0.0]
    coordinator._get_energy_data = lambda: {
        "solar_power": 10.0,
        "load_power": 1.0,
        "site_load_power": 4.0,
    }
    assert coordinator._anchor_current_load_to_live_surplus(
        [10.0, 3.0], [11.0, 1.0]
    ) == [pytest.approx(4.0), 1.0]
    coordinator._fixed_ev_load_forecast_w = None
    # Unreadable telemetry: unchanged.
    coordinator._get_energy_data = lambda: {"solar_power": None, "load_power": 0.2}
    assert coordinator._anchor_current_load_to_live_surplus([3.0, 3.0], load) is load


def test_profit_max_solar_export_fails_closed_without_capability(opt_module):
    coordinator = _sigenergy_profit_max_coordinator(
        opt_module, export_limit_kw=None
    )

    slots = coordinator._profit_max_solar_export_slots(
        [0.40, 0.05],
        [0.50, 0.05],
        [5.0, 0.0],
        [1.0, 1.0],
        0.5,
        [False, False],
        [True, True],
    )

    assert slots == [False, False]


@pytest.mark.parametrize("fallback", [False, True])
def test_battery_price_floor_preserves_solar_export_and_home_supply(
    opt_module, monkeypatch, fallback
):
    """#368: sell 9c solar, refill at 3c, never sell battery below 30c."""
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator.battery_system = "fronius_reserva"
    coordinator._entry.options["electricity_provider"] = "amber"
    coordinator._saving_session_coordinator = None
    coordinator._config.min_export_price = 0.30
    coordinator._config.allow_grid_charge = False
    coordinator._solar_export_hold.capability = lambda: {
        "supported": True,
        "reason": "supported",
        "adapter": "fronius_reserva.entity.block_charging.v1",
        "export_limit_kw": 5.0,
    }
    prices = [0.09, 0.03, 0.03, 0.03]
    solar = [2.0, 5.0, 0.0, 0.0]
    load = [1.0] * 4
    allowed = coordinator._battery_export_allowed_slots(4, prices)
    held = coordinator._profit_max_solar_export_slots(
        [0.40] * 4, prices, solar, load, 0.5, [False] * 4, [False] * 4
    )
    assert allowed == [False] * 4
    assert held == [True, False, False, False]
    monkeypatch.delitem(sys.modules, "power_sync.optimization.battery_optimizer")
    monkeypatch.delitem(sys.modules, "power_sync.optimization.schedule_reader")
    optimizer_module = importlib.import_module("power_sync.optimization.battery_optimizer")
    if fallback:
        monkeypatch.setattr(optimizer_module, "HIGHS_AVAILABLE", False)
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        max_grid_export_w=5000, efficiency=0.92, backup_reserve=0.2,
        interval_minutes=60, horizon_hours=4,
    )
    result = optimizer.optimize(
        import_prices=[0.40] * 4, export_prices=prices,
        solar_forecast=solar, load_forecast=load, current_soc=0.5,
        allow_battery_export=allowed, allow_grid_charge=False,
        block_battery_charge=held, profit_max_solar_export_slots=held,
    )
    assert result.feasible
    assert result.solver_used == ("greedy" if fallback else "highs")
    assert result.schedule.actions[0].action == "solar_export"
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(0, abs=0.1)
    assert result.grid_export_w[0] == pytest.approx(1000, abs=0.1)
    assert result.schedule.actions[1].battery_charge_w > 0
    assert max(result.schedule.battery_export_w) <= 0.1
    assert result.schedule.actions[2].battery_discharge_w > 0


@pytest.mark.parametrize("deadline", [False, True])
def test_battery_floor_solar_hold_releases_when_repayment_is_unavailable(
    opt_module, deadline
):
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._config.min_export_price = 0.30
    coordinator._config.allow_grid_charge = False
    coordinator._config.charge_by_time_enabled = deadline
    coordinator._optimizer.pre_window_slot = 1 if deadline else None
    held = coordinator._profit_max_solar_export_slots(
        [0.40] * 3, [0.09, 0.03, 0.03],
        [2.0, 5.0 if deadline else 0.0, 0.0], [1.0] * 3,
        0.5, [False] * 3, [False] * 3,
    )
    assert held == [False] * 3
    assert coordinator._solar_export_capability_status["current_slot"]["reason"] == (
        "insufficient_cheaper_replenishment"
    )


def test_charge_by_time_requires_repayment_before_deadline(opt_module):
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._config.charge_by_time_enabled = True
    coordinator._optimizer.pre_window_slot = 2

    slots = coordinator._profit_max_solar_export_slots(
        import_prices=[0.40, 0.40, 0.05],
        export_prices=[0.50, 0.20, 0.05],
        solar=[5.0, 0.0, 0.0],
        load=[1.0, 1.0, 1.0],
        current_soc=0.5,
        hard_charge_blocks=[False] * 3,
        grid_charge_allowed=[False, False, True],
    )

    assert slots == [False, False, False]


def test_provider_charge_block_is_never_relabeled_as_profit_max(opt_module):
    coordinator = _sigenergy_profit_max_coordinator(opt_module)

    slots = coordinator._profit_max_solar_export_slots(
        [0.40, 0.00],
        [0.50, 0.00],
        [5.0, 0.0],
        [1.0, 1.0],
        0.5,
        [True, False],
        [False, True],
    )

    assert slots == [False, False]


def test_initial_optimization_task_handle_clears_after_startup_pass(opt_module):
    async def _run():
        coordinator = _coordinator(opt_module, "globird")
        coordinator.hass = SimpleNamespace(is_running=True)
        coordinator._enabled = True
        coordinator._initial_opt_task = asyncio.current_task()
        calls = []

        async def _run_optimization():
            calls.append(True)

        coordinator._run_optimization = _run_optimization

        await coordinator._run_initial_optimization_after_startup_delay()

        assert calls == [True]
        assert coordinator._initial_opt_task is None

    asyncio.run(_run())


def test_tesla_force_charge_yields_to_live_solar(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.battery_system = "tesla"
    coordinator._last_import_prices = [0.12]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 3.8,
            "load_power": 0.7,
            "battery_power": 0.0,
            "grid_power": 0.0,
            "battery_level": 46.0,
        }
    )

    assert coordinator._tesla_force_charge_should_yield_to_live_solar() is True


def test_tesla_force_charge_allowed_during_free_import(opt_module):
    coordinator = _coordinator(opt_module, "globird")
    coordinator.battery_system = "tesla"
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 3.8,
            "load_power": 0.7,
            "battery_power": 0.0,
            "grid_power": 0.0,
            "battery_level": 46.0,
        }
    )

    assert coordinator._tesla_force_charge_should_yield_to_live_solar() is False


def test_tesla_force_charge_allowed_when_action_slot_is_free(opt_module):
    coordinator = _coordinator(opt_module, "globird")
    coordinator.battery_system = "tesla"
    start = datetime(2026, 6, 29, 10, 50, tzinfo=timezone(timedelta(hours=10)))
    coordinator._last_display_import_prices = [0.55, 0.55, 0.0]
    coordinator._last_price_timestamps = [
        start,
        start + timedelta(minutes=5),
        start + timedelta(minutes=10),
    ]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 6.3,
            "load_power": 2.7,
            "battery_power": -3.6,
            "grid_power": 0.0,
            "battery_level": 14.0,
        }
    )

    action = SimpleNamespace(
        action="charge",
        timestamp=start + timedelta(minutes=10),
    )

    assert coordinator._tesla_force_charge_should_yield_to_live_solar() is True
    assert coordinator._tesla_force_charge_should_yield_to_live_solar(action) is False


def test_forecast_data_exposes_battery_discharge_split_for_lp_chart(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator._solar_nowcast_derate = 1.0
    coordinator._last_solar_nowcast_ratio = None
    coordinator._last_solar_forecast = []
    coordinator._last_load_forecast = []
    coordinator._last_planned_ev_load_forecast_w = None
    coordinator._last_display_import_prices = []
    coordinator._last_import_prices = []
    coordinator._last_display_export_prices = []
    coordinator._last_export_prices = []
    start = datetime(2026, 7, 12, 17, 30, tzinfo=timezone(timedelta(hours=10)))
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="export",
            power_w=5500,
            soc=0.80,
            battery_discharge_w=7500,
        )
    ]

    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        battery_consume_w=[2000],
        battery_export_w=[5500],
    )

    data = coordinator.get_forecast_data()

    assert data["battery_discharge_forecast"] == [7.5]
    assert data["battery_home_consumption_forecast"] == [2.0]
    assert data["battery_export_forecast"] == [5.5]


def test_tesla_force_charge_does_not_yield_when_solar_misses_charge_target(
    opt_module,
    monkeypatch,
):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.battery_system = "tesla"
    coordinator._config.battery_capacity_wh = 13500
    start = datetime(2026, 7, 9, 13, 50, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda: start + timedelta(minutes=1),
    )
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=idx * 5),
            action="charge",
            power_w=10000,
            soc=soc,
            battery_charge_w=10000,
        )
        for idx, soc in enumerate(
            (0.58, 0.61, 0.65, 0.70, 0.75, 0.80, 0.86, 0.93)
        )
    ]
    actions.append(
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=40),
            action="self_consumption",
            power_w=0,
            soc=0.93,
        )
    )
    coordinator._current_schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 5.9,
            "load_power": 0.4,
            "battery_power": -3.5,
            "grid_power": 0.0,
            "battery_level": 54.0,
        }
    )

    assert (
        coordinator._tesla_force_charge_should_yield_to_live_solar(actions[0])
        is False
    )


def test_tesla_force_charge_yields_when_solar_can_reach_charge_target(
    opt_module,
    monkeypatch,
):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.battery_system = "tesla"
    coordinator._config.battery_capacity_wh = 13500
    start = datetime(2026, 7, 9, 13, 50, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda: start + timedelta(minutes=1),
    )
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=idx * 5),
            action="charge",
            power_w=5000,
            soc=soc,
            battery_charge_w=5000,
        )
        for idx, soc in enumerate((0.56, 0.58, 0.60, 0.62, 0.64, 0.66))
    ]
    actions.append(
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=30),
            action="self_consumption",
            power_w=0,
            soc=0.66,
        )
    )
    coordinator._current_schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 5.9,
            "load_power": 0.4,
            "battery_power": -3.5,
            "grid_power": 0.0,
            "battery_level": 54.0,
        }
    )

    assert (
        coordinator._tesla_force_charge_should_yield_to_live_solar(actions[0])
        is True
    )


def test_tesla_force_charge_allowed_without_live_solar(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.battery_system = "tesla"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 0.0,
            "battery_level": 46.0,
        }
    )

    assert coordinator._tesla_force_charge_should_yield_to_live_solar() is False


def test_tesla_force_charge_allowed_when_site_load_absorbs_live_solar(opt_module):
    coordinator = _coordinator(opt_module, "globird")
    coordinator.battery_system = "tesla"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 3.1,
            "load_power": 11.8,
            "battery_power": 8.7,
            "grid_power": 0.0,
            "battery_level": 24.0,
        }
    )

    assert coordinator._tesla_force_charge_should_yield_to_live_solar() is False


class _FakeMinSocCoordinator:
    def __init__(self) -> None:
        self.min_soc_calls = []

    def set_min_soc_pct(self, min_soc_pct: float) -> None:
        self.min_soc_calls.append(min_soc_pct)


class _FakeTeslaBattery:
    def __init__(self, reserve: int) -> None:
        self.reserve = reserve

    async def get_backup_reserve(self) -> int:
        return self.reserve


def test_update_config_propagates_backup_reserve_to_software_floor(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    energy = _FakeMinSocCoordinator()
    coordinator.energy_coordinator = energy

    coordinator.update_config(backup_reserve=0.35)

    assert energy.min_soc_calls == [35]


def test_update_config_forces_fixed_five_minute_interval(opt_module):
    coordinator = _coordinator(opt_module, "amber")

    coordinator.update_config(interval_minutes=30)

    assert coordinator._config.interval_minutes == 5


def test_update_config_propagates_horizon_hours_to_optimizer(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **kwargs: update_calls.append(kwargs),
        max_grid_export_w=None,
        terminal_weight=0,
    )

    coordinator.update_config(horizon_hours=12)

    assert coordinator._config.horizon_hours == 12
    assert update_calls[-1]["horizon_hours"] == 12


def test_startup_restore_target_prefers_newer_legacy_controls_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        hardware_backup_reserve=0.2,
        _user_backup_reserve=45,
        optimization_backup_reserve=30,
    )

    assert coordinator._configured_startup_backup_reserve() == (
        45,
        "persisted user backup reserve",
    )


def test_startup_restore_target_prefers_legacy_controls_reserve_during_migration(
    opt_module,
):
    coordinator = _coordinator(
        opt_module,
        "amber",
        hardware_backup_reserve=0.45,
        _user_backup_reserve=45,
        optimization_backup_reserve=30,
    )
    coordinator._entry.data = {"hardware_backup_reserve": 0.2}

    assert coordinator._configured_startup_backup_reserve() == (
        45,
        "persisted user backup reserve",
    )


def test_startup_restore_target_uses_optimizer_floor_when_no_user_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=20,
    )

    assert coordinator._configured_startup_backup_reserve() == (
        20,
        "optimizer floor config",
    )


def test_startup_restore_target_does_not_treat_live_idle_reserve_as_persisted(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator._config.backup_reserve = 0.20

    assert coordinator._configured_startup_backup_reserve() == (
        20,
        "optimizer floor",
    )


def test_tesla_startup_ignores_polluted_zero_user_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        _user_backup_reserve=0,
        optimization_backup_reserve=60,
    )
    coordinator.battery_system = "tesla"

    assert coordinator._configured_startup_backup_reserve() == (
        60,
        "optimizer floor config",
    )


def test_tesla_startup_replaces_stale_persisted_reserve_with_lower_live_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        _user_backup_reserve=52,
    )
    coordinator.battery_system = "tesla"
    coordinator.entry_id = "entry-1"
    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    assert asyncio.run(
        coordinator._resolve_startup_backup_reserve(
            _FakeTeslaBattery(30),
            52,
            "persisted user backup reserve",
        )
    ) == (30, "live Tesla backup reserve")
    assert coordinator._entry.options["_user_backup_reserve"] == 30
    assert updates[-1]["options"]["_user_backup_reserve"] == 30


def test_tesla_startup_does_not_replace_persisted_reserve_with_live_zero(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        _user_backup_reserve=30,
    )
    coordinator.battery_system = "tesla"

    assert asyncio.run(
        coordinator._resolve_startup_backup_reserve(
            _FakeTeslaBattery(0),
            30,
            "persisted user backup reserve",
        )
    ) == (30, "persisted user backup reserve")


def test_tesla_startup_keeps_persisted_reserve_when_live_reserve_is_higher(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        _user_backup_reserve=30,
    )
    coordinator.battery_system = "tesla"

    assert asyncio.run(
        coordinator._resolve_startup_backup_reserve(
            _FakeTeslaBattery(80),
            30,
            "persisted user backup reserve",
        )
    ) == (30, "persisted user backup reserve")


def test_set_settings_persists_hardware_reserve_to_data_and_options(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        hardware_backup_reserve=0.45,
        _user_backup_reserve=52,
    )
    coordinator.entry_id = "entry-1"
    coordinator._startup_backup_reserve = 45
    coordinator._optimizer = SimpleNamespace(update_hardware_reserve=lambda reserve: None)

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"hardware_backup_reserve": 20}))

    assert result["success"] is True
    assert coordinator._startup_backup_reserve == 20
    assert coordinator._entry.data["hardware_backup_reserve"] == 0.2
    assert coordinator._entry.options["hardware_backup_reserve"] == 0.2
    assert "_user_backup_reserve" not in coordinator._entry.options
    assert updates[-1]["data"]["hardware_backup_reserve"] == 0.2
    assert updates[-1]["options"]["hardware_backup_reserve"] == 0.2
    assert "_user_backup_reserve" not in updates[-1]["options"]


def test_set_settings_reset_battery_specs_re_detects_without_zeroing_model(
    opt_module,
):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.entry_id = "entry-1"
    coordinator._entry.data = {
        "battery_capacity_wh": 13500,
        "max_charge_w": 5000,
        "max_discharge_w": 5000,
    }
    coordinator._entry.options = dict(coordinator._entry.data)
    coordinator._battery_specs_source = "manual"
    coordinator._enabled = False
    detected = []
    defaults_seen = []
    optimizer_updates = []

    async def _auto_detect_battery_specs():
        detected.append(True)
        defaults_seen.append(
            (
                coordinator._config.battery_capacity_wh,
                coordinator._config.max_charge_w,
                coordinator._config.max_discharge_w,
            )
        )
        coordinator._config.battery_capacity_wh = 16000
        coordinator._config.max_charge_w = 6000
        coordinator._config.max_discharge_w = 5500
        coordinator._battery_specs_source = "auto"

    coordinator._auto_detect_battery_specs = _auto_detect_battery_specs
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **values: optimizer_updates.append(values)
    )

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(
        coordinator.set_settings(
            {
                "battery_capacity_wh": 0,
                "max_charge_w": 0,
                "max_discharge_w": 0,
            }
        )
    )

    assert result["success"] is True
    assert detected == [True]
    assert defaults_seen == [(13500, 5000, 5000)]
    assert coordinator._entry.data == {}
    assert coordinator._entry.options == {}
    assert coordinator._battery_specs_source == "auto"
    assert optimizer_updates == [
        {
            "capacity_wh": 16000,
            "max_charge_w": 6000,
            "max_discharge_w": 5500,
        }
    ]


def test_battery_only_solve_skips_disabled_price_level_observations(opt_module, monkeypatch):
    coordinator = _coordinator(opt_module, "amber")
    reads = []
    async def observe_vehicles():
        reads.append(True)
        return []

    executor = SimpleNamespace(
        _get_settings=lambda: {"enabled": False},
        collect_projection_snapshots=observe_vehicles,
        is_grid_charging_blocked_at=lambda _time: False,
    )
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.get_price_level_executor = lambda: executor
    monkeypatch.setitem(sys.modules, planner.__name__, planner)

    projection = asyncio.run(coordinator._build_price_level_projection(3))
    assert reads == []
    assert projection == opt_module.PriceLevelProjection.empty(3)


def test_set_settings_ev_participation_allows_options_reload(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_ev_integration=False,
    )
    coordinator.entry_id = "entry-1"
    coordinator._ev_integration_enabled = False
    coordinator._enabled = False
    entry_data = {}

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": entry_data}},
        config_entries=_ConfigEntries(),
    )

    coordinator._last_ev_charge_by_vehicle_w = {"car": [0.0]}
    coordinator._last_ev_charge_schedule_updated = datetime.now(timezone.utc)
    previous_generation = getattr(coordinator, "_historical_ev_generation", 0)
    result = asyncio.run(coordinator.set_settings({"ev_integration": True}))

    assert result["success"] is True
    assert coordinator._ev_integration_enabled is True
    assert coordinator._entry.options["optimization_ev_integration"] is True
    assert coordinator._last_ev_charge_by_vehicle_w is None
    assert coordinator._last_ev_charge_schedule_updated is None
    assert coordinator._historical_ev_generation != previous_generation
    assert "_skip_reload" not in entry_data


def test_set_settings_enabled_noop_does_not_leave_stale_skip_reload_flag(opt_module):
    """OB-21: a no-op 'enabled' push (e.g. periodic API sync) must not set
    _skip_reload, or a later genuine structural reload gets silently swallowed
    when the update listener pops this stale flag."""
    coordinator = _coordinator(opt_module, "amber", optimization_enabled=True)
    coordinator.entry_id = "entry-1"
    coordinator._enabled = True

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "options" in kwargs:
                entry.options = kwargs["options"]

    entry_data: dict = {}
    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": entry_data}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"enabled": True}))

    assert result["success"] is True
    assert entry_data.get("_skip_reload") is not True


def test_set_settings_cost_function_noop_does_not_leave_stale_skip_reload_flag(opt_module):
    """OB-21: resending the same cost_function value must not set _skip_reload."""
    coordinator = _coordinator(opt_module, "amber")
    coordinator.entry_id = "entry-1"
    coordinator._entry.data = {"optimization_cost_function": "cost"}

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "data" in kwargs:
                entry.data = kwargs["data"]

    entry_data: dict = {}
    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": entry_data}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"cost_function": "cost"}))

    assert result["success"] is True
    assert entry_data.get("_skip_reload") is not True


def test_set_settings_persists_optimizer_reserve_to_data_and_options(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=45,
    )
    coordinator.entry_id = "entry-1"
    coordinator._entry.data = {"optimization_backup_reserve": 0.45}

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"backup_reserve": 20}))

    assert result["success"] is True
    assert coordinator._config.backup_reserve == 0.2
    assert coordinator._entry.data["optimization_backup_reserve"] == 0.2
    assert coordinator._entry.options["optimization_backup_reserve"] == 0.2
    assert updates[-1]["data"]["optimization_backup_reserve"] == 0.2
    assert updates[-1]["options"]["optimization_backup_reserve"] == 0.2


def test_set_settings_persists_grid_export_cap_zero_and_clear(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.entry_id = "entry-1"

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"max_grid_export_w": 0}))

    assert result["success"] is True
    assert coordinator._config.max_grid_export_w == 0
    assert coordinator._entry.options["optimization_max_grid_export_w"] == 0
    assert updates[-1]["options"]["optimization_max_grid_export_w"] == 0

    result = asyncio.run(coordinator.set_settings({"max_grid_export_w": None}))

    assert result["success"] is True
    assert coordinator._config.max_grid_export_w is None
    assert "optimization_max_grid_export_w" not in coordinator._entry.options
    assert "optimization_max_grid_export_w" not in coordinator._entry.data


def test_set_settings_max_grid_charge_price_is_minor_units_ticket_215(opt_module):
    """Ticket 215: 1 c/kWh must cap grid charging at $0.01/kWh, not $1/kWh."""
    coordinator = _coordinator(opt_module, "amber")
    coordinator.entry_id = "entry-1"

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    for cents, dollars in ((1, 0.01), (0.5, 0.005), (30, 0.3), (150, 1.5)):
        result = asyncio.run(
            coordinator.set_settings({"max_grid_charge_price": cents})
        )
        assert result["success"] is True
        assert coordinator._config.max_grid_charge_price == pytest.approx(dollars)
        key = "optimization_max_grid_charge_price"
        assert coordinator._entry.options[key] == pytest.approx(dollars)
        assert coordinator._entry.data[key] == pytest.approx(dollars)

    result = asyncio.run(coordinator.set_settings({"max_grid_charge_price": 0}))
    assert result["success"] is True
    assert coordinator._config.max_grid_charge_price is None
    assert "optimization_max_grid_charge_price" not in coordinator._entry.options


def test_auto_apply_reserve_enable_snapshots_current_optimizer_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.35,
    )
    coordinator.entry_id = "entry-1"
    coordinator._config.backup_reserve = 0.35
    coordinator._auto_apply_reserve_enabled = False
    coordinator._manual_backup_reserve = None
    coordinator._enabled = False

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    asyncio.run(coordinator.set_auto_apply_reserve_enabled(True))

    assert coordinator.auto_apply_reserve_enabled is True
    assert coordinator.manual_backup_reserve == 0.35
    assert coordinator._entry.data["optimization_auto_apply_reserve"] is True
    assert coordinator._entry.options["optimization_manual_reserve"] == 0.35
    assert updates[-1]["options"]["optimization_manual_reserve"] == 0.35


def test_auto_apply_reserve_enable_replaces_stale_manual_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.30,
        optimization_manual_reserve=0.15,
        optimization_auto_apply_reserve=False,
    )
    coordinator.entry_id = "entry-1"
    coordinator._config.backup_reserve = 0.30
    coordinator._auto_apply_reserve_enabled = False
    coordinator._manual_backup_reserve = 0.15
    coordinator._enabled = False

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    asyncio.run(coordinator.set_auto_apply_reserve_enabled(True))

    assert coordinator.auto_apply_reserve_enabled is True
    assert coordinator.manual_backup_reserve == 0.30
    assert coordinator._entry.data["optimization_manual_reserve"] == 0.30
    assert coordinator._entry.options["optimization_manual_reserve"] == 0.30


def test_auto_apply_reserve_manual_edit_updates_restore_value(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.45,
        optimization_manual_reserve=0.45,
        optimization_auto_apply_reserve=True,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.45
    coordinator._enabled = False

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"backup_reserve": 25}))

    assert result["success"] is True
    assert coordinator._config.backup_reserve == 0.25
    assert coordinator.manual_backup_reserve == 0.25
    assert coordinator._entry.options["optimization_backup_reserve"] == 0.25
    assert coordinator._entry.options["optimization_manual_reserve"] == 0.25
    assert updates[-1]["options"]["optimization_manual_reserve"] == 0.25


def test_manual_reserve_tracks_backup_reserve_while_auto_apply_is_off(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.15,
        optimization_manual_reserve=0.15,
        optimization_auto_apply_reserve=False,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = False
    coordinator._manual_backup_reserve = 0.15
    coordinator._enabled = False

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"backup_reserve": 30}))

    assert result["success"] is True
    assert coordinator._config.backup_reserve == 0.30
    assert coordinator.manual_backup_reserve == 0.30
    assert coordinator._entry.data["optimization_manual_reserve"] == 0.30
    assert coordinator._entry.options["optimization_manual_reserve"] == 0.30


def test_auto_apply_reserve_disable_restores_manual_optimizer_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.60,
        optimization_manual_reserve=0.30,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.10,
        _user_backup_reserve=55,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.30
    coordinator._config.backup_reserve = 0.60
    coordinator._enabled = False

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    asyncio.run(coordinator.set_auto_apply_reserve_enabled(False))

    assert coordinator.auto_apply_reserve_enabled is False
    assert coordinator._config.backup_reserve == 0.30
    assert coordinator._entry.options["optimization_auto_apply_reserve"] is False
    assert coordinator._entry.options["optimization_backup_reserve"] == 0.30
    assert coordinator._entry.options["optimization_manual_reserve"] == 0.30
    assert coordinator._entry.options["hardware_backup_reserve"] == 0.10
    assert coordinator._entry.options["_user_backup_reserve"] == 55


def test_auto_apply_reserve_applies_clamped_optimizer_recommendation(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.50,
        optimization_manual_reserve=0.50,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.20,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.50
    coordinator._config.backup_reserve = 0.50
    coordinator._startup_backup_reserve = 20
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **kwargs: update_calls.append(kwargs),
        max_grid_export_w=None,
        terminal_weight=0,
    )

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    changed = coordinator._apply_auto_reserve_recommendation(
        SimpleNamespace(
            reserve_recommendation={"suggested_optimizer_reserve_percent": 70}
        )
    )

    assert changed is True
    assert coordinator._config.backup_reserve == 0.70
    assert update_calls[-1]["backup_reserve"] == 0.70
    # The forecast floor is applied to the running optimiser only — it must NOT
    # write the config entry (that fired a dashboard refresh every ~5 minutes).
    assert updates == []

    changed = coordinator._apply_auto_reserve_recommendation(
        SimpleNamespace(
            reserve_recommendation={"suggested_optimizer_reserve_percent": 10}
        )
    )

    assert changed is True
    assert coordinator._config.backup_reserve == 0.50
    assert update_calls[-1]["backup_reserve"] == 0.50
    assert updates == []


def test_profit_max_auto_apply_never_lowers_below_manual_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.15,
        optimization_manual_reserve=0.15,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.05,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.15
    coordinator._config.backup_reserve = 0.15
    coordinator._startup_backup_reserve = 5
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **kwargs: update_calls.append(kwargs),
        max_grid_export_w=None,
        terminal_weight=0,
    )

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )
    recommendation = {"suggested_optimizer_reserve_percent": 5}

    changed = coordinator._apply_auto_reserve_recommendation(
        SimpleNamespace(reserve_recommendation=recommendation)
    )

    assert changed is False
    assert coordinator._config.backup_reserve == 0.15
    assert update_calls == []
    # Runtime-only: no per-cycle config-entry write.
    assert updates == []
    assert recommendation["manual_optimizer_reserve_percent"] == 15
    assert recommendation["applied_optimizer_reserve_percent"] == 15


def test_auto_apply_forecast_bridge_is_independent_of_export_run_length(opt_module):
    """Ticket #263: the manual seed must not choose between 0% and a ratchet."""
    coordinator = _coordinator(
        opt_module,
        "globird",
        optimization_backup_reserve=0.15,
        optimization_manual_reserve=0.15,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.0,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.15
    coordinator._config.backup_reserve = 0.15
    coordinator._config.battery_capacity_wh = 40000
    coordinator._config.interval_minutes = 60
    coordinator._startup_backup_reserve = 0
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)

    start = datetime(2026, 7, 13, 17, 0, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda: datetime(
        2026, 7, 13, 8, 30, tzinfo=timezone.utc
    )
    export_allowed = [False, True, True, True] + [False] * 6

    def _result(export_slots):
        actions = []
        for idx in range(10):
            is_export = idx in export_slots
            is_charge = idx == 8
            actions.append(
                opt_module.ScheduleAction(
                    timestamp=start + timedelta(hours=idx),
                    action=(
                        "export"
                        if is_export
                        else ("charge" if is_charge else "self_consumption")
                    ),
                    power_w=5000 if is_export or is_charge else 0,
                    soc=0.50,
                    battery_charge_w=5000 if is_charge else 0,
                    battery_discharge_w=5000 if is_export else 0,
                )
            )
        return SimpleNamespace(
            schedule=opt_module.OptimizationSchedule(
                actions=actions,
                predicted_cost=0,
                predicted_savings=0,
                last_updated=start,
            ),
            reserve_recommendation={"suggested_optimizer_reserve_percent": 0},
        )

    short_export = _result({1})
    full_window_export = _result({1, 2, 3})
    solar = None
    load = [0.0] * 4 + [1.0] * 4 + [0.0] * 2

    coordinator._set_forecast_bridge_reserve_recommendation(
        short_export,
        coordinator._reference_export_bridge_windows(
            short_export.schedule,
            export_allowed,
            export_allowed,
        ),
        solar,
        load,
    )
    coordinator._set_forecast_bridge_reserve_recommendation(
        full_window_export,
        coordinator._reference_export_bridge_windows(
            full_window_export.schedule,
            export_allowed,
            export_allowed,
        ),
        solar,
        load,
    )

    for result in (short_export, full_window_export):
        recommendation = result.reserve_recommendation
        assert recommendation["manual_optimizer_reserve_percent"] == 15
        assert recommendation["forecast_bridge_kwh"] == pytest.approx(4.0)
        assert recommendation["forecast_bridge_reserve_percent"] == 10
        assert recommendation["suggested_optimizer_reserve_percent"] == 25
        assert recommendation["next_charge_reason"] == "scheduled_grid_charge"
        assert (
            recommendation["forecast_bridge_boundary_source"]
            == "bounded_priority_window"
        )


def test_auto_apply_forecast_bridge_uses_current_local_day_only(opt_module):
    """Ticket #243: a future-day bridge must not raise today's scalar floor."""
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        optimization_backup_reserve=0.05,
        optimization_manual_reserve=0.05,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.05,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.05
    coordinator._config.backup_reserve = 0.05
    coordinator._config.battery_capacity_wh = 40000
    coordinator._config.interval_minutes = 60
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)

    local_tz = timezone(timedelta(hours=10))
    opt_module.dt_util.as_local = lambda value: value.astimezone(local_tz)
    opt_module.dt_util.now = lambda: datetime(
        2026, 5, 3, 14, 0, tzinfo=timezone.utc
    )
    # UTC dates differ while both values fall on 4 May in the configured
    # local timezone. Comparing in a slot's own offset would skip this window.
    start = datetime(2026, 5, 4, 0, 30, tzinfo=timezone.utc)
    export_slots = {0, 24}
    charge_slots = {9, 44}
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + timedelta(hours=idx),
            action=(
                "export"
                if idx in export_slots
                else ("charge" if idx in charge_slots else "self_consumption")
            ),
            power_w=5000 if idx in export_slots or idx in charge_slots else 0,
            soc=0.50,
            battery_charge_w=5000 if idx in charge_slots else 0,
            battery_discharge_w=5000 if idx in export_slots else 0,
        )
        for idx in range(60)
    ]
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)
    load_forecast = [
        2.0 if 1 <= idx <= 8 or 25 <= idx <= 43 else 0.0
        for idx in range(len(actions))
    ]
    result = SimpleNamespace(
        schedule=schedule,
        reserve_recommendation={"suggested_optimizer_reserve_percent": 5},
    )

    windows = coordinator._reference_export_bridge_windows(
        schedule,
        [True] * len(actions),
        [False] * len(actions),
    )
    assert windows == [
        (0, 1, "manual_baseline_export_episode"),
        (24, 25, "manual_baseline_export_episode"),
    ]

    coordinator._set_forecast_bridge_reserve_recommendation(
        result,
        windows,
        None,
        load_forecast,
    )

    recommendation = result.reserve_recommendation
    assert recommendation["forecast_bridge_kwh"] == pytest.approx(16.0)
    assert recommendation["forecast_bridge_reserve_percent"] == 40
    assert recommendation["suggested_optimizer_reserve_percent"] == 45
    assert recommendation["forecast_bridge_export_window_start"] == (
        actions[0].timestamp.isoformat()
    )


@pytest.mark.parametrize(
    ("now_hour", "export_hours", "expected_reserve", "expected_start_hour"),
    [
        # 01:00: overnight export until 03:00, then 4 h of home load to 07:00.
        (1, {1, 2, 19, 20}, 25, 1),
        # 05:00: only 1 h of home load is left before solar.
        (5, {5, 19, 20}, 18, 5),
        # 09:00: the evening export is next and needs the whole night.
        (9, {19, 20}, 40, 19),
    ],
)
def test_auto_apply_forecast_bridge_excludes_evening_after_recharge(
    opt_module, now_hour, export_hours, expected_reserve, expected_start_hour
):
    """ticket-244: tonight's home load must not hold back this morning's export."""
    coordinator = opt_module.OptimizationCoordinator.__new__(
        opt_module.OptimizationCoordinator
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.15
    coordinator._startup_backup_reserve = 0
    coordinator._config = opt_module.OptimizationConfig(
        battery_capacity_wh=40000, backup_reserve=0.15, interval_minutes=60
    )
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)

    midnight = datetime(2026, 5, 4, tzinfo=timezone.utc)
    start = midnight + timedelta(hours=now_hour)
    opt_module.dt_util.now = lambda *_args, **_kwargs: start
    opt_module.dt_util.as_local = lambda value: value
    hours = range(now_hour, 36)
    actions = [
        opt_module.ScheduleAction(
            timestamp=midnight + timedelta(hours=hour),
            action="export" if hour in export_hours else "self_consumption",
            power_w=5000 if hour in export_hours else 0,
            soc=0.50,
            battery_charge_w=0,
            battery_discharge_w=5000 if hour in export_hours else 0,
        )
        for hour in hours
    ]
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)
    solar = [8.0 if 7 <= hour % 24 < 18 else 0.0 for hour in hours]
    result = SimpleNamespace(schedule=schedule, reserve_recommendation={})

    coordinator._set_forecast_bridge_reserve_recommendation(
        result,
        coordinator._reference_export_bridge_windows(
            schedule, [True] * len(actions), [False] * len(actions)
        ),
        solar,
        [1.0] * len(actions),
    )

    recommendation = result.reserve_recommendation
    assert recommendation["suggested_optimizer_reserve_percent"] == expected_reserve
    assert recommendation["forecast_bridge_export_window_start"] == (
        midnight + timedelta(hours=expected_start_hour)
    ).isoformat()


@pytest.mark.parametrize(
    "unknown_timestamp",
    [None, datetime(2026, 5, 4, 0, 30)],
)
def test_auto_apply_forecast_bridge_ignores_unknown_window_day(
    opt_module,
    unknown_timestamp,
):
    """An unknown local date must not leak a future bridge or crash metadata."""
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        optimization_backup_reserve=0.05,
        optimization_manual_reserve=0.05,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.05,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.05
    coordinator._config.backup_reserve = 0.05
    coordinator._config.battery_capacity_wh = 40000
    coordinator._config.interval_minutes = 60
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)

    actions = [
        opt_module.ScheduleAction(
            timestamp=unknown_timestamp,
            action="export" if idx == 0 else "self_consumption",
            power_w=5000 if idx == 0 else 0,
            soc=0.50,
            battery_discharge_w=5000 if idx == 0 else 0,
        )
        for idx in range(10)
    ]
    result = SimpleNamespace(
        schedule=opt_module.OptimizationSchedule(actions, 0, 0, None),
        reserve_recommendation={"suggested_optimizer_reserve_percent": 5},
    )

    coordinator._set_forecast_bridge_reserve_recommendation(
        result,
        [(0, 1, "manual_baseline_export_episode")],
        None,
        [0.0] + [4.0] * 9,
    )

    recommendation = result.reserve_recommendation
    assert recommendation["suggested_optimizer_reserve_percent"] == 5
    assert recommendation["needs_optimizer_reserve_raise"] is False
    assert "forecast_bridge_kwh" not in recommendation


def test_auto_apply_forecast_bridge_uses_manual_episode_for_flat_export_tariff(
    opt_module,
):
    """Ticket #286: generic all-horizon permission must not erase the bridge."""
    coordinator = _coordinator(
        opt_module,
        "octopus",
        optimization_backup_reserve=0.70,
        optimization_manual_reserve=0.35,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.08,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.35
    coordinator._config.backup_reserve = 0.70
    coordinator._config.battery_capacity_wh = 40000
    coordinator._config.interval_minutes = 60
    coordinator._startup_backup_reserve = 8
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)

    start = datetime(2026, 7, 18, 17, 0, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda: datetime(
        2026, 7, 18, 8, 30, tzinfo=timezone.utc
    )
    actions = []
    for idx in range(12):
        is_export = idx in {2, 3}
        is_charge = idx == 8
        actions.append(
            opt_module.ScheduleAction(
                timestamp=start + timedelta(hours=idx),
                action=(
                    "export"
                    if is_export
                    else ("charge" if is_charge else "self_consumption")
                ),
                power_w=5000 if is_export or is_charge else 0,
                soc=0.50,
                battery_charge_w=5000 if is_charge else 0,
                battery_discharge_w=5000 if is_export else 0,
            )
        )
    result = SimpleNamespace(
        schedule=opt_module.OptimizationSchedule(actions, 0, 0, start),
        reserve_recommendation={"suggested_optimizer_reserve_percent": 70},
    )

    windows = coordinator._reference_export_bridge_windows(
        result.schedule,
        [True] * len(actions),
        [False] * len(actions),
    )
    coordinator._set_forecast_bridge_reserve_recommendation(
        result,
        windows,
        None,
        [0.0] * 4 + [1.0] * 4 + [0.0] * 4,
    )

    assert windows == [(2, 4, "manual_baseline_export_episode")]
    recommendation = result.reserve_recommendation
    assert recommendation["manual_optimizer_reserve_percent"] == 35
    assert recommendation["forecast_bridge_kwh"] == pytest.approx(4.0)
    assert recommendation["forecast_bridge_reserve_percent"] == 10
    assert recommendation["suggested_optimizer_reserve_percent"] == 45
    assert recommendation["needs_optimizer_reserve_raise"] is True
    assert (
        recommendation["forecast_bridge_boundary_source"]
        == "manual_baseline_export_episode"
    )


def test_reference_export_bridge_window_respects_export_denial(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    start = datetime(2026, 7, 18, 17, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5 * idx),
            action="export" if idx in {2, 3} else "self_consumption",
            power_w=2000 if idx in {2, 3} else 0,
            soc=0.50,
            battery_discharge_w=2000 if idx in {2, 3} else 0,
        )
        for idx in range(8)
    ]
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)

    windows = coordinator._reference_export_bridge_windows(
        schedule,
        [True, True, True, True, False, False, True, True],
        [False, True, True, True, True, True, False, False],
    )

    assert windows == [(2, 4, "bounded_priority_window")]


def test_auto_apply_reserve_ignores_home_load_export_bridge_floor(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.05,
        optimization_manual_reserve=0.05,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.05,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.05
    coordinator._config.backup_reserve = 0.05
    coordinator._startup_backup_reserve = 5
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **kwargs: update_calls.append(kwargs),
        max_grid_export_w=None,
        terminal_weight=0,
    )

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )
    recommendation = {
        "suggested_optimizer_reserve_percent": 5,
        "home_load_export_floor_percent": 25,
    }

    changed = coordinator._apply_auto_reserve_recommendation(
        SimpleNamespace(reserve_recommendation=recommendation)
    )

    assert changed is False
    assert coordinator._config.backup_reserve == 0.05
    assert update_calls == []
    assert updates == []
    assert recommendation["applied_optimizer_reserve_percent"] == 5


def test_auto_export_reserve_floor_ignores_future_export_bridge(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.15,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._config.backup_reserve = 0.15

    floor = coordinator._auto_export_reserve_floor(
        {
            "home_load_export_floor_percent": 83,
            "home_load_bridge_after_export_start": "2026-05-04T17:30:00+10:00",
        }
    )

    assert floor is None


def test_auto_export_reserve_floor_scopes_future_export_bridge(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.15,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._config.backup_reserve = 0.15
    coordinator._config.interval_minutes = 5

    floors = coordinator._auto_export_reserve_floor_slots(
        {
            "home_load_export_floor_percent": 83,
            "home_load_bridge_after_export_start": "2026-05-04T17:30:00+10:00",
        },
        576,
    )

    assert floors is not None
    first_scoped_slot = next(idx for idx, value in enumerate(floors) if value)
    assert first_scoped_slot > 200
    assert max(floors[:first_scoped_slot]) == 0
    assert max(floors[first_scoped_slot:]) == pytest.approx(0.83)


def test_auto_export_reserve_floor_applies_same_day_export_bridge(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.15,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._config.backup_reserve = 0.15

    floor = coordinator._auto_export_reserve_floor(
        {
            "home_load_export_floor_percent": 83,
            "home_load_bridge_after_export_start": "2026-05-03T17:30:00+10:00",
        }
    )

    assert floor == pytest.approx(0.83)


def test_auto_apply_export_bridge_floor_can_exceed_lowered_active_reserve(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.40,
        optimization_manual_reserve=0.20,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.0,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.20
    coordinator._config.backup_reserve = 0.40
    coordinator._config.battery_capacity_wh = 40000
    coordinator._startup_backup_reserve = 0
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **kwargs: update_calls.append(kwargs),
        efficiency=0.95,
        hardware_reserve_known=True,
        hardware_reserve=0.0,
        max_grid_export_w=None,
        terminal_weight=0,
    )

    changed = coordinator._apply_auto_reserve_recommendation(
        SimpleNamespace(
            reserve_recommendation={"suggested_optimizer_reserve_percent": 20}
        )
    )

    assert changed is True
    assert coordinator._config.backup_reserve == pytest.approx(0.20)
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 3 else ("charge" if idx == 30 else "idle"),
            power_w=20000 if idx < 3 else 0,
            soc=0.70,
            battery_charge_w=20000 if idx == 30 else 0,
            battery_discharge_w=20000 if idx < 3 else 0,
        )
        for idx in range(36)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    floors, metadata = coordinator._post_processed_export_reserve_floor_slots(
        schedule,
        solar_forecast=[0.0] * 30 + [10.0] * 6,
        load_forecast=[5.0] * 36,
    )

    assert floors is not None
    assert max(floors) > coordinator._config.backup_reserve
    assert metadata["home_load_export_floor_percent"] > 20
    assert metadata["home_load_bridge_next_charge_reason"] == "scheduled_grid_charge"


def test_auto_apply_export_bridge_includes_post_no_idle_home_load(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.05,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.05,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._config.backup_reserve = 0.05
    coordinator._config.battery_capacity_wh = 10000
    coordinator._startup_backup_reserve = 5
    coordinator._optimizer = SimpleNamespace(
        efficiency=0.95,
        hardware_reserve_known=True,
        hardware_reserve=0.05,
    )
    start = datetime(2026, 5, 3, 18, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx == 0 else ("charge" if idx == 13 else "self_consumption"),
            power_w=5000 if idx == 0 else 0,
            soc=0.70,
            battery_charge_w=5000 if idx == 13 else 0,
            battery_discharge_w=5000 if idx == 0 else 0,
        )
        for idx in range(18)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    floors, metadata = coordinator._post_processed_export_reserve_floor_slots(
        schedule,
        solar_forecast=[0.0] * 13 + [6.0] * 5,
        load_forecast=[2.0] * 18,
    )

    assert floors is not None
    assert floors[0] > 0.05
    assert metadata["home_load_bridge_kwh"] == pytest.approx(2.0)
    assert metadata["home_load_bridge_next_charge_reason"] == "scheduled_grid_charge"


def test_force_discharge_reserve_floor_ignores_future_export_bridge(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.15,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._config.backup_reserve = 0.15
    coordinator._last_optimizer_result = SimpleNamespace(
        reserve_recommendation={
            "home_load_export_floor_percent": 83,
            "home_load_bridge_after_export_start": "2026-05-04T17:30:00+10:00",
        }
    )

    floor = coordinator._force_discharge_reserve_floor()

    assert floor == pytest.approx(0.15)


def test_auto_apply_reserve_ignores_relaxed_infeasible_result(opt_module):
    """A relaxed/infeasible solve must never lower the optimiser reserve.

    Relaxed solves run with an artificially lowered 5% floor, so their reserve
    recommendation is bogus. Regression for the optimiser reserve collapsing to
    the hardware floor under Profit Max + Auto-Apply.
    """
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        optimization_backup_reserve=0.15,
        optimization_manual_reserve=0.15,
        optimization_auto_apply_reserve=True,
        hardware_backup_reserve=0.05,
    )
    coordinator.entry_id = "entry-1"
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.15
    coordinator._config.backup_reserve = 0.15
    coordinator._startup_backup_reserve = 5
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        update_config=lambda **kwargs: update_calls.append(kwargs),
        max_grid_export_w=None,
        terminal_weight=0,
    )
    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=SimpleNamespace(async_update_entry=lambda *a, **k: None),
    )

    changed = coordinator._apply_auto_reserve_recommendation(
        SimpleNamespace(
            feasible=False,
            reserve_recommendation={"suggested_optimizer_reserve_percent": 5},
        )
    )

    assert changed is False
    assert coordinator._config.backup_reserve == 0.15
    assert update_calls == []


def test_set_settings_ignores_interval_minutes_override(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.entry_id = "entry-1"
    coordinator._config.interval_minutes = 30
    coordinator._entry.data = {"optimization_interval": 30}
    coordinator._entry.options["optimization_interval"] = 30

    updates = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
    )

    result = asyncio.run(coordinator.set_settings({"interval_minutes": 30}))

    assert result["success"] is True
    assert result["changes"] == []
    assert coordinator._config.interval_minutes == 5
    assert updates == []


def _prepare_enabled_settings_coordinator(coordinator):
    coordinator.entry_id = "entry-1"
    coordinator._enabled = True
    coordinator._load_estimator = None
    coordinator._settings_reoptimize_task = None
    coordinator._settings_reoptimize_requested = False
    updates = []
    run_calls = []
    background_tasks = []

    class _ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)
            if "data" in kwargs:
                entry.data = kwargs["data"]
            if "options" in kwargs:
                entry.options = kwargs["options"]

    async def _run_optimization():
        run_calls.append(True)

    def async_create_background_task(coro, name):
        background_tasks.append(name)
        coro.close()
        return SimpleNamespace(done=lambda: True, cancel=lambda: None)

    coordinator.hass = SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=_ConfigEntries(),
        async_create_background_task=async_create_background_task,
    )
    coordinator._run_optimization = _run_optimization
    return updates, run_calls, background_tasks


def test_auto_apply_reserve_setting_schedules_background_reoptimization(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_backup_reserve=0.60,
        optimization_manual_reserve=0.30,
        optimization_auto_apply_reserve=True,
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.30
    coordinator._config.backup_reserve = 0.60
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(
        coordinator.set_settings({"auto_apply_reserve_enabled": False})
    )

    assert result["success"] is True
    assert result["changes"] == ["auto_apply_reserve_enabled: False"]
    assert coordinator.auto_apply_reserve_enabled is False
    assert coordinator._config.backup_reserve == 0.30
    assert updates[-1]["options"]["optimization_auto_apply_reserve"] is False
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_profit_max_setting_change_schedules_background_reoptimization(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=False)
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(coordinator.set_settings({"profit_max_enabled": True}))

    assert result["success"] is True
    assert result["changes"] == ["profit_max_enabled: True"]
    assert coordinator._config.profit_max_enabled is True
    assert updates[-1]["options"]["profit_max_enabled"] is True
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_cost_neutral_setting_atomically_disables_profit_max(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(
        coordinator.set_settings({"cost_neutral_enabled": True})
    )

    assert result["success"] is True
    assert result["changes"] == ["cost_neutral_enabled: True"]
    assert coordinator._config.cost_neutral_enabled is True
    assert coordinator._config.profit_max_enabled is False
    assert updates[-1]["options"]["cost_neutral_enabled"] is True
    assert updates[-1]["options"]["profit_max_enabled"] is False
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_daily_supply_charge_setting_persists_and_reoptimizes(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(
        coordinator.set_settings({"daily_supply_charge": 1.23})
    )

    assert result["success"] is True
    assert result["changes"] == ["daily_supply_charge: 1.23"]
    assert updates[-1]["data"]["daily_supply_charge"] == pytest.approx(1.23)
    assert updates[-1]["options"]["daily_supply_charge"] == pytest.approx(1.23)
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_daily_supply_charge_setting_rejects_invalid_value_before_writes(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    updates, _, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(
        coordinator.set_settings({
            "daily_supply_charge": -1,
            "profit_max_enabled": True,
        })
    )

    assert result == {
        "success": False,
        "error": "Daily supply charge must be a non-negative number",
        "changes": [],
    }
    assert updates == []
    assert coordinator._config.profit_max_enabled is False
    assert background_tasks == []


def test_zero_daily_supply_charge_keeps_legacy_monthly_fallback(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        daily_supply_charge=0.0,
        monthly_supply_charge=31.0,
    )

    value, source = coordinator._daily_supply_charge_for_cost_neutral(
        datetime(2026, 8, 2, tzinfo=timezone.utc)
    )

    assert value == pytest.approx(1.0)
    assert source == "configured_monthly"


def _cost_neutral_accounting_coordinator(
    opt_module,
    provider: str,
    *,
    supply_charge: float = 1.0,
):
    coordinator = _coordinator(
        opt_module,
        provider,
        daily_supply_charge=supply_charge,
    )
    coordinator._config.cost_neutral_enabled = True
    coordinator._config.interval_minutes = 60
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._last_cost_date = None
    coordinator._last_cost_tracking_time = None
    coordinator._last_import_bonus_group_ids = None
    coordinator._last_import_bonus_caps_by_group = {}
    coordinator._last_export_bonus_group_ids = None
    coordinator._last_export_bonus_caps_by_group = {}
    coordinator._optimizer = SimpleNamespace(
        capacity_kwh=10.0,
        efficiency=1.0,
        max_charge_kw=5.0,
        max_discharge_kw=5.0,
        _natural_self_consumption_floor=lambda soc: 0.0,
        _grid_export_limit_kw_for_range=lambda start, end: None,
        _allocate_capped_bonus=lambda flows, *args, **kwargs: [0.0] * len(flows),
    )
    return coordinator


@pytest.mark.parametrize("provider", _registered_electricity_providers())
def test_cost_neutral_builds_tomorrow_budget_for_every_electricity_provider(
    opt_module,
    provider,
):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, provider)
    local_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 1, 22, 0, tzinfo=local_tz)
    timestamps = [now + timedelta(hours=idx) for idx in range(4)]

    plan, status = coordinator._cost_neutral_solve_inputs(
        now=now,
        timestamps=timestamps,
        import_prices=[0.20] * 4,
        export_prices=[0.10] * 4,
        export_bonus_prices=None,
        export_bonus_cap_kwh=None,
        import_bonus_prices=None,
        import_bonus_cap_kwh=None,
        solar=[0.0] * 4,
        load=[1.0] * 4,
        current_soc=0.0,
    )

    assert plan is not None
    assert plan.day_ids == [
        "2026-08-01",
        "2026-08-01",
        "2026-08-02",
        "2026-08-02",
    ]
    assert plan.earnings_caps_by_day == pytest.approx({
        "2026-08-01": 1.2,
        "2026-08-02": 1.4,
    })
    assert plan.forecast_natural_export_earnings_by_day == {
        "2026-08-01": 0.0, "2026-08-02": 0.0,
    }
    assert set(status["days"]) == {"2026-08-01", "2026-08-02"}
    assert status["current_day"] == "2026-08-01"


def test_cost_neutral_uses_each_target_month_for_monthly_supply_charge(
    opt_module,
):
    coordinator = _cost_neutral_accounting_coordinator(
        opt_module,
        "globird",
        supply_charge=0.0,
    )
    coordinator._entry.options.pop("daily_supply_charge", None)
    coordinator._entry.options["monthly_supply_charge"] = 61.0
    now = datetime(2026, 8, 31, 23, 0, tzinfo=timezone.utc)

    plan, status = coordinator._cost_neutral_solve_inputs(
        now=now,
        timestamps=[now, now + timedelta(hours=1)],
        import_prices=[0.0, 0.0],
        export_prices=[0.0, 0.0],
        export_bonus_prices=None,
        export_bonus_cap_kwh=None,
        import_bonus_prices=None,
        import_bonus_cap_kwh=None,
        solar=[0.0, 0.0],
        load=[0.0, 0.0],
        current_soc=0.5,
    )

    assert plan is not None
    assert status["days"]["2026-08-31"]["supply_charge"]["value"] == pytest.approx(
        61.0 / 31,
        abs=1e-4,
    )
    assert status["days"]["2026-09-01"]["supply_charge"]["value"] == pytest.approx(
        61.0 / 30,
        abs=1e-4,
    )


@pytest.mark.parametrize(
    ("local_day", "expected_slots"),
    [
        (datetime(2026, 10, 4), 23),
        (datetime(2026, 4, 5), 25),
    ],
)
def test_cost_neutral_groups_dst_horizons_by_ha_local_date(
    opt_module,
    local_day,
    expected_slots,
):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "other")
    local_tz = ZoneInfo("Australia/Sydney")
    local_start = local_day.replace(tzinfo=local_tz)
    local_end = (local_day + timedelta(days=1)).replace(tzinfo=local_tz)
    cursor = local_start.astimezone(timezone.utc)
    end_utc = local_end.astimezone(timezone.utc)
    timestamps = []
    while cursor < end_utc:
        timestamps.append(cursor)
        cursor += timedelta(hours=1)

    plan, _ = coordinator._cost_neutral_solve_inputs(
        now=local_start,
        timestamps=timestamps,
        import_prices=[0.0] * len(timestamps),
        export_prices=[0.0] * len(timestamps),
        export_bonus_prices=None,
        export_bonus_cap_kwh=None,
        import_bonus_prices=None,
        import_bonus_cap_kwh=None,
        solar=[0.0] * len(timestamps),
        load=[0.0] * len(timestamps),
        current_soc=0.5,
    )

    assert plan is not None
    assert len(plan.day_ids) == expected_slots
    assert set(plan.day_ids) == {local_start.date().isoformat()}
    assert plan.timezone == "Australia/Sydney"


def test_cost_neutral_48_hour_horizon_contains_three_local_dates(opt_module):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "amber")
    local_tz = ZoneInfo("Australia/Sydney")
    now = datetime(2026, 8, 1, 12, 0, tzinfo=local_tz)
    timestamps = [now + timedelta(hours=idx) for idx in range(48)]

    plan, status = coordinator._cost_neutral_solve_inputs(
        now=now,
        timestamps=timestamps,
        import_prices=[0.0] * 48,
        export_prices=[0.0] * 48,
        export_bonus_prices=None,
        export_bonus_cap_kwh=None,
        import_bonus_prices=None,
        import_bonus_cap_kwh=None,
        solar=[0.0] * 48,
        load=[0.0] * 48,
        current_soc=0.5,
    )

    assert plan is not None
    assert list(status["days"]) == [
        "2026-08-01",
        "2026-08-02",
        "2026-08-03",
    ]


def test_cost_neutral_drops_stale_measured_counters_after_midnight(opt_module):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "flow_power")
    coordinator._actual_import_cost_today = 99.0
    coordinator._actual_export_earnings_today = 25.0
    coordinator._last_cost_date = "2026-08-01"
    coordinator._last_cost_tracking_time = datetime(
        2026,
        8,
        1,
        23,
        55,
        tzinfo=timezone.utc,
    )
    now = datetime(2026, 8, 2, 0, 1, tzinfo=timezone.utc)

    plan, status = coordinator._cost_neutral_solve_inputs(
        now=now,
        timestamps=[now],
        import_prices=[0.0],
        export_prices=[0.0],
        export_bonus_prices=None,
        export_bonus_cap_kwh=None,
        import_bonus_prices=None,
        import_bonus_cap_kwh=None,
        solar=[0.0],
        load=[0.0],
        current_soc=0.5,
    )

    assert plan is not None
    assert plan.earnings_caps_by_day == {"2026-08-02": pytest.approx(1.0)}
    assert status["measured_import_cost"] == 0.0
    assert status["measured_export_earnings"] == 0.0


def test_cost_neutral_keeps_today_covered_and_builds_tomorrow_target(
    opt_module,
):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "globird")
    coordinator._actual_import_cost_today = 1.0
    coordinator._actual_export_earnings_today = 3.0
    local_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 1, 22, 0, tzinfo=local_tz)
    coordinator._last_cost_date = "2026-08-01"
    coordinator._last_cost_tracking_time = now
    timestamps = [now + timedelta(hours=idx) for idx in range(4)]

    plan, status = coordinator._cost_neutral_solve_inputs(
        now=now,
        timestamps=timestamps,
        import_prices=[0.20] * 4,
        export_prices=[0.10] * 4,
        export_bonus_prices=None,
        export_bonus_cap_kwh=None,
        import_bonus_prices=None,
        import_bonus_cap_kwh=None,
        solar=[0.0] * 4,
        load=[1.0] * 4,
        current_soc=0.0,
    )

    assert plan is not None
    assert plan.earnings_caps_by_day["2026-08-01"] == 0.0
    assert plan.earnings_caps_by_day["2026-08-02"] == pytest.approx(1.4)
    assert status["days"]["2026-08-01"]["reason"] == (
        "already_covered_by_measured_or_natural_export"
    )
    assert status["days"]["2026-08-02"][
        "battery_export_earnings_cap"
    ] == pytest.approx(1.4)


def test_cost_neutral_uses_billable_prices_not_lp_overlays(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator._last_display_import_prices = [0.20, 0.30]
    coordinator._last_display_export_prices = [0.10, -0.05]

    import_prices, export_prices = coordinator._cost_neutral_settlement_prices(
        [9.0, 8.0, 7.0],
        [6.0, 5.0, 4.0],
    )

    assert import_prices == [0.20, 0.30, 0.30]
    assert export_prices == [0.10, -0.05, -0.05]


def test_cost_neutral_uses_base_rates_before_quota_bonus(opt_module):
    coordinator = _coordinator(opt_module, "covau")
    coordinator._last_display_import_prices = [0.0]
    coordinator._last_display_export_prices = [0.12]
    coordinator._last_settlement_import_prices = [0.30]
    coordinator._last_settlement_export_prices = [0.06]

    import_prices, export_prices = coordinator._cost_neutral_settlement_prices(
        [0.30],
        [0.06],
    )

    assert import_prices == [0.30]
    assert export_prices == [0.06]


@pytest.mark.parametrize(
    ("local_day", "expected_slots"),
    [
        (datetime(2026, 10, 4), 23),
        (datetime(2026, 4, 5), 25),
    ],
)
def test_production_price_timeline_is_dst_safe(
    opt_module,
    monkeypatch,
    local_day,
    expected_slots,
):
    coordinator = _coordinator(opt_module, "globird")
    coordinator._config.interval_minutes = 60
    coordinator._pending_price_timestamps = None
    coordinator._last_price_timestamps = None
    local_tz = ZoneInfo("Australia/Sydney")
    local_start = local_day.replace(tzinfo=local_tz)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: local_start)

    timestamps = coordinator._price_timestamps(26)
    utc_timestamps = [value.astimezone(timezone.utc) for value in timestamps]

    assert all(
        right - left == timedelta(hours=1)
        for left, right in zip(utc_timestamps, utc_timestamps[1:])
    )
    assert sum(
        value.date() == local_start.date()
        for value in timestamps
    ) == expected_slots


def test_optimizer_settings_reject_both_exclusive_modes(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=False)
    _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(coordinator.set_settings({
        "profit_max_enabled": True,
        "cost_neutral_enabled": True,
    }))

    assert result == {
        "success": False,
        "error": "Profit Max and Cost Neutral cannot both be enabled",
        "changes": [],
    }
    assert coordinator._config.profit_max_enabled is False
    assert coordinator._config.cost_neutral_enabled is False


@pytest.mark.parametrize(
    ("settings", "expected_change"),
    [
        ({"spread_export_enabled": True}, "spread_export_enabled: True"),
        ({"spread_import_enabled": True}, "spread_import_enabled: True"),
        ({"disable_idle_enabled": True}, "disable_idle_enabled: True"),
    ],
)
def test_optimizer_mode_setting_change_schedules_background_reoptimization(
    opt_module,
    settings,
    expected_change,
):
    coordinator = _coordinator(opt_module, "flow_power")
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(coordinator.set_settings(settings))

    assert result["success"] is True
    assert expected_change in result["changes"]
    assert updates
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_optimizer_config_setting_change_schedules_background_reoptimization(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(coordinator.set_settings({"allow_grid_charge": False}))

    assert result["success"] is True
    assert "config: ['allow_grid_charge']" in result["changes"]
    assert coordinator._config.allow_grid_charge is False
    assert updates[-1]["options"]["allow_grid_charge"] is False
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_grid_charge_advanced_settings_persist_and_reoptimize(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(
        coordinator.set_settings({
            "max_grid_charge_price": 30,
            "grid_charge_soc_cap": 80,
        })
    )

    assert result["success"] is True
    assert "config: ['max_grid_charge_price', 'grid_charge_soc_cap']" in result["changes"]
    assert coordinator._config.max_grid_charge_price == pytest.approx(0.30)
    assert coordinator._config.grid_charge_soc_cap == pytest.approx(0.80)
    assert updates[-1]["options"]["optimization_max_grid_charge_price"] == pytest.approx(0.30)
    assert updates[-1]["options"]["optimization_grid_charge_soc_cap"] == pytest.approx(0.80)
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_grid_charge_allowed_slots_apply_price_caps_before_lp_soc_cap(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_charge_w = 5000
    coordinator._config.max_grid_charge_price = 0.30
    coordinator._config.grid_charge_soc_cap = 0.80

    allowed = coordinator._grid_charge_allowed_slots(
        import_prices=[0.20, 0.20, 0.40, 0.20],
        solar_forecast=[5.0, 5.0, 0.0, 0.0],
        load_forecast=[0.0, 0.0, 0.0, 0.0],
        current_soc=0.79,
    )

    assert allowed == [True, True, False, True]


def test_globird_zerohero_groups_bonus_caps_by_local_date(
    opt_module,
    monkeypatch,
):
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 6, 20, 5, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerohero_start="18:00",
        globird_zerohero_end="21:00",
        globird_zerohero_export_cap_kwh=15.0,
        globird_zerohero_super_export_rate=0.15,
    )
    coordinator._config.horizon_hours = 48
    n = 48 * 12
    coordinator._last_price_timestamps = [
        start + timedelta(minutes=5 * idx) for idx in range(n)
    ]
    coordinator._actual_zerohero_bonus_export_kwh_today = 12.06

    coordinator._apply_zerohero_optimizer_inputs(
        [0.33] * n,
        [0.0] * n,
    )

    assert coordinator._last_zerohero_bonus_cap_kwh == pytest.approx(2.94)
    assert coordinator._last_export_bonus_caps_by_group == {
        "2026-08-06": pytest.approx(2.94),
        "2026-08-07": pytest.approx(15.0),
        "2026-08-08": pytest.approx(15.0),
    }
    assert {
        group
        for group in coordinator._last_export_bonus_group_ids
        if group is not None
    } == {"2026-08-06", "2026-08-07", "2026-08-08"}


def test_globird_zerohero_exhausted_today_keeps_future_bonus_windows(
    opt_module,
    monkeypatch,
):
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 6, 17, 0, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerohero_start="18:00",
        globird_zerohero_end="21:00",
        globird_zerohero_export_cap_kwh=15.0,
        globird_zerohero_super_export_rate=0.15,
    )
    n = 30 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps
    coordinator._actual_zerohero_bonus_export_kwh_today = 15.0
    import_prices = [0.33] * n

    coordinator._apply_zerohero_optimizer_inputs(import_prices, [0.0] * n)

    assert coordinator._last_zerohero_bonus_cap_kwh == pytest.approx(0.0)
    assert coordinator._last_export_bonus_caps_by_group == {
        "2026-08-07": pytest.approx(15.0),
    }
    current_slots = [
        idx
        for idx, timestamp in enumerate(timestamps)
        if timestamp.date() == start.date() and 18 <= timestamp.hour < 21
    ]
    future_slots = [
        idx
        for idx, timestamp in enumerate(timestamps)
        if timestamp.date() == (start + timedelta(days=1)).date()
        and 18 <= timestamp.hour < 21
    ]
    assert current_slots and future_slots
    assert coordinator._last_export_bonus_group_ids[current_slots[0]] is None
    assert coordinator._last_export_bonus_group_ids[future_slots[0]] == "2026-08-07"
    assert all(import_prices[idx] == pytest.approx(5.33) for idx in current_slots)
    assert _true_indexes(
        coordinator._battery_export_allowed_slots(n, [0.0] * n)
    ) == future_slots
    assert _true_indexes(
        coordinator._priority_export_slots_for_run(n, [0.0] * n)
    ) == future_slots


def test_globird_zerohero_same_day_keeps_remaining_bonus_cap(
    opt_module,
    monkeypatch,
):
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 6, 17, 0, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerohero_start="18:00",
        globird_zerohero_end="21:00",
        globird_zerohero_export_cap_kwh=15.0,
        globird_zerohero_super_export_rate=0.15,
    )
    n = 24 * 12
    coordinator._last_price_timestamps = [
        start + timedelta(minutes=5 * idx) for idx in range(n)
    ]
    coordinator._actual_zerohero_bonus_export_kwh_today = 6.0

    coordinator._apply_zerohero_optimizer_inputs(
        [0.33] * n,
        [0.0] * n,
    )

    assert coordinator._last_zerohero_bonus_cap_kwh == pytest.approx(9.0)
    assert coordinator._last_export_bonus_caps_by_group == {
        "2026-08-06": pytest.approx(9.0),
    }


def test_globird_zerohero_overnight_groups_slots_by_timestamp_local_date(
    opt_module,
    monkeypatch,
):
    """Overnight windows retain each slot's local calendar date as its group."""
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 6, 22, 55, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerohero_start="23:00",
        globird_zerohero_end="02:00",
        globird_zerohero_export_cap_kwh=15.0,
        globird_zerohero_super_export_rate=0.15,
    )
    n = 8 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps
    coordinator._actual_zerohero_bonus_export_kwh_today = 6.0

    coordinator._apply_zerohero_optimizer_inputs([0.33] * n, [0.0] * n)

    assert coordinator._last_export_bonus_caps_by_group == {
        "2026-08-06": pytest.approx(9.0),
        "2026-08-07": pytest.approx(15.0),
    }


def test_globird_zerocharge_limits_grid_charge_to_configured_window(
    opt_module,
    monkeypatch,
):
    monkeypatch.setattr(
        opt_module.dt_util,
        "now",
        lambda: datetime(
            2026,
            7,
            7,
            13,
            50,
            tzinfo=timezone(timedelta(hours=10)),
        ),
    )
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerocharge_start="11:00",
        globird_zerocharge_end="14:00",
        globird_zerocharge_import_cap_kwh=50.0,
    )
    coordinator._last_price_timestamps = [
        datetime(2026, 7, 7, 13, 50, tzinfo=timezone(timedelta(hours=10)))
        + timedelta(minutes=5 * idx)
        for idx in range(6)
    ]

    allowed = coordinator._grid_charge_allowed_slots(
        import_prices=[0.0] * 6,
        solar_forecast=[0.0] * 6,
        load_forecast=[0.0] * 6,
        current_soc=0.50,
    )

    assert allowed == [True, True, False, False, False, False]

    # 1550 kWh is July's fair-use guide, not a cap: charging stays allowed.
    coordinator._actual_zerocharge_import_kwh_today = 1550.0
    assert coordinator._grid_charge_allowed_slots(
        import_prices=[0.0] * 6,
        solar_forecast=[0.0] * 6,
        load_forecast=[0.0] * 6,
        current_soc=0.50,
    ) == [True, True, False, False, False, False]


def test_globird_zerocharge_past_monthly_guide_still_allows_tomorrow(
    opt_module,
    monkeypatch,
):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerohero_start="18:00",
        globird_zerohero_end="21:00",
        globird_zerohero_export_cap_kwh=15.0,
        globird_zerohero_super_export_rate=0.15,
        globird_zerocharge_start="11:00",
        globird_zerocharge_end="14:00",
        globird_zerocharge_import_cap_kwh=50.0,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 1, 17, 15, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    n = 24 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps
    coordinator._actual_zerocharge_import_kwh_today = 1550.0

    allowed = coordinator._grid_charge_allowed_slots(
        import_prices=[0.33] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.8] * n,
        current_soc=1.0,
    )

    tomorrow = (start + timedelta(days=1)).date()
    tomorrow_zerocharge = [
        idx
        for idx, timestamp in enumerate(timestamps)
        if timestamp.date() == tomorrow and 11 <= timestamp.hour < 14
    ]
    assert len(tomorrow_zerocharge) == 36
    assert all(allowed[idx] for idx in tomorrow_zerocharge), 'fair use: the guide never blocks charging'


def test_globird_zerocharge_uses_one_month_pool_for_multiple_local_days(
    opt_module,
    monkeypatch,
):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerohero_start="18:00",
        globird_zerohero_end="21:00",
        globird_zerohero_export_cap_kwh=15.0,
        globird_zerohero_super_export_rate=0.15,
        globird_zerocharge_start="11:00",
        globird_zerocharge_end="14:00",
        globird_zerocharge_import_cap_kwh=50.0,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 1, 17, 15, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    n = 24 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps
    coordinator._actual_zerocharge_import_kwh_today = 50.0
    import_prices = [0.33] * n
    export_prices = [0.0] * n

    coordinator._apply_zerohero_optimizer_inputs(import_prices, export_prices)

    month_key = "2026-08"
    # Fair use: the free-import bound is 1000 kWh a day, far above the guide.
    assert coordinator._last_zerocharge_bonus_cap_kwh == pytest.approx(30950.0)
    assert coordinator._last_import_bonus_caps_by_group == {
        month_key: pytest.approx(30950.0),
    }
    active_groups = {
        group
        for group in coordinator._last_import_bonus_group_ids
        if group is not None
    }
    assert active_groups == {month_key}


def test_globird_zerocharge_keeps_month_to_date_pool_across_local_days(
    opt_module,
    monkeypatch,
):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerocharge_start="11:00",
        globird_zerocharge_end="14:00",
        globird_zerocharge_import_cap_kwh=50.0,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 1, 10, 55, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    n = 30 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps
    coordinator._actual_zerocharge_import_kwh_today = 12.5

    coordinator._apply_zerohero_optimizer_inputs(
        [0.33] * n,
        [0.0] * n,
    )

    assert coordinator._last_import_bonus_caps_by_group == {
        "2026-08": pytest.approx(30987.5),
    }


def test_globird_overnight_zerocharge_stays_in_same_month_at_midnight(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerocharge_start="23:00",
        globird_zerocharge_end="02:00",
        globird_zerocharge_import_cap_kwh=50.0,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 1, 22, 55, tzinfo=aest)
    n = 4 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps

    coordinator._apply_zerohero_optimizer_inputs(
        [0.33] * n,
        [0.0] * n,
    )

    active_groups = {
        group
        for group in coordinator._last_import_bonus_group_ids
        if group is not None
    }
    assert active_groups == {"2026-08"}
    assert coordinator._last_import_bonus_caps_by_group == {
        "2026-08": pytest.approx(31000.0),
    }


def test_globird_zerocharge_splits_august_and_september_pools(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_custom",
        globird_zerocharge_start="11:00",
        globird_zerocharge_end="14:00",
        globird_zerocharge_import_cap_kwh=50.0,
    )
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 8, 31, 10, 55, tzinfo=aest)
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(48 * 12)]
    coordinator._last_price_timestamps = timestamps

    coordinator._apply_zerohero_optimizer_inputs(
        [0.33] * len(timestamps),
        [0.0] * len(timestamps),
    )

    assert coordinator._last_import_bonus_caps_by_group == {
        "2026-08": pytest.approx(31000.0),
        "2026-09": pytest.approx(30000.0),
    }


def test_globird_zerocharge_stale_forecast_does_not_reset_current_month_state(
    opt_module,
    monkeypatch,
):
    aest = timezone(timedelta(hours=10))
    now = datetime(2026, 9, 1, 0, 5, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_jul_2026",
    )
    coordinator._set_zerocharge_period_state(
        period_key="2026-09",
        import_kwh=100.0,
        credit_value=5.0,
    )
    stale_start = datetime(2026, 8, 31, 12, 0, tzinfo=aest)
    coordinator._last_price_timestamps = [
        stale_start + timedelta(minutes=5 * idx) for idx in range(48 * 12)
    ]

    coordinator._apply_zerohero_optimizer_inputs(
        [0.33] * len(coordinator._last_price_timestamps),
        [0.0] * len(coordinator._last_price_timestamps),
    )

    assert coordinator._actual_zerocharge_period_key == "2026-09"
    assert coordinator._actual_zerocharge_import_kwh_month == pytest.approx(100.0)
    assert coordinator._last_import_bonus_caps_by_group == {
        "2026-08": pytest.approx(31000.0),
        "2026-09": pytest.approx(29900.0),
    }


@pytest.mark.parametrize(
    ("settings", "expected_change"),
    [
        ({"charge_by_time_enabled": True}, "charge_by_time_enabled: True"),
        ({"charge_by_time_target_time": "16:00"}, "charge_by_time_target_time: 16:00"),
        ({"charge_by_time_target_soc": 80}, "charge_by_time_target_soc: 80%"),
        ({"profit_max_target_time": "16:00"}, "profit_max_target_time: 16:00"),
        ({"profit_max_target_soc": 80}, "profit_max_target_soc: 80%"),
    ],
)
def test_charge_by_time_setting_change_schedules_background_reoptimization(
    opt_module,
    settings,
    expected_change,
):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=False,
        charge_by_time_target_time="17:15",
        charge_by_time_target_soc=1.0,
    )
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(coordinator)
    published = []
    coordinator.get_api_data = lambda: {
        "charge_by_time_enabled": coordinator.charge_by_time_enabled,
        "config": {
            "charge_by_time_target_time": (
                coordinator._config.charge_by_time_target_time
            ),
            "charge_by_time_target_soc": int(
                round(coordinator._config.charge_by_time_target_soc * 100)
            ),
        },
    }
    coordinator.async_set_updated_data = published.append

    result = asyncio.run(coordinator.set_settings(settings))

    assert result["success"] is True
    assert expected_change in result["changes"]
    assert updates
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]
    if "target_time" in next(iter(settings)):
        assert coordinator._config.charge_by_time_target_time == "16:00"
    if "target_soc" in next(iter(settings)):
        assert coordinator._config.charge_by_time_target_soc == 0.8
    assert published == [coordinator.get_api_data()]
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_charge_by_time_switch_setter_publishes_when_optimizer_disabled(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=False,
    )
    _prepare_enabled_settings_coordinator(coordinator)
    coordinator._enabled = False
    published = []
    coordinator.get_api_data = lambda: {
        "charge_by_time_enabled": coordinator.charge_by_time_enabled,
    }
    coordinator.async_set_updated_data = published.append

    assert coordinator.set_charge_by_time_enabled(True) is True
    assert published == [{"charge_by_time_enabled": True}]

    assert coordinator.set_charge_by_time_enabled(True) is False
    assert published == [{"charge_by_time_enabled": True}]


def test_combined_charge_by_time_settings_publish_one_final_snapshot(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=False,
        charge_by_time_target_time="17:15",
        charge_by_time_target_soc=1.0,
    )
    _updates, _run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )
    published = []
    coordinator.get_api_data = lambda: {
        "charge_by_time_enabled": coordinator.charge_by_time_enabled,
        "config": {
            "charge_by_time_target_time": (
                coordinator._config.charge_by_time_target_time
            ),
            "charge_by_time_target_soc": int(
                round(coordinator._config.charge_by_time_target_soc * 100)
            ),
        },
    }
    coordinator.async_set_updated_data = published.append

    result = asyncio.run(
        coordinator.set_settings(
            {
                "charge_by_time_enabled": True,
                "charge_by_time_target_time": "16:00",
                "charge_by_time_target_soc": 80,
            }
        )
    )

    assert result["success"] is True
    assert published == [
        {
            "charge_by_time_enabled": True,
            "config": {
                "charge_by_time_target_time": "16:00",
                "charge_by_time_target_soc": 80,
            },
        }
    ]
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_startup_uses_fixed_optimization_interval_not_persisted_value():
    init_source = (ROOT / "custom_components" / "power_sync" / "__init__.py").read_text()

    assert "saved_interval_minutes = DEFAULT_OPTIMIZATION_INTERVAL" in init_source
    assert "CONF_OPTIMIZATION_INTERVAL, entry.data.get" not in init_source


def _covau_snapshot_dict() -> dict:
    return {
        "schema_version": 1,
        "parser_version": 1,
        "plan_id": "COV1117616MRE2@EME",
        "display_name": "SolarMax SA Residential TOU",
        "distributor": "SA Power Networks",
        "state": "SA",
        "effective_date": "2026-07-01T00:00:00Z",
        "withdrawn_date": None,
        "timezone_token": "AEST",
        "supply_c_per_day": 172.0,
        "import_periods": [
            {"start": "00:00", "end": "06:00", "c_per_kwh": 16.5},
            {"start": "06:00", "end": "15:00", "c_per_kwh": 35.17},
            {"start": "15:00", "end": "21:00", "c_per_kwh": 58.78},
            {"start": "21:00", "end": "24:00", "c_per_kwh": 35.17},
        ],
        "export_base_c_per_kwh": 5.0,
        "free_import_start": "11:00",
        "free_import_end": "14:00",
        "free_import_cap_kwh": 50.0,
        "premium_export_start": "18:00",
        "premium_export_end": "21:00",
        "premium_export_cap_kwh": 30.0,
        "premium_export_total_c_per_kwh": 15.0,
        "source_kind": "aer_cdr",
        "source_url": "https://example.test/covau",
        "source_last_updated": "2026-06-30T14:06:51Z",
        "content_hash": "fixture-hash",
        "manual": False,
    }


def test_covau_forecast_partitions_caps_by_adelaide_tariff_day(opt_module):
    now = datetime(2026, 5, 3, 0, 30, tzinfo=timezone.utc)  # 10:00 ACST
    opt_module.dt_util.now = lambda: now
    coordinator = _coordinator(
        opt_module,
        "covau",
        covau_plan_snapshot=_covau_snapshot_dict(),
    )
    coordinator.hass = SimpleNamespace(data={}, states=SimpleNamespace(get=lambda _eid: None))
    coordinator._config.horizon_hours = 48
    state = opt_module.QuotaLedgerState(
        tariff_day="2026-05-03",
        timezone_token="Australia/Adelaide",
        confidence="authoritative",
        settled_kwh={
            opt_module.COVAU_IMPORT_RULE_ID: 1.0,
            opt_module.COVAU_EXPORT_RULE_ID: 2.0,
        },
    )
    coordinator._ensure_covau_ledger(state, now=now)

    prices = coordinator._covau_price_forecast()

    assert prices is not None
    assert coordinator._last_zerocharge_bonus_cap_kwh == pytest.approx(99.0)
    assert coordinator._last_zerohero_bonus_cap_kwh == pytest.approx(58.0)
    assert coordinator._last_import_bonus_caps_by_group == {
        "2026-05-03": pytest.approx(49.0),
        "2026-05-04": pytest.approx(50.0),
    }
    assert coordinator._last_export_bonus_caps_by_group == {
        "2026-05-03": pytest.approx(28.0),
        "2026-05-04": pytest.approx(30.0),
    }
    timestamps = coordinator._pending_price_timestamps
    for bonuses in (
        coordinator._last_zerocharge_bonus_prices,
        coordinator._last_zerohero_bonus_prices,
    ):
        active = [timestamps[idx] for idx, value in enumerate(bonuses) if value > 0]
        assert active
        assert {
            opt_module.tariff_datetime(
                value,
                "Australia/Adelaide",
            ).date().isoformat()
            for value in active
        } == {"2026-05-03", "2026-05-04"}

    priority = coordinator._priority_export_slots_for_run(
        len(timestamps),
        prices[1],
    )
    priority_times = [timestamps[idx] for idx, value in enumerate(priority) if value]
    assert priority_times
    assert {
        opt_module.tariff_datetime(
            value,
            "Australia/Adelaide",
        ).date().isoformat()
        for value in priority_times
    } == {"2026-05-03", "2026-05-04"}

    saved = coordinator._quota_state_v2_to_save()
    assert saved["provider"] == "covau"
    assert saved["settled_kwh"][opt_module.COVAU_IMPORT_RULE_ID] == 1.0


@pytest.mark.parametrize("confidence", ["authoritative", "unknown"])
def test_covau_forecast_resets_exhausted_allowances_per_day(opt_module, confidence):
    now = datetime(2026, 5, 3, 9, 30, tzinfo=timezone.utc)  # 19:00 ACST
    opt_module.dt_util.now = lambda: now
    coordinator = _coordinator(
        opt_module,
        "covau",
        covau_plan_snapshot=_covau_snapshot_dict(),
    )
    coordinator.hass = SimpleNamespace(data={}, states=SimpleNamespace(get=lambda _eid: None))
    coordinator._config.horizon_hours = 24
    coordinator._ensure_covau_ledger(
        opt_module.QuotaLedgerState(
            tariff_day="2026-05-03",
            timezone_token="Australia/Adelaide",
            confidence=confidence,
            settled_kwh={
                opt_module.COVAU_IMPORT_RULE_ID: 50.0,
                opt_module.COVAU_EXPORT_RULE_ID: 30.0,
            },
        ),
        now=now,
    )
    prices = coordinator._covau_price_forecast()
    timestamps = coordinator._pending_price_timestamps
    tomorrow_import = timestamps.index(datetime(2026, 5, 4, 1, 30, tzinfo=timezone.utc))
    tomorrow_export = timestamps.index(datetime(2026, 5, 4, 8, 30, tzinfo=timezone.utc))
    trusted = confidence == "authoritative"
    assert coordinator._last_display_import_prices[tomorrow_import] == pytest.approx(
        0.0 if trusted else 0.3517
    )
    assert coordinator._last_display_export_prices[tomorrow_export] == pytest.approx(
        0.15 if trusted else 0.05
    )
    assert coordinator._last_display_export_prices[0] == pytest.approx(0.05)
    coordinator._apply_covau_optimizer_inputs(*prices)
    assert coordinator._last_import_bonus_caps_by_group == (
        {"2026-05-04": 50.0} if trusted else {}
    )
    assert coordinator._last_export_bonus_caps_by_group == (
        {"2026-05-04": 30.0} if trusted else {}
    )


def test_covau_cumulative_pcc_settlement_counts_only_matching_windows(opt_module):
    snapshot = _covau_snapshot_dict()
    options = {
        "covau_plan_snapshot": snapshot,
        "covau_import_energy_entity": "sensor.grid_import_energy",
        "covau_export_energy_entity": "sensor.grid_export_energy",
    }
    coordinator = _coordinator(opt_module, "covau", **options)
    first = datetime(2026, 5, 3, 1, 35, tzinfo=timezone.utc)  # 11:05 ACST
    previous = first - timedelta(minutes=5)
    states = {
        "sensor.grid_import_energy": SimpleNamespace(
            state="100.5",
            attributes={"unit_of_measurement": "kWh"},
            last_updated=first,
        ),
        "sensor.grid_export_energy": SimpleNamespace(
            state="200.5",
            attributes={"unit_of_measurement": "kWh"},
            last_updated=first,
        ),
    }
    coordinator.hass = SimpleNamespace(
        data={},
        states=SimpleNamespace(get=states.get),
    )
    state = opt_module.QuotaLedgerState(
        tariff_day="2026-05-03",
        timezone_token="Australia/Adelaide",
        confidence="authoritative",
        settled_kwh={
            opt_module.COVAU_IMPORT_RULE_ID: 0.0,
            opt_module.COVAU_EXPORT_RULE_ID: 0.0,
        },
        last_meter_kwh={"import": 100.0, "export": 200.0},
        last_sample_at={
            "import": previous.isoformat(),
            "export": previous.isoformat(),
        },
        source_kind={"import": "total_increasing", "export": "total_increasing"},
    )
    coordinator._ensure_covau_ledger(state, now=first)

    settled = coordinator._settle_covau_measurements(first, 0.0, 0.0)
    assert settled == {"import": pytest.approx(0.5), "export": 0.0}

    export_time = datetime(2026, 5, 3, 8, 35, tzinfo=timezone.utc)  # 18:05 ACST
    states["sensor.grid_import_energy"] = SimpleNamespace(
        state="100.5",
        attributes={"unit_of_measurement": "kWh"},
        last_updated=export_time,
    )
    states["sensor.grid_export_energy"] = SimpleNamespace(
        state="200.9",
        attributes={"unit_of_measurement": "kWh"},
        last_updated=export_time,
    )
    coordinator._covau_ledger.state.last_sample_at["export"] = (
        export_time - timedelta(minutes=5)
    ).isoformat()
    coordinator._covau_ledger.state.last_meter_kwh["export"] = 200.5
    settled = coordinator._settle_covau_measurements(export_time, 0.0, 0.0)
    assert settled == {"import": 0.0, "export": pytest.approx(0.4)}
    assert coordinator._covau_ledger.remaining_kwh(
        opt_module.COVAU_IMPORT_RULE_ID
    ) == pytest.approx(49.5)
    assert coordinator._covau_ledger.remaining_kwh(
        opt_module.COVAU_EXPORT_RULE_ID
    ) == pytest.approx(29.6)


def test_globird_legacy_status_is_preserved_while_dual_writing_quota_v2(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_current",
    )
    coordinator._last_cost_date = "2026-05-03"
    coordinator._actual_zerohero_bonus_export_kwh_today = 6.25
    coordinator._actual_zerocharge_import_kwh_today = 3.5

    legacy = coordinator._zerohero_cost_breakdown()
    quota_state = coordinator._quota_state_v2_to_save()

    assert legacy["status"] == "enabled"
    assert legacy["bonus_export_kwh_used"] == pytest.approx(6.25)
    assert quota_state["provider"] == "globird"
    assert quota_state["settled_kwh"][
        opt_module.GLOBIRD_QUOTA_EXPORT_RULE_ID
    ] == pytest.approx(6.25)
    assert quota_state["settled_kwh"][
        opt_module.GLOBIRD_QUOTA_IMPORT_RULE_ID
    ] == pytest.approx(3.5)


def test_globird_status_reports_calendar_month_pool(opt_module, monkeypatch):
    now = datetime(2026, 8, 3, 13, 0, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_jul_2026",
    )
    coordinator._actual_zerocharge_import_kwh_today = 50.0

    status = coordinator._zerohero_cost_breakdown()

    assert status["zerocharge_period_key"] == "2026-08"
    assert status["zerocharge_monthly_cap_kwh"] == pytest.approx(1550.0)
    assert status["zerocharge_import_kwh_used"] == pytest.approx(50.0)
    assert status["zerocharge_import_kwh_remaining"] == pytest.approx(1500.0)


def _true_indexes(slots: list[bool]) -> list[int]:
    return [idx for idx, value in enumerate(slots) if value]


def test_positive_export_prices_allowed_when_profit_max_off(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)

    assert coordinator._battery_export_allowed_slots(4, [0.0, 0.01, 0.08, -0.02]) == [
        False,
        True,
        True,
        False,
    ]
    assert coordinator._profit_max_terminal_weight() == 1.0


def test_global_export_floor_filters_every_provider_export_source(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._config.min_export_price = 0.10

    assert coordinator._battery_export_allowed_slots(
        4,
        [0.0999, 0.10, 0.25, 0.0],
    ) == [False, True, True, False]


def test_set_settings_treats_sub_cent_export_floor_as_cents(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    updates, _, background_tasks = _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(coordinator.set_settings({"min_export_price": 0.5}))

    assert result["success"] is True
    assert coordinator._config.min_export_price == pytest.approx(0.005)
    assert updates[-1]["data"]["optimization_min_export_price"] == pytest.approx(
        0.005
    )
    assert updates[-1]["options"][
        "optimization_min_export_price"
    ] == pytest.approx(0.005)
    assert background_tasks == ["powersync_settings_reoptimize"]


@pytest.mark.parametrize("value", [-0.1, float("nan"), "invalid"])
def test_set_settings_rejects_invalid_export_floor(opt_module, value):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    updates, _, background_tasks = _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(coordinator.set_settings({"min_export_price": value}))

    assert result["success"] is False
    assert "non-negative" in result["error"]
    assert updates == []
    assert background_tasks == []


def test_zero_export_floor_preserves_legacy_bonus_window_behavior(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._config.min_export_price = 0.0
    coordinator._saving_session_coordinator = SimpleNamespace(
        data={
            "sessions": [
                SimpleNamespace(
                    joined=True,
                    session_type="saving",
                    start=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
                    end=datetime(2026, 5, 3, 8, 35, tzinfo=timezone.utc),
                )
            ]
        }
    )

    assert coordinator._battery_export_allowed_slots(1, [0.0]) == [True]


def test_zero_backup_allowance_disables_external_energy_resource(opt_module):
    """The default 3.6 kW / 18:00-06:00 values are inert while the allowance is 0."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.entry_id = "entry-1"
    coordinator._config = opt_module.OptimizationConfig(interval_minutes=5)
    coordinator.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))

    assert coordinator._config.backup_energy_wh == 0
    assert coordinator._config.backup_energy_max_power_w > 0
    assert coordinator._external_energy_resource_config() is None


def test_external_energy_second_stage_offsets_only_native_home_import(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.entry_id = "entry-1"
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=5,
        backup_energy_wh=100,
        backup_energy_max_power_w=1000,
        backup_energy_start="18:00",
        backup_energy_end="19:00",
    )
    coordinator.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))

    class _Store:
        def __init__(self):
            self.saved = []

        async def async_load(self):
            return None

        async def async_save(self, value):
            self.saved.append(value)

    store = _Store()
    coordinator._external_energy_ledger_store = store
    coordinator._external_energy_ledger_loaded = False
    start = datetime(2026, 5, 3, 18, 0, tzinfo=timezone.utc)
    timestamps = [start, start + timedelta(minutes=5)]
    schedule = SimpleNamespace(predicted_cost=1.0, predicted_savings=0.0)
    result = SimpleNamespace(
        schedule=schedule,
        grid_import_w=[2000.0, 2000.0],
        grid_export_w=[0.0, 1000.0],
        lp_stats={},
    )

    returned = asyncio.run(
        coordinator._apply_external_energy_plan(
            result,
            timestamps=timestamps,
            native_home_load_w=[2000.0, 2000.0],
            solar_forecast_kw=[0.0, 0.0],
            avoided_import_prices=[0.10, 0.50],
            now=start,
        )
    )

    assert returned is result
    assert result.schedule is schedule
    assert result.grid_export_w == [0.0, 1000.0]
    assert result.grid_import_w == pytest.approx([1800.0, 1000.0])
    assert coordinator._last_external_energy_allocation.external_energy_kwh == pytest.approx(0.1)
    assert store.saved


@pytest.mark.parametrize("provider", ["amber", "aemo_vpp", "globird", "octopus", "nz"])
@pytest.mark.parametrize("profit_max", [False, True])
def test_positive_export_prices_allowed_for_all_providers(
    opt_module,
    provider,
    profit_max,
):
    coordinator = _coordinator(opt_module, provider, profit_max=profit_max)

    slots = coordinator._battery_export_allowed_slots(
        6,
        [0.0, -0.02, 0.01, 0.08, 0.12, None],
    )

    assert _true_indexes(slots) == [2, 3, 4]


def test_zerohero_positive_base_fit_does_not_allow_export_outside_bonus_window(
    opt_module,
):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_current",
    )
    coordinator._last_zerohero_bonus_cap_kwh = 5.0
    coordinator._last_price_timestamps = [
        datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * idx)
        for idx in range(48)
    ]

    slots = coordinator._battery_export_allowed_slots(48, [0.05] * 48)

    assert _true_indexes(slots) == list(range(6, 42))


def test_tesla_tariff_auto_activates_grandfathered_zerohero_priority(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="not_zerohero",
    )
    coordinator._tariff_schedule = {
        "plan_name": "Zerohero",
        "buy_rates": {"ON_PEAK": 0.53, "SUPER_OFF_PEAK": 0.0},
        "sell_rates": {"ON_PEAK": 0.10, "SUPER_OFF_PEAK": 0.0},
        "tou_periods": {
            "ON_PEAK": [
                {"fromHour": 18, "fromMinute": 0, "toHour": 21, "toMinute": 0}
            ],
            "SUPER_OFF_PEAK": [
                {"fromHour": 11, "fromMinute": 0, "toHour": 14, "toMinute": 0}
            ],
        },
    }
    coordinator._last_price_timestamps = [
        datetime(2026, 8, 4, 17, 30, tzinfo=timezone.utc)
        + timedelta(minutes=5 * idx)
        for idx in range(48)
    ]
    import_prices = [0.53] * 48
    export_prices = [0.0] * 48
    for idx in range(6, 42):
        export_prices[idx] = 0.10

    config = coordinator._zerohero_config()
    coordinator._apply_zerohero_optimizer_inputs(import_prices, export_prices)
    priority_slots = coordinator._priority_export_slots_for_run(48, export_prices)

    assert config is not None
    assert config.plan == "zerohero_pre_jul_2026"
    assert config.zerocharge_start == "11:00"
    assert _true_indexes(priority_slots) == list(range(6, 42))


def test_zerohero_bonus_window_is_priority_export_while_cap_remains(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_current",
    )
    coordinator._last_zerohero_bonus_cap_kwh = 5.0
    coordinator._last_price_timestamps = [
        datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * idx)
        for idx in range(48)
    ]

    export_allowed = coordinator._battery_export_allowed_slots(48, [0.05] * 48)
    priority_slots = coordinator._priority_export_slots_for_run(48, [0.05] * 48)

    assert _true_indexes(export_allowed) == list(range(6, 42))
    assert _true_indexes(priority_slots) == list(range(6, 42))


def test_zerohero_priority_export_survives_lost_no_import_credit(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_current",
    )
    coordinator._actual_zerohero_import_kwh_today = 1.0
    coordinator._actual_zerohero_bonus_export_kwh_today = 6.0
    coordinator._last_price_timestamps = [
        datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * idx)
        for idx in range(48)
    ]
    import_prices = [0.40] * 48
    export_prices = [0.05] * 48

    coordinator._apply_zerohero_optimizer_inputs(import_prices, export_prices)
    export_allowed = coordinator._battery_export_allowed_slots(48, export_prices)
    priority_slots = coordinator._priority_export_slots_for_run(48, export_prices)

    assert coordinator._zerohero_credit_lost()
    assert coordinator._last_zerohero_bonus_cap_kwh == pytest.approx(9.0)
    assert _true_indexes(export_allowed) == list(range(6, 42))
    assert _true_indexes(priority_slots) == list(range(6, 42))


def test_zerohero_priority_export_disabled_when_bonus_cap_exhausted(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_current",
    )
    coordinator._last_zerohero_bonus_cap_kwh = 0.0
    coordinator._last_price_timestamps = [
        datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * idx)
        for idx in range(48)
    ]

    export_allowed = coordinator._battery_export_allowed_slots(48, [0.05] * 48)
    priority_slots = coordinator._priority_export_slots_for_run(48, [0.05] * 48)

    assert export_allowed == [False] * 48
    assert priority_slots == [False] * 48


def test_flow_power_profit_window_is_priority_export(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        flow_power_state="NSW1",
    )

    slots = coordinator._priority_export_slots_for_run(288, [0.45] * 288)

    assert _true_indexes(slots) == list(range(108, 132))


def test_agl_reward_window_is_priority_export_only_with_a_usable_rate(opt_module):
    coordinator = _coordinator(opt_module, "agl")
    n = 51
    coordinator._last_price_timestamps = [
        datetime(2026, 7, 31, 16, 55, tzinfo=timezone.utc)
        + timedelta(minutes=5 * idx)
        for idx in range(n)
    ]
    export_prices = [0.26] * n
    export_prices[12] = 0.0

    slots = coordinator._priority_export_slots_for_run(n, export_prices)

    expected = list(range(1, 49))
    expected.remove(12)
    assert _true_indexes(slots) == expected


def test_flow_power_happy_hour_is_priority_export_without_profit_max(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=False,
        flow_power_state="NSW1",
    )

    slots = coordinator._priority_export_slots_for_run(288, [0.45] * 288)

    assert _true_indexes(slots) == list(range(108, 132))


def test_flow_power_extended_happy_hour_uses_selected_end(opt_module):
    """The four-hour plan extends priority export through the 21:00 slot."""
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        flow_power_state="NSW1",
        flow_power_happy_hour_end="21:30",
    )

    slots = coordinator._flow_power_export_window_slots(288)

    assert _true_indexes(slots) == list(range(108, 156))


def test_solar_only_charge_does_not_use_median_import_as_acquisition_cost(
    opt_module,
):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = True
    coordinator._actual_charge_kwh_today = 31.0
    coordinator._actual_discharge_kwh_today = 0.5
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.43],
        current_soc=0.94,
        capacity_wh=32_000,
    )

    assert acquisition_cost == 0.0
    assert coordinator._last_acquisition_cost_known_zero is True
    assert coordinator._last_acquisition_cost_diagnostics["known_zero_cost"] is True


def test_solar_top_up_blends_unknown_carry_over_with_free_solar(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = True
    coordinator._actual_charge_kwh_today = 9.4
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.41],
        current_soc=0.94,
        capacity_wh=32_000,
    )

    current_stored_energy_kwh = 0.94 * 32.0
    expected_unknown_fraction = (
        current_stored_energy_kwh - 9.4
    ) / current_stored_energy_kwh
    assert acquisition_cost == pytest.approx(0.43 * expected_unknown_fraction)


def test_solar_filled_battery_does_not_price_entire_overnight_reserve(
    opt_module,
):
    """Regression for Discord #338 after the v2.12.999 provenance fix."""
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = True
    coordinator._actual_charge_kwh_today = 25.6
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.41],
        current_soc=1.0,
        capacity_wh=32_000,
    )

    # The 20% overnight remainder stays conservatively valued, while the 80%
    # measured solar charge is free. Happy Hour's 35c rate is therefore not
    # vetoed by applying the 43c proxy to the full battery.
    assert acquisition_cost == pytest.approx(0.43 * 0.20)
    assert acquisition_cost < 0.35


def test_mixed_solar_and_grid_charge_blends_current_inventory_provenance(
    opt_module,
):
    """Ticket #338: a small measured grid top-up must not price all storage."""
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = True
    coordinator._actual_charge_kwh_today = 19.17
    coordinator._actual_discharge_kwh_today = 2.61
    coordinator._actual_grid_charge_kwh_today = 0.0284
    coordinator._actual_grid_charge_cost_today = 0.0119
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "energy_summary": {
                "charge_today_kwh": 19.17,
                "discharge_today_kwh": 2.61,
                "grid_import_today_kwh": 0.03,
            }
        }
    )

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.434, 0.532, 0.434],
        current_soc=1.0,
        capacity_wh=24_200,
    )

    expected = (0.0119 + (24.2 - 16.5316 - 0.0284) * 0.434) / 24.2
    assert acquisition_cost == pytest.approx(expected)
    assert acquisition_cost < 0.35


def test_unknown_charge_provenance_keeps_median_import_acquisition_cost(
    opt_module,
):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = False
    coordinator._actual_charge_kwh_today = 31.0
    coordinator._actual_discharge_kwh_today = 0.5
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.41],
        current_soc=0.94,
        capacity_wh=32_000,
    )

    assert acquisition_cost == pytest.approx(0.43)
    assert coordinator._last_acquisition_cost_known_zero is False
    assert coordinator._last_acquisition_cost_diagnostics["known_zero_cost"] is False


def test_dynamic_price_padding_does_not_reprice_unknown_inventory(opt_module):
    """Ticket #334: repeated tail padding is not acquisition provenance.

    Amber can extend its real forecast from one solve to the next.  The LP pads
    the remaining 48-hour horizon with the final known price, but those copied
    slots must not dominate the proxy cost assigned to energy already stored in
    the battery.
    """
    coordinator = _coordinator(opt_module, "amber")
    coordinator._grid_charge_tracking_known = False
    real_prices = [0.10] * 195 + [0.40] * 31
    padded_lp_prices = real_prices + [0.40] * (576 - len(real_prices))
    coordinator._last_acquisition_reference_import_prices = real_prices

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=coordinator._acquisition_reference_prices_for_run(
            padded_lp_prices
        ),
        current_soc=0.80,
        capacity_wh=10_000,
    )

    assert acquisition_cost == pytest.approx(0.10)
    assert coordinator._last_acquisition_cost_diagnostics == {
        "cost_kwh": 0.10,
        "source": "median_reference_fallback",
        "known_zero_cost": False,
        "reference_price_slots": 226,
        "reference_price_median_kwh": 0.10,
        "tracking_known": False,
        "current_stored_energy_kwh": 8.0,
        "actual_charge_kwh_today": 0.0,
        "actual_discharge_kwh_today": 0.0,
        "actual_grid_charge_kwh_today": 0.0,
        "actual_grid_charge_cost_today": 0.0,
        "measured_grid_unit_cost_kwh": None,
        "full_day_energy_summary": None,
        "proven_solar_candidates_kwh": [],
        "unknown_carry_over_kwh": 8.0,
    }


def test_acquisition_reference_falls_back_when_unpadded_prices_are_unavailable(
    opt_module,
):
    """Legacy/lightweight coordinators retain the conservative fallback."""
    coordinator = _coordinator(opt_module, "amber")

    assert coordinator._acquisition_reference_prices_for_run([0.21, 0.34]) == [
        0.21,
        0.34,
    ]


def test_optimizer_solve_debug_record_contains_decisive_export_inputs(opt_module):
    """Ticket #334: one DEBUG record carries provenance, arrays, and masks."""
    coordinator = _coordinator(opt_module, "amber")
    coordinator._last_acquisition_reference_import_prices = [0.10, 0.20]
    coordinator._last_acquisition_cost_diagnostics = {
        "source": "median_reference_fallback",
        "reference_price_slots": 2,
    }
    timestamps = [
        datetime(2026, 9, 4, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 9, 4, 6, 5, tzinfo=timezone.utc),
    ]
    result = SimpleNamespace(
        solver_used="highs",
        feasible=True,
        objective_value=1.234567891,
        lp_stats={
            "battery_export_constraints": {
                "active_reasons": ["acquisition_cost"],
                "acquisition_blocked_periods": 1,
            }
        },
        schedule=SimpleNamespace(
            actions=[
                SimpleNamespace(action="self_consumption"),
                SimpleNamespace(action="export"),
            ]
        ),
        battery_to_grid_w=[0.0, 5000.0],
        grid_export_w=[0.0, 4500.0],
    )

    record = coordinator._optimizer_solve_debug_record(
        solve_timestamp=timestamps[0],
        schedule_timestamps=timestamps,
        acquisition_cost_kwh=0.15,
        effective_acquisition_costs=[0.15, 0.10],
        import_prices=[0.10, 0.20],
        export_prices=[0.12, 0.30],
        export_bonus_prices=[0.0, 0.0],
        import_bonus_prices=[0.0, 0.0],
        battery_export_allowed=[True, True],
        priority_export_slots=[False, True],
        hard_battery_charge_blocked=[False, True],
        profit_max_solar_export_slots=[False, True],
        battery_charge_blocked=[False, True],
        grid_charge_allowed=[True, False],
        result=result,
    )

    assert record["schema"] == "powersync_optimizer_solve_v1"
    assert record["acquisition"]["cost_kwh"] == pytest.approx(0.15)
    assert record["acquisition"]["reference_import_prices"] == [0.10, 0.20]
    assert record["lp_inputs"]["priority_export"] == [0, 1]
    assert record["lp_inputs"]["effective_export_prices"] == [0.12, 0.30]
    assert record["lp_inputs"]["base_effective_acquisition_costs"] == [
        0.15,
        0.10,
    ]
    assert record["lp_inputs"]["base_acquisition_blocked"] == [1, 0]
    assert record["lp_inputs"]["combined_battery_charge_blocked"] == [0, 1]
    assert record["result"]["battery_export_constraints"][
        "acquisition_blocked_periods"
    ] == 1
    assert record["result"]["actions"] == ["self_consumption", "export"]


def test_unknown_charge_provenance_blends_main_energy_summary(opt_module):
    """Use full-day counters when the private tracking state was lost."""
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = False
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "energy_summary": {
                "pv_today_kwh": 37.07,
                "grid_import_today_kwh": 0.03,
                "charge_today_kwh": 17.86,
                "discharge_today_kwh": 2.18,
            }
        }
    )

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.43],
        current_soc=1.0,
        capacity_wh=24_200,
    )

    stored_energy_kwh = 24.2
    proven_solar_kwh = 17.86 - 2.18 - 0.03
    expected_unknown_fraction = (
        stored_energy_kwh - proven_solar_kwh
    ) / stored_energy_kwh
    assert acquisition_cost == pytest.approx(0.43 * expected_unknown_fraction)
    assert acquisition_cost < 0.35


def test_incomplete_private_tracking_uses_main_energy_summary(opt_module):
    """A newly enabled optimizer can have known-but-partial private totals."""
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = True
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "energy_summary": {
                "pv_today_kwh": 37.07,
                "grid_import_today_kwh": 0.03,
                "charge_today_kwh": 17.86,
                "discharge_today_kwh": 2.18,
            }
        }
    )

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.43],
        current_soc=1.0,
        capacity_wh=24_200,
    )

    assert acquisition_cost < 0.35


@pytest.mark.parametrize(
    "energy_summary",
    [
        {"charge_today_kwh": 10.0, "discharge_today_kwh": 2.0},
        {
            "charge_today_kwh": 10.0,
            "discharge_today_kwh": 2.0,
            "grid_import_today_kwh": -0.1,
        },
        {
            "charge_today_kwh": 10.0,
            "discharge_today_kwh": 2.0,
            "grid_import_today_kwh": "unknown",
        },
        {
            "charge_today_kwh": True,
            "discharge_today_kwh": False,
            "grid_import_today_kwh": False,
        },
    ],
)
def test_unknown_charge_provenance_keeps_conservative_fallback_for_bad_summary(
    opt_module,
    energy_summary,
):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = False
    coordinator.energy_coordinator = SimpleNamespace(
        data={"energy_summary": energy_summary}
    )

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.43],
        current_soc=1.0,
        capacity_wh=24_200,
    )

    assert acquisition_cost == pytest.approx(0.43)


def test_unknown_charge_provenance_caps_proven_solar_at_current_inventory(
    opt_module,
):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = False
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "energy_summary": {
                "charge_today_kwh": 100.0,
                "discharge_today_kwh": 0.0,
                "grid_import_today_kwh": 0.0,
            }
        }
    )

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.43],
        current_soc=0.5,
        capacity_wh=10_000,
    )

    assert acquisition_cost == pytest.approx(0.0)


def test_all_grid_charge_keeps_measured_acquisition_cost(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._grid_charge_tracking_known = True
    # All of the currently stored inventory is known to be grid-origin.
    coordinator._actual_charge_kwh_today = 30.08
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator._actual_grid_charge_kwh_today = 30.08
    coordinator._actual_grid_charge_cost_today = 12.032

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.532, 0.41],
        current_soc=0.94,
        capacity_wh=32_000,
    )

    assert acquisition_cost == pytest.approx(0.40)


class _ProvenanceStore:
    def __init__(self, data=None):
        self.data = data
        self.delayed_callback = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data

    def async_delay_save(self, callback, _delay):
        self.delayed_callback = callback


def _provenance_coordinator(opt_module, store=None):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._battery_provenance_store = store or _ProvenanceStore()
    coordinator._actual_grid_charge_kwh_today = 0.0
    coordinator._actual_grid_charge_cost_today = 0.0
    coordinator._grid_charge_tracking_known = False
    coordinator._battery_provenance_solar_kwh = 0.0
    coordinator._battery_provenance_grid_kwh = 0.0
    coordinator._battery_provenance_grid_cost = 0.0
    coordinator._battery_provenance_unknown_kwh = 0.0
    coordinator._battery_provenance_available = False
    coordinator._battery_provenance_last_soc = None
    coordinator._battery_provenance_last_capacity_wh = None
    coordinator._battery_provenance_last_observed_at = None
    coordinator._battery_provenance_reconciliation = "uninitialized"
    return coordinator


class _AcquisitionCostCaptured(BaseException):
    """Stop the real solve at its acquisition-cost input, before any commands."""


def _charging_solve_coordinator(opt_module, monkeypatch, clock):
    coordinator = _provenance_coordinator(opt_module)
    coordinator._entry.entry_id = coordinator.entry_id
    coordinator._config.battery_capacity_wh = 27_000
    coordinator._battery_specs_source = "configured"
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._optimizer = SimpleNamespace(apply_resolved_parameters=lambda _: None)
    coordinator._battery_efficiency_learner = SimpleNamespace(
        ensure_topology=lambda _: False,
        resolved_parameters=lambda **_: None,
    )
    coordinator._battery_efficiency_topology_fingerprint = lambda _: "two-pw2"
    coordinator._observe_battery_efficiency = lambda **_: None
    coordinator._energy_telemetry_ready = lambda: True
    coordinator._capture_provider_quota_measurements_before_plan = lambda: None
    coordinator._provider_priced_reference_prices = lambda: [0.2986]
    coordinator._last_import_prices = [0.093]
    coordinator._last_export_prices = [0.125]
    coordinator._last_display_import_prices = [0.093]
    coordinator._last_display_export_prices = [0.125]
    coordinator._last_cost_date = None
    coordinator._last_cost_tracking_time = None
    coordinator._schedule_cost_save = lambda: None
    coordinator._get_energy_data = lambda: clock["data"]
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: clock["now"])

    async def no_restore():
        return False

    async def restored():
        return True

    async def no_forecast():
        return []

    async def prices():
        return ([0.093], [0.125])

    coordinator._wait_for_deferred_enable_restore = restored
    coordinator._wait_for_restart_force_restore = no_restore
    coordinator._refresh_ev_forecast_inputs = no_forecast
    coordinator._get_price_forecast = prices
    coordinator._get_solar_forecast = no_forecast
    coordinator._get_load_forecast = no_forecast
    acquisition_cost = coordinator._acquisition_cost_for_run

    def capture_cost(**kwargs):
        clock["acquisition_cost"] = acquisition_cost(**kwargs)
        raise _AcquisitionCostCaptured

    coordinator._acquisition_cost_for_run = capture_cost
    return coordinator


def _run_to_acquisition_cost(coordinator):
    # Exercise the actual forecast/state/reconciliation ordering. Stop before
    # the solver and hardware; all interval accounting methods remain real.
    with pytest.raises(_AcquisitionCostCaptured):
        asyncio.run(coordinator._run_optimization.__wrapped__(coordinator))


@pytest.mark.parametrize(("seconds", "efficiency"), [(50, 1.0), (50, 0.93), (10, 0.93)])
def test_charging_solves_preserve_measured_origin_before_pricing(
    opt_module, monkeypatch, seconds, efficiency
):
    """Ticket #123: ordinary and short solves must not duplicate SOC rises."""
    clock = {
        "now": datetime(2026, 10, 23, 11, 9, tzinfo=timezone.utc),
        "data": {"battery_level": 12.3, "battery_power": -10.0,
                 "grid_power": 6.0, "solar_power": 4.0},
    }
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    coordinator._config.backup_reserve = 0.0  # price the whole ledger, none held in reserve
    _run_to_acquisition_cost(coordinator)
    coordinator._track_actual_cost()  # end-of-solve initialization
    opening_kwh = 0.123 * 27
    # A restored ledger is usable from the first charging interval.
    coordinator._battery_provenance_available = True
    expected_solar, expected_grid, expected_cost = 0.0, 0.0, 0.0
    expected_unknown = opening_kwh

    for _ in range(60):
        clock["now"] += timedelta(seconds=seconds)
        input_kwh = 10.0 * seconds / 3600
        stored_kwh = input_kwh * efficiency
        clock["data"]["battery_level"] += stored_kwh / 27 * 100
        expected_solar += input_kwh * 0.4
        expected_grid += input_kwh * 0.6
        expected_cost += input_kwh * 0.6 * 0.093
        _run_to_acquisition_cost(coordinator)
        coordinator._track_actual_cost()  # existing post-solve/refresh path

    assert coordinator._battery_provenance_unknown_kwh <= opening_kwh + 1e-6
    assert coordinator._actual_charge_kwh_today == pytest.approx(10 * seconds / 60)
    assert coordinator._actual_grid_charge_kwh_today == pytest.approx(6 * seconds / 60)
    assert coordinator._actual_grid_charge_cost_today == pytest.approx(
        6 * seconds / 60 * 0.093
    )
    # Reconcile cumulative charge once against the opening inventory. Repeated
    # per-sample loss trimming discarded sources before later SOC catch-up.
    ratio = (clock["data"]["battery_level"] / 100 * 27) / (
        opening_kwh + expected_solar + expected_grid
    )
    expected_solar *= ratio
    expected_grid *= ratio
    expected_cost *= ratio
    expected_unknown *= ratio
    assert coordinator._battery_provenance_grid_kwh == pytest.approx(expected_grid)
    assert coordinator._battery_provenance_solar_kwh == pytest.approx(expected_solar)
    assert coordinator._battery_provenance_grid_cost == pytest.approx(expected_cost)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(expected_unknown)
    assert coordinator._battery_provenance_total_kwh() == pytest.approx(
        clock["data"]["battery_level"] / 100 * 27
    )
    expected_cost = (
        coordinator._battery_provenance_grid_cost
        + coordinator._battery_provenance_unknown_kwh * 0.2986
    ) / coordinator._battery_provenance_total_kwh()
    assert clock["acquisition_cost"] == pytest.approx(expected_cost)
    if seconds == 50:
        # This inventory can clear the reported evening price under the
        # existing acquisition-cost rule; no export policy changes are needed.
        assert clock["acquisition_cost"] < 0.125


@pytest.mark.parametrize("power", [-6.0, 6.0])
def test_cached_energy_snapshots_preserve_solar_origin(
    opt_module, monkeypatch, power
):
    """Repeated solves between telemetry updates must not replace solar with unknown."""
    opening = datetime(2026, 10, 27, 6, 0, tzinfo=timezone.utc)
    clock = {"now": opening, "data": {
        "battery_level": 50.0, "battery_power": power,
        "grid_power": 0.0, "solar_power": max(0.0, -power),
        "last_update": opening,
    }}
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 13.5
    _run_to_acquisition_cost(coordinator)

    for i in range(1, 61):
        clock["now"] = opening + timedelta(seconds=30 * i)
        if i % 2 == 0:
            clock["data"]["last_update"] = clock["now"]
            clock["data"]["battery_level"] = (
                50.0 - power * (30 * i / 3600) / 27 * 100
            )
        _run_to_acquisition_cost(coordinator)
        coordinator._track_actual_cost()  # regular refresh of the same snapshot

    assert coordinator._battery_provenance_solar_kwh == pytest.approx(13.5 - power * 0.5)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.0, abs=1e-6)
    assert coordinator._actual_charge_kwh_today == pytest.approx(max(0, -power) * 0.5)
    assert coordinator._actual_discharge_kwh_today == pytest.approx(max(0, power) * 0.5)
    assert clock["acquisition_cost"] == pytest.approx(0.0, abs=1e-6)
    assert coordinator._last_acquisition_cost_known_zero is True


def test_observation_settlement_preserves_wall_clock_quota_time(opt_module, monkeypatch):
    opening = datetime(2026, 10, 27, 6, 0, tzinfo=timezone.utc)
    clock = {"now": opening, "data": {
        "battery_level": 50.0, "battery_power": -6.0,
        "grid_power": 6.0, "solar_power": 0.0, "last_update": opening,
    }}
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 13.5
    _run_to_acquisition_cost(coordinator)
    quota_times = []
    coordinator._settle_flow_power_measurements = (
        lambda now, *_: quota_times.append(now) or {"import": 0.0, "export": 0.0}
    )
    coordinator._ensure_flow_power_ledger = lambda **_: None

    clock["now"] += timedelta(seconds=90)
    clock["data"]["last_update"] += timedelta(seconds=60)
    clock["data"]["battery_level"] += 0.1 / 27 * 100
    _run_to_acquisition_cost(coordinator)

    assert coordinator._actual_grid_charge_kwh_today == pytest.approx(0.1)
    assert coordinator._battery_provenance_grid_kwh == pytest.approx(0.1)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.0, abs=1e-6)
    assert quota_times == [clock["now"]]
    _run_to_acquisition_cost(coordinator)  # same source snapshot cannot settle again
    assert coordinator._actual_grid_charge_kwh_today == pytest.approx(0.1)
    assert quota_times == [clock["now"]]


def test_old_observation_after_missing_data_does_not_reset_cost_day(opt_module, monkeypatch):
    opening = datetime(2026, 10, 27, 23, 59, tzinfo=timezone.utc)
    clock = {"now": opening, "data": {
        "battery_level": 50.0, "battery_power": -6.0,
        "grid_power": 0.0, "solar_power": 6.0, "last_update": opening,
    }}
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    _run_to_acquisition_cost(coordinator)
    data = clock["data"]
    for _ in range(2):
        clock["now"] += timedelta(seconds=60)
        data["last_update"] = clock["now"]
        coordinator._track_actual_cost(force=True)
    assert coordinator._actual_charge_kwh_today == pytest.approx(0.1)
    clock["now"] += timedelta(seconds=30)
    clock["data"] = None
    coordinator._track_actual_cost(force=True)
    clock["data"] = data
    data["last_update"] = opening
    coordinator._track_actual_cost(force=True)

    assert coordinator._last_cost_date == "2026-10-28"
    assert coordinator._last_cost_tracking_time == clock["now"]
    assert coordinator._actual_charge_kwh_today == pytest.approx(0.1)


def test_cached_observation_still_resets_daily_counters_at_midnight(opt_module, monkeypatch):
    opening = datetime(2026, 10, 27, 23, 58, tzinfo=timezone.utc)
    clock = {"now": opening, "data": {
        "battery_level": 50.0, "battery_power": -6.0,
        "grid_power": 0.0, "solar_power": 6.0, "last_update": opening,
    }}
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    _run_to_acquisition_cost(coordinator)
    clock["now"] += timedelta(seconds=60)
    clock["data"]["last_update"] = clock["now"]
    coordinator._track_actual_cost(force=True)
    assert coordinator._actual_charge_kwh_today == pytest.approx(0.1)
    clock["now"] += timedelta(minutes=2)
    _run_to_acquisition_cost(coordinator)

    assert coordinator._last_cost_date == "2026-10-28"
    assert coordinator._actual_charge_kwh_today == 0.0
    assert coordinator._last_cost_tracking_time == clock["now"].replace(minute=0)
    # The next fresh observation accounts only for the new day's interval.
    clock["data"]["last_update"] = clock["now"]
    coordinator._track_actual_cost(force=True)
    assert coordinator._actual_charge_kwh_today == pytest.approx(0.1)


def test_timestamped_gap_keeps_unobserved_charge_unknown(opt_module, monkeypatch):
    opening = datetime(2026, 10, 27, 6, 0, tzinfo=timezone.utc)
    clock = {"now": opening, "data": {
        "battery_level": 50.0, "battery_power": -6.0,
        "grid_power": 0.0, "solar_power": 6.0, "last_update": opening,
    }}
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    coordinator._config.backup_reserve = 0.0  # price the whole ledger, none held in reserve
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 13.5
    _run_to_acquisition_cost(coordinator)
    for _ in range(11):
        clock["now"] += timedelta(seconds=60)
        _run_to_acquisition_cost(coordinator)
    clock["data"]["last_update"] = clock["now"]
    clock["data"]["battery_level"] += 1.1 / 27 * 100
    _run_to_acquisition_cost(coordinator)

    assert coordinator._battery_provenance_solar_kwh == pytest.approx(13.5)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(1.1)
    assert coordinator._actual_charge_kwh_today == pytest.approx(1.0)  # ten-minute cap
    assert clock["acquisition_cost"] > 0.0


def test_solve_settlement_preserves_refresh_guard_and_post_solve_interval(
    opt_module, monkeypatch
):
    clock = {
        "now": datetime(2026, 10, 23, 11, 9, tzinfo=timezone.utc),
        "data": {"battery_level": 12.3, "battery_power": -10.0,
                 "grid_power": 6.0, "solar_power": 4.0},
    }
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    _run_to_acquisition_cost(coordinator)
    coordinator._track_actual_cost()
    coordinator._battery_provenance_available = True

    def advance(seconds):
        clock["now"] += timedelta(seconds=seconds)
        clock["data"]["battery_level"] += 10 * seconds / 3600 / 27 * 100

    advance(10)
    coordinator._track_actual_cost()  # regular refresh still coalesces <30s
    assert coordinator._actual_charge_kwh_today == 0.0
    _run_to_acquisition_cost(coordinator)
    assert coordinator._actual_charge_kwh_today == pytest.approx(10 * 10 / 3600)
    # A slow solve can accumulate another real interval before its existing
    # closing tracker, and the next immediate solve must not count it again.
    advance(40)
    coordinator._track_actual_cost()
    _run_to_acquisition_cost(coordinator)
    coordinator._track_actual_cost()
    assert coordinator._actual_charge_kwh_today == pytest.approx(10 * 50 / 3600)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.123 * 27)
    assert coordinator._battery_provenance_grid_cost == pytest.approx(6 * 50 / 3600 * 0.093)


@pytest.mark.parametrize("boundary", ["first_measurement", "missing_prices", "long_gap"])
def test_solve_settlement_keeps_unobserved_energy_unknown(
    opt_module, monkeypatch, boundary
):
    clock = {
        "now": datetime(2026, 10, 23, 11, 9, tzinfo=timezone.utc),
        "data": {"battery_level": 12.3, "battery_power": -10.0,
                 "grid_power": 6.0, "solar_power": 4.0},
    }
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    _run_to_acquisition_cost(coordinator)
    coordinator._track_actual_cost()
    if boundary != "first_measurement":
        coordinator._battery_provenance_available = True
    if boundary == "missing_prices":
        coordinator._last_import_prices = []
    seconds = 650 if boundary == "long_gap" else 50
    clock["now"] += timedelta(seconds=seconds)
    clock["data"]["battery_level"] += 1 / 27 * 100
    _run_to_acquisition_cost(coordinator)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.123 * 27 + 1)
    assert coordinator._battery_provenance_grid_kwh == 0.0
    assert coordinator._battery_provenance_solar_kwh == 0.0
    assert coordinator._battery_provenance_grid_cost == 0.0
    assert clock["acquisition_cost"] == pytest.approx(0.2986)


def test_forced_settlement_missing_data_and_nonpositive_time_do_not_invent_origin(
    opt_module, monkeypatch
):
    clock = {
        "now": datetime(2026, 10, 23, 11, 9, tzinfo=timezone.utc),
        "data": {"battery_level": 12.3, "battery_power": -10.0,
                 "grid_power": 6.0, "solar_power": 4.0},
    }
    coordinator = _charging_solve_coordinator(opt_module, monkeypatch, clock)
    _run_to_acquisition_cost(coordinator)
    coordinator._battery_provenance_available = True
    data = clock["data"]
    clock["now"] += timedelta(seconds=50)
    clock["data"] = None
    coordinator._track_actual_cost(force=True)
    assert coordinator._last_cost_tracking_time == clock["now"]
    clock["data"] = data
    data["battery_level"] += 1 / 27 * 100
    _run_to_acquisition_cost(coordinator)
    clock["now"] -= timedelta(seconds=1)
    coordinator._track_actual_cost(force=True)
    assert coordinator._actual_charge_kwh_today == 0.0
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.123 * 27 + 1)
    assert coordinator._battery_provenance_grid_cost == 0.0


def test_persistent_provenance_restores_after_midnight_and_blends_cost(opt_module):
    """Carry-over source and purchase cost must not depend on daily totals."""
    store = _ProvenanceStore(
        {
            "solar_kwh": 3.0,
            "grid_kwh": 2.0,
            "grid_cost": 0.80,
            "unknown_kwh": 3.0,
            "last_soc": 0.8,
            "last_capacity_wh": 10_000,
            "last_observed_at": "2026-05-02T23:55:00+00:00",
        }
    )
    coordinator = _provenance_coordinator(opt_module, store)
    coordinator._config.backup_reserve = 0.0  # price the whole ledger, none held in reserve

    asyncio.run(coordinator._restore_battery_provenance())
    coordinator._reconcile_battery_provenance(0.8, 10_000, reason="startup")

    assert coordinator._actual_grid_charge_kwh_today == 0.0
    assert coordinator._battery_provenance_total_kwh() == pytest.approx(8.0)
    coordinator._schedule_battery_provenance_save()
    assert store.delayed_callback()["grid_cost"] == pytest.approx(0.80)
    assert coordinator._acquisition_cost_for_run(
        import_prices=[0.50], current_soc=0.8, capacity_wh=10_000
    ) == pytest.approx((0.80 + 3.0 * 0.50) / 8.0)
    assert coordinator._last_acquisition_cost_diagnostics["source"] == (
        "persistent_provenance"
    )


def test_persistent_all_solar_inventory_preserves_known_zero_for_fallback(
    opt_module,
):
    """A persisted solar-only battery at the reported SOC remains known-free."""
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 8.505
    coordinator._battery_provenance_grid_kwh = 0.0
    coordinator._battery_provenance_grid_cost = 0.0
    coordinator._battery_provenance_unknown_kwh = 0.0

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43] * 24 + [0.05] * 24,
        current_soc=0.63,
        capacity_wh=13_500,
    )

    assert acquisition_cost == pytest.approx(0.0)
    assert coordinator._last_acquisition_cost_known_zero is True
    assert coordinator._last_acquisition_cost_diagnostics["known_zero_cost"] is True


@pytest.mark.parametrize("fallback", [False, True])
def test_mixed_solar_inventory_keeps_active_export_after_rolling_replan(
    opt_module, monkeypatch, fallback,
):
    """Ticket #133 recurrence: measured solar leaves the forecast, not storage."""
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_unknown_kwh = 5.0
    coordinator._record_battery_provenance_interval(
        solar_charge_kwh=1.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
        discharge_kwh=0.0, current_soc=0.592, capacity_wh=10_000,
        telemetry_gap=False,
    )
    initial_solar = coordinator._battery_provenance_solar_kwh
    monkeypatch.delitem(sys.modules, "power_sync.optimization.battery_optimizer")
    monkeypatch.delitem(sys.modules, "power_sync.optimization.schedule_reader", raising=False)
    module = importlib.import_module("power_sync.optimization.battery_optimizer")
    monkeypatch.setattr(module, "HIGHS_AVAILABLE", not fallback)
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5_000, max_discharge_w=5_000,
        backup_reserve=0.2, hardware_reserve=0.0, efficiency=0.92,
        interval_minutes=60, horizon_hours=2, terminal_weight=0.0,
    )
    soc = 0.592
    executed_kwh = 0.0
    for cycle in range(12):
        cost = coordinator._acquisition_cost_for_run(
            import_prices=[0.528], current_soc=soc, capacity_wh=10_000,
        )
        assert cost > 0.10  # The mixed scalar must keep guarding paid inventory.
        result = optimizer.optimize(
            import_prices=[0.528] * 2, export_prices=[0.10] * 2,
            solar_forecast=[0.0] * 2, load_forecast=[0.0] * 2,
            current_soc=soc, acquisition_cost_kwh=cost,
            allow_grid_charge=False, allow_battery_export=True,
            priority_export_slots=True, priority_export_enabled=True,
            initial_solar_energy_kwh=coordinator._battery_provenance_solar_kwh,
        )
        assert result.feasible
        assert max(result.grid_import_w) < 0.1
        exported = result.battery_to_grid_w[0] / 1000
        if cycle == 0:
            assert exported > 0.8
        executed_kwh += exported
        soc -= exported / (0.92 * 10.0)
        # Only execute the current slot. Future planned exports are not usage.
        coordinator._record_battery_provenance_interval(
            solar_charge_kwh=0.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
            discharge_kwh=exported, battery_export_kwh=exported,
            current_soc=soc, capacity_wh=10_000, telemetry_gap=False,
        )
    assert 0.8 < executed_kwh <= initial_solar + 1e-6
    assert soc >= 0.2
    assert result.battery_to_grid_w[0] < 0.1


def test_measured_battery_export_spends_solar_before_replanning(opt_module):
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 1.0
    coordinator._battery_provenance_grid_kwh = 4.0
    coordinator._battery_provenance_grid_cost = 2.0
    coordinator._battery_provenance_unknown_kwh = 5.0
    coordinator._record_battery_provenance_interval(
        solar_charge_kwh=0.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
        discharge_kwh=1.0, battery_export_kwh=1.0,
        current_soc=0.9, capacity_wh=10_000, telemetry_gap=False,
    )
    assert coordinator._battery_provenance_solar_kwh == 0.0
    assert coordinator._battery_provenance_grid_kwh == 4.0
    assert coordinator._battery_provenance_grid_cost == 2.0
    assert coordinator._battery_provenance_unknown_kwh == 5.0
    assert coordinator._battery_provenance_data_to_save()["solar_kwh"] == 0.0


def test_export_during_telemetry_gap_cannot_regrant_solar_credit(opt_module):
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 1.0
    coordinator._battery_provenance_unknown_kwh = 5.0
    coordinator._record_battery_provenance_interval(
        solar_charge_kwh=1.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
        discharge_kwh=1.0, battery_export_kwh=1.0,
        current_soc=0.6, capacity_wh=10_000, telemetry_gap=True,
    )
    # Equal opening/closing SOC does not prove a replacement's source.
    assert coordinator._battery_provenance_solar_kwh == 0.0
    assert coordinator._battery_provenance_unknown_kwh == 6.0
    assert coordinator._battery_provenance_data_to_save()["solar_kwh"] == 0.0


def test_persistent_zero_cost_grid_inventory_preserves_known_zero_for_fallback(
    opt_module,
):
    """A persisted free-grid inventory is also explicitly known-free."""
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 0.0
    coordinator._battery_provenance_grid_kwh = 8.505
    coordinator._battery_provenance_grid_cost = 0.0
    coordinator._battery_provenance_unknown_kwh = 0.0

    acquisition_cost = coordinator._acquisition_cost_for_run(
        import_prices=[0.43] * 24 + [0.05] * 24,
        current_soc=0.63,
        capacity_wh=13_500,
    )

    assert acquisition_cost == pytest.approx(0.0)
    assert coordinator._last_acquisition_cost_known_zero is True


def test_persistent_provenance_discharge_reduces_energy_and_grid_cost_proportionally(
    opt_module,
):
    coordinator = _provenance_coordinator(opt_module)
    coordinator._config.backup_reserve = 0.0  # price the whole ledger, none held in reserve
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 4.0
    coordinator._battery_provenance_grid_kwh = 4.0
    coordinator._battery_provenance_grid_cost = 2.0
    coordinator._battery_provenance_unknown_kwh = 2.0

    coordinator._record_battery_provenance_interval(
        solar_charge_kwh=0.0,
        grid_charge_kwh=0.0,
        grid_charge_cost=0.0,
        discharge_kwh=2.0,
        current_soc=0.8,
        capacity_wh=10_000,
        telemetry_gap=False,
    )

    assert coordinator._battery_provenance_solar_kwh == pytest.approx(3.2)
    assert coordinator._battery_provenance_grid_kwh == pytest.approx(3.2)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(1.6)
    assert coordinator._battery_provenance_grid_cost == pytest.approx(1.6)
    assert coordinator._acquisition_cost_for_run(
        import_prices=[0.50], current_soc=0.8, capacity_wh=10_000
    ) == pytest.approx(0.30)


def test_persistent_provenance_defers_unchanged_soc_until_catchup(opt_module):
    """Do not reconcile a measured interval against a stale SOC snapshot."""
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 4.0
    coordinator._battery_provenance_grid_kwh = 4.0
    coordinator._battery_provenance_grid_cost = 2.0
    coordinator._battery_provenance_unknown_kwh = 0.0
    coordinator._battery_provenance_last_soc = 0.8
    coordinator._battery_provenance_last_capacity_wh = 10_000

    # Power has already moved 2 kWh, but SOC is still the prior 80% sample.
    coordinator._record_battery_provenance_interval(
        solar_charge_kwh=0.0,
        grid_charge_kwh=0.0,
        grid_charge_cost=0.0,
        discharge_kwh=2.0,
        current_soc=0.8,
        capacity_wh=10_000,
        telemetry_gap=False,
    )
    assert coordinator._battery_provenance_total_kwh() == pytest.approx(6.0)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.0)
    assert coordinator._battery_provenance_reconciliation == (
        "deferred_unchanged_soc:measured_interval"
    )

    # When SOC catches up, the authoritative value matches the measured ledger
    # without a synthetic unknown addition or proportional loss of known origin.
    coordinator._reconcile_battery_provenance(0.6, 10_000, reason="optimizer_run")
    assert coordinator._battery_provenance_total_kwh() == pytest.approx(6.0)
    assert coordinator._battery_provenance_solar_kwh == pytest.approx(3.0)
    assert coordinator._battery_provenance_grid_kwh == pytest.approx(3.0)
    assert coordinator._battery_provenance_grid_cost == pytest.approx(1.5)
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(0.0)


def test_persistent_provenance_reconciles_soc_capacity_and_gaps_as_unknown(
    opt_module,
):
    coordinator = _provenance_coordinator(opt_module)
    coordinator._battery_provenance_available = True
    coordinator._battery_provenance_solar_kwh = 4.0
    coordinator._battery_provenance_grid_kwh = 4.0
    coordinator._battery_provenance_grid_cost = 2.0
    coordinator._battery_provenance_unknown_kwh = 2.0

    coordinator._reconcile_battery_provenance(0.6, 20_000, reason="reload")
    assert coordinator._battery_provenance_unknown_kwh == pytest.approx(4.0)
    assert coordinator._battery_provenance_reconciliation == "unknown_added:reload"

    coordinator._record_battery_provenance_interval(
        solar_charge_kwh=0.0,
        grid_charge_kwh=0.0,
        grid_charge_cost=0.0,
        discharge_kwh=0.0,
        current_soc=0.5,
        capacity_wh=20_000,
        telemetry_gap=True,
    )
    assert coordinator._battery_provenance_total_kwh() == pytest.approx(10.0)
    assert coordinator._battery_provenance_reconciliation == (
        "proportional_trim:telemetry_gap"
    )
    assert coordinator._battery_provenance_grid_cost == pytest.approx(
        10.0 / 12.0 * 2.0
    )


@pytest.mark.parametrize(
    "stored", [None, {}, {"solar_kwh": "bad", "grid_kwh": 1.0}]
)
def test_missing_or_malformed_persistent_provenance_keeps_median_fallback(
    opt_module, stored
):
    coordinator = _provenance_coordinator(opt_module, _ProvenanceStore(stored))

    asyncio.run(coordinator._restore_battery_provenance())

    assert coordinator._battery_provenance_available is False
    assert coordinator._acquisition_cost_for_run(
        import_prices=[0.43, 0.53], current_soc=0.8, capacity_wh=10_000
    ) == pytest.approx(0.53)


@pytest.mark.parametrize(
    ("grid_fields", "expected_known"),
    [({}, False), ({"grid_charge_kwh": 0.0, "grid_charge_cost": 0.0}, True)],
)
def test_cost_restore_distinguishes_legacy_missing_grid_charge_provenance(
    opt_module,
    grid_fields,
    expected_known,
):
    coordinator = _coordinator(opt_module, "flow_power")
    payload = {
        "date": "2026-05-03",
        "charge_kwh": 31.0,
        "discharge_kwh": 0.5,
        **grid_fields,
    }

    async def _load():
        return payload

    coordinator._cost_store = SimpleNamespace(async_load=_load)
    coordinator._ensure_custom_tariff_quota_ledger = lambda *args, **kwargs: None
    coordinator._covau_snapshot = lambda: None

    asyncio.run(coordinator._restore_cost_data())

    assert coordinator._grid_charge_tracking_known is expected_known


def test_zerocharge_month_state_restores_across_midnight_from_explicit_period(
    opt_module,
    monkeypatch,
):
    now = datetime(2026, 8, 3, 0, 15, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    coordinator = _coordinator(opt_module, "globird", globird_plan="zerohero_jul_2026")
    payload = {
        "date": "2026-08-02",
        "zerohero": {
            "zerocharge_period_key": "2026-08",
            "zerocharge_import_kwh_month": 50.0,
            "zerocharge_credit_value_month": 2.5,
            "baseline_zerocharge_period_key": "2026-08",
            "baseline_zerocharge_import_kwh_month": 40.0,
            "baseline_zerocharge_credit_value_month": 2.0,
        },
    }

    async def _load():
        return payload

    coordinator._cost_store = SimpleNamespace(async_load=_load)
    coordinator._ensure_custom_tariff_quota_ledger = lambda *args, **kwargs: None
    coordinator._covau_snapshot = lambda: None

    asyncio.run(coordinator._restore_cost_data())

    assert coordinator._actual_zerocharge_period_key == "2026-08"
    assert coordinator._actual_zerocharge_import_kwh_month == pytest.approx(50.0)
    assert coordinator._actual_zerocharge_credit_value_month == pytest.approx(2.5)
    assert coordinator._baseline_zerocharge_period_key == "2026-08"
    assert coordinator._baseline_zerocharge_import_kwh_month == pytest.approx(40.0)
    assert coordinator._baseline_zerocharge_credit_value_month == pytest.approx(2.0)
    # Legacy/public aliases remain synchronized.
    assert coordinator._actual_zerocharge_import_kwh_today == pytest.approx(50.0)


def test_zerocharge_month_restore_tolerates_malformed_values(
    opt_module,
    monkeypatch,
):
    now = datetime(2026, 8, 3, 0, 15, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    coordinator = _coordinator(opt_module, "globird", globird_plan="zerohero_jul_2026")
    payload = {
        "date": "2026-08-02",
        "zerohero": {
            "zerocharge_period_key": "2026-08",
            "zerocharge_import_kwh_month": "invalid",
            "zerocharge_import_kwh": 50.0,
            "zerocharge_credit_value_month": None,
            "zerocharge_credit_value": 2.5,
            "baseline_zerocharge_period_key": "2026-08",
            "baseline_zerocharge_import_kwh_month": float("nan"),
            "baseline_zerocharge_credit_value_month": -1.0,
        },
    }

    async def _load():
        return payload

    coordinator._cost_store = SimpleNamespace(async_load=_load)
    coordinator._ensure_custom_tariff_quota_ledger = lambda *args, **kwargs: None
    coordinator._covau_snapshot = lambda: None

    asyncio.run(coordinator._restore_cost_data())

    assert coordinator._actual_zerocharge_import_kwh_month == pytest.approx(50.0)
    assert coordinator._actual_zerocharge_credit_value_month == pytest.approx(2.5)
    assert coordinator._baseline_zerocharge_import_kwh_month == 0.0
    assert coordinator._baseline_zerocharge_credit_value_month == 0.0


def test_zerocharge_month_restore_tolerates_malformed_section_shape(
    opt_module,
    monkeypatch,
):
    now = datetime(2026, 8, 3, 0, 15, tzinfo=timezone(timedelta(hours=10)))
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    coordinator = _coordinator(opt_module, "globird", globird_plan="zerohero_jul_2026")

    async def _load():
        return {"date": "2026-08-02", "zerohero": "invalid"}

    coordinator._cost_store = SimpleNamespace(async_load=_load)
    coordinator._ensure_custom_tariff_quota_ledger = lambda *args, **kwargs: None
    coordinator._covau_snapshot = lambda: None

    asyncio.run(coordinator._restore_cost_data())

    assert coordinator._actual_zerocharge_import_kwh_month == 0.0
    assert coordinator._baseline_zerocharge_import_kwh_month == 0.0


def test_zerohero_blocks_battery_charge_during_no_import_window(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        globird_plan="zerohero_current",
    )
    coordinator._last_price_timestamps = [
        datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * idx)
        for idx in range(48)
    ]

    slots = coordinator._battery_charge_blocked_slots(48)

    assert _true_indexes(slots) == list(range(6, 42))


def test_non_positive_export_prices_are_blocked(opt_module):
    coordinator = _coordinator(opt_module, "amber", profit_max=False)

    assert coordinator._battery_export_allowed_slots(4, [0.0, -0.03, None, 0.0]) == [
        False,
        False,
        False,
        False,
    ]


def test_profit_max_reduces_terminal_soc_weight_for_all_providers(opt_module):
    coordinator = _coordinator(opt_module, "amber", profit_max=True)

    assert coordinator._profit_max_terminal_weight() == 0.3


def test_octopus_joined_saving_session_allows_only_session_slots(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._saving_session_coordinator = SimpleNamespace(
        data={
            "sessions": [
                SimpleNamespace(
                    joined=True,
                    session_type="saving",
                    start=datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc),
                    end=datetime(2026, 5, 3, 9, 30, tzinfo=timezone.utc),
                )
            ]
        }
    )

    slots = coordinator._battery_export_allowed_slots(12, [0.0] * 12)

    assert _true_indexes(slots) == list(range(6, 12))


def test_octopus_free_electricity_does_not_allow_battery_export(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._saving_session_coordinator = SimpleNamespace(
        data={
            "sessions": [
                SimpleNamespace(
                    joined=True,
                    session_type="free_electricity",
                    start=datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc),
                    end=datetime(2026, 5, 3, 9, 30, tzinfo=timezone.utc),
                )
            ]
        }
    )

    assert coordinator._battery_export_allowed_slots(12, [0.0] * 12) == [False] * 12


def test_octopus_partial_cheap_period_does_not_make_surrounding_five_minute_cells_cheap(opt_module, monkeypatch):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._entry = None
    coordinator._electricity_provider = lambda: "octopus"
    coordinator._read_epex_import_price_entity = lambda _: None
    coordinator._read_epex_export_price_entity = lambda _: None
    coordinator._epex_export_source = lambda: "fixed"
    now = datetime(2026, 5, 3, 9, 10, tzinfo=timezone.utc)
    rows = []
    for start, end, price in ((0, 12, 30), (12, 18, 7), (18, 30, 30)):
        rows.append({"channelType": "general", "perKwh": price,
                     "valid_from": now.replace(minute=start).isoformat(),
                     "valid_to": now.replace(minute=end).isoformat(), "duration": end-start})
    coordinator.price_coordinator = SimpleNamespace(data={"forecast": rows})
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)
    prices, _ = asyncio.run(coordinator._get_price_forecast())
    # 09:10–09:15 and 09:15–09:20 both include expensive minutes.
    assert prices[:2] == [0.30, 0.30]


def test_octopus_free_electricity_credit_does_not_replace_retail_import_price(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._saving_session_coordinator = SimpleNamespace(data={"sessions": [SimpleNamespace(
        joined=True, session_type="free_electricity", start=datetime(2026, 5, 3, 8, 0, tzinfo=timezone.utc),
        end=datetime(2026, 5, 3, 10, 0, tzinfo=timezone.utc), octopoints_per_kwh=0,
    )]})
    imported, exported = coordinator._apply_saving_session_prices([0.3] * 12, [0.1] * 12)
    assert imported == [0.3] * 12
    assert exported == [0.1] * 12


def test_saving_session_price_overlay_ignores_null_octopoints(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=True)
    coordinator._saving_session_coordinator = SimpleNamespace(
        data={
            "sessions": [
                SimpleNamespace(
                    joined=True,
                    session_type="saving",
                    start=datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc),
                    end=datetime(2026, 5, 3, 9, 30, tzinfo=timezone.utc),
                    octopoints_per_kwh=None,
                )
            ]
        },
        _octopoints_per_penny=8,
    )

    import_prices, export_prices = coordinator._apply_saving_session_prices(
        [0.20] * 12,
        [0.05] * 12,
    )

    assert import_prices == [0.20] * 12
    assert export_prices == [0.05] * 12


def test_saving_session_price_overlay_normalizes_naive_session_datetimes(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=True)
    coordinator._saving_session_coordinator = SimpleNamespace(
        data={
            "sessions": [
                SimpleNamespace(
                    joined=True,
                    session_type="saving",
                    start=datetime(2026, 5, 3, 9, 0),
                    end=datetime(2026, 5, 3, 9, 30),
                    octopoints_per_kwh=800,
                )
            ]
        },
        _octopoints_per_penny=8,
    )

    import_prices, export_prices = coordinator._apply_saving_session_prices(
        [0.20] * 12,
        [0.05] * 12,
    )

    assert import_prices[:6] == [0.20] * 6
    assert export_prices[:6] == [0.05] * 6
    assert import_prices[6:] == [2.0] * 6
    assert export_prices[6:] == [1.05] * 6


def test_flow_power_profit_max_allows_only_happy_hour(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        flow_power_state="NSW1",
    )

    slots = coordinator._battery_export_allowed_slots(288, [0.0] * 288)

    assert _true_indexes(slots) == list(range(108, 132))
    assert coordinator._profit_max_terminal_weight() == 0.3


def test_profit_max_without_charge_by_time_does_not_set_prefill_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        profit_max=True,
        charge_by_time=False,
    )

    assert coordinator._next_charge_by_time_target_slot() is None
    assert coordinator._profit_max_terminal_weight() == 0.3


@pytest.mark.parametrize("provider", ["amber", "aemo_vpp", "globird", "octopus", "nz", "flow_power"])
def test_charge_by_time_uses_default_target_for_all_providers(opt_module, provider):
    coordinator = _coordinator(
        opt_module,
        provider,
        charge_by_time=True,
    )

    assert coordinator._next_charge_by_time_target_slot() == 105


def test_charge_by_time_uses_configured_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "octopus",
        charge_by_time=True,
        charge_by_time_target_time="16:00",
    )

    assert coordinator._next_charge_by_time_target_slot() == 90


def test_charge_by_time_floors_non_boundary_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "globird",
        charge_by_time=True,
        charge_by_time_target_time="16:01",
    )

    assert coordinator._next_charge_by_time_target_slot() == 90


def test_charge_by_time_target_uses_live_coordinator_setting(opt_module):
    coordinator = _coordinator(
        opt_module,
        "aemo_vpp",
        charge_by_time=True,
        charge_by_time_target_time="16:00",
    )
    coordinator._entry.options["charge_by_time_target_time"] = "17:15"

    assert coordinator._next_charge_by_time_target_slot() == 105


def test_charge_by_time_accepts_legacy_live_target_setting(opt_module):
    coordinator = _coordinator(
        opt_module,
        "aemo_vpp",
        charge_by_time=True,
        charge_by_time_target_time="16:00",
    )
    coordinator._entry.options.pop("charge_by_time_target_time", None)
    coordinator._entry.options["profit_max_target_time"] = "17:15"

    assert coordinator._next_charge_by_time_target_slot() == 105


def test_charge_by_time_accepts_compact_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "nz",
        charge_by_time=True,
        charge_by_time_target_time="1615",
    )

    assert coordinator._next_charge_by_time_target_slot() == 93


def test_charge_by_time_uses_default_soc_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=True,
    )

    assert coordinator._charge_by_time_target_soc() == 1.0


def test_charge_by_time_uses_configured_soc_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=True,
        charge_by_time_target_soc=0.8,
    )

    assert coordinator._charge_by_time_target_soc() == 0.8
    assert coordinator._next_charge_by_time_target_slot() == 105


def test_charge_by_time_accepts_percent_soc_target(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=True,
        charge_by_time_target_soc=80,
    )

    assert coordinator._charge_by_time_target_soc() == 0.8


def test_charge_by_time_accepts_target_after_flow_power_happy_hour_start(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        charge_by_time=True,
        charge_by_time_target_time="18:00",
    )

    assert coordinator._next_charge_by_time_target_slot() == 114


def test_flow_power_blocks_battery_charge_during_happy_hour(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=False,
        flow_power_state="NSW1",
    )

    slots = coordinator._battery_charge_blocked_slots(288)

    assert _true_indexes(slots) == list(range(108, 132))


def test_export_boost_allows_only_configured_window_above_threshold(opt_module):
    coordinator = _coordinator(
        opt_module,
        "octopus",
        export_boost_enabled=True,
        export_price_offset=5.0,
        export_boost_start="09:00",
        export_boost_end="09:30",
        export_boost_threshold=10.0,
    )
    export_prices = [0.09] * 6 + [0.12] * 6

    boosted, boost_mask = coordinator._apply_export_boost(
        export_prices,
        [0.05] * 12,
    )
    slots = coordinator._battery_export_allowed_slots(12, boosted)

    assert _true_indexes(boost_mask) == list(range(6, 12))
    assert _true_indexes(slots) == list(range(12))
    assert boosted[:6] == export_prices[:6]
    assert all(price > 0.12 for price in boosted[6:])


def test_negative_signed_export_price_cannot_enter_export_boost(opt_module, monkeypatch):
    coordinator = _coordinator(
        opt_module,
        "amber",
        export_boost_enabled=True,
        export_price_offset=5.0,
        export_boost_start="08:00",
        export_boost_end="09:00",
        export_boost_threshold=0.0,
    )
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)

    boosted, boost_mask = coordinator._apply_export_boost(
        [-0.0055, -0.0055],
        [0.278, 0.0416816],
    )

    assert boosted == [0.0, 0.0]
    assert boost_mask == [False, False]


def test_chip_mode_threshold_uses_real_export_price_after_boost(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        export_boost_enabled=True,
        export_price_offset=10.0,
        export_boost_start="08:30",
        export_boost_end="09:30",
        export_boost_threshold=0.0,
        chip_mode_enabled=True,
        chip_mode_start="08:30",
        chip_mode_end="09:30",
        chip_mode_threshold=25.0,
    )
    export_prices = [0.208] * 12

    boosted, _ = coordinator._apply_export_boost(export_prices, [0.05] * 12)
    chipped = coordinator._apply_chip_mode(boosted, export_prices)

    assert all(price > 0.25 for price in boosted)
    assert chipped == [0.0] * 12


class _FakeBattery:
    def __init__(
        self,
        hardware_mode: str | None = None,
        backup_reserve: int | None = None,
        force_charge_result: bool | None = None,
        force_discharge_result: bool | None = None,
        restore_normal_result: bool | None = None,
        self_consumption_result: bool | None = None,
    ) -> None:
        self.hardware_mode = hardware_mode
        self.backup_reserve = backup_reserve
        self.self_consumption_calls = 0
        self.restore_normal_calls = 0
        self.restore_normal_force_flags = []
        self.restore_normal_result = restore_normal_result
        self.self_consumption_result = self_consumption_result
        self.backup_reserve_calls = []
        self.force_charge_calls = []
        self.force_charge_result = force_charge_result
        self.force_discharge_calls = []
        self.force_discharge_result = force_discharge_result

    async def get_tesla_operation_mode(self):
        return self.hardware_mode

    async def get_backup_reserve(self):
        return self.backup_reserve

    async def set_self_consumption_mode(self):
        self.self_consumption_calls += 1
        return self.self_consumption_result

    async def restore_normal(self, *, force_restore=False):
        self.restore_normal_calls += 1
        self.restore_normal_force_flags.append(force_restore)
        return self.restore_normal_result

    async def set_backup_reserve(self, percent):
        self.backup_reserve_calls.append(percent)

    async def force_charge(self, duration_minutes=60, power_w=5000, _extend_hardware=False):
        self.force_charge_calls.append((duration_minutes, power_w, _extend_hardware))
        return self.force_charge_result

    async def force_discharge(
        self,
        duration_minutes=60,
        power_w=5000,
        _extend_hardware=False,
        _tariff_duration=None,
    ):
        self.force_discharge_calls.append(
            (duration_minutes, power_w, _extend_hardware, _tariff_duration)
        )
        return self.force_discharge_result


class _FakeEnergyCoordinator:
    def __init__(self) -> None:
        self.restore_work_mode_from_idle_calls = 0
        self.no_discharge_calls = 0
        self.restore_no_discharge_calls = 0
        self.restore_no_discharge_result = True
        self.discharge_blocked_after_restore = False

    async def restore_work_mode_from_idle(self):
        self.restore_work_mode_from_idle_calls += 1

    async def set_no_discharge_mode(self):
        self.no_discharge_calls += 1
        return True

    async def restore_no_discharge_mode(self):
        self.restore_no_discharge_calls += 1
        return self.restore_no_discharge_result

    def _discharge_appears_blocked_after_restore(self):
        return self.discharge_blocked_after_restore


def _execution_coordinator(opt_module, battery: _FakeBattery, soc: float):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.hass = SimpleNamespace(data={}, scheduled=[])
    coordinator.entry_id = "entry-1"
    coordinator._entry = SimpleNamespace(options={}, data={})
    coordinator._executor = SimpleNamespace(battery_controller=battery)
    coordinator._force_state_getter = None
    coordinator._force_state_clearer = None
    coordinator._last_executed_action = "self_consumption"
    coordinator._last_executed_planned_action = None
    coordinator._startup_backup_reserve = 20
    coordinator._pre_idle_backup_reserve = None
    coordinator._idle_hold_reserve = None
    coordinator._scheduled_ev_no_discharge_active = False
    coordinator._optimizer_force_state = {
        "active": False,
        "type": None,
        "expires_at": None,
        "hardware_expires_at": None,
        "power_w": 0,
        "started_at": None,
        "source": "optimizer",
        "scope": "optimizer",
    }
    coordinator._last_export_prices = None
    coordinator.energy_coordinator = None
    coordinator.battery_system = "tesla"
    coordinator._is_in_demand_window = lambda: False
    coordinator._should_block_export_for_demand = lambda: False
    coordinator._minutes_to_demand_start = lambda: None

    async def _battery_state():
        return soc, 13500

    coordinator._get_battery_state = _battery_state
    return coordinator


def test_tesla_optimizer_force_discharge_holds_confirmed_shared_commitment(
    opt_module,
):
    """A confirmed Tesla force command survives a sliding self-use slot."""
    shared_state = {
        "active": False,
        "type": "discharge",
        "source": "optimizer",
        "scope": "external",
        "commitment_eligible": False,
    }
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)

    class TeslaSharedStateBattery(_FakeBattery):
        async def force_discharge(self, *args, **kwargs):
            result = await super().force_discharge(*args, **kwargs)
            shared_state.update(
                {
                    "active": True,
                    "type": "discharge",
                    "source": "optimizer",
                    "scope": "optimizer",
                    "started_at": start,
                    "commitment_eligible": True,
                    "expires_at": start + timedelta(minutes=20),
                    "hardware_expires_at": start + timedelta(minutes=20),
                }
            )
            return True if result is None else result

    battery = TeslaSharedStateBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.58)
    coordinator._force_state_getter = lambda: shared_state
    coordinator._force_state_clearer = lambda: shared_state.update(active=False)
    coordinator._config.battery_capacity_wh = 13_500
    actions = [
        SimpleNamespace(
            action="export",
            power_w=5_000,
            timestamp=start,
        ),
        SimpleNamespace(
            action="export",
            power_w=5_000,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._last_price_timestamps = [action.timestamp for action in actions]
    coordinator._last_export_prices = [0.20] * len(actions)
    coordinator._last_battery_export_allowed_slots = [True] * len(actions)
    coordinator._last_priority_export_slots = [True] * len(actions)

    original_now = opt_module.dt_util.now
    original_utcnow = opt_module.dt_util.utcnow
    try:
        opt_module.dt_util.now = lambda *args, **kwargs: start
        opt_module.dt_util.utcnow = lambda *args, **kwargs: start
        asyncio.run(coordinator._execute_optimizer_action(actions[0]))

        opt_module.dt_util.now = lambda *args, **kwargs: start + timedelta(minutes=5)
        opt_module.dt_util.utcnow = lambda *args, **kwargs: start + timedelta(minutes=5)
        dropped_action = SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        )
        coordinator._current_schedule = SimpleNamespace(actions=[dropped_action])
        asyncio.run(coordinator._execute_optimizer_action(dropped_action))
    finally:
        opt_module.dt_util.now = original_now
        opt_module.dt_util.utcnow = original_utcnow

    assert battery.force_discharge_calls == [(10, 5_000, False, None)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["started_at"] == start
    assert battery.restore_normal_calls == 0
    assert battery.self_consumption_calls == 0


def test_tesla_unconfirmed_force_discharge_does_not_hold_private_commitment(
    opt_module,
):
    """A degraded Tesla cleanup state cannot retain an old optimizer hold."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.58)
    coordinator._optimizer_force_state.update(
        {
            "active": True,
            "type": "discharge",
            "started_at": datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
            "expires_at": datetime(2026, 5, 3, 8, 50, tzinfo=timezone.utc),
        }
    )
    shared_state = {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
        "scope": "external",
        "commitment_eligible": False,
    }
    coordinator._force_state_getter = lambda: shared_state

    active_state = coordinator._get_active_force_state()

    assert active_state["scope"] == "external"
    assert active_state["source"] == "optimizer"


class _FakeSolarExportHold:
    def __init__(self, apply_result=True, clear_result=True):
        self.apply_result = apply_result
        self.clear_result = clear_result
        self.active = False
        self.applied = []
        self.cleared = []
        self.status = {}

    async def apply(self, owner, generation):
        self.applied.append((owner, generation))
        self.active = self.apply_result
        return self.apply_result

    async def clear(self, reason):
        self.cleared.append(reason)
        if self.clear_result:
            self.active = False
        return self.clear_result


@pytest.mark.parametrize("floor", [0.0, 0.30])
def test_solar_export_action_records_effective_only_after_hold_confirmation(opt_module, floor):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sigenergy"
    coordinator._config.min_export_price = floor
    coordinator._last_settlement_export_prices = [0.09]
    hold = _FakeSolarExportHold()
    coordinator._solar_export_hold = hold
    action = SimpleNamespace(
        action="solar_export",
        power_w=4000,
        timestamp=datetime(2026, 7, 30, 7, 30, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert hold.applied == [("entry-1", action.timestamp.isoformat())]
    assert coordinator._last_executed_planned_action == "solar_export"
    assert coordinator._last_executed_action == "solar_export"
    assert battery.force_charge_calls == []
    assert battery.force_discharge_calls == []


@pytest.mark.parametrize(
    "runtime,options,export_price",
    [
        # Ticket #191: Sungrow load-following curtailment held export at 0 W
        # while a solar-export hold blocked charging at 20% SOC.
        ({"sungrow_curtailment_state": "curtailed"}, {}, 0.05),
        ({"sigenergy_curtailment_state": "curtailed"}, {}, 0.05),
        ({}, {"curtailment_export_threshold_cents": 5.0}, 0.02),
        ({}, {}, -0.017),
    ],
)
@pytest.mark.parametrize("hold_active", [False, True])
def test_solar_export_hold_never_runs_while_export_is_curtailed(
    opt_module, runtime, options, export_price, hold_active
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.20)
    coordinator.battery_system = "sungrow"
    coordinator._entry = SimpleNamespace(options=options, data={})
    coordinator.hass.data = {"power_sync": {"entry-1": dict(runtime)}}
    coordinator._last_export_prices = [export_price]
    hold = _FakeSolarExportHold()
    hold.active = hold_active
    coordinator._solar_export_hold = hold
    action = SimpleNamespace(
        action="solar_export",
        power_w=4000,
        timestamp=datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert hold.applied == []
    assert hold.active is False
    assert hold.cleared == (
        ["transition_to_self_consumption"] if hold_active else []
    )
    assert coordinator._last_executed_action == "self_consumption"
    assert battery.force_charge_calls == []
    assert battery.force_discharge_calls == []


def test_solar_export_hold_still_runs_above_curtailment_threshold(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.20)
    coordinator.battery_system = "sungrow"
    coordinator._entry = SimpleNamespace(
        options={"curtailment_export_threshold_cents": 5.0}, data={}
    )
    coordinator.hass.data = {
        "power_sync": {"entry-1": {"sungrow_curtailment_state": "normal"}}
    }
    coordinator._last_export_prices = [0.06]
    hold = _FakeSolarExportHold()
    coordinator._solar_export_hold = hold
    action = SimpleNamespace(
        action="solar_export",
        power_w=4000,
        timestamp=datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert hold.applied == [("entry-1", action.timestamp.isoformat())]
    assert coordinator._last_executed_action == "solar_export"


@pytest.mark.parametrize(
    "runtime,options,export_price,expected_reason",
    [
        ({"sungrow_curtailment_state": "curtailed"}, {}, 0.20, "export_curtailed"),
        (
            {},
            {"curtailment_export_threshold_cents": 5.0},
            0.03,
            "below_curtailment_threshold",
        ),
        ({"sungrow_curtailment_state": "normal"}, {}, 0.20, "selected"),
    ],
)
def test_profit_max_does_not_select_holds_into_curtailed_export(
    opt_module, runtime, options, export_price, expected_reason
):
    coordinator = _sigenergy_profit_max_coordinator(opt_module, export_limit_kw=5.0)
    coordinator.battery_system = "sungrow"
    coordinator._entry = SimpleNamespace(options=options, data={})
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": runtime}})

    selected = coordinator._profit_max_solar_export_slots(
        [0.30, 0.30, 0.30, 0.30],
        [export_price, 0.0, 0.0, 0.0],
        [6.0, 6.0, 0.0, 0.0],
        [1.0, 1.0, 1.0, 1.0],
        0.20,
        [False] * 4,
        [False] * 4,
    )

    status = coordinator._solar_export_capability_status
    assert status["current_slot"]["reason"] == expected_reason, status
    assert selected[0] is (expected_reason == "selected")


def test_cached_dynamic_solar_export_waits_for_its_settled_feed_in_interval(opt_module):
    """A prior forecast must not block charging at an unpriced tariff boundary."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._enabled = True
    coordinator._is_dynamic_pricing = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    boundary = datetime(2026, 9, 12, 21, 35, tzinfo=timezone.utc)
    action = SimpleNamespace(action="solar_export", power_w=0, timestamp=boundary)
    coordinator._get_current_action = lambda: action
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                {
                    "channelType": "feedIn",
                    "type": "CurrentInterval",
                    "nemTime": boundary.isoformat(),
                }
            ]
        }
    )
    executed = []

    async def execute(candidate):
        executed.append(candidate)

    coordinator._execute_optimizer_action = execute

    asyncio.run(coordinator._execute_cached_current_action_if_changed())

    assert executed == []

    coordinator.price_coordinator.data["current"][0]["nemTime"] = (
        boundary + timedelta(minutes=5)
    ).isoformat()
    asyncio.run(coordinator._execute_cached_current_action_if_changed())

    assert executed == [action]


@pytest.mark.parametrize(
    "price,floor,allowed,reason",
    [
        (0.299999, 0.30, False, "below_minimum_price"),
        (0.30, 0.30, True, "price_at_or_above_minimum"),
        (0.31, 0.30, True, "price_at_or_above_minimum"),
        (None, 0.30, False, "price_unavailable"),
        (float("nan"), 0.30, False, "price_unavailable"),
        (0.09, 0.0, True, "disabled"),
    ],
)
def test_battery_export_price_status_uses_settlement_price(
    opt_module, price, floor, allowed, reason
):
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.8)
    coordinator._config.min_export_price = floor
    coordinator._last_settlement_export_prices = [price]
    coordinator._last_export_prices = [0.50]
    now = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    coordinator._last_price_timestamps = [now]
    status = coordinator._battery_export_price_status(SimpleNamespace(timestamp=now))
    assert status["price_allows_battery_export"] is allowed
    assert status["reason"] == reason


def test_solar_export_apply_failure_executes_normal_control_fallback(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sungrow"
    hold = _FakeSolarExportHold(apply_result=False)
    coordinator._solar_export_hold = hold
    action = SimpleNamespace(
        action="solar_export",
        power_w=4000,
        timestamp=datetime(2026, 7, 30, 7, 30, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_planned_action == "solar_export"
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("restore_only", [False, True])
def test_solar_export_failed_fallback_keeps_previous_action_and_retries(
    opt_module, restore_only
):
    """A rejected hold and failed normal-mode restore cannot acknowledge success."""
    battery = _FakeBattery(self_consumption_result=False, restore_normal_result=False)
    execution_battery = (
        SimpleNamespace(restore_normal=battery.restore_normal)
        if restore_only else battery
    )
    coordinator = _execution_coordinator(opt_module, execution_battery, soc=0.50)
    coordinator.battery_system = "sungrow"
    coordinator._last_executed_action = "charge"
    coordinator._last_executed_planned_action = "charge"
    coordinator._solar_export_hold = _FakeSolarExportHold(apply_result=False)
    action = SimpleNamespace(
        action="solar_export", power_w=4000,
        timestamp=datetime(2026, 10, 23, 6, 15, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert coordinator._last_executed_planned_action == "charge"
    assert coordinator._last_executed_action == "charge"
    assert battery.force_charge_calls == []
    assert battery.force_discharge_calls == []
    assert (battery.restore_normal_calls if restore_only else battery.self_consumption_calls) == 1

    battery.restore_normal_result = True
    battery.self_consumption_result = True
    action.action = "self_consumption"
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert (battery.restore_normal_calls if restore_only else battery.self_consumption_calls) == 2
    assert coordinator._last_executed_action == "self_consumption"
    assert coordinator._last_executed_planned_action == "self_consumption"


def test_transition_clears_solar_export_hold_before_next_action(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sigenergy"
    hold = _FakeSolarExportHold()
    hold.active = True
    coordinator._solar_export_hold = hold
    action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=datetime(2026, 7, 30, 7, 35, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert hold.cleared == ["transition_to_self_consumption"]
    assert coordinator._last_executed_action == "self_consumption"


def test_monitoring_mode_defers_solar_export_hold_cleanup(opt_module):
    """Monitoring must retain persisted hold ownership without writing."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._entry.options["monitoring_mode"] = True
    hold = _FakeSolarExportHold()
    hold.active = True
    coordinator._solar_export_hold = hold

    action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=datetime(2026, 7, 30, 7, 35, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert hold.cleared == []
    assert battery.self_consumption_calls == 0


def test_monitoring_mode_defers_startup_solar_export_hold_reconciliation(opt_module):
    """Startup must not load and clear persisted hold state while monitoring."""
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.50)
    coordinator._entry.options["monitoring_mode"] = True
    calls = []

    class _Hold:
        async def async_reconcile_startup(self):
            calls.append(True)
            return True

    coordinator._solar_export_hold = _Hold()

    assert asyncio.run(coordinator._async_reconcile_solar_export_hold_startup())
    assert calls == []


def _observe_previous_grid_charge(coordinator, data):
    coordinator._observe_tesla_grid_charge({
        **data, "last_update": data["last_update"] - timedelta(seconds=15)
    })


def test_tesla_self_consumption_restores_stale_grid_charge(opt_module):
    """A confirmed mode/reserve cannot hide continued force-charge flow."""
    battery = _FakeBattery(
        hardware_mode="self_consumption",
        backup_reserve=10,
        restore_normal_result=True,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=0.225)
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "battery_power": -3.34,
            "grid_power": 3.96,
            "battery_level": 22.5,
            "grid_services_active": False,
            "last_update": opt_module.dt_util.utcnow(),
        }
    )
    coordinator._get_energy_data = lambda: coordinator.energy_coordinator.data
    _observe_previous_grid_charge(coordinator, coordinator.energy_coordinator.data)
    action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=datetime(2026, 8, 22, 7, 20, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert battery.restore_normal_force_flags == [True]
    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == [20]
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_stale_grid_charge_rechecks_after_restore_cooldown(opt_module):
    """Continued physical charging triggers another restore after cooldown."""
    battery = _FakeBattery(
        hardware_mode="self_consumption",
        backup_reserve=20,
        restore_normal_result=True,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=0.235)
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "battery_power": -3.34,
            "grid_power": 3.96,
            "battery_level": 23.5,
            "grid_services_active": False,
        }
    )
    coordinator._get_energy_data = lambda: coordinator.energy_coordinator.data
    now = datetime(2026, 8, 22, 7, 20, tzinfo=timezone.utc)
    current_time = {"now": now}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    coordinator.energy_coordinator.data["last_update"] = now
    _observe_previous_grid_charge(coordinator, coordinator.energy_coordinator.data)
    action = SimpleNamespace(action="self_consumption", power_w=0)

    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 1

    current_time["now"] += opt_module.TESLA_STALE_GRID_CHARGE_RESTORE_COOLDOWN
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 1

    coordinator.energy_coordinator.data["last_update"] = current_time["now"]
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 1

    current_time["now"] += timedelta(seconds=15)
    coordinator.energy_coordinator.data["last_update"] = current_time["now"]
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 2


def test_tesla_stale_grid_charge_retries_failed_restore(opt_module):
    """A failed restore remains immediately retryable on the next cycle."""
    battery = _FakeBattery(
        hardware_mode="self_consumption",
        backup_reserve=20,
        restore_normal_result=False,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=0.235)
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "battery_power": -3.34,
            "grid_power": 3.96,
            "battery_level": 23.5,
            "grid_services_active": False,
            "last_update": opt_module.dt_util.utcnow(),
        }
    )
    coordinator._get_energy_data = lambda: coordinator.energy_coordinator.data
    _observe_previous_grid_charge(coordinator, coordinator.energy_coordinator.data)
    action = SimpleNamespace(action="self_consumption", power_w=0)

    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 2
    assert not hasattr(coordinator, "_last_tesla_stale_grid_charge_restore_at")


def test_tesla_self_consumption_ignores_old_grid_import_during_solar_charge(opt_module):
    """A cached import sample must not restore tariff and controls."""
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.315)
    now = datetime(2026, 11, 23, 0, 41, 7, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda: now
    data = {
        "battery_power": -3.73,
        "grid_power": 4.50,
        "battery_level": 31.5,
        "last_update": now - timedelta(minutes=3),
    }
    coordinator._get_energy_data = lambda: data
    action = SimpleNamespace(action="self_consumption", power_w=0)

    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 0

    data.update(last_update=now, telemetry_observed_at={"battery_power": None})
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 0

    data["telemetry_observed_at"]["battery_power"] = now
    data.update(battery_power=-4.5, grid_power=0.12, last_update=now)
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 0


def test_tesla_self_consumption_ignores_one_fresh_import_sample(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.315)
    now = datetime(2026, 11, 23, 0, 41, 2, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda: now
    data = {
        "battery_power": -3.73,
        "grid_power": 4.496,
        "solar_power": 0.017,
        "battery_level": 31.5,
        "last_update": now - timedelta(seconds=1),
    }
    coordinator._get_energy_data = lambda: data
    action = SimpleNamespace(action="self_consumption", power_w=0)

    coordinator._observe_tesla_grid_charge({
        **data, "last_update": now - timedelta(seconds=3),
        "grid_power": -0.042, "solar_power": 4.93, "battery_power": -4.45,
    })
    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 0

    now += timedelta(seconds=2)
    coordinator._observe_tesla_grid_charge({
        **data, "last_update": now,
        "grid_power": 0.003, "solar_power": 4.916, "battery_power": -4.52,
    })
    now += timedelta(seconds=2)
    data["last_update"] = now
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 0

    now += timedelta(seconds=2)
    data["last_update"] = now
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 1


@pytest.mark.parametrize(
    ("battery_kw", "grid_kw", "soc_pct", "grid_services_active"),
    [
        (-3.34, 0.20, 23.5, False),  # Predominantly solar-funded charge.
        (-3.34, 3.96, 21.5, False),  # Legitimate reserve recovery.
        (-3.34, 3.96, 23.5, True),  # Native grid-service dispatch owns it.
    ],
)
def test_tesla_self_consumption_keeps_expected_charge_sources(
    opt_module,
    battery_kw,
    grid_kw,
    soc_pct,
    grid_services_active,
):
    battery = _FakeBattery(
        hardware_mode="self_consumption",
        backup_reserve=20,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=soc_pct / 100)
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "battery_power": battery_kw,
            "grid_power": grid_kw,
            "battery_level": soc_pct,
            "grid_services_active": grid_services_active,
            "last_update": opt_module.dt_util.utcnow(),
        }
    )
    coordinator._get_energy_data = lambda: coordinator.energy_coordinator.data

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.restore_normal_calls == 0
    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []


def test_failed_hold_cleanup_suppresses_next_force_action_and_uses_normal_control(
    opt_module,
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "neovolt"
    hold = _FakeSolarExportHold(clear_result=False)
    hold.active = True
    coordinator._solar_export_hold = hold
    action = SimpleNamespace(
        action="charge",
        power_w=3000,
        timestamp=datetime(2026, 7, 30, 7, 35, tzinfo=timezone.utc),
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert hold.cleared == ["transition_to_charge"]
    assert battery.force_charge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_optimizer_waits_for_startup_hardware_restore_task(opt_module):
    async def run_wait():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        restore_started = asyncio.Event()
        allow_restore = asyncio.Event()

        async def restore_hardware():
            restore_started.set()
            await allow_restore.wait()

        restore_task = asyncio.create_task(restore_hardware())
        coordinator._deferred_restore_task = restore_task
        wait_task = asyncio.create_task(
            coordinator._wait_for_deferred_enable_restore()
        )
        await restore_started.wait()
        await asyncio.sleep(0)
        was_waiting = not wait_task.done()
        allow_restore.set()
        result = await wait_task
        return was_waiting, result

    was_waiting, result = asyncio.run(run_wait())
    assert was_waiting is True
    assert result is True


def test_cancelled_solve_does_not_cancel_shared_startup_restore(opt_module):
    async def run():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        allow_restore = asyncio.Event()
        restore_task = asyncio.create_task(allow_restore.wait())
        coordinator._deferred_restore_task = restore_task
        waiter = asyncio.create_task(coordinator._wait_for_deferred_enable_restore())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        try:
            assert not restore_task.done()
            allow_restore.set()
            assert await coordinator._wait_for_deferred_enable_restore() is True
        finally:
            restore_task.cancel()
            await asyncio.gather(restore_task, return_exceptions=True)

    asyncio.run(run())


def test_superseded_startup_restore_does_not_stop_polling(opt_module):
    async def run():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        coordinator.hass = SimpleNamespace(
            async_create_background_task=lambda coro, _name: asyncio.create_task(coro)
        )
        restore_started = asyncio.Event()
        supersede_restore = asyncio.Event()
        restore_attempts = 0
        solves = []

        async def restore():
            nonlocal restore_attempts
            restore_attempts += 1
            if restore_attempts == 1:
                restore_started.set()
                await supersede_restore.wait()
                # The Tesla settings dispatcher uses cancellation when a newer
                # settings owner supersedes the startup hardware operation.
                raise asyncio.CancelledError("Powerwall settings request superseded")

        async def optimize(**_kwargs):
            ready = await coordinator._wait_for_deferred_enable_restore()
            solves.append(ready)
            if ready:
                coordinator._enabled = False

        async def no_action():
            pass

        coordinator._deferred_enable_restore = restore
        coordinator._deferred_restore_task = asyncio.create_task(restore())
        coordinator._should_restore_pre_idle_backup_reserve_from_polling = lambda: False
        coordinator._seconds_until_next_interval = lambda: 0
        coordinator._seconds_until_initial_optimization_allowed = lambda: 0
        coordinator._execute_cached_current_action_if_changed = no_action
        coordinator.async_set_updated_data = lambda _data: None
        coordinator.get_api_data = lambda: {}
        coordinator._run_optimization = optimize
        polling = asyncio.create_task(coordinator._schedule_polling_loop())
        await restore_started.wait()
        await asyncio.sleep(0)
        supersede_restore.set()
        await asyncio.wait_for(polling, timeout=1)
        assert solves == [False, True]
        assert restore_attempts == 2

    asyncio.run(run())


def test_cancelled_startup_restore_retry_is_shared_and_still_blocks_solves(opt_module):
    async def run():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        coordinator.hass = SimpleNamespace(
            async_create_background_task=lambda coro, _name: asyncio.create_task(coro)
        )
        allow_restore = asyncio.Event()
        restore_attempts = 0

        async def restore():
            nonlocal restore_attempts
            restore_attempts += 1
            await allow_restore.wait()

        coordinator._deferred_enable_restore = restore
        old_restore = asyncio.create_task(asyncio.sleep(0))
        old_restore.cancel()
        await asyncio.gather(old_restore, return_exceptions=True)
        coordinator._deferred_restore_task = old_restore
        waiters = [asyncio.create_task(coordinator._wait_for_deferred_enable_restore())
                   for _ in range(3)]
        try:
            for _ in range(3):
                await asyncio.sleep(0)
            assert all(not task.done() for task in waiters)
            assert restore_attempts == 1
            allow_restore.set()
            assert await asyncio.gather(*waiters) == [True, True, True]
        finally:
            for task in waiters:
                task.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    asyncio.run(run())


def test_disabled_optimizer_does_not_retry_cancelled_startup_restore(opt_module):
    async def run():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        restore = asyncio.create_task(asyncio.Event().wait())
        coordinator._deferred_restore_task = restore
        waiter = asyncio.create_task(coordinator._wait_for_deferred_enable_restore())
        await asyncio.sleep(0)
        coordinator._enabled = False
        restore.cancel()
        assert await waiter is False
        # No hass/task factory is needed: disabled retries must not reach it.
        assert await coordinator._wait_for_deferred_enable_restore() is False
        assert coordinator._deferred_restore_task is restore

    asyncio.run(run())


def test_rejected_optimizer_export_does_not_record_active_force_state(opt_module):
    battery = _FakeBattery(force_discharge_result=False)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "sigenergy"
    action = SimpleNamespace(
        action="export",
        power_w=5000,
        timestamp=datetime(2026, 7, 30, 7, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == [(5, 5000, False, None)]
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def _api_action(timestamp: datetime, action: str, power_w: float, soc: float):
    return SimpleNamespace(
        timestamp=timestamp,
        action=action,
        power_w=power_w,
        soc=soc,
        battery_charge_w=0,
        battery_discharge_w=power_w if action in ("discharge", "export") else 0,
        to_dict=lambda: {
            "timestamp": timestamp.isoformat(),
            "action": action,
            "power_w": power_w,
            "soc": soc,
        },
    )


def test_api_current_action_uses_effective_runtime_action(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        _api_action(now, "export", 5000, 0.55),
        _api_action(now + timedelta(minutes=5), "export", 5000, 0.54),
        _api_action(now + timedelta(minutes=10), "self_consumption", 0, 0.54),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = now
    coordinator._last_optimizer_result = None
    coordinator._last_executed_planned_action = "export"
    coordinator._last_executed_action = "self_consumption"
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: -300
    coordinator._get_current_action = lambda: actions[0]
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: False

    coordinator._config.min_export_price = 0.30
    coordinator._last_price_timestamps = [now]
    coordinator._last_settlement_export_prices = [0.09]
    forecast_status = {
        "preferred_provider": "solcast", "active_provider": "open_meteo",
        "fallback_reason": "solcast_quota_exhausted", "solcast_quota_exhausted": True,
    }
    coordinator._solar_forecaster = SimpleNamespace(forecast_status=forecast_status)
    data = coordinator.get_api_data()

    assert data["solar_forecast_status"] == forecast_status
    assert data["planned_current_action"] == "export"
    assert data["planned_current_power_w"] == 5000
    assert data["effective_current_action"] == "self_consumption"
    assert data["current_action"] == "self_consumption"
    assert data["current_power_w"] == -300
    assert data["next_action"] == "self_consumption"
    assert data["battery_export_price_policy"] == {
        "enabled": True,
        "minimum_price_c_per_kwh": 30.0,
        "evaluated_price_c_per_kwh": 9.0,
        "price_allows_battery_export": False,
        "reason": "below_minimum_price",
        "scope": "optimizer_battery_export",
    }


def test_api_no_idle_never_publishes_or_executes_residual_idle(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        _api_action(now, "idle", 0, 0.55),
        _api_action(now + timedelta(minutes=5), "idle", 0, 0.55),
        _api_action(now + timedelta(minutes=10), "charge", 5000, 0.60),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = now
    coordinator._last_optimizer_result = None
    coordinator._last_executed_planned_action = None
    coordinator._last_executed_action = None
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: -300
    coordinator._get_current_action = lambda: actions[0]
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: False

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == "idle"
    assert data["effective_current_action"] == "self_consumption"
    assert data["current_action"] == "self_consumption"
    assert data["current_power_w"] == -300
    assert data["next_action"] == "charge"
    assert data["next_action_power_w"] == 5000
    assert data["next_actions"][0]["action"] == "self_consumption"
    assert data["next_actions"][0]["planned_action"] == "idle"

    # Ordinary No Idle slots are modeled as self-consumption before
    # publication, so the 24-hour Action Plan must show that same action.
    self_use_actions = [
        _api_action(now, "self_consumption", 1200, 0.55),
        _api_action(now + timedelta(minutes=5), "self_consumption", 1200, 0.54),
        _api_action(now + timedelta(minutes=10), "charge", 5000, 0.60),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=self_use_actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in self_use_actions],
            "soc": [action.soc for action in self_use_actions],
            "actions": [action.action for action in self_use_actions],
        },
    )
    coordinator._get_current_action = lambda: self_use_actions[0]

    data = coordinator.get_api_data()

    assert data["current_action"] == "self_consumption"
    assert data["next_actions"][0]["action"] == "self_consumption"

    # Startup, expired-schedule, and failed-solve states must not fall back to
    # displaying IDLE while No Idle is enabled.
    coordinator._current_schedule = None
    coordinator._get_current_action = lambda: None

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == "self_consumption"
    assert data["effective_current_action"] == "self_consumption"
    assert data["current_action"] == "self_consumption"
    assert data["next_action"] == "self_consumption"


def test_get_current_action_returns_none_past_schedule_end(opt_module):
    """HD-4: a schedule whose slots have all elapsed must not pin the final action forever."""
    coordinator = _coordinator(opt_module, "octopus")
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        _api_action(now - timedelta(hours=4), "charge", 5000, 0.5),
        _api_action(now - timedelta(hours=3, minutes=55), "charge", 5000, 0.5),
        _api_action(now - timedelta(hours=3, minutes=50), "self_consumption", 0, 0.5),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    assert coordinator._get_current_action() is None


def test_api_reports_stale_status_when_schedule_and_update_time_expired(opt_module):
    """HD-4: a swallowed solve failure must surface as a stale status, not silent 'active'."""
    coordinator = _coordinator(opt_module, "octopus")
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    stale_update_time = now - timedelta(hours=4)
    actions = [
        _api_action(now - timedelta(hours=4), "charge", 5000, 0.5),
        _api_action(now - timedelta(hours=3, minutes=55), "charge", 5000, 0.5),
        _api_action(now - timedelta(hours=3, minutes=50), "self_consumption", 0, 0.5),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = stale_update_time
    coordinator._last_optimizer_result = None
    coordinator._last_executed_planned_action = None
    coordinator._last_executed_action = None
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: 0
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: False

    data = coordinator.get_api_data()

    assert data["schedule_age_s"] == pytest.approx(4 * 3600, abs=5)
    assert data["optimization_status"] == "stale"


def test_api_current_action_uses_optimizer_force_command_power(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        _api_action(now, "charge", 10000, 0.55),
        _api_action(now + timedelta(minutes=5), "charge", 10000, 0.56),
        _api_action(now + timedelta(minutes=10), "self_consumption", 0, 0.57),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = now
    coordinator._last_optimizer_result = None
    coordinator._last_executed_planned_action = "charge"
    coordinator._last_executed_action = "charge"
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "charge",
        "power_w": 1019,
    }
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: -900
    coordinator._get_current_action = lambda: actions[0]
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: False

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == "charge"
    assert data["planned_current_power_w"] == 10000
    assert data["effective_current_action"] == "charge"
    assert data["current_action"] == "charge"
    assert data["current_power_w"] == 1019


@pytest.mark.parametrize(
    ("last_executed_action", "last_executed_planned_action"),
    [
        ("charge", "charge"),
        (None, None),
    ],
)
def test_api_external_self_consumption_overrides_planned_charge_status(
    opt_module,
    last_executed_action,
    last_executed_planned_action,
):
    """A persisted user override must win before and after reload markers."""
    coordinator = _coordinator(opt_module, "amber")
    now = datetime(2026, 8, 14, 8, 55, tzinfo=timezone.utc)
    actions = [
        _api_action(now, "charge", 5000, 0.25),
        _api_action(now + timedelta(minutes=5), "charge", 5000, 0.29),
        _api_action(now + timedelta(minutes=10), "self_consumption", 0, 0.33),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = now
    coordinator._last_optimizer_result = None
    coordinator._last_executed_action = last_executed_action
    coordinator._last_executed_planned_action = last_executed_planned_action
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: -838
    coordinator._get_current_action = lambda: actions[0]
    coordinator._get_active_force_state = lambda: {
        "active": True,
        "type": "self_consumption",
        "source": "user",
        "scope": "external",
    }
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: False

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == "charge"
    assert data["planned_current_power_w"] == 5000
    assert data["effective_current_action"] == "self_consumption"
    assert data["current_action"] == "self_consumption"
    assert data["current_power_w"] == -838
    assert data["actual_battery_power_w"] == -838

    # A manual takeover is still the effective status after the optimizer
    # relinquishes its cached plan.  Exercise both cleared-plan shapes seen in
    # runtime state: None and an empty schedule object.
    for empty_schedule in (
        None,
        SimpleNamespace(
            actions=[],
            to_api_response=lambda: {
                "timestamps": [],
                "soc": [],
                "actions": [],
            },
        ),
    ):
        coordinator._current_schedule = empty_schedule
        data = coordinator.get_api_data()

        assert data["planned_current_action"] == "idle"
        assert data["planned_current_power_w"] == -838
        assert data["effective_current_action"] == "self_consumption"
        assert data["current_action"] == "self_consumption"
        assert data["current_power_w"] == -838


@pytest.mark.parametrize("planned_action", ["charge", "export"])
@pytest.mark.parametrize(
    (
        "last_executed_action",
        "last_executed_planned_action",
        "in_demand_window",
        "expected_action",
    ),
    [
        (None, None, False, "idle"),
        (None, None, True, "self_consumption"),
        ("self_consumption", "self_consumption", False, "self_consumption"),
    ],
)
def test_api_unacknowledged_force_plan_is_not_effective_hardware_status(
    opt_module,
    planned_action,
    last_executed_action,
    last_executed_planned_action,
    in_demand_window,
    expected_action,
):
    coordinator = _coordinator(opt_module, "flow_power")
    now = datetime(2026, 8, 14, 17, 30, tzinfo=timezone.utc)
    actions = [
        _api_action(now, planned_action, 5000, 0.80),
        _api_action(now + timedelta(minutes=5), "self_consumption", 0, 0.78),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = now
    coordinator._last_optimizer_result = None
    coordinator._last_executed_action = last_executed_action
    coordinator._last_executed_planned_action = last_executed_planned_action
    coordinator._optimizer_force_state = {"active": False, "type": None}
    coordinator._force_state_getter = None
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: 630
    coordinator._get_current_action = lambda: actions[0]
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: in_demand_window

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == planned_action
    assert data["planned_current_power_w"] == 5000
    assert data["effective_current_action"] == expected_action
    assert data["current_action"] == expected_action
    assert data["current_power_w"] == 630


def test_api_current_action_uses_held_optimizer_force_when_plan_changes(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        _api_action(now, "self_consumption", 0, 0.55),
        _api_action(now + timedelta(minutes=5), "self_consumption", 0, 0.56),
        _api_action(now + timedelta(minutes=10), "charge", 10000, 0.57),
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    coordinator._optimizer = object()
    coordinator._enabled = True
    coordinator._cost_function = opt_module.CostFunction("cost")
    coordinator._last_update_time = now
    coordinator._last_optimizer_result = None
    coordinator._last_executed_planned_action = "charge"
    coordinator._last_executed_action = "charge"
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "charge",
        "power_w": 10000,
        "expires_at": now + timedelta(minutes=15),
        "source": "optimizer",
        "scope": "optimizer",
    }
    coordinator._startup_backup_reserve = 20
    coordinator._battery_specs_source = "config"
    coordinator._planned_ev_load_entity_id = None
    coordinator._ev_integration_enabled = False
    coordinator._ev_configs = []
    coordinator._ev_coordinator = None
    coordinator._last_planned_ev_load_forecast_w = []
    coordinator._last_import_prices = None
    coordinator._last_export_prices = None
    coordinator._last_display_import_prices = None
    coordinator._last_display_export_prices = None
    coordinator._actual_cost_today = 0.0
    coordinator._actual_baseline_today = 0.0
    coordinator._actual_import_cost_today = 0.0
    coordinator._actual_export_earnings_today = 0.0
    coordinator._actual_import_kwh_today = 0.0
    coordinator._actual_export_kwh_today = 0.0
    coordinator._actual_charge_kwh_today = 0.0
    coordinator._actual_discharge_kwh_today = 0.0
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "entry-1"
    coordinator._get_actual_battery_power_w = lambda: -9000
    coordinator._get_current_action = lambda: actions[0]
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._get_demand_window_config = lambda: None
    coordinator._is_in_demand_window_at = lambda timestamp: False

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == "self_consumption"
    assert data["planned_current_power_w"] == 0
    assert data["effective_current_action"] == "charge"
    assert data["current_action"] == "charge"
    assert data["current_power_w"] == 10000


def test_solar_forecast_warning_waits_for_forecast_attempt(opt_module):
    coordinator = _coordinator(opt_module, "octopus")

    coordinator._has_solar_forecast = None
    assert coordinator._get_warnings() == []

    coordinator._has_solar_forecast = False
    warnings = coordinator._get_warnings()
    assert [warning["type"] for warning in warnings] == ["no_solar_forecast"]

    coordinator._has_solar_forecast = True
    assert coordinator._get_warnings() == []


@pytest.mark.parametrize("active,reason,warning_type", [
    ("open_meteo", "solcast_quota_exhausted", "solar_forecast_fallback"),
    ("solcast", "solcast_quota_exhausted_fallback_unavailable", "solar_forecast_fallback_unavailable"),
    (None, "solcast_quota_exhausted_fallback_unavailable", "no_solar_forecast"),
])
def test_solar_quota_warning_tracks_active_provider_and_clears_on_recovery(
    opt_module, active, reason, warning_type
):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator._has_solar_forecast = active is not None
    status = {"active_provider": active, "fallback_reason": reason}
    coordinator._solar_forecaster = SimpleNamespace(forecast_status=status)

    assert [warning["type"] for warning in coordinator._get_warnings()] == [warning_type]

    status.update(active_provider="solcast", fallback_reason=None)
    coordinator._has_solar_forecast = True
    assert coordinator._get_warnings() == []


def test_zero_forecast_from_confirmed_provider_does_not_warn(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator._solar_forecaster = SimpleNamespace(last_forecast_source="solcast")

    coordinator._record_solar_forecast_availability([0.0, 0.0])

    assert coordinator._has_solar_forecast is True
    assert coordinator._get_warnings() == []


def test_zero_forecast_without_provider_keeps_unavailable_warning(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator._solar_forecaster = SimpleNamespace(last_forecast_source=None)

    coordinator._record_solar_forecast_availability([0.0, 0.0])

    assert coordinator._has_solar_forecast is False
    warnings = coordinator._get_warnings()
    assert [warning["type"] for warning in warnings] == ["no_solar_forecast"]


def test_coordinator_refresh_executes_cached_charge_at_action_boundary(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator._enabled = True
    coordinator._optimization_lock = SimpleNamespace(locked=lambda: False)
    coordinator.get_api_data = lambda: {"ok": True}
    coordinator._track_actual_cost = lambda: None
    boundary = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary - timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=boundary,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    original_now = opt_module.dt_util.now
    opt_module.dt_util.now = lambda *args, **kwargs: boundary

    try:
        result = asyncio.run(coordinator._async_update_data())
    finally:
        opt_module.dt_util.now = original_now

    assert result == {"ok": True}
    assert battery.force_charge_calls == [(5, 5000, False)]
    assert coordinator._last_executed_action == "charge"


def test_cached_below_floor_export_restores_active_optimizer_force(opt_module, monkeypatch):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "fronius_reserva"
    coordinator._enabled = True
    coordinator._config.min_export_price = 0.30
    coordinator._optimization_lock = asyncio.Lock()
    coordinator.get_api_data = lambda: {"ok": True}
    coordinator._track_actual_cost = lambda: None
    boundary = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: boundary)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: boundary)
    coordinator._current_schedule = SimpleNamespace(actions=[
        SimpleNamespace(action="export", power_w=4000, timestamp=boundary),
        SimpleNamespace(
            action="self_consumption", power_w=0,
            timestamp=boundary + timedelta(minutes=5),
        ),
    ])
    coordinator._last_price_timestamps = [boundary]
    coordinator._last_settlement_export_prices = [0.09]
    coordinator._last_executed_action = "export"
    coordinator._boundary_execution = {
        "slot_start": boundary - timedelta(minutes=5),
        "slot_end": boundary, "action": "export", "was_forced": True,
    }
    coordinator._optimizer_force_state = {
        "active": True, "type": "discharge", "power_w": 4000,
        "expires_at": boundary + timedelta(minutes=3),
        "hardware_expires_at": boundary + timedelta(minutes=3),
        "started_at": boundary - timedelta(minutes=2),
        "source": "optimizer", "scope": "optimizer",
    }

    assert asyncio.run(coordinator._async_update_data()) == {"ok": True}

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_planned_action == "export"
    assert coordinator._last_executed_action == "self_consumption"


def test_failed_force_charge_keeps_previous_action_marker_for_retry(opt_module):
    battery = _FakeBattery(force_charge_result=False)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator._enabled = True
    coordinator._optimization_lock = SimpleNamespace(locked=lambda: False)
    coordinator.get_api_data = lambda: {"ok": True}
    coordinator._track_actual_cost = lambda: None
    coordinator._last_executed_action = "self_consumption"
    boundary = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    coordinator._current_schedule = SimpleNamespace(
        actions=[
            SimpleNamespace(
                action="self_consumption",
                power_w=0,
                timestamp=boundary - timedelta(minutes=5),
            ),
            SimpleNamespace(action="charge", power_w=5000, timestamp=boundary),
            SimpleNamespace(
                action="self_consumption",
                power_w=0,
                timestamp=boundary + timedelta(minutes=5),
            ),
        ]
    )
    original_now = opt_module.dt_util.now
    opt_module.dt_util.now = lambda *args, **kwargs: boundary

    try:
        result = asyncio.run(coordinator._async_update_data())
    finally:
        opt_module.dt_util.now = original_now

    assert result == {"ok": True}
    assert battery.force_charge_calls == [(5, 5000, False)]
    assert coordinator._last_executed_action == "self_consumption"


def test_cached_force_is_refreshed_once_when_same_action_crosses_boundary(opt_module):
    """A retained force action must not let its previous timer expire mid-slot."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.97)
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_action = "charge"
    boundary = datetime(2026, 7, 15, 13, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(action="charge", power_w=15000, timestamp=boundary),
        SimpleNamespace(
            action="charge",
            power_w=15000,
            timestamp=boundary + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary + timedelta(minutes=10),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._boundary_execution = {
        "slot_start": boundary - timedelta(minutes=5),
        "slot_end": boundary,
        "action": "charge",
        "was_forced": True,
    }
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "charge",
        "expires_at": boundary + timedelta(minutes=3),
        "hardware_expires_at": boundary + timedelta(minutes=3),
        "power_w": 15000,
        "started_at": boundary - timedelta(minutes=2),
        "source": "optimizer",
        "scope": "optimizer",
    }
    original_now = opt_module.dt_util.now
    original_utcnow = opt_module.dt_util.utcnow
    opt_module.dt_util.now = lambda *args, **kwargs: boundary
    opt_module.dt_util.utcnow = lambda *args, **kwargs: boundary

    try:
        asyncio.run(coordinator._execute_cached_current_action_if_changed())
        asyncio.run(coordinator._execute_cached_current_action_if_changed())
    finally:
        opt_module.dt_util.now = original_now
        opt_module.dt_util.utcnow = original_utcnow

    assert battery.force_charge_calls == [(10, 15000, True)]
    assert coordinator._boundary_execution == {
        "slot_start": boundary,
        "slot_end": boundary + timedelta(minutes=5),
        "action": "charge",
        "was_forced": True,
    }


def test_cached_no_idle_releases_stale_goodwe_charge_by_time_hold(opt_module):
    """A stale planned IDLE must not deduplicate the effective self-use action."""

    class SuccessfulGoodWeBattery(_FakeBattery):
        async def set_self_consumption_mode(self):
            self.self_consumption_calls += 1
            return True

    battery = SuccessfulGoodWeBattery(backup_reserve=15)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.92)
    coordinator.battery_system = "goodwe"
    coordinator.energy_coordinator = SimpleNamespace(data={})
    coordinator._config.disable_idle_enabled = True
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_planned_action = "idle"
    coordinator._last_executed_action = "idle"
    coordinator._idle_hold_reserve = None
    boundary = datetime(2026, 7, 25, 15, 45, tzinfo=timezone.utc)
    action = SimpleNamespace(action="idle", power_w=0, timestamp=boundary)
    coordinator._get_current_action = lambda: action

    asyncio.run(coordinator._execute_cached_current_action_if_changed())

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_planned_action == "idle"
    assert coordinator._last_executed_action == "self_consumption"
    assert coordinator._boundary_execution == {
        "slot_start": boundary,
        "slot_end": boundary + timedelta(minutes=5),
        "action": "self_consumption",
        "was_forced": False,
    }


def test_cached_no_idle_retries_failed_goodwe_charge_by_time_hold_release(opt_module):
    """A failed GoodWe restore must keep the stale IDLE marker retryable."""

    class FailingGoodWeBattery(_FakeBattery):
        async def set_self_consumption_mode(self):
            self.self_consumption_calls += 1
            return False

    battery = FailingGoodWeBattery(backup_reserve=15)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.92)
    coordinator.battery_system = "goodwe"
    coordinator.energy_coordinator = SimpleNamespace(data={})
    coordinator._config.disable_idle_enabled = True
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_planned_action = "idle"
    coordinator._last_executed_action = "idle"
    coordinator._idle_hold_reserve = None
    action = SimpleNamespace(
        action="idle",
        power_w=0,
        timestamp=datetime(2026, 7, 25, 15, 45, tzinfo=timezone.utc),
    )
    coordinator._get_current_action = lambda: action

    asyncio.run(coordinator._execute_cached_current_action_if_changed())

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_planned_action == "idle"
    assert coordinator._last_executed_action == "idle"
    assert getattr(coordinator, "_boundary_execution", None) is None


def test_periodic_slow_solve_defers_new_force_until_next_boundary(opt_module):
    """A late periodic result must not reverse the cached boundary action."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.97)
    coordinator.battery_system = "foxess"
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_action = "charge"
    boundary = datetime(2026, 7, 15, 13, 10, tzinfo=timezone.utc)
    now = [boundary]
    original_now = opt_module.dt_util.now
    opt_module.dt_util.now = lambda *args, **kwargs: now[0]

    cached_actions = [
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=cached_actions)

    try:
        asyncio.run(coordinator._execute_cached_current_action_if_changed())
        assert coordinator._boundary_execution == {
            "slot_start": boundary,
            "slot_end": boundary + timedelta(minutes=5),
            "action": "self_consumption",
            "was_forced": False,
        }

        fresh_actions = [
            SimpleNamespace(action="charge", power_w=20000, timestamp=boundary),
            SimpleNamespace(
                action="charge",
                power_w=20000,
                timestamp=boundary + timedelta(minutes=5),
            ),
            SimpleNamespace(
                action="self_consumption",
                power_w=0,
                timestamp=boundary + timedelta(minutes=10),
            ),
        ]
        coordinator._current_schedule = SimpleNamespace(actions=fresh_actions)
        now[0] = boundary + timedelta(minutes=3, seconds=16)

        asyncio.run(
            coordinator._execute_optimizer_action(
                fresh_actions[0],
                execution_trigger="poll",
            )
        )

        assert battery.force_charge_calls == []
        assert coordinator._last_executed_action == "self_consumption"

        now[0] = boundary + timedelta(minutes=5)
        asyncio.run(coordinator._execute_cached_current_action_if_changed())

        assert battery.force_charge_calls == [(5, 20000, False)]
        assert coordinator._last_executed_action == "charge"
    finally:
        opt_module.dt_util.now = original_now


def test_periodic_boundary_solve_can_start_fresh_export_immediately(opt_module):
    """A fast boundary solve must not lose the new slot to the cached plan."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.97)
    coordinator.battery_system = "foxess"
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_action = "charge"
    boundary = datetime(2026, 7, 21, 18, 5, tzinfo=timezone.utc)
    now = [boundary]
    original_now = opt_module.dt_util.now
    opt_module.dt_util.now = lambda *args, **kwargs: now[0]

    cached_actions = [
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=cached_actions)

    try:
        asyncio.run(coordinator._execute_cached_current_action_if_changed())

        fresh_actions = [
            SimpleNamespace(action="export", power_w=8000, timestamp=boundary),
            SimpleNamespace(
                action="self_consumption",
                power_w=0,
                timestamp=boundary + timedelta(minutes=5),
            ),
        ]
        coordinator._current_schedule = SimpleNamespace(actions=fresh_actions)
        now[0] = boundary + timedelta(seconds=2)

        asyncio.run(
            coordinator._execute_optimizer_action(
                fresh_actions[0],
                execution_trigger="poll",
            )
        )
    finally:
        opt_module.dt_util.now = original_now

    assert battery.force_discharge_calls == [(5, 5000.0, False, None)]
    assert coordinator._last_executed_action == "export"


def test_price_solve_can_override_non_force_boundary_mid_slot(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    boundary = datetime(2026, 7, 15, 13, 10, tzinfo=timezone.utc)
    now = boundary + timedelta(minutes=3)
    original_now = opt_module.dt_util.now
    opt_module.dt_util.now = lambda *args, **kwargs: now
    action = SimpleNamespace(action="charge", power_w=5000, timestamp=boundary)
    coordinator._current_schedule = SimpleNamespace(
        actions=[
            action,
            SimpleNamespace(
                action="self_consumption",
                power_w=0,
                timestamp=boundary + timedelta(minutes=5),
            ),
        ]
    )
    coordinator._boundary_execution = {
        "slot_start": boundary,
        "slot_end": boundary + timedelta(minutes=5),
        "action": "self_consumption",
        "was_forced": False,
    }

    try:
        asyncio.run(
            coordinator._execute_optimizer_action(
                action,
                execution_trigger="price",
            )
        )
    finally:
        opt_module.dt_util.now = original_now

    assert battery.force_charge_calls == [(2, 5000, False)]


def test_force_duration_uses_wall_clock_time_remaining_in_action_block(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 7, 15, 13, 10, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(action="charge", power_w=5000, timestamp=start),
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    original_now = opt_module.dt_util.now
    opt_module.dt_util.now = lambda *args, **kwargs: start + timedelta(
        minutes=3,
        seconds=16,
    )

    try:
        duration = coordinator._force_duration_for_action_window(
            actions[0],
            {"charge"},
            allow_boundary_overrun=False,
        )
    finally:
        opt_module.dt_util.now = original_now

    assert duration == 7


def _enable_scheduled_ev_preserve(coordinator):
    coordinator.hass.data = {
        "power_sync": {
            coordinator.entry_id: {
                "scheduled_ev_preserve_state": {"active": True}
            }
        }
    }


def test_self_consumption_reapplies_when_tesla_mode_drifted_to_tou(opt_module):
    battery = _FakeBattery(hardware_mode="autonomous")
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [20]
    assert coordinator._last_executed_action == "self_consumption"


def test_scheduled_ev_preserve_blocks_export_but_allows_charge(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    energy = _FakeEnergyCoordinator()
    coordinator.energy_coordinator = energy
    _enable_scheduled_ev_preserve(coordinator)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="export", power_w=5000)
        )
    )

    assert battery.force_discharge_calls == []
    assert energy.no_discharge_calls == 1
    assert coordinator._last_executed_action == "no_discharge"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=3000)
        )
    )

    assert battery.force_charge_calls == [(10, 3000, False)]
    assert energy.no_discharge_calls == 1


def test_no_idle_uses_self_consumption_after_smart_schedule_preserve_clears(
    opt_module,
):
    battery = _FakeBattery(hardware_mode="autonomous")
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    energy = _FakeEnergyCoordinator()
    coordinator.energy_coordinator = energy
    coordinator._config.disable_idle_enabled = True
    coordinator.hass.data = {
        "power_sync": {
            coordinator.entry_id: {
                "scheduled_ev_preserve_state": {
                    "active": False,
                    "source": "smart_schedule",
                    "reason": "no active Smart Schedule charging",
                }
            }
        }
    }

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert energy.no_discharge_calls == 0
    assert coordinator._last_executed_action == "self_consumption"


def test_scheduled_ev_preserve_blocks_polling_backup_reserve_restore(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator._pre_idle_backup_reserve = 20
    coordinator._last_executed_action = "self_consumption"
    coordinator._scheduled_ev_no_discharge_active = True

    assert not coordinator._should_restore_pre_idle_backup_reserve_from_polling()

    coordinator._scheduled_ev_no_discharge_active = False

    assert coordinator._should_restore_pre_idle_backup_reserve_from_polling()


def test_free_import_charge_uses_live_solar_headroom_under_site_import_cap(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 13600
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 6.2,
            "load_power": 1.9,
            "grid_power": 9.3,
            "battery_power": -13.5,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=11300)
        )
    )

    assert battery.force_charge_calls == [(10, 13600, False)]
    assert coordinator._optimizer_force_state["power_w"] == 13600


def test_free_import_charge_lowers_command_when_live_site_headroom_drops(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 13600
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 0.5,
            "load_power": 2.0,
            "grid_power": 0.0,
            "battery_power": 0.0,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=12100)
        )
    )

    assert battery.force_charge_calls == [(10, 8500, False)]
    assert coordinator._optimizer_force_state["power_w"] == 8500


def _ticket_220_mains_coordinator(opt_module, battery, price, settings):
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_grid_import_w = None
    coordinator._config.max_charge_w = 5000
    coordinator._last_import_prices = [price]
    coordinator.hass.data[opt_module.DOMAIN] = {
        "entry-1": {
            "automation_store": SimpleNamespace(
                _data={"home_power_settings": settings}
            )
        }
    }
    # Ticket 220: a 7.2 kW car plus 0.5 kW house load against 3.4 kW solar.
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 3.4,
            "load_power": 7.7,
            "grid_power": 4.3,
            "battery_power": 0.0,
        }
    )
    return coordinator


@pytest.mark.parametrize("price", [0.0, 0.12])
def test_grid_charge_stays_within_home_power_mains_limit_with_ev_running(
    opt_module, price
):
    """Ticket 220: 5 kW grid charging on top of a car tripped a 40 A main."""
    battery = _FakeBattery()
    coordinator = _ticket_220_mains_coordinator(
        opt_module,
        battery,
        price,
        {"phase_type": "single", "max_grid_import_amps": 38, "default_voltage": 230},
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    # 38 A x 230 V = 8740 W site limit; 8740 + 3400 solar - 7700 load = 4440 W,
    # rounded down to a 250 W step.
    assert battery.force_charge_calls == [(10, 4250, False)]
    assert coordinator._optimizer_force_state["power_w"] == 4250


def test_exhausted_mains_limit_uses_self_consumption_not_zero_watt_charge(opt_module):
    """A 0 W force charge falls back to full power, so no headroom must not charge."""
    battery = _FakeBattery()
    coordinator = _ticket_220_mains_coordinator(
        opt_module,
        battery,
        0.0,
        {"phase_type": "single", "max_grid_import_amps": 38, "default_voltage": 230},
    )
    # The car alone now fills the mains limit.
    coordinator.energy_coordinator.data.update(
        {"solar_power": 0.0, "load_power": 9.0, "grid_power": 9.0}
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    assert battery.force_charge_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_active_grid_charge_is_released_when_mains_headroom_runs_out(opt_module):
    """The extension path must not refresh an active charge to 0 W either."""
    from datetime import timedelta

    battery = _FakeBattery()
    coordinator = _ticket_220_mains_coordinator(
        opt_module,
        battery,
        0.0,
        {"phase_type": "single", "max_grid_import_amps": 38, "default_voltage": 230},
    )
    coordinator.energy_coordinator.data.update(
        {"solar_power": 0.0, "load_power": 9.0, "grid_power": 14.0, "battery_power": -5.0}
    )
    now = opt_module.dt_util.utcnow()
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "charge",
        "power_w": 5000,
        "expires_at": now + timedelta(minutes=10),
        "hardware_expires_at": now + timedelta(minutes=10),
        "source": "optimizer",
        "scope": "optimizer",
    }
    coordinator._last_executed_planned_action = "charge"
    coordinator._last_executed_action = "charge"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls + battery.self_consumption_calls >= 1
    assert coordinator._last_executed_action == "self_consumption"


def test_small_planned_charge_is_not_blamed_on_the_mains_limit(opt_module, caplog):
    """Ticket 478: Spread Import planned under 250 W beside a charging car."""
    battery = _FakeBattery()
    coordinator = _ticket_220_mains_coordinator(
        opt_module,
        battery,
        0.0,
        {"phase_type": "single", "max_grid_import_amps": 63, "default_voltage": 230},
    )
    coordinator.energy_coordinator.data.update(
        {"solar_power": 7.4, "load_power": 10.5, "grid_power": 4.3, "battery_power": -1.2}
    )
    coordinator._should_spread_import_schedule = lambda: True

    with caplog.at_level("INFO"):
        blocked = coordinator._mains_limit_blocks_grid_charge(
            SimpleNamespace(action="charge", power_w=120)
        )

    assert blocked is True
    assert "planned grid charge is below 250W" in caplog.text
    assert "leaves no room" not in caplog.text


def _ticket_477_mains_hold_coordinator(opt_module, battery, hold_result=True):
    """Ticket 477: a car fills a 16 A three-phase mains limit before dawn."""
    coordinator = _ticket_220_mains_coordinator(
        opt_module,
        battery,
        0.12,
        {"phase_type": "three", "max_grid_import_amps": 16, "default_voltage": 240},
    )
    hold_calls = []

    async def _set_backup_mode():
        hold_calls.append(True)
        return hold_result

    # 11.5 kW house and car within the 11.52 kW limit; no room to charge.
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 0.0,
            "load_power": 11.4,
            "grid_power": 11.4,
            "battery_power": 0.0,
        },
        set_backup_mode=_set_backup_mode,
    )
    return coordinator, hold_calls


def test_mains_limited_grid_charge_holds_battery_instead_of_feeding_car(opt_module):
    """Ticket 477: self-consumption drained a battery planned to charge into the car."""
    battery = _FakeBattery()
    coordinator, hold_calls = _ticket_477_mains_hold_coordinator(opt_module, battery)

    action = SimpleNamespace(action="charge", power_w=5000)
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == []
    assert battery.self_consumption_calls == 0
    assert hold_calls == [True]
    assert coordinator._last_executed_action == "idle"

    # The next cycle keeps the hold instead of releasing it and re-applying.
    restores = []

    async def _restore_work_mode_from_idle():
        restores.append(True)
        return True

    coordinator.energy_coordinator.restore_work_mode_from_idle = (
        _restore_work_mode_from_idle
    )
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert restores == []
    assert battery.self_consumption_calls == 0
    assert battery.force_charge_calls == []
    assert coordinator._last_executed_action == "idle"


def test_active_grid_charge_holds_battery_when_mains_headroom_runs_out(opt_module):
    """Ticket 477: the active force charge ended in self-consumption at 06:10."""
    from datetime import timedelta

    battery = _FakeBattery()
    coordinator, hold_calls = _ticket_477_mains_hold_coordinator(opt_module, battery)
    now = opt_module.dt_util.utcnow()
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "charge",
        "power_w": 250,
        "expires_at": now + timedelta(minutes=10),
        "hardware_expires_at": now + timedelta(minutes=10),
        "source": "optimizer",
        "scope": "optimizer",
    }
    coordinator._last_executed_planned_action = "charge"
    coordinator._last_executed_action = "charge"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    assert battery.force_charge_calls == []
    assert hold_calls == [True]
    assert battery.self_consumption_calls == 0
    assert coordinator._optimizer_force_state.get("active") is not True
    assert coordinator._last_executed_action == "idle"


def test_mains_limited_charge_uses_self_consumption_when_hold_unconfirmed(opt_module):
    battery = _FakeBattery()
    coordinator, hold_calls = _ticket_477_mains_hold_coordinator(
        opt_module, battery, hold_result=False
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    assert hold_calls == [True]
    assert battery.force_charge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_mains_limited_charge_keeps_self_consumption_when_load_exceeds_limit(opt_module):
    """Holding would leave the grid above the mains limit, so the battery helps."""
    battery = _FakeBattery()
    coordinator, hold_calls = _ticket_477_mains_hold_coordinator(opt_module, battery)
    coordinator.energy_coordinator.data.update(
        {"load_power": 12.5, "grid_power": 12.5}
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    assert hold_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_grid_charge_without_home_power_mains_limit_keeps_scheduled_power(opt_module):
    battery = _FakeBattery()
    coordinator = _ticket_220_mains_coordinator(
        opt_module, battery, 0.12, {"phase_type": "single", "max_grid_import_amps": 0}
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5000)
        )
    )

    assert battery.force_charge_calls == [(10, 5000, False)]


def test_sigenergy_spread_import_keeps_scheduled_free_charge_target(opt_module):
    """Spread Import must not be widened back to free-window headroom."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "sigenergy"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 10000
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 0.0,
            "load_power": 0.0,
            "grid_power": 0.0,
            "battery_power": 0.0,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5327)
        )
    )

    assert battery.force_charge_calls == [(10, 5327, False)]
    assert coordinator._optimizer_force_state["power_w"] == 5327


def test_sigenergy_spread_import_clamps_to_lower_live_headroom(opt_module):
    """Spread Import still fails safely when live site headroom falls."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "sigenergy"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 10000
    coordinator._last_import_prices = [0.0]
    coordinator._live_site_import_charge_limit_w = lambda: 4000.0

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=5327)
        )
    )

    assert battery.force_charge_calls == [(10, 4000, False)]
    assert coordinator._optimizer_force_state["power_w"] == 4000


def test_paid_import_charge_keeps_scheduled_optimizer_power(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 13600
    coordinator._last_import_prices = [0.12]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 6.2,
            "load_power": 1.9,
            "grid_power": 9.3,
            "battery_power": -13.5,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=11300)
        )
    )

    assert battery.force_charge_calls == [(10, 11300, False)]
    assert coordinator._optimizer_force_state["power_w"] == 11300


def test_free_import_charge_keeps_schedule_for_non_target_power_battery(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "tesla"
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 13600
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 0.0,
            "load_power": 1.9,
            "grid_power": 9.3,
            "battery_power": -13.5,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=11300)
        )
    )

    assert battery.force_charge_calls == [(10, 11300, False)]


def test_tesla_force_charge_action_yields_to_live_solar(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "tesla"
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 13600
    coordinator._last_import_prices = [0.12]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 3.8,
            "load_power": 3.3,
            "grid_power": 0.0,
            "battery_power": -0.5,
            "battery_level": 46.0,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=10000)
        )
    )

    assert battery.force_charge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_force_charge_action_runs_during_free_import_with_live_solar(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator.battery_system = "tesla"
    coordinator._config.max_grid_import_w = 10000
    coordinator._config.max_charge_w = 13600
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "solar_power": 3.8,
            "load_power": 0.7,
            "grid_power": 0.0,
            "battery_power": -0.5,
            "battery_level": 46.0,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=10000)
        )
    )

    assert battery.force_charge_calls == [(10, 10000, False)]
    assert battery.self_consumption_calls == 0


def test_scheduled_ev_preserve_cancels_active_optimizer_export(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    energy = _FakeEnergyCoordinator()
    coordinator.energy_coordinator = energy
    coordinator.battery_system = "goodwe"
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=5000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))
    _enable_scheduled_ev_preserve(coordinator)
    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 5000, False, None)]
    assert battery.restore_normal_calls == 1
    assert energy.no_discharge_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "no_discharge"


def test_active_optimizer_export_at_reserve_is_canceled_not_extended(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.15)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.15
    action = SimpleNamespace(
        action="export",
        power_w=5000,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._set_optimizer_force_state("discharge", 15, 5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_optimizer_export_may_finish_exactly_at_reserve(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.18)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.15
    action = SimpleNamespace(
        action="export",
        power_w=3000,
        soc=0.15,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls
    assert coordinator._last_executed_action == "export"


def test_tesla_targetless_partial_export_stops_before_crossing_reserve(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.6643)
    coordinator.battery_system = "tesla"
    coordinator._config.backup_reserve = 0.66
    coordinator._config.battery_capacity_wh = 27000
    coordinator._config.max_discharge_w = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._last_executed_action = "export"
    action = SimpleNamespace(
        action="export",
        power_w=1281.7,
        soc=0.66,
        timestamp=datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_targetless_full_interval_may_finish_at_reserve(opt_module):
    battery = _FakeBattery()
    interval_drop = 10000 * (5 / 60) / 0.92 / 27000
    coordinator = _execution_coordinator(
        opt_module,
        battery,
        soc=0.66 + interval_drop,
    )
    coordinator.battery_system = "tesla"
    coordinator._config.backup_reserve = 0.66
    coordinator._config.battery_capacity_wh = 27000
    coordinator._config.max_discharge_w = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    action = SimpleNamespace(
        action="export",
        power_w=10000,
        soc=0.66,
        timestamp=datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == [(5, 10000, False, None)]
    assert coordinator._last_executed_action == "export"


def test_tesla_targetless_export_window_is_shortened_to_safe_duration(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.832)
    coordinator.battery_system = "tesla"
    coordinator._config.backup_reserve = 0.66
    coordinator._config.battery_capacity_wh = 27000
    coordinator._config.max_discharge_w = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=10000 if idx < 5 else 1281.7,
            soc=0.832 - min(idx + 1, 5) * (10000 * (5 / 60) / 0.92 / 27000),
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    actions[-1].soc = 0.66
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls
    assert battery.force_discharge_calls[0][0] == 25
    assert battery.force_discharge_calls[0][1] == 10000
    assert coordinator._last_executed_action == "export"


def test_active_tesla_partial_export_restores_before_crossing_reserve(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.6643)
    coordinator.battery_system = "tesla"
    coordinator._config.backup_reserve = 0.66
    coordinator._config.battery_capacity_wh = 27000
    coordinator._config.max_discharge_w = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._last_executed_action = "export"
    force_state_clears = []
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
    }
    coordinator._force_state_clearer = lambda: force_state_clears.append(True)
    action = SimpleNamespace(
        action="export",
        power_w=1281.7,
        soc=0.66,
        timestamp=datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.restore_normal_calls == 1
    assert force_state_clears == [True]
    assert coordinator._last_executed_action == "self_consumption"


def test_active_tesla_targetless_extension_uses_safe_window(opt_module):
    now = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.832)
    coordinator.battery_system = "tesla"
    coordinator._config.backup_reserve = 0.66
    coordinator._config.battery_capacity_wh = 27000
    coordinator._config.max_discharge_w = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._last_executed_action = "export"
    actions = [
        SimpleNamespace(
            action="export",
            power_w=10000 if idx < 5 else 1281.7,
            soc=0.832 - min(idx + 1, 5) * (10000 * (5 / 60) / 0.92 / 27000),
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    actions[-1].soc = 0.66
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    force_state = {
        "active": True,
        "expires_at": now + timedelta(minutes=30),
        "hardware_expires_at": now + timedelta(minutes=30),
        "source": "optimizer",
        "cancel_expiry_timer": lambda: None,
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_discharge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls
    assert battery.force_discharge_calls[0][:3] == (25, 10000, True)
    assert force_state["expires_at"] == now + timedelta(minutes=25)
    assert coordinator._last_executed_action == "export"


@pytest.mark.parametrize(
    ("capacity_wh", "efficiency"),
    [
        (0, 0.92),
        (27000, "invalid"),
    ],
)
def test_tesla_targetless_export_fails_closed_without_safety_inputs(
    opt_module,
    capacity_wh,
    efficiency,
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "tesla"
    coordinator._config.backup_reserve = 0.20
    coordinator._config.battery_capacity_wh = capacity_wh
    coordinator._config.max_discharge_w = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=efficiency)
    coordinator._last_executed_action = "export"
    action = SimpleNamespace(
        action="export",
        power_w=10000,
        soc=0.75,
        timestamp=datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_stale_profit_max_bridge_metadata_does_not_raise_export_floor(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.10)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.05
    coordinator._config.profit_max_enabled = True
    coordinator._auto_apply_reserve_enabled = True
    coordinator._last_optimizer_result = SimpleNamespace(
        reserve_recommendation={"home_load_export_floor_percent": 15}
    )
    action = SimpleNamespace(
        action="export",
        power_w=5000,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._set_optimizer_force_state("discharge", 5, 5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls
    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True


def test_profit_max_uses_configured_export_floor_not_bridge_metadata(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.18)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.05
    coordinator._config.profit_max_enabled = True
    coordinator._auto_apply_reserve_enabled = True
    coordinator._last_optimizer_result = SimpleNamespace(
        reserve_recommendation={"home_load_export_floor_percent": 15}
    )
    action = SimpleNamespace(
        action="export",
        power_w=5000,
        soc=0.14,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls
    assert coordinator._last_executed_action == "export"


def test_auto_apply_uses_active_reserve_not_bridge_metadata_without_profit_max(
    opt_module,
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.18)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.05
    coordinator._config.profit_max_enabled = False
    coordinator._auto_apply_reserve_enabled = True
    coordinator._last_optimizer_result = SimpleNamespace(
        reserve_recommendation={"home_load_export_floor_percent": 15}
    )
    action = SimpleNamespace(
        action="export",
        power_w=5000,
        soc=0.14,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls
    assert coordinator._last_executed_action == "export"


def test_stale_per_slot_export_floor_does_not_override_active_reserve(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.30)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.05
    coordinator._auto_apply_reserve_enabled = True
    timestamp = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(
        action="export",
        power_w=5000,
        soc=0.24,
        timestamp=timestamp,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._set_active_export_reserve_floor_slots(
        [0.25],
        coordinator._current_schedule,
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls
    assert coordinator._last_executed_action == "export"


def test_scheduled_ev_preserve_release_restores_no_discharge_mode(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    energy = _FakeEnergyCoordinator()
    coordinator.energy_coordinator = energy
    _enable_scheduled_ev_preserve(coordinator)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )
    coordinator.hass.data["power_sync"][coordinator.entry_id][
        "scheduled_ev_preserve_state"
    ]["active"] = False

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert energy.no_discharge_calls == 1
    assert energy.restore_no_discharge_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_skips_redundant_call_when_tesla_mode_matches(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption")
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_reapplies_tesla_reserve_floor_when_mode_matches(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=0)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == [20]
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_keeps_authoritative_tesla_reserve_below_current_soc(
    opt_module,
):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.19)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == []


@pytest.mark.parametrize(
    ("current_reserve", "expected_calls"),
    [(20, [25]), (25, [])],
)
def test_self_consumption_restores_authoritative_tesla_reserve_below_current_soc(
    opt_module,
    current_reserve,
    expected_calls,
):
    battery = _FakeBattery(
        hardware_mode="self_consumption",
        backup_reserve=current_reserve,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=0.11)
    coordinator._startup_backup_reserve = 25

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == expected_calls


def test_self_consumption_raises_lower_tesla_reserve_toward_startup_floor(
    opt_module,
):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=18)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.19)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == [20]


def test_self_consumption_does_not_ratchet_tesla_reserve_down_after_raise(
    opt_module,
):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=18)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.19)
    soc_values = [0.19, 0.18]

    async def _battery_state():
        return soc_values.pop(0), 13500

    coordinator._get_battery_state = _battery_state

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )
    battery.backup_reserve = 19

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == [20, 20]
    assert coordinator._last_optimizer_self_consumption_reserve_target == 20


def test_self_consumption_transition_keeps_authoritative_tesla_reserve(
    opt_module,
):
    battery = _FakeBattery(hardware_mode="autonomous", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.19)
    coordinator._last_executed_action = "idle"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [20]


def test_self_consumption_mode_failure_clears_reserve_provenance(
    opt_module,
):
    battery = _FakeBattery(
        hardware_mode="autonomous",
        backup_reserve=18,
        self_consumption_result=False,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=0.19)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [20]
    assert coordinator._last_executed_action == "self_consumption"
    assert coordinator._last_optimizer_self_consumption_reserve_target is None


def test_self_consumption_reserve_write_failure_does_not_advance_provenance(
    opt_module,
):
    class FailingReserveBattery(_FakeBattery):
        async def set_backup_reserve(self, percent):
            self.backup_reserve_calls.append(percent)
            return False

    battery = FailingReserveBattery(
        hardware_mode="self_consumption",
        backup_reserve=18,
    )
    coordinator = _execution_coordinator(opt_module, battery, soc=0.19)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == [20]
    assert (
        getattr(
            coordinator,
            "_last_optimizer_self_consumption_reserve_target",
            None,
        )
        is None
    )


def test_self_consumption_reserve_provenance_clears_on_disable_reset(opt_module):
    async def _run():
        battery = _FakeBattery(
            hardware_mode="self_consumption",
            backup_reserve=18,
        )
        coordinator = _execution_coordinator(opt_module, battery, soc=0.19)
        soc_values = [0.19, 0.18]

        async def _battery_state():
            return soc_values.pop(0), 13500

        coordinator._get_battery_state = _battery_state
        coordinator._enabled = True

        await coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
        assert battery.backup_reserve_calls == [20]
        assert coordinator._last_optimizer_self_consumption_reserve_target == 20

        coordinator._polling_task = None
        coordinator._initial_opt_task = None
        coordinator._deferred_restore_task = None
        coordinator._settings_reoptimize_task = None
        coordinator._price_reoptimize_task = None
        coordinator._price_listener_unsub = None
        coordinator._octopus_gate_listener_unsub = None
        coordinator._ev_coordinator = None
        coordinator._cost_store = SimpleNamespace(
            async_save=lambda *_args: asyncio.sleep(0)
        )
        coordinator._cost_data_to_save = lambda: {}
        coordinator._executor.stop = lambda **_kwargs: asyncio.sleep(0)

        await coordinator.disable()

        assert coordinator._last_executed_action is None
        assert coordinator._last_optimizer_self_consumption_reserve_target is None

        coordinator._enabled = True
        battery.backup_reserve = 19
        await coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )

        assert battery.backup_reserve_calls == [20, 20]

    asyncio.run(_run())


def test_self_consumption_uses_hardware_reserve_when_startup_reserve_is_lower(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=0)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._startup_backup_reserve = 0

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == []


def test_self_consumption_adopts_manual_tesla_reserve_above_cached_target(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=10)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.65)
    coordinator._startup_backup_reserve = 5
    coordinator._config.backup_reserve = 0.10

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._startup_backup_reserve == 10
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_does_not_adopt_pending_tesla_idle_hold(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=55)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.55)
    coordinator._startup_backup_reserve = 5
    coordinator._config.backup_reserve = 0.10
    coordinator._pre_idle_backup_reserve = 5
    coordinator._idle_hold_reserve = 55

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == [5]
    assert coordinator._startup_backup_reserve == 5


def test_self_consumption_reapplies_stale_tesla_full_reserve(opt_module):
    battery = _FakeBattery(hardware_mode="autonomous", backup_reserve=100)
    coordinator = _execution_coordinator(opt_module, battery, soc=1.0)
    coordinator._startup_backup_reserve = 0
    coordinator._config.backup_reserve = 0.20

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [0]
    assert coordinator._startup_backup_reserve == 0
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_does_not_raise_tesla_reserve_above_current_soc(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=5)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.11)
    coordinator._config.backup_reserve = 0.25
    coordinator._startup_backup_reserve = 5

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_lowers_stale_tesla_reserve_when_below_floor(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=25)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.11)
    coordinator._config.backup_reserve = 0.25
    coordinator._startup_backup_reserve = 5

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == [5]
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_does_not_push_optimizer_floor_to_goodwe_reserve(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.43)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.45
    coordinator._startup_backup_reserve = 20
    coordinator._last_executed_action = "idle"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_does_not_reapply_goodwe_reserve_when_mode_matches(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.43)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.45
    coordinator._startup_backup_reserve = 20

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_reapplies_goodwe_when_battery_is_exporting_to_grid(opt_module):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.45
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "grid_power": -5.09,
            "battery_power": 3.48,
        }
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_reapplies_sungrow_when_discharge_is_blocked(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.15)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.discharge_blocked_after_restore = True

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=435)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_reapplies_pending_sungrow_export_restore(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.pending_optimizer_export_restore = True

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )
    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 2
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_does_not_reapply_without_pending_sungrow_export_restore(
    opt_module,
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.pending_optimizer_export_restore = False

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "self_consumption"


def test_pending_sungrow_export_restore_retries_after_false_mode_apply(opt_module):
    class RejectingBattery(_FakeBattery):
        async def set_self_consumption_mode(self):
            self.self_consumption_calls += 1
            return False

    battery = RejectingBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.pending_optimizer_export_restore = True

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )
    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 2
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_throttles_inferred_sungrow_restore(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.15)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.discharge_blocked_after_restore = True
    now = datetime(2026, 7, 10, 5, 20, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    action = SimpleNamespace(action="self_consumption", power_w=435)

    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_explicit_sungrow_forced_mode_bypasses_inferred_restore_cooldown(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.data = {
        "ems_mode_name": "forced",
        "charge_cmd": 0xBB,
    }
    now = datetime(2026, 7, 10, 5, 20, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    coordinator._last_sungrow_inferred_restore_at = now
    action = SimpleNamespace(action="self_consumption", power_w=435)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_self_consumption_repairs_sungrow_reserve_when_it_blocks_discharge(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.149)
    coordinator.battery_system = "sungrow"
    coordinator._startup_backup_reserve = 5
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator.energy_coordinator.data = {
        "battery_power": 0.0,
        "grid_power": 0.232,
        "load_power": 0.227,
        "battery_level": 14.9,
        "backup_reserve": 15.0,
    }

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=418)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [5]
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("soc", [0.21, 0.24])
@pytest.mark.parametrize("route", ["tariff", "local"])
@pytest.mark.parametrize("guard", [None, "disable_idle", "demand", "monitoring"])
def test_future_home_hold_near_reserve_reaches_tesla_route(
    opt_module, soc, route, guard,
):
    """A valuable household hold survives execution unless a policy blocks it."""
    from unittest.mock import AsyncMock

    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=soc)
    coordinator._config.disable_idle_enabled = guard == "disable_idle"
    coordinator._is_in_demand_window = lambda: guard == "demand"
    coordinator._entry.options["monitoring_mode"] = guard == "monitoring"
    zero_hold = AsyncMock(return_value=True)
    coordinator._supports_local_powerwall_target_power = lambda direction="discharge": route == "local"
    coordinator._entry.entry_id = coordinator.entry_id
    coordinator.hass.data[opt_module.DOMAIN] = {
        coordinator.entry_id: {"async_zero_power_optimizer_idle": zero_hold},
    }

    asyncio.run(coordinator._execute_optimizer_action(
        SimpleNamespace(action="idle", power_w=0, reason="future_home_use_hold")
    ))

    if guard == "monitoring":
        assert battery.self_consumption_calls == 0
        assert battery.backup_reserve_calls == []
        zero_hold.assert_not_awaited()
    elif guard:
        assert coordinator._last_executed_action == "self_consumption"
        zero_hold.assert_not_awaited()
        assert battery.backup_reserve_calls == []
    else:
        assert coordinator._last_executed_action == "idle"
        if route == "local":
            zero_hold.assert_awaited_once_with()
            assert battery.backup_reserve_calls == []
        else:
            zero_hold.assert_not_awaited()
            assert battery.backup_reserve_calls == [int(soc * 100)]


def test_unmarked_idle_near_reserve_keeps_natural_self_consumption(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.24)
    asyncio.run(coordinator._execute_optimizer_action(
        SimpleNamespace(action="idle", power_w=0)
    ))
    assert coordinator._last_executed_action == "self_consumption"
    assert battery.backup_reserve_calls == []


def test_idle_at_reserve_floor_is_not_overridden_to_self_consumption(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.20)

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [20]
    assert coordinator._last_executed_action == "idle"


def test_sungrow_idle_uses_discharge_cap_without_backup_reserve_write(opt_module):
    class SungrowEnergyCoordinator(_FakeEnergyCoordinator):
        def __init__(self) -> None:
            super().__init__()
            self.backup_mode_calls = 0

        async def set_backup_mode(self):
            self.backup_mode_calls += 1
            return True

    battery = _FakeBattery(backup_reserve=10)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.984)
    coordinator.battery_system = "sungrow"
    coordinator._startup_backup_reserve = 10
    energy_coordinator = SungrowEnergyCoordinator()
    coordinator.energy_coordinator = energy_coordinator

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert energy_coordinator.backup_mode_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "idle"


def test_fronius_idle_uses_power_limits_without_backup_reserve_write(opt_module):
    class FroniusEnergyCoordinator(_FakeEnergyCoordinator):
        def __init__(self) -> None:
            super().__init__()
            self.backup_mode_calls = 0

        async def set_backup_mode(self):
            self.backup_mode_calls += 1
            return True

    battery = _FakeBattery(backup_reserve=4)
    coordinator = _execution_coordinator(opt_module, battery, soc=1.0)
    coordinator.battery_system = "fronius_reserva"
    coordinator._startup_backup_reserve = 4
    energy_coordinator = FroniusEnergyCoordinator()
    coordinator.energy_coordinator = energy_coordinator

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert energy_coordinator.backup_mode_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "idle"


@pytest.mark.parametrize("failure_mode", ["unavailable", "rejected"])
def test_fronius_idle_never_falls_back_to_backup_reserve_write(
    opt_module,
    failure_mode,
):
    class RejectingFroniusEnergyCoordinator(_FakeEnergyCoordinator):
        async def set_backup_mode(self):
            return False

    battery = _FakeBattery(backup_reserve=4)
    coordinator = _execution_coordinator(opt_module, battery, soc=1.0)
    coordinator.battery_system = "fronius_reserva"
    coordinator.energy_coordinator = (
        _FakeEnergyCoordinator()
        if failure_mode == "unavailable"
        else RejectingFroniusEnergyCoordinator()
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_fronius_exit_idle_restores_auto_without_reserve_write(opt_module):
    battery = _FakeBattery(backup_reserve=4)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.75)
    coordinator.battery_system = "fronius_reserva"
    coordinator.energy_coordinator = _FakeEnergyCoordinator()
    coordinator._last_executed_action = "idle"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert coordinator.energy_coordinator.restore_work_mode_from_idle_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("result", [False, True])
def test_saj_idle_propagates_result_without_backup_reserve_write(
    opt_module,
    result,
):
    class SajEnergyCoordinator(_FakeEnergyCoordinator):
        def __init__(self) -> None:
            super().__init__()
            self.backup_mode_calls = 0

        async def set_backup_mode(self):
            self.backup_mode_calls += 1
            return result

    battery = _FakeBattery(backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.216)
    coordinator.battery_system = "saj_h2"
    coordinator._config.backup_reserve = 0.56
    energy_coordinator = SajEnergyCoordinator()
    coordinator.energy_coordinator = energy_coordinator

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert energy_coordinator.backup_mode_calls == 1
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == (
        "idle" if result else "self_consumption"
    )


def test_fronius_rejected_auto_restore_keeps_idle_for_retry(opt_module):
    class RejectingFroniusEnergyCoordinator(_FakeEnergyCoordinator):
        async def restore_work_mode_from_idle(self):
            self.restore_work_mode_from_idle_calls += 1
            return False

    battery = _FakeBattery(backup_reserve=4)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.75)
    coordinator.battery_system = "fronius_reserva"
    coordinator.energy_coordinator = RejectingFroniusEnergyCoordinator()
    coordinator._last_executed_action = "idle"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert coordinator.energy_coordinator.restore_work_mode_from_idle_calls == 1
    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "idle"


@pytest.mark.parametrize("failure_mode", ["unavailable", "rejected"])
def test_sungrow_idle_never_falls_back_to_backup_reserve_write(
    opt_module,
    failure_mode,
):
    class RejectingSungrowEnergyCoordinator(_FakeEnergyCoordinator):
        async def set_backup_mode(self):
            return False

    battery = _FakeBattery(backup_reserve=10)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.984)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = (
        _FakeEnergyCoordinator()
        if failure_mode == "unavailable"
        else RejectingSungrowEnergyCoordinator()
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"


def test_sungrow_idle_does_not_discard_pending_reserve_restore_state(opt_module):
    class SungrowEnergyCoordinator(_FakeEnergyCoordinator):
        async def set_backup_mode(self):
            return True

    battery = _FakeBattery(backup_reserve=10)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.984)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = SungrowEnergyCoordinator()
    coordinator._pre_idle_backup_reserve = 10
    coordinator._idle_hold_reserve = 98

    assert asyncio.run(coordinator._set_idle_hold_mode(battery)) is True

    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve == 10
    assert coordinator._idle_hold_reserve == 98


def test_goodwe_idle_does_not_write_dod_reserve_hold(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.20
    coordinator._startup_backup_reserve = 5

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.restore_normal_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "idle"


@pytest.mark.parametrize("ems_prefix", ["goodwe", None])
@pytest.mark.parametrize("confirmed", [True, False])
def test_goodwe_ems_idle_holds_battery_instead_of_powering_house_ticket_477(
    opt_module, confirmed, ems_prefix
):
    """A planned hold must hold on EMS control. An unconfirmed hold still
    returns to self-consumption so an earlier forced charge cannot persist."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.20
    conserve_calls = []

    async def set_backup_mode():
        conserve_calls.append(True)
        return confirmed

    coordinator.energy_coordinator = SimpleNamespace(
        _ems_prefix=ems_prefix, set_backup_mode=set_backup_mode
    )

    async def run():
        await coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
        assert conserve_calls == [True]
        assert battery.self_consumption_calls == (0 if confirmed else 1)
        assert battery.backup_reserve_calls == []
        assert coordinator._last_executed_action == "idle"
        # Leaving the hold must return the inverter to normal operation.
        before = battery.self_consumption_calls
        await coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
        assert battery.self_consumption_calls == before + 1

    asyncio.run(run())


def test_goodwe_no_idle_overrides_residual_hold_without_entering_conserve(
    opt_module,
):
    class GoodWeEnergyCoordinator:
        def __init__(self):
            self.backup_mode_calls = 0
            self.restore_work_mode_from_idle_calls = 0

        async def set_backup_mode(self):
            self.backup_mode_calls += 1
            return True

        async def restore_work_mode_from_idle(self):
            self.restore_work_mode_from_idle_calls += 1

    battery = _FakeBattery(backup_reserve=20)
    energy_coordinator = GoodWeEnergyCoordinator()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.92)
    coordinator.battery_system = "goodwe"
    coordinator.energy_coordinator = energy_coordinator
    coordinator._config.disable_idle_enabled = True
    coordinator._startup_backup_reserve = 15

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert energy_coordinator.backup_mode_calls == 0
    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("plan_expired", [False, True])
def test_goodwe_direct_idle_slot_retries_restore_until_inverter_reports_auto(
    opt_module, direct_hold_controller, plan_expired,
):
    energy, inverter = direct_hold_controller
    battery = _FakeBattery()
    # The GoodWe self-consumption service dispatches to this coordinator
    # method and propagates an unconfirmed restore as an error.
    battery.set_self_consumption_mode = energy.restore_normal
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator.energy_coordinator = energy
    coordinator._config.backup_reserve = 0.20
    coordinator._enabled = True
    coordinator._current_schedule = None
    coordinator._execute_lock = asyncio.Lock()

    async def end_hold():
        if plan_expired:
            await coordinator._execute_cached_current_action_if_changed()
        else:
            await coordinator._execute_optimizer_action(
                SimpleNamespace(action="self_consumption", power_w=0)
            )

    async def run():
        await coordinator._execute_optimizer_action(SimpleNamespace(action="idle", power_w=0))
        assert inverter.registers[47511] == 6
        assert coordinator._last_executed_action == "idle"

        inverter.accept_writes = False
        await end_hold()
        assert inverter.registers[47511] == 6
        assert coordinator._last_executed_action == "idle"

        inverter.accept_writes = True
        await end_hold()
        assert inverter.registers[47511] == 1
        assert inverter.work_mode == 0
        assert coordinator._last_executed_action == "self_consumption"
        assert battery.backup_reserve_calls == []

    asyncio.run(run())


def test_tesla_idle_holds_current_soc_when_below_optimizer_floor(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.32)
    coordinator._config.backup_reserve = 0.50
    coordinator._startup_backup_reserve = 0

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [32]
    assert coordinator._pre_idle_backup_reserve == 0
    assert coordinator._last_executed_action == "idle"


def test_tesla_idle_uses_configured_restore_fallback_when_read_unavailable(opt_module):
    battery = _FakeBattery(backup_reserve=None)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.55)
    coordinator._startup_backup_reserve = None
    coordinator._config.backup_reserve = 0.20

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == [55]
    assert coordinator._pre_idle_backup_reserve == 20
    assert coordinator._idle_hold_reserve == 55
    assert coordinator._last_executed_action == "idle"


def test_tesla_idle_failed_reserve_write_keeps_previous_marker(opt_module):
    class FailingIdleBattery(_FakeBattery):
        async def set_backup_reserve(self, percent):
            self.backup_reserve_calls.append(percent)
            return False

    battery = FailingIdleBattery(backup_reserve=15)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.55)
    coordinator._startup_backup_reserve = 15
    coordinator._last_executed_action = "self_consumption"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.backup_reserve_calls == [55]
    assert coordinator._pre_idle_backup_reserve == 15
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_idle_restore_false_keeps_idle_marker_and_retries(opt_module):
    class RetryRestoreBattery(_FakeBattery):
        async def set_backup_reserve(self, percent):
            self.backup_reserve_calls.append(percent)
            return len(self.backup_reserve_calls) > 1

    battery = RetryRestoreBattery(backup_reserve=55)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.55)
    coordinator._last_executed_action = "idle"
    coordinator._startup_backup_reserve = 15
    coordinator._pre_idle_backup_reserve = 15
    coordinator._idle_hold_reserve = 55
    action = SimpleNamespace(action="self_consumption", power_w=0)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.backup_reserve_calls == [15]
    assert coordinator._pre_idle_backup_reserve == 15
    assert coordinator._idle_hold_reserve == 55
    assert coordinator._last_executed_action == "idle"

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.backup_reserve_calls == [15, 15, 15]
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


def test_charge_executes_immediately_above_reserve(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="charge", power_w=4200)
        )
    )

    assert battery.force_charge_calls == [(10, 4200, False)]
    assert battery.self_consumption_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["type"] == "charge"
    assert coordinator._last_executed_action == "charge"


def test_charge_at_grid_soc_cap_restores_without_force_command(opt_module):
    """A stale/free-slot charge action cannot bypass the live SOC cap."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.90)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {"battery_level": 90}
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("requested_w", [384.3, 645.1, 1158.8])
def test_saj_partial_charge_below_grid_cap_does_not_send_full_tou_command(
    opt_module,
    requested_w,
):
    """Ticket #319: a fractional top-up cannot become SAJ's fixed 5 kW mode."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.979)
    coordinator.battery_system = "saj_h2"
    coordinator._config.battery_capacity_wh = 20_000
    coordinator._config.max_charge_w = 5_000
    coordinator._config.grid_charge_soc_cap = 0.98
    coordinator._get_energy_data = lambda: {"battery_level": 97.9}
    start = datetime(2026, 8, 3, 3, 45, tzinfo=timezone.utc)
    action = SimpleNamespace(action="charge", power_w=requested_w, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_saj_full_fixed_rate_charge_executes_when_slot_fits_below_cap(
    opt_module,
):
    """A complete SAJ fixed-rate slot remains valid when it fits the SOC cap."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.95)
    coordinator.battery_system = "saj_h2"
    coordinator._config.battery_capacity_wh = 20_000
    coordinator._config.max_charge_w = 5_000
    coordinator._config.grid_charge_soc_cap = 0.98
    coordinator._get_energy_data = lambda: {"battery_level": 95.0}
    start = datetime(2026, 8, 3, 3, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(action="charge", power_w=5_000, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == [(5, 5_000, False)]
    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._last_executed_action == "charge"


def test_unknown_soc_with_lower_grid_cap_blocks_force_charge(opt_module):
    """A lower cap fails safe when live SOC telemetry is unavailable."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {}
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_grid_cap_state_read_error_blocks_force_charge(opt_module):
    """Unexpected live-state errors cannot make a configured cap fail open."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._config.grid_charge_soc_cap = 0.89

    def _raise_state_error():
        raise RuntimeError("state unavailable")

    coordinator._get_energy_data = _raise_state_error
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_stale_charge_retries_failed_soc_cap_restore(opt_module):
    """A failed stale-action restore retries before recording cap enforcement."""
    battery = _FakeBattery(restore_normal_result=False)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.90)
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {"battery_level": 90}
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_planned_action is None

    battery.restore_normal_result = True
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 2
    assert coordinator._last_executed_planned_action == "charge"
    assert coordinator._last_executed_action == "self_consumption"


def test_repeated_charge_at_grid_soc_cap_restores_once_then_can_resume(opt_module):
    """An at-cap stale slot is idempotent but can charge again below the cap."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.90)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {"battery_level": 90}
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert battery.force_charge_calls == []

    coordinator._get_energy_data = lambda: {"battery_level": 88}
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == [(10, 5000, False)]


def test_user_force_charge_at_grid_soc_cap_is_untouched(opt_module):
    """The optimizer cap cannot override a user-owned force command."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.90)
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "charge",
        "source": "user",
    }
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 0
    assert battery.force_charge_calls == []


def test_full_grid_soc_cap_keeps_charge_execution(opt_module):
    """The default 100% cap preserves free-slot force charging."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=1.0)
    coordinator._config.grid_charge_soc_cap = 1.0
    action = SimpleNamespace(action="charge", power_w=5000)

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 0
    assert battery.force_charge_calls == [(10, 5000, False)]


def _with_local_charge_soc(coordinator, soc, *, age=0, success=True):
    import time
    coordinator._supports_local_powerwall_target_power = lambda: True
    coordinator.hass.data = {'power_sync': {coordinator.entry_id: {'powerwall_local': {
        'coordinator': SimpleNamespace(data=SimpleNamespace(soc=soc),
            last_success_monotonic=time.monotonic()-age, last_update_success=success),
    }}}}


def test_full_local_powerwall_suppresses_cached_charge_and_can_resume(opt_module):
    """Physical full SOC ends repeated local refusals without pinning a stale plan."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.95)
    coordinator._config.grid_charge_soc_cap = 1.0
    _with_local_charge_soc(coordinator, 100)
    action = SimpleNamespace(action='charge', power_w=20000)
    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'self_consumption'
    _with_local_charge_soc(coordinator, 99)
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert len(battery.force_charge_calls) == 1


def _with_native_tariff_charge_soc(coordinator, soc, *, method='tariff', **kwargs):
    _with_local_charge_soc(coordinator, soc, **kwargs)
    coordinator._entry.data.update(powerwall_local_paired=True, powerwall_local_ip='gateway.local',
                                   tesla_control_method=method)
    coordinator._powerwall_plan_routes = {'charge': 'tariff', 'discharge': 'tariff'}
    coordinator._powerwall_plan_method = method
    coordinator._powerwall_route = lambda direction: coordinator._powerwall_plan_routes[direction]
    coordinator._supports_local_powerwall_target_power = lambda *args: False


@pytest.mark.parametrize('method', ['tariff', 'auto'])
@pytest.mark.parametrize('active', [False, True])
def test_full_native_tariff_powerwall_suppresses_charge_and_can_resume(opt_module, method, active):
    """Native Max must use fresh local SOC before a cached charge is submitted."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.95)
    coordinator._config.grid_charge_soc_cap = 1.0
    _with_native_tariff_charge_soc(coordinator, 100, method=method)
    if active:
        coordinator._set_optimizer_force_state('charge', 120, 0)
    action = SimpleNamespace(action='charge', power_w=20000)

    asyncio.run(coordinator._execute_optimizer_action(action))
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'self_consumption'
    _with_native_tariff_charge_soc(coordinator, 99, method=method)
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert len(battery.force_charge_calls) == 1
    assert battery.force_charge_calls[0][1] == 0  # Native Max, not physical 0 W.


def _full_free_import_site(opt_module, *, method='local', price=-0.291, hold_result=True):
    """Ticket 488: full Powerwall, negative import, plan still says charge."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=1.0)
    coordinator._config.grid_charge_soc_cap = 1.0
    _with_local_charge_soc(coordinator, 100)
    if method != 'local':
        _with_native_tariff_charge_soc(coordinator, 100, method=method)
    coordinator._supports_local_powerwall_target_power = lambda *args: method == 'local'
    coordinator._entry.data['tesla_control_method'] = method
    coordinator._last_display_import_prices = [price]
    runtime = coordinator.hass.data['power_sync'][coordinator.entry_id]
    state = runtime['force_charge_state'] = {'active': False}
    holds = []

    async def zero_hold():
        holds.append(battery.restore_normal_calls)
        state['battery_output_operation_id'] = f'op-{len(holds)}'
        if isinstance(hold_result, Exception):
            raise hold_result
        if hold_result:
            state.update(active=True, type='charge', source='optimizer', power_w=0,
                         powerwall_local_dispatch=True, power_target_basis='battery_output')
        return hold_result

    runtime['async_zero_power_optimizer_idle'] = zero_hold
    coordinator._force_state_getter = lambda: dict(state)
    coordinator._force_state_clearer = lambda: state.update(active=False)
    coordinator.hass.retries = []

    def background(coro, _name):
        coordinator.hass.retries.append(coro)
        weakref.finalize(coordinator, coro.close)  # No "never awaited" warnings.

    coordinator.hass.async_create_background_task = background
    return coordinator, battery, state, holds, runtime


def _full_charge_action():
    return SimpleNamespace(action='charge', power_w=8174, timestamp=datetime.now(timezone.utc))


@pytest.mark.parametrize('method', ['local', 'auto'])
@pytest.mark.parametrize('price', [-0.291, 0.0])
@pytest.mark.parametrize('charging', [False, True])
def test_full_powerwall_holds_during_free_import(opt_module, method, price, charging):
    coordinator, battery, state, holds, runtime = _full_free_import_site(
        opt_module, method=method, price=price)
    if charging:
        state.update(active=True, type='charge', source='optimizer', power_w=8174,
                     powerwall_local_dispatch=True, power_target_basis='battery')
    run = lambda: asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    run()
    # An active charge is released before the hold takes over.
    assert holds == [1 if charging else 0]
    assert coordinator._last_executed_action == 'idle'
    assert battery.self_consumption_calls == 0

    # Same-interval refreshes and a small standby loss leave the hold alone.
    runtime['powerwall_local']['coordinator'].data.soc = 98.5
    run()
    assert len(holds) == 1
    # A later plan interval renews it without dropping to self-consumption.
    coordinator._full_battery_hold_at -= 300
    run()
    assert len(holds) == 2
    assert battery.restore_normal_calls == (1 if charging else 0)
    assert battery.force_charge_calls == []
    assert coordinator._last_executed_action == 'idle'

    # The hold ends with the free price.
    runtime['powerwall_local']['coordinator'].data.soc = 100
    coordinator._last_display_import_prices = [0.30]
    run()
    assert battery.restore_normal_calls == (2 if charging else 1)
    assert coordinator._last_executed_action == 'self_consumption'
    assert len(holds) == 2


def test_full_powerwall_hold_charges_again_after_real_discharge(opt_module):
    coordinator, battery, _state, _holds, runtime = _full_free_import_site(opt_module)
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    runtime['powerwall_local']['coordinator'].data.soc = 96.5
    coordinator._current_schedule = SimpleNamespace(actions=[_full_charge_action()])
    asyncio.run(coordinator._execute_optimizer_action(coordinator._current_schedule.actions[0]))
    assert len(battery.force_charge_calls) == 1
    assert battery.force_charge_calls[0][1] > 0
    assert coordinator._full_battery_hold_active() is False


def test_full_powerwall_hold_yields_to_a_new_plan(opt_module):
    coordinator, battery, _state, _holds, _runtime = _full_free_import_site(opt_module)
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    asyncio.run(coordinator._execute_optimizer_action(
        SimpleNamespace(action='self_consumption', power_w=0, timestamp=datetime.now(timezone.utc))))
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'self_consumption'


@pytest.mark.parametrize('case', ['paid', 'no_idle', 'monitoring', 'cap'])
def test_full_powerwall_hold_respects_settings(opt_module, case):
    coordinator, _battery, _state, holds, _runtime = _full_free_import_site(
        opt_module, price=0.05 if case == 'paid' else -0.1)
    coordinator._config.disable_idle_enabled = case == 'no_idle'
    coordinator._entry.options['monitoring_mode'] = case == 'monitoring'
    if case == 'cap':
        coordinator._config.grid_charge_soc_cap = 0.8
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    assert holds == []


@pytest.mark.parametrize('result', [False, RuntimeError('known site import limit')])
def test_full_powerwall_refused_hold_falls_back_once(opt_module, result):
    coordinator, battery, _state, holds, _runtime = _full_free_import_site(
        opt_module, hold_result=result)
    action = _full_charge_action()
    for _ in range(3):
        asyncio.run(coordinator._execute_optimizer_action(action))
    assert len(holds) == 1  # Not retried on every refresh in the same interval.
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'self_consumption'
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    assert len(holds) == 2  # A new interval tries again.


def _full_hold_retry_site(opt_module, monkeypatch, hold_result):
    """A refused hold whose retry runs without the real one-minute wait."""
    site = _full_free_import_site(opt_module, hold_result=hold_result)
    coordinator = site[0]
    action = _full_charge_action()
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._enabled = True
    coordinator._optimization_lock = coordinator._execute_lock = None
    coordinator.async_set_updated_data = lambda data: None
    coordinator.get_api_data = lambda: {}
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    module = sys.modules[type(coordinator)._retry_full_battery_hold.__module__]
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    return (*site, action, waits)


def test_full_hold_refused_while_solar_stops_is_retried_in_the_same_interval(
        opt_module, monkeypatch, caplog):
    """ticket-276: the price turned negative while the Fronius still exported.

    Solar stopped 40 s later, but the full Powerwall supplied the home until
    the next interval because the refused hold was not tried again.
    """
    coordinator, battery, state, holds, runtime, action, waits = _full_hold_retry_site(
        opt_module, monkeypatch, RuntimeError('would exceed the site export limit'))
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert coordinator._last_executed_action == 'self_consumption'
    assert len(coordinator.hass.retries) == 1
    assert 'would exceed the site export limit' in caplog.text

    async def accepted():
        holds.append(battery.restore_normal_calls)
        state.update(active=True, type='charge', source='optimizer', power_w=0,
                     powerwall_local_dispatch=True, power_target_basis='battery_output',
                     battery_output_operation_id='retry')
        return True

    runtime['async_zero_power_optimizer_idle'] = accepted
    asyncio.run(coordinator.hass.retries[0])
    assert waits == [60]
    assert len(holds) == 2
    assert coordinator._last_executed_action == 'idle'
    assert coordinator._full_battery_hold_active()


def test_full_hold_is_retried_only_once_per_interval(opt_module, monkeypatch, caplog):
    coordinator, _battery, _state, holds, _runtime, action, _waits = _full_hold_retry_site(
        opt_module, monkeypatch, RuntimeError('still exporting'))
    asyncio.run(coordinator._execute_optimizer_action(action))
    _runtime['async_zero_power_optimizer_idle'] = other_refusal = mock.AsyncMock(
        side_effect=RuntimeError('gateway fault'))
    # A slow solve still running does not hold up the retry.
    coordinator._optimization_lock = SimpleNamespace(locked=lambda: True)
    asyncio.run(coordinator.hass.retries[0])
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert len(holds) == 1
    assert other_refusal.await_count == 1
    assert 'gateway fault); the next plan interval' in caplog.text
    assert len(coordinator.hass.retries) == 1
    assert caplog.text.count('trying once more') == 1


@pytest.mark.parametrize('change', ['plan', 'price', 'disabled'])
def test_full_hold_retry_follows_the_current_plan(opt_module, monkeypatch, change):
    coordinator, _battery, _state, holds, _runtime, action, _waits = _full_hold_retry_site(
        opt_module, monkeypatch, False)
    asyncio.run(coordinator._execute_optimizer_action(action))
    if change == 'plan':
        coordinator._current_schedule = SimpleNamespace(actions=[SimpleNamespace(
            action='self_consumption', power_w=0, timestamp=action.timestamp)])
    elif change == 'price':
        coordinator._last_display_import_prices = [0.30]
    else:
        coordinator._enabled = False
    asyncio.run(coordinator.hass.retries[0])
    assert len(holds) == 1
    assert coordinator._last_executed_action == 'self_consumption'


def _filling_site(opt_module, monkeypatch, *, soc=99.5, hold_result=True):
    """A free charge accepted this interval, with local SOC updates followed."""
    coordinator, battery, state, holds, runtime, action, _waits = _full_hold_retry_site(
        opt_module, monkeypatch, hold_result)
    local = runtime['powerwall_local']['coordinator']
    listeners = []

    def add_listener(update):
        listeners.append(update)
        return lambda: listeners.remove(update)

    local.async_add_listener = add_listener
    local.data.soc = soc
    asyncio.run(coordinator._execute_cached_current_action_if_changed())
    assert coordinator._last_executed_action == 'charge'
    assert len(listeners) == 1 and holds == []
    state.update(active=True, type='charge', source='optimizer', power_w=8174,
                 powerwall_local_dispatch=True, power_target_basis='battery')
    return coordinator, battery, holds, runtime, action, local, listeners


def test_powerwall_filling_mid_interval_is_held_at_once(opt_module, monkeypatch):
    """ticket-276: full at 12:52:42, but it fed the home until 12:55:13."""
    coordinator, battery, holds, _runtime, _action, local, listeners = _filling_site(
        opt_module, monkeypatch)
    listeners[0]()
    assert coordinator.hass.retries == []  # Not full yet.
    local.data.soc = 100
    listeners[0]()
    asyncio.run(coordinator.hass.retries[0])
    assert len(holds) == 1 and battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'idle'
    assert coordinator._full_battery_hold_active()
    # Later readings and the periodic refresh leave the hold alone.
    listeners[0]()
    asyncio.run(coordinator._execute_cached_current_action_if_changed())
    assert len(holds) == 1 and len(coordinator.hass.retries) == 1
    assert len(listeners) == 1
    coordinator._stop_full_powerwall_watch()
    assert listeners == []


@pytest.mark.parametrize('change', [
    'paid', 'no_idle', 'cap', 'plan', 'disabled', 'stale', 'tariff', 'fault'])
def test_filling_powerwall_keeps_its_charge_when_no_hold_applies(
        opt_module, monkeypatch, change):
    coordinator, battery, holds, runtime, action, local, listeners = _filling_site(
        opt_module, monkeypatch)
    local.data.soc = 100
    if change == 'paid':
        coordinator._last_display_import_prices = [0.30]
    elif change == 'no_idle':
        coordinator._config.disable_idle_enabled = True
    elif change == 'cap':
        coordinator._config.grid_charge_soc_cap = 0.8
    elif change == 'plan':
        coordinator._current_schedule = SimpleNamespace(actions=[SimpleNamespace(
            action='self_consumption', power_w=0, timestamp=action.timestamp)])
    elif change == 'disabled':
        coordinator._enabled = False
    elif change == 'stale':
        local.last_update_success = False
    elif change == 'tariff':
        coordinator._entry.data['tesla_control_method'] = 'tariff'
    else:
        coordinator._entry.data['tesla_control_method'] = 'auto'
        runtime['powerwall_local_gateway_fault_until'] = time.monotonic() + 3600
    listeners[0]()
    assert coordinator.hass.retries == [] and holds == []
    assert len(battery.force_charge_calls) == 1


def test_refused_hold_on_a_filling_powerwall_uses_the_normal_retry(opt_module, monkeypatch):
    coordinator, _battery, holds, _runtime, _action, local, listeners = _filling_site(
        opt_module, monkeypatch, hold_result=RuntimeError('still exporting'))
    local.data.soc = 100
    for _ in range(3):
        listeners[0]()
        if len(coordinator.hass.retries) == 1:
            asyncio.run(coordinator.hass.retries[0])
    assert len(holds) == 1
    assert len(coordinator.hass.retries) == 2  # The fill check, then the 60 s retry.
    assert coordinator._last_executed_action == 'self_consumption'


def test_other_zero_watt_hold_is_not_taken_for_the_full_battery_hold(opt_module):
    coordinator, _battery, state, _holds, _runtime = _full_free_import_site(opt_module)
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    assert coordinator._full_battery_hold_active()
    state['battery_output_operation_id'] = 'plain-idle-hold'
    assert not coordinator._full_battery_hold_active()


def test_full_powerwall_on_tariff_control_keeps_the_free_charge(opt_module):
    """Cloud tariff charging is not refused at 100% and prevents discharge."""
    coordinator, battery, _state, holds, _runtime = _full_free_import_site(
        opt_module, method='tariff')
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    assert holds == [] and battery.restore_normal_calls == 0
    assert len(battery.force_charge_calls) == 1
    assert coordinator._last_executed_action == 'charge'


def _faulted_auto_site(opt_module, **kwargs):
    """Ticket-276: Automatic in its Tariff hour after a failed gateway command."""
    site = _full_free_import_site(opt_module, method='auto', hold_result=False, **kwargs)
    coordinator, _battery, _state, _holds, runtime = site
    runtime['powerwall_local_gateway_fault_until'] = time.monotonic() + 3600
    coordinator._current_schedule = SimpleNamespace(actions=[_full_charge_action()])
    return site


def test_full_powerwall_keeps_tariff_charge_while_automatic_cannot_hold(opt_module):
    """Blocking both the hold and the charge let the battery feed the home."""
    coordinator, battery, _state, holds, _runtime = _faulted_auto_site(opt_module)
    action = coordinator._current_schedule.actions[0]
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert holds == [] and battery.restore_normal_calls == 0
    assert [call[1] for call in battery.force_charge_calls] == [0]  # Tariff, not watts.
    assert coordinator._last_executed_action == 'charge'
    assert coordinator.full_powerwall_tariff_charge_allowed() is True


def test_full_powerwall_tariff_charge_stays_on_while_running(opt_module):
    coordinator, battery, state, _holds, _runtime = _faulted_auto_site(opt_module)
    state.update(active=True, type='charge', source='optimizer', power_w=0, native_tariff_force=True)
    action = coordinator._current_schedule.actions[0]
    for _ in range(2):
        asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 0 and state['active']


def test_refused_full_tariff_charge_is_tried_once_per_interval(opt_module):
    coordinator, battery, _state, _holds, _runtime = _faulted_auto_site(opt_module)
    attempts = []

    async def refused(**kwargs):
        attempts.append(kwargs)
        return False

    battery.force_charge = refused
    action = coordinator._current_schedule.actions[0]
    for _ in range(4):
        asyncio.run(coordinator._execute_optimizer_action(action))
    assert len(attempts) == 1
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'self_consumption'


def test_refused_full_tariff_charge_keeps_the_reserve_fallback(opt_module):
    """The cap check must not end the 100% reserve hold on the next refresh."""
    coordinator, battery, _state, _holds, _runtime = _faulted_auto_site(opt_module)
    attempts, reserves = [], []

    async def refused(**kwargs):
        attempts.append(kwargs)
        return False

    async def set_reserve(percent):
        reserves.append(percent)
        return True

    battery.force_charge, battery.set_backup_reserve = refused, set_reserve
    coordinator._pre_idle_backup_reserve = None
    coordinator._startup_backup_reserve = 20
    coordinator._is_in_demand_window = lambda: False
    coordinator._minutes_to_demand_start = lambda: None
    action = coordinator._current_schedule.actions[0]
    for _ in range(4):
        asyncio.run(coordinator._execute_optimizer_action(action))
    assert len(attempts) == 1 and reserves == [100]
    assert battery.restore_normal_calls == 0
    assert coordinator._last_executed_action == 'idle'


@pytest.mark.parametrize('case', ['paid', 'cap', 'no_fault', 'local'])
def test_full_tariff_charge_needs_free_import_full_cap_and_a_fault(opt_module, case):
    coordinator, battery, _state, _holds, runtime = _faulted_auto_site(
        opt_module, price=0.05 if case == 'paid' else -0.1)
    if case == 'cap':
        coordinator._config.grid_charge_soc_cap = 0.8
    if case == 'no_fault':
        runtime.pop('powerwall_local_gateway_fault_until')
    if case == 'local':
        coordinator._entry.data['tesla_control_method'] = 'local'
    assert coordinator.full_powerwall_tariff_charge_allowed() is False
    asyncio.run(coordinator._execute_optimizer_action(coordinator._current_schedule.actions[0]))
    assert battery.force_charge_calls == []
    assert coordinator._last_executed_action == 'self_consumption'


def _preserve_site(opt_module, *, soc=100, method='local', price=0.30):
    """Ticket 234: Price-Level charges the car with Preserve home battery on."""
    site = _full_free_import_site(opt_module, method=method, price=price)
    coordinator, _battery, _state, _holds, runtime = site
    runtime['powerwall_local']['coordinator'].data.soc = soc
    coordinator._get_battery_state = lambda: _async_value((soc / 100, 13.5))
    coordinator._scheduled_ev_preserve_active = lambda: True
    return site


async def _async_value_impl(value):
    return value


def _async_value(value):
    return _async_value_impl(value)


@pytest.mark.parametrize('method', ['local', 'auto'])
def test_preserve_holds_full_powerwall_at_paid_charge_cap(opt_module, method):
    """The cap fallback no longer hands the car a full Powerwall at paid prices."""
    coordinator, battery, _state, holds, _runtime = _preserve_site(opt_module, method=method)
    run = lambda: asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    run()
    assert len(holds) == 1
    assert coordinator._last_executed_action == 'no_discharge'
    assert battery.restore_normal_calls == 0 and battery.self_consumption_calls == 0
    run()
    assert len(holds) == 1  # Same interval: the lease is still fresh.
    coordinator._ev_preserve_zero_hold_at -= 300
    run()
    assert len(holds) == 2  # Renewed once per interval.
    assert battery.force_charge_calls == []


def test_charge_cap_without_preserve_keeps_self_consumption(opt_module):
    coordinator, battery, _state, holds, _runtime = _preserve_site(opt_module)
    coordinator._scheduled_ev_preserve_active = lambda: False
    asyncio.run(coordinator._execute_optimizer_action(_full_charge_action()))
    assert holds == []
    assert coordinator._last_executed_action == 'self_consumption'


@pytest.mark.parametrize('action', ['self_consumption', 'discharge'])
def test_preserve_above_80_percent_holds_powerwall_at_zero(opt_module, action):
    """The reserve hold stops at 80%, so a 96% Powerwall fed the car."""
    coordinator, battery, _state, holds, _runtime = _preserve_site(opt_module, soc=96)
    plan = SimpleNamespace(action=action, power_w=0, timestamp=datetime.now(timezone.utc))
    run = lambda: asyncio.run(coordinator._execute_optimizer_action(plan))
    run()
    assert len(holds) == 1
    assert coordinator._last_executed_action == 'no_discharge'
    # The active 0 W lease is not torn down as a stale optimiser charge.
    run()
    assert len(holds) == 1 and battery.restore_normal_calls == 0
    coordinator._ev_preserve_zero_hold_at -= 300
    run()
    assert len(holds) == 2 and battery.restore_normal_calls == 0
    assert battery.force_discharge_calls == []


@pytest.mark.parametrize('case', ['below_80', 'tariff'])
def test_preserve_keeps_reserve_hold_where_it_works(opt_module, case):
    coordinator, _battery, _state, holds, _runtime = _preserve_site(
        opt_module,
        soc=70 if case == 'below_80' else 96,
        method='tariff' if case == 'tariff' else 'local',
    )
    plan = SimpleNamespace(action='self_consumption', power_w=0, timestamp=datetime.now(timezone.utc))
    asyncio.run(coordinator._execute_optimizer_action(plan))
    assert holds == []


def test_preserve_failed_zero_hold_renewal_applies_reserve_fallback(opt_module):
    coordinator, battery, _state, holds, runtime = _preserve_site(opt_module, soc=96)
    plan = SimpleNamespace(action='self_consumption', power_w=0, timestamp=datetime.now(timezone.utc))
    asyncio.run(coordinator._execute_optimizer_action(plan))
    assert coordinator._ev_preserve_zero_hold_active()

    async def refused():
        holds.append('refused')
        return False

    runtime['async_zero_power_optimizer_idle'] = refused
    fallback = []

    async def reserve_hold(_battery, preserve_charge=False):
        fallback.append(preserve_charge)
        return True

    coordinator._set_idle_hold_mode = reserve_hold
    coordinator._ev_preserve_zero_hold_at -= 300
    asyncio.run(coordinator._set_scheduled_ev_no_discharge_mode(battery, 'renew'))
    assert holds[-1] == 'refused'
    assert fallback == [True]  # Not swallowed by the no-discharge dedup.
    assert coordinator._scheduled_ev_no_discharge_active is True


def test_preserve_refused_zero_hold_logs_why_it_used_the_reserve_hold(opt_module, caplog):
    """Ticket 251: the reserve fallback above 80% gave no reason in the log."""
    coordinator, battery, _state, holds, runtime = _preserve_site(opt_module, soc=95, method='auto')

    async def refused():
        holds.append('refused')
        return False

    runtime['async_zero_power_optimizer_idle'] = refused
    coordinator._set_idle_hold_mode = lambda *_a, **_k: _async_value(True)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(coordinator._set_scheduled_ev_no_discharge_mode(battery, 'price level'))
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any('Powerwall above 80% but the 0 W Powerwall hold was not applied' in m for m in infos)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(coordinator._set_scheduled_ev_no_discharge_mode(battery, 'price level'))
    # A repeated reason drops to DEBUG instead of filling the log every cycle.
    assert not [r for r in caplog.records if r.levelno == logging.INFO and '0 W Powerwall hold' in r.getMessage()]
    assert holds == ['refused', 'refused']


def test_preserve_release_clears_zero_hold(opt_module):
    coordinator, battery, _state, holds, _runtime = _preserve_site(opt_module, soc=96)
    plan = SimpleNamespace(action='self_consumption', power_w=0, timestamp=datetime.now(timezone.utc))
    asyncio.run(coordinator._execute_optimizer_action(plan))
    assert coordinator._ev_preserve_zero_hold_active()
    coordinator._scheduled_ev_preserve_active = lambda: False
    asyncio.run(coordinator._execute_optimizer_action(plan))
    assert coordinator._ev_preserve_zero_hold_at is None
    assert coordinator._scheduled_ev_no_discharge_active is False
    assert battery.restore_normal_calls >= 1


@pytest.mark.parametrize('age, success, soc', [(91, True, 100), (0, False, 100),
    (0, True, float('nan')), (0, True, True), (0, True, 101)])
def test_native_tariff_full_soc_ignores_unverified_snapshot(opt_module, age, success, soc):
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.95)
    _with_native_tariff_charge_soc(coordinator, soc, age=age, success=success)
    reached, _, _ = asyncio.run(coordinator._grid_charge_soc_cap_reached())
    assert reached is False


def test_native_tariff_full_soc_does_not_override_user_force(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=1)
    _with_native_tariff_charge_soc(coordinator, 100)
    coordinator._force_state_getter = lambda: {'active': True, 'type': 'charge', 'source': 'user'}
    asyncio.run(coordinator._execute_optimizer_action(SimpleNamespace(action='charge', power_w=5000)))
    assert battery.force_charge_calls == [] and battery.restore_normal_calls == 0


@pytest.mark.parametrize('age, success, soc', [(91, True, 100), (0, False, 100),
    (0, True, float('nan')), (0, True, True), (0, True, 101)])
def test_full_local_guard_ignores_unverified_snapshot(opt_module, age, success, soc):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.95)
    _with_local_charge_soc(coordinator, soc, age=age, success=success)
    reached, _, _ = asyncio.run(coordinator._grid_charge_soc_cap_reached())
    assert reached is False


def test_full_local_guard_does_not_override_user_force(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=1)
    _with_local_charge_soc(coordinator, 100)
    coordinator._force_state_getter = lambda: {'active': True, 'type': 'charge', 'source': 'user'}
    asyncio.run(coordinator._execute_optimizer_action(SimpleNamespace(action='charge', power_w=5000)))
    assert battery.force_charge_calls == [] and battery.restore_normal_calls == 0


def test_full_local_charge_releases_owned_force_instead_of_extending(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.95)
    _with_local_charge_soc(coordinator, 100)
    coordinator._set_optimizer_force_state('charge', 10, 5000)
    action = SimpleNamespace(action='charge', power_w=5000,
                             timestamp=datetime.now(timezone.utc))
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restore_normal_calls == 1
    assert battery.force_charge_calls == []
    assert coordinator._optimizer_force_state['active'] is False


def test_local_soc_preempts_stale_fleet_reading_at_lower_configured_cap(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {'battery_level': 50}
    _with_local_charge_soc(coordinator, 90)
    asyncio.run(coordinator._execute_optimizer_action(SimpleNamespace(action='charge', power_w=5000)))
    assert battery.force_charge_calls == []
    assert battery.restore_normal_calls == 1


@pytest.mark.parametrize("cap", [None, "invalid"])
def test_invalid_grid_soc_cap_defaults_to_full(opt_module, cap):
    """Missing or malformed persisted caps cannot block optimizer charging."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=1.0)
    coordinator._config.grid_charge_soc_cap = cap

    reached, soc, normalized_cap = asyncio.run(
        coordinator._grid_charge_soc_cap_reached()
    )

    assert reached is False
    assert soc is None
    assert normalized_cap == 1.0


def test_active_optimizer_charge_stops_when_live_soc_reaches_cap(opt_module):
    """The SOC cap overrides the optimizer's anti-thrash charge commitment."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.88)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {"battery_level": 88}
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(action="charge", power_w=5000, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    coordinator._get_energy_data = lambda: {"battery_level": 90}
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_charge_calls == [(5, 5000, False)]
    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_active_optimizer_charge_cap_executes_new_export_same_invocation(opt_module):
    """A capped charge yields directly to a fresh optimizer export action."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.63)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.59
    coordinator._get_energy_data = lambda: {"battery_level": 63}
    coordinator._set_optimizer_force_state("charge", 10, 5000)
    action = SimpleNamespace(
        action="export",
        power_w=4200,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert battery.force_charge_calls == []
    assert battery.force_discharge_calls == [(5, 4200, False, None)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["type"] == "discharge"
    assert coordinator._last_executed_action == "export"


def test_active_optimizer_charge_cap_restore_is_reentrant_safe(opt_module):
    """A restore callback cannot duplicate the transition's export command."""

    class _ReentrantRestoreBattery(_FakeBattery):
        def __init__(self):
            super().__init__()
            self.coordinator = None
            self.reentrant_action = None

        async def restore_normal(self):
            self.restore_normal_calls += 1
            if self.coordinator is not None and self.reentrant_action is not None:
                await self.coordinator._execute_optimizer_action(self.reentrant_action)
            return self.restore_normal_result

    battery = _ReentrantRestoreBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.63)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.59
    coordinator._get_energy_data = lambda: {"battery_level": 63}
    coordinator._set_optimizer_force_state("charge", 10, 5000)
    action = SimpleNamespace(
        action="export",
        power_w=4200,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    battery.coordinator = coordinator
    battery.reentrant_action = action

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert battery.force_discharge_calls == [(5, 4200, False, None)]
    assert coordinator._optimizer_force_state["type"] == "discharge"
    assert coordinator._last_executed_action == "export"


def test_active_optimizer_charge_cap_restore_failure_keeps_export_pending(opt_module):
    """A failed cap restore rolls back charge state and does not export."""
    battery = _FakeBattery(restore_normal_result=False)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.63)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.59
    coordinator._get_energy_data = lambda: {"battery_level": 63}
    coordinator._set_optimizer_force_state("charge", 10, 5000)
    action = SimpleNamespace(
        action="export",
        power_w=4200,
        timestamp=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert battery.force_discharge_calls == []
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["type"] == "charge"
    assert coordinator._last_executed_action == "self_consumption"


def test_active_optimizer_charge_retries_failed_soc_cap_restore(opt_module):
    """A failed cap restore retains force state until a retry succeeds."""
    battery = _FakeBattery(restore_normal_result=False)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.88)
    coordinator.battery_system = "fronius_reserva"
    coordinator._config.grid_charge_soc_cap = 0.89
    coordinator._get_energy_data = lambda: {"battery_level": 88}
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(action="charge", power_w=5000, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])

    asyncio.run(coordinator._execute_optimizer_action(action))

    coordinator._get_energy_data = lambda: {"battery_level": 90}
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is True

    battery.restore_normal_result = True
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restore_normal_calls == 2
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_optimizer_owned_force_charge_holds_when_current_slot_stops_charging(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    initial_actions = [
        SimpleNamespace(
            action="charge",
            power_w=23500,
            timestamp=start,
        ),
        SimpleNamespace(
            action="charge",
            power_w=23500,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=initial_actions)

    asyncio.run(coordinator._execute_optimizer_action(initial_actions[0]))
    current_time["now"] = start + timedelta(minutes=5)

    shuffled_actions = [
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start,
        ),
        SimpleNamespace(
            action="charge",
            power_w=23500,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=shuffled_actions)

    asyncio.run(coordinator._execute_optimizer_action(shuffled_actions[0]))

    assert battery.force_charge_calls == [(10, 23500, False)]
    assert battery.self_consumption_calls == 0
    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._last_executed_action == "charge"


def test_optimizer_owned_force_discharge_holds_when_future_export_remains(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.60)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    initial_actions = [
        SimpleNamespace(
            action="export",
            power_w=5000,
            timestamp=start,
        ),
        SimpleNamespace(
            action="export",
            power_w=5000,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=initial_actions)

    asyncio.run(coordinator._execute_optimizer_action(initial_actions[0]))
    current_time["now"] = start + timedelta(minutes=5)

    shuffled_actions = [
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=5000,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=shuffled_actions)

    asyncio.run(coordinator._execute_optimizer_action(shuffled_actions[0]))

    assert battery.force_discharge_calls == [(10, 5000.0, False, None)]
    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._last_executed_action == "export"


def test_optimizer_owned_force_discharge_cancels_when_export_window_ends(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.60)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    initial_actions = [
        SimpleNamespace(
            action="export",
            power_w=5000,
            timestamp=start,
        ),
        SimpleNamespace(
            action="export",
            power_w=5000,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=initial_actions)

    asyncio.run(coordinator._execute_optimizer_action(initial_actions[0]))
    current_time["now"] = start + timedelta(minutes=5)

    end_action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=start + timedelta(minutes=5),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[end_action])

    asyncio.run(coordinator._execute_optimizer_action(end_action))

    assert battery.force_discharge_calls == [(10, 5000.0, False, None)]
    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_optimizer_owned_priority_export_holds_after_one_solve_drops_export(opt_module):
    """A fresh LP omission cannot flap an active priority export after five minutes."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.90)
    coordinator.battery_system = "fronius_reserva"
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._config.battery_capacity_wh = 38600
    coordinator._config.max_discharge_w = 8000
    start = datetime(2026, 8, 6, 7, 55, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    opt_module.dt_util.now = lambda *args, **kwargs: current_time["now"]
    initial_action = SimpleNamespace(
        action="export",
        power_w=8000,
        timestamp=start,
        soc=0.882,
    )
    coordinator._last_price_timestamps = [start]
    coordinator._last_battery_export_allowed_slots = [True]
    coordinator._last_priority_export_slots = [True]
    coordinator._current_schedule = SimpleNamespace(
        actions=[
            initial_action,
            SimpleNamespace(
                action="export",
                power_w=8000,
                timestamp=start + timedelta(minutes=5),
                soc=0.864,
            ),
        ]
    )

    asyncio.run(coordinator._execute_optimizer_action(initial_action))
    current_time["now"] = start + timedelta(minutes=5)
    dropped_action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=start + timedelta(minutes=5),
        soc=0.89,
    )
    coordinator._last_price_timestamps = [dropped_action.timestamp]
    coordinator._last_battery_export_allowed_slots = [True]
    coordinator._last_priority_export_slots = [True]
    coordinator._current_schedule = SimpleNamespace(actions=[dropped_action])

    asyncio.run(coordinator._execute_optimizer_action(dropped_action))

    assert battery.force_discharge_calls == [(10, 8000, False, None)]
    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._last_executed_action == "export"


def test_optimizer_owned_priority_export_releases_when_fresh_gate_closes(opt_module):
    """The commitment cannot carry export past a fresh hard eligibility gate."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.90)
    coordinator.battery_system = "fronius_reserva"
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._config.battery_capacity_wh = 38600
    coordinator._config.max_discharge_w = 8000
    start = datetime(2026, 8, 6, 7, 55, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    opt_module.dt_util.now = lambda *args, **kwargs: current_time["now"]
    initial_action = SimpleNamespace(
        action="export",
        power_w=8000,
        timestamp=start,
        soc=0.882,
    )
    coordinator._last_price_timestamps = [start]
    coordinator._last_battery_export_allowed_slots = [True]
    coordinator._last_priority_export_slots = [True]
    coordinator._current_schedule = SimpleNamespace(
        actions=[
            initial_action,
            SimpleNamespace(
                action="export",
                power_w=8000,
                timestamp=start + timedelta(minutes=5),
                soc=0.864,
            ),
        ]
    )

    asyncio.run(coordinator._execute_optimizer_action(initial_action))
    current_time["now"] = start + timedelta(minutes=5)
    stopped_action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=start + timedelta(minutes=5),
        soc=0.89,
    )
    coordinator._last_price_timestamps = [stopped_action.timestamp]
    coordinator._last_battery_export_allowed_slots = [False]
    coordinator._last_priority_export_slots = [False]
    coordinator._current_schedule = SimpleNamespace(actions=[stopped_action])

    asyncio.run(coordinator._execute_optimizer_action(stopped_action))

    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_optimizer_owned_priority_export_commitment_respects_reserve(opt_module):
    """The anti-flap hold releases when its remaining energy would cross reserve."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.215)
    coordinator.battery_system = "fronius_reserva"
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._config.battery_capacity_wh = 13500
    coordinator._config.max_discharge_w = 5000
    coordinator._config.backup_reserve = 0.20
    start = datetime(2026, 8, 6, 7, 55, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    opt_module.dt_util.now = lambda *args, **kwargs: current_time["now"]
    coordinator._set_optimizer_force_state("discharge", 20, 5000)
    current_time["now"] = start + timedelta(minutes=5)
    stopped_action = SimpleNamespace(
        action="self_consumption",
        power_w=0,
        timestamp=start + timedelta(minutes=5),
        soc=0.215,
    )
    coordinator._last_price_timestamps = [stopped_action.timestamp]
    coordinator._last_battery_export_allowed_slots = [True]
    coordinator._last_priority_export_slots = [True]
    coordinator._current_schedule = SimpleNamespace(actions=[stopped_action])

    asyncio.run(coordinator._execute_optimizer_action(stopped_action))

    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_optimizer_owned_force_charge_preserves_commitment_start_on_refresh(opt_module):
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "work_mode_name": "Self Use",
            "battery_power": -3.4,
        }
    )
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=10000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("charge", 120, 10000)
    coordinator._optimizer_force_state["hardware_expires_at"] = (
        start + timedelta(minutes=4)
    )

    current_time["now"] = start + timedelta(minutes=10)
    asyncio.run(coordinator._execute_optimizer_action(actions[2]))

    assert battery.force_charge_calls == [(20, 10000, True)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["started_at"] == start


@pytest.mark.parametrize("paired,route,expected_w", [(True, "tariff", 0), (True, "local", 20000), (False, "tariff", 20000)])
def test_powerwall_charge_refresh_preserves_planned_actuator(opt_module, paired, route, expected_w):
    start = datetime(2026, 10, 25, 0, 5, tzinfo=timezone.utc)
    current = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current["now"]
    battery = _FakeBattery(force_charge_result=True)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.25)
    coordinator._entry.data.update(powerwall_local_paired=paired, powerwall_local_ip="gateway.local")
    coordinator._powerwall_plan_routes = {"charge": route, "discharge": "tariff"}
    coordinator._powerwall_plan_method = "tariff"
    coordinator._powerwall_route = lambda direction: coordinator._powerwall_plan_routes[direction]
    coordinator._config.max_charge_w = 20000
    coordinator._config.battery_capacity_wh = 54000
    coordinator._tesla_force_charge_should_yield_to_live_solar = lambda action: False
    actions = [SimpleNamespace(action="charge", power_w=20000,
        timestamp=start + timedelta(minutes=5 * i)) for i in range(11)]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("charge", 55, 20000)
    coordinator._optimizer_force_state["hardware_expires_at"] = start + timedelta(minutes=4)
    current["now"] = start + timedelta(minutes=5)

    asyncio.run(coordinator._execute_optimizer_action(actions[1]))

    assert battery.force_charge_calls == [(50, expected_w, True)]
    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["started_at"] == start


def test_optimizer_owned_force_charge_reissues_when_foxess_mode_drops_to_self_use(opt_module):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "work_mode_name": "Self Use",
            "battery_power": -3.4,
        }
    )
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=10000,
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("charge", 120, 10000)
    coordinator._optimizer_force_state["hardware_expires_at"] = now + timedelta(hours=1)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(30, 10000, True)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["type"] == "charge"


def test_optimizer_owned_saj_charge_does_not_rewrite_active_tou_slot(opt_module):
    """An active SAJ TOU command must not be treated as an external force."""
    now = datetime(2026, 7, 28, 1, 5, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "saj_h2"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "app_mode": 1,
            "battery_power": -2.5,
        }
    )
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("charge", 75, 5000)
    shared_force_state = {
        "active": True,
        "type": "charge",
        "source": "optimizer",
        "expires_at": now + timedelta(minutes=75),
        "hardware_expires_at": now + timedelta(minutes=75),
        "power_w": 5000,
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_charge_state": shared_force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: shared_force_state

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == []
    assert coordinator._get_active_force_state()["scope"] == "optimizer"


def test_optimizer_owned_saj_charge_reissues_when_app_mode_drops(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "saj_h2"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "app_mode": 0,
            "battery_power": -2.5,
        }
    )

    assert coordinator._force_charge_hardware_needs_refresh(5000) is True


def test_optimizer_owned_saj_failed_refresh_retains_retry_state(opt_module):
    now = datetime(2026, 7, 28, 1, 5, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery(force_charge_result=False)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "saj_h2"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "app_mode": 0,
            "battery_power": -2.5,
        }
    )
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("charge", 12, 5000)
    prior_hardware_expiry = coordinator._optimizer_force_state[
        "hardware_expires_at"
    ]

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(30, 5000.0, True)]
    assert (
        coordinator._optimizer_force_state["hardware_expires_at"]
        == prior_hardware_expiry
    )


@pytest.mark.parametrize("app_mode", [None, "unknown"])
def test_optimizer_owned_saj_charge_does_not_guess_from_power_without_app_mode(
    opt_module,
    app_mode,
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "saj_h2"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "app_mode": app_mode,
            "battery_power": -2.5,
        }
    )

    assert coordinator._force_charge_hardware_needs_refresh(5000) is False


def test_optimizer_owned_force_charge_reissues_when_sungrow_ems_is_not_charging(opt_module):
    now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "ems_mode_name": "self_consumption",
            "charge_cmd": 0xCC,
            "battery_power": 13.4,
        }
    )
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=15000,
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("charge", 120, 15000)
    coordinator._optimizer_force_state["hardware_expires_at"] = now + timedelta(hours=1)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(30, 15000, True)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["type"] == "charge"


def test_optimizer_owned_force_charge_reissues_when_sungrow_mode_is_missing(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = SimpleNamespace(
        data={"battery_power": 13.4}
    )

    assert coordinator._force_charge_hardware_needs_refresh(15000) is True


def test_optimizer_owned_force_charge_accepts_sungrow_forced_charge_cmd(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.64)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "ems_mode_name": "forced",
            "charge_cmd": 0xAA,
            "battery_power": 0,
        }
    )

    assert coordinator._force_charge_hardware_needs_refresh(15000) is False


def test_optimizer_owned_force_discharge_reissues_when_goodwe_stays_self_consumption(opt_module):
    now = datetime(2026, 6, 6, 7, 35, tzinfo=timezone.utc)
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.99)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_discharge_w = 15000
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "ems_mode_name": "self_consumption",
            "battery_power": 0.31,
            "grid_power": 0.0,
        }
    )
    actions = [
        SimpleNamespace(
            action="export",
            power_w=15000,
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(6)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("discharge", 120, 15000)
    coordinator._optimizer_force_state["hardware_expires_at"] = now + timedelta(hours=1)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(30, 15000, True, None)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["type"] == "discharge"


def test_optimizer_owned_force_discharge_accepts_goodwe_sell_power_mode(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.99)
    coordinator.battery_system = "goodwe"
    coordinator.energy_coordinator = SimpleNamespace(
        data={
            "ems_mode_name": "sell_power",
            "battery_power": 0.25,
            "grid_power": 0.0,
        }
    )

    assert coordinator._force_discharge_hardware_needs_refresh(15000) is False


def test_optimizer_owned_force_charge_does_not_override_idle_with_lookahead_charge(opt_module):
    hold_calls = []

    async def set_backup_mode():
        hold_calls.append(True)
        return True

    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = SimpleNamespace(set_backup_mode=set_backup_mode)
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    initial_action = SimpleNamespace(
        action="charge",
        power_w=23500,
        timestamp=start,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[initial_action])

    asyncio.run(coordinator._execute_optimizer_action(initial_action))
    coordinator._optimizer_force_state["expires_at"] = start + timedelta(hours=1)
    current_time["now"] = start + timedelta(minutes=21)

    shuffled_actions = [
        SimpleNamespace(
            action="idle",
            power_w=0,
            timestamp=start,
        ),
        SimpleNamespace(
            action="charge",
            power_w=23500,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=shuffled_actions)
    coordinator._optimizer_force_state["hardware_expires_at"] = start

    asyncio.run(coordinator._execute_optimizer_action(shuffled_actions[0]))

    assert battery.force_charge_calls == [(5, 23500, False)]
    assert battery.restore_normal_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "idle"
    assert hold_calls == [True]
    assert battery.backup_reserve_calls == []


def test_optimizer_owned_force_charge_clears_when_lp_really_stops_charging(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    current_time = {"now": start}
    opt_module.dt_util.utcnow = lambda *args, **kwargs: current_time["now"]
    charge_action = SimpleNamespace(action="charge", power_w=23500, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[charge_action])

    asyncio.run(coordinator._execute_optimizer_action(charge_action))
    coordinator._optimizer_force_state["expires_at"] = start + timedelta(hours=1)
    current_time["now"] = start + timedelta(minutes=21)

    stop_actions = [
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=stop_actions)

    asyncio.run(coordinator._execute_optimizer_action(stop_actions[0]))

    assert battery.restore_normal_calls == 1
    assert battery.self_consumption_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_action == "self_consumption"


def test_charge_duration_clips_at_next_lp_action_boundary(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.95)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 7, 25, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=23500,
            timestamp=start,
        ),
        SimpleNamespace(
            action="export",
            power_w=23600,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(5, 23500, False)]
    assert coordinator._last_executed_action == "charge"


def test_contiguous_charge_duration_uses_full_lp_block(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 7, 10, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=12000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(4)
    ]
    actions.append(
        SimpleNamespace(
            action="export",
            power_w=12000,
            timestamp=start + timedelta(minutes=20),
        )
    )
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(20, 12000, False)]
    assert coordinator._last_executed_action == "charge"


def test_idle_to_self_consumption_exits_idle_immediately(opt_module):
    battery = _FakeBattery()
    energy_coordinator = _FakeEnergyCoordinator()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator._last_executed_action = "idle"
    coordinator._pre_idle_backup_reserve = 47
    coordinator.energy_coordinator = energy_coordinator

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert energy_coordinator.restore_work_mode_from_idle_calls == 1
    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [47, 20]
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("soc", [0.91, 0.22])
def test_foxess_idle_preserves_minimum_soc_across_restart(opt_module, soc):
    """A temporary hold must not leave its SOC in persistent FoxESS settings."""
    class FoxESSEnergy:
        def __init__(self):
            self.mode = "Self Use"

        async def set_backup_mode(self):
            self.mode = "Back-up"
            return True

        async def restore_normal(self):
            self.mode = "Self Use"
            return True

        async def restore_work_mode_from_idle(self):
            return await self.restore_normal()

    battery = _FakeBattery(backup_reserve=20)

    async def write_reserve(percent):
        battery.backup_reserve_calls.append(percent)
        battery.backup_reserve = percent
        return True

    battery.set_backup_reserve = write_reserve
    energy = FoxESSEnergy()
    before = _execution_coordinator(opt_module, battery, soc=soc)
    before.battery_system = "foxess"
    before.energy_coordinator = energy
    action = SimpleNamespace(action="idle", power_w=0, reason="rte_economic_hold")
    asyncio.run(before._execute_optimizer_action(action))

    assert energy.mode == "Back-up"
    assert before._last_executed_action == "idle"
    assert battery.backup_reserve == 20
    assert battery.backup_reserve_calls == []

    # Lose the old optimizer's in-memory restore markers as on a hard restart.
    after = _execution_coordinator(opt_module, battery, soc=soc)
    after.battery_system = "foxess"
    after.energy_coordinator = energy
    after._last_executed_action = None
    battery.set_self_consumption_mode = energy.restore_normal
    asyncio.run(after._execute_optimizer_action(
        SimpleNamespace(action="self_consumption", power_w=0)
    ))

    assert energy.mode == "Self Use"
    assert battery.backup_reserve == 20
    assert battery.backup_reserve_calls == []


@pytest.mark.parametrize("result", [False, None, "unavailable"])
def test_foxess_idle_requires_hold_confirmation_without_reserve_fallback(opt_module, result):
    async def set_backup_mode():
        return result

    battery = _FakeBattery(backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.91)
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = (
        SimpleNamespace() if result == "unavailable"
        else SimpleNamespace(set_backup_mode=set_backup_mode)
    )

    asyncio.run(coordinator._execute_optimizer_action(
        SimpleNamespace(action="idle", power_w=0)
    ))

    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


def test_foxess_new_hold_retains_pending_legacy_reserve_restore(opt_module):
    async def set_backup_mode():
        return True

    battery = _FakeBattery(backup_reserve=91)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.91)
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = SimpleNamespace(set_backup_mode=set_backup_mode)
    coordinator._pre_idle_backup_reserve = 20
    coordinator._idle_hold_reserve = 91

    assert asyncio.run(coordinator._set_idle_hold_mode(battery)) is True
    assert battery.backup_reserve_calls == []
    assert coordinator._pre_idle_backup_reserve == 20
    assert coordinator._idle_hold_reserve == 91


def test_foxess_idle_exit_restores_user_reserve_without_applying_optimizer_floor(opt_module):
    battery = _FakeBattery()
    energy_coordinator = _FakeEnergyCoordinator()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.50)
    coordinator.battery_system = "foxess"
    coordinator._config.backup_reserve = 0.45
    coordinator._startup_backup_reserve = 15
    coordinator._last_executed_action = "idle"
    coordinator._pre_idle_backup_reserve = 15
    coordinator._idle_hold_reserve = 100
    coordinator.energy_coordinator = energy_coordinator

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert energy_coordinator.restore_work_mode_from_idle_calls == 1
    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [15]
    assert coordinator._pre_idle_backup_reserve is None
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_export_uses_contiguous_export_window_duration(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(8)
    ]
    actions.append(
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=40),
        )
    )
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(40, 5000, False, None)]
    assert coordinator._last_executed_action == "export"


def test_single_slot_self_consumption_gap_between_exports_is_bridged(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator._config.max_discharge_w = 10000
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=9000,
            battery_charge_w=0,
            battery_discharge_w=9000,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=1200,
            battery_charge_w=0,
            battery_discharge_w=1200,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=7000,
            battery_charge_w=0,
            battery_discharge_w=7000,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    schedule = SimpleNamespace(actions=actions)

    coordinator._bridge_short_export_gaps(schedule, [0.45, 0.45, 0.45])

    assert [action.action for action in actions] == ["export", "export", "export"]
    assert actions[1].power_w == 7000
    assert actions[1].battery_discharge_w == 8200


def test_single_slot_export_gap_is_not_bridged_below_reserve(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.32)
    coordinator._config.backup_reserve = 0.30
    coordinator._config.battery_capacity_wh = 10000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=9000,
            battery_charge_w=0,
            battery_discharge_w=9000,
            soc=0.32,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=1200,
            battery_charge_w=0,
            battery_discharge_w=1200,
            soc=0.32,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=7000,
            battery_charge_w=0,
            battery_discharge_w=7000,
            soc=0.31,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    schedule = SimpleNamespace(actions=actions)

    coordinator._bridge_short_export_gaps(schedule, [0.45, 0.45, 0.45])

    assert [action.action for action in actions] == [
        "export",
        "self_consumption",
        "export",
    ]
    assert actions[1].power_w == 1200
    assert actions[1].battery_discharge_w == 1200
    assert actions[1].soc == 0.32


def test_bridge_short_export_gaps_authoritative_floor_ignores_active_auto_reserve(
    opt_module,
):
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.60)
    coordinator._config.backup_reserve = 0.70
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)

    def _schedule():
        return SimpleNamespace(
            actions=[
                SimpleNamespace(
                    action="export",
                    power_w=1000,
                    battery_charge_w=0,
                    battery_discharge_w=1000,
                    soc=0.60,
                    timestamp=start,
                ),
                SimpleNamespace(
                    action="self_consumption",
                    power_w=500,
                    battery_charge_w=0,
                    battery_discharge_w=500,
                    soc=0.59,
                    timestamp=start + timedelta(minutes=5),
                ),
                SimpleNamespace(
                    action="export",
                    power_w=1000,
                    battery_charge_w=0,
                    battery_discharge_w=1000,
                    soc=0.58,
                    timestamp=start + timedelta(minutes=10),
                ),
            ]
        )

    active_floor_schedule = _schedule()
    coordinator._bridge_short_export_gaps(
        active_floor_schedule,
        [0.45, 0.45, 0.45],
    )
    assert active_floor_schedule.actions[1].action == "self_consumption"

    reference_floor_schedule = _schedule()
    coordinator._bridge_short_export_gaps(
        reference_floor_schedule,
        [0.45, 0.45, 0.45],
        authoritative_reserve_floor=0.35,
    )
    assert reference_floor_schedule.actions[1].action == "export"


def test_bridge_short_export_gaps_rejects_two_floor_authorities(opt_module):
    coordinator = _coordinator(opt_module, "globird")
    schedule = SimpleNamespace(actions=[])

    with pytest.raises(ValueError, match="mutually exclusive"):
        coordinator._bridge_short_export_gaps(
            schedule,
            [0.45],
            export_reserve_floor=0.20,
            authoritative_reserve_floor=0.30,
        )


def test_future_export_protection_floor_blocks_post_solve_gap_bridge(opt_module):
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.35)
    coordinator._config.backup_reserve = 0.20
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=1000,
            battery_charge_w=0,
            battery_discharge_w=1000,
            soc=0.35,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=500,
            battery_charge_w=0,
            battery_discharge_w=500,
            soc=0.34,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=1000,
            battery_charge_w=0,
            battery_discharge_w=1000,
            soc=0.33,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    merged_floor = coordinator._merge_export_protection_floors(
        0.20,
        [0.0, 0.34, 0.0],
        len(actions),
    )

    coordinator._bridge_short_export_gaps(
        SimpleNamespace(actions=actions),
        [0.45, 0.45, 0.45],
        authoritative_reserve_floor=merged_floor,
    )

    assert merged_floor == [0.20, 0.34, 0.20]
    assert actions[1].action == "self_consumption"
    assert actions[1].battery_discharge_w == 500


def test_single_slot_export_gap_respects_transient_export_floor(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.88)
    coordinator._config.backup_reserve = 0.06
    coordinator._config.battery_capacity_wh = 32000
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=15000,
            battery_charge_w=0,
            battery_discharge_w=15000,
            soc=0.91,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=900,
            battery_charge_w=0,
            battery_discharge_w=900,
            soc=0.90,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=15000,
            battery_charge_w=0,
            battery_discharge_w=15000,
            soc=0.88,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    schedule = SimpleNamespace(actions=actions)

    coordinator._bridge_short_export_gaps(
        schedule,
        [0.45, 0.45, 0.45],
        export_reserve_floor=0.90,
    )

    assert [action.action for action in actions] == [
        "export",
        "self_consumption",
        "export",
    ]
    assert actions[1].power_w == 900
    assert actions[1].battery_discharge_w == 900
    assert actions[1].soc == 0.90


def test_multi_slot_self_consumption_gap_between_exports_is_not_bridged(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(action="export", power_w=9000, timestamp=start),
        SimpleNamespace(
            action="self_consumption",
            power_w=1200,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=1300,
            timestamp=start + timedelta(minutes=10),
        ),
        SimpleNamespace(
            action="export",
            power_w=7000,
            timestamp=start + timedelta(minutes=15),
        ),
    ]
    schedule = SimpleNamespace(actions=actions)

    coordinator._bridge_short_export_gaps(schedule, [0.45, 0.45, 0.45, 0.45])

    assert [action.action for action in actions] == [
        "export",
        "self_consumption",
        "self_consumption",
        "export",
    ]


def test_flow_power_no_idle_converts_schedule_idle_to_self_consumption(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    charge_action = opt_module.ScheduleAction(
        timestamp=start + timedelta(minutes=5),
        action="charge",
        power_w=5000,
        soc=0.66,
        battery_charge_w=5000,
        battery_discharge_w=0,
    )
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="idle",
                power_w=0,
                soc=0.65,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            charge_action,
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(schedule)

    assert coordinator._should_disable_idle_schedule() is True
    assert converted.actions[0].action == "self_consumption"
    assert converted.actions[0].soc == 0.65
    assert converted.actions[0].power_w == 0
    assert converted.actions[1] is charge_action
    assert converted.predicted_cost == schedule.predicted_cost


def test_flow_power_no_idle_schedule_simulates_home_load(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    coordinator._config.battery_capacity_wh = 13500
    coordinator._config.max_discharge_w = 5000
    coordinator._config.backup_reserve = 0.2

    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="idle",
                power_w=0,
                soc=0.65,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="idle",
                power_w=0,
                soc=0.65,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(
        schedule,
        solar_forecast=[0.0, 0.0],
        load_forecast=[2.0, 2.0],
        initial_soc=0.65,
    )

    assert [action.action for action in converted.actions] == [
        "self_consumption",
        "self_consumption",
    ]
    assert [action.battery_discharge_w for action in converted.actions] == [
        2000.0,
        2000.0,
    ]
    assert [action.power_w for action in converted.actions] == [2000.0, 2000.0]
    assert converted.actions[0].soc < 0.65
    assert converted.actions[1].soc < converted.actions[0].soc


def test_no_idle_uses_self_consumption_at_hardware_floor_before_recovery_charge(
    opt_module,
):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    coordinator._config.battery_capacity_wh = 42000
    coordinator._config.max_discharge_w = 10000
    coordinator._config.backup_reserve = 0.35
    coordinator._startup_backup_reserve = 10

    start = datetime(2026, 7, 10, 3, 30, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="idle",
                power_w=0,
                soc=0.10,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="idle",
                power_w=0,
                soc=0.10,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=10),
                action="charge",
                power_w=10000,
                soc=0.13,
                battery_charge_w=10000,
                battery_discharge_w=0,
            ),
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(
        schedule,
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[5.0, 5.0, 5.0],
        initial_soc=0.10,
    )

    assert [action.action for action in converted.actions] == [
        "self_consumption",
        "self_consumption",
        "charge",
    ]
    assert [action.soc for action in converted.actions] == [0.10, 0.10, 0.1188]
    assert converted.actions[0].battery_discharge_w == 0
    assert converted.actions[1].battery_discharge_w == 0


def test_no_idle_overrides_charge_by_time_prefill_hold(opt_module):
    coordinator = _coordinator(
        opt_module,
        "octopus",
        charge_by_time=True,
        charge_by_time_target_time="16:01",
        charge_by_time_target_soc=1.0,
    )
    coordinator._config.disable_idle_enabled = True
    coordinator._config.battery_capacity_wh = 47900
    coordinator._config.max_discharge_w = 23000
    coordinator._config.backup_reserve = 0.15

    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="self_consumption",
                power_w=0,
                soc=0.80,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="idle",
                power_w=0,
                soc=0.80,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(
        schedule,
        solar_forecast=[0.0, 0.0],
        load_forecast=[2.0, 2.0],
        initial_soc=0.80,
    )

    assert coordinator._next_charge_by_time_target_slot() == 90
    assert [action.action for action in converted.actions] == [
        "self_consumption",
        "self_consumption",
    ]
    assert all(
        action.battery_discharge_w == 2000.0 for action in converted.actions
    )
    assert converted.actions[0].soc < 0.80
    assert converted.actions[1].soc < converted.actions[0].soc


def test_flow_power_no_idle_schedule_fills_zero_self_consumption_after_export(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 5000
    coordinator._config.backup_reserve = 0.30
    coordinator._startup_backup_reserve = 5

    start = datetime(2026, 5, 3, 18, 45, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="export",
                power_w=5000,
                soc=0.30,
                battery_charge_w=0,
                battery_discharge_w=5000,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="self_consumption",
                power_w=0,
                soc=0.05,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=10),
                action="self_consumption",
                power_w=0,
                soc=0.05,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(
        schedule,
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[0.0, 2.0, 2.0],
        initial_soc=0.30,
    )

    assert [action.action for action in converted.actions] == [
        "export",
        "self_consumption",
        "self_consumption",
    ]
    assert converted.actions[1].battery_discharge_w == 2000.0
    assert converted.actions[2].battery_discharge_w == 2000.0
    assert converted.actions[1].soc > 0.05
    assert converted.actions[2].soc > 0.05
    assert converted.actions[2].soc < converted.actions[1].soc


def test_flow_power_no_idle_schedule_keeps_export_soc_continuous(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 5000
    coordinator._config.backup_reserve = 0.30
    coordinator._startup_backup_reserve = 5

    start = datetime(2026, 5, 3, 17, 20, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="self_consumption",
                power_w=0,
                soc=0.40,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="self_consumption",
                power_w=0,
                soc=0.40,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=10),
                action="export",
                power_w=5000,
                soc=0.90,
                battery_charge_w=0,
                battery_discharge_w=5000,
            ),
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(
        schedule,
        solar_forecast=[0.0, 0.0, 0.0],
        load_forecast=[2.0, 2.0, 0.0],
        initial_soc=0.40,
    )

    assert converted.actions[2].action == "export"
    assert converted.actions[2].soc != 0.90
    assert converted.actions[2].soc < converted.actions[1].soc
    assert converted.actions[2].soc > 0.05


def test_flow_power_no_idle_schedule_uses_hardware_floor_for_home_load(opt_module):
    coordinator = _coordinator(opt_module, "flow_power")
    coordinator._config.disable_idle_enabled = True
    coordinator._config.battery_capacity_wh = 13500
    coordinator._config.max_discharge_w = 5000
    coordinator._config.backup_reserve = 0.20
    coordinator._startup_backup_reserve = 5

    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="idle",
                power_w=0,
                soc=0.205,
                battery_charge_w=0,
                battery_discharge_w=0,
            ),
        ],
        predicted_cost=1.23,
        predicted_savings=0.45,
        last_updated=start,
    )

    converted = coordinator._disable_idle_schedule(
        schedule,
        solar_forecast=[0.0],
        load_forecast=[2.0],
        initial_soc=0.205,
    )

    assert converted.actions[0].action == "self_consumption"
    assert converted.actions[0].battery_discharge_w == 2000.0
    assert converted.actions[0].soc < 0.20


@pytest.mark.parametrize(
    "provider",
    _registered_electricity_providers(),
)
def test_no_idle_schedule_guard_supports_every_provider(opt_module, provider):
    coordinator = _coordinator(opt_module, provider)
    coordinator._config.disable_idle_enabled = True

    assert coordinator._should_disable_idle_schedule() is True


def test_no_idle_setting_accepts_formerly_unsupported_provider(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(coordinator.set_settings({"disable_idle_enabled": True}))

    assert result["success"] is True
    assert result["changes"] == ["disable_idle_enabled: True"]
    assert coordinator._config.disable_idle_enabled is True
    assert coordinator.disable_idle_enabled is True
    assert updates[-1]["options"]["optimization_disable_idle"] is True
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_no_idle_setting_noop_preserves_formerly_unsupported_provider_value(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator._config.disable_idle_enabled = True
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(coordinator.set_settings({"disable_idle_enabled": True}))

    assert result["success"] is True
    assert result["changes"] == []
    assert coordinator._config.disable_idle_enabled is True
    assert coordinator.disable_idle_enabled is True
    assert updates == []
    assert run_calls == []
    assert background_tasks == []


def test_no_idle_setting_reconciles_stale_runtime_without_stuck_reload_flag(
    opt_module,
):
    """A saved true value must repair a stale false runtime value in place.

    Resubmitting the unchanged persisted value does not fire Home Assistant's
    config-entry update listener, so the reconciliation must also avoid leaving
    ``_skip_reload`` set for the next unrelated structural change.
    """
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        optimization_disable_idle=True,
    )
    coordinator._entry.data["optimization_disable_idle"] = True
    coordinator._config.disable_idle_enabled = False
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )
    entry_data = coordinator.hass.data["power_sync"]["entry-1"]

    result = asyncio.run(
        coordinator.set_settings({"disable_idle_enabled": True})
    )

    assert result["success"] is True
    assert result["changes"] == ["disable_idle_enabled: True"]
    assert coordinator.disable_idle_enabled is True
    assert updates == []
    assert entry_data.get("_skip_reload") is not True
    assert run_calls == []
    assert background_tasks == ["powersync_settings_reoptimize"]


def test_flow_power_no_idle_executor_overrides_residual_idle(opt_module):
    battery = _FakeBattery(backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator._entry.options["electricity_provider"] = "flow_power"
    coordinator._config.disable_idle_enabled = True
    coordinator._last_executed_action = "export"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert battery.self_consumption_calls == 1
    assert battery.backup_reserve_calls == [20]
    assert coordinator._idle_hold_reserve is None
    assert coordinator._last_executed_action == "self_consumption"


def test_sigenergy_no_idle_overrides_residual_idle_without_discharge_hold(opt_module):
    """No Idle must not turn a residual action into a Sigenergy hold."""
    battery = _FakeBattery(backup_reserve=20)
    energy_coordinator = _FakeEnergyCoordinator()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.37)
    coordinator._entry.options["electricity_provider"] = "flow_power"
    coordinator._config.disable_idle_enabled = True
    coordinator.battery_system = "sigenergy"
    coordinator.energy_coordinator = energy_coordinator
    coordinator._last_executed_action = "self_consumption"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="idle", power_w=0)
        )
    )

    assert energy_coordinator.no_discharge_calls == 0
    assert battery.backup_reserve_calls == []
    assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert energy_coordinator.restore_no_discharge_calls == 0
    assert energy_coordinator.restore_work_mode_from_idle_calls == 0
    assert coordinator._last_executed_action == "self_consumption"


def test_sigenergy_stale_no_idle_hold_retries_failed_restore(opt_module):
    """An upgrade must still retry release of a previously retained hold."""
    battery = _FakeBattery(backup_reserve=20)
    energy_coordinator = _FakeEnergyCoordinator()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.37)
    coordinator._entry.options["electricity_provider"] = "flow_power"
    coordinator._config.disable_idle_enabled = True
    coordinator.battery_system = "sigenergy"
    coordinator.energy_coordinator = energy_coordinator

    coordinator._idle_no_discharge_active = True
    coordinator._last_executed_action = "idle"
    energy_coordinator.restore_no_discharge_result = False

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert energy_coordinator.restore_no_discharge_calls == 1
    assert coordinator._idle_no_discharge_active is True
    assert coordinator._last_executed_action == "idle"
    assert battery.self_consumption_calls == 0

    energy_coordinator.restore_no_discharge_result = True
    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
    )

    assert energy_coordinator.restore_no_discharge_calls == 2
    assert coordinator._idle_no_discharge_active is False
    assert coordinator._last_executed_action == "self_consumption"


@pytest.mark.parametrize("new_manual_owner", [False, True])
def test_sigenergy_failed_disable_cleanup_retries_before_enable(opt_module, new_manual_owner):
    """A failed disable cleanup must be retried before a new optimizer run."""

    async def _run():
        battery = _FakeBattery(backup_reserve=20)
        energy_coordinator = _FakeEnergyCoordinator()
        coordinator = _execution_coordinator(opt_module, battery, soc=0.37)
        coordinator.battery_system = "sigenergy"
        coordinator.energy_coordinator = energy_coordinator
        coordinator._idle_no_discharge_active = True
        coordinator._last_executed_action = "idle"
        coordinator._enabled = True
        coordinator._polling_task = None
        coordinator._initial_opt_task = None
        coordinator._deferred_restore_task = None
        coordinator._settings_reoptimize_task = None
        coordinator._price_reoptimize_task = None
        coordinator._price_listener_unsub = None
        coordinator._octopus_gate_listener_unsub = None
        coordinator._ev_coordinator = None
        coordinator._ev_configs = []
        coordinator._cost_store = SimpleNamespace(
            async_save=lambda *_args: asyncio.sleep(0)
        )
        coordinator._cost_data_to_save = lambda: {}

        async def _stop(*, restore_normal=True):
            return None

        async def _start(*, use_periodic_timer=False):
            return True

        coordinator._executor = SimpleNamespace(
            battery_controller=battery,
            stop=_stop,
            start=_start,
            set_config=lambda _config: None,
        )
        coordinator._optimizer = object()
        coordinator._setup_price_listener = lambda: asyncio.sleep(0)

        background_tasks = []

        def _background_task(coro, name):
            coro.close()
            background_tasks.append(name)
            return None

        coordinator.hass.async_create_background_task = _background_task

        energy_coordinator.restore_no_discharge_result = False
        await coordinator.disable()

        assert coordinator._enabled is False
        assert coordinator._idle_no_discharge_active is True
        assert energy_coordinator.restore_no_discharge_calls == 1

        energy_coordinator.restore_no_discharge_result = True
        if new_manual_owner:
            coordinator._get_active_force_state = lambda: {"active": True, "source": "user"}
        assert await coordinator.enable() is True
        assert coordinator._idle_no_discharge_active is new_manual_owner
        assert energy_coordinator.restore_no_discharge_calls == (1 if new_manual_owner else 2)
        assert background_tasks == [
            "powersync_enable_restore",
            "powersync_initial_optimization",
            "powersync_schedule_polling",
        ]

    asyncio.run(_run())


def test_flow_power_no_idle_monitoring_reports_effective_self_consumption(
    opt_module,
    caplog,
):
    battery = _FakeBattery(backup_reserve=20)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator._entry.data["monitoring_mode"] = True
    coordinator._entry.options["electricity_provider"] = "flow_power"
    coordinator._config.disable_idle_enabled = True
    coordinator._last_executed_action = "export"

    with caplog.at_level(logging.INFO):
        asyncio.run(
            coordinator._execute_optimizer_action(
                SimpleNamespace(action="idle", power_w=0)
            )
        )

    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "export"
    assert "Optimizer would execute: idle" not in caplog.text
    assert "Optimizer would execute: self_consumption" in caplog.text


def test_single_slot_export_gap_with_price_change_is_not_bridged(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(action="export", power_w=9000, timestamp=start),
        SimpleNamespace(
            action="self_consumption",
            power_w=1200,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=7000,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    schedule = SimpleNamespace(actions=actions)

    coordinator._bridge_short_export_gaps(schedule, [0.45, 0.05, 0.45])

    assert [action.action for action in actions] == [
        "export",
        "self_consumption",
        "export",
    ]


def test_dynamic_price_provider_single_slot_export_gap_is_not_bridged(opt_module):
    class AmberPriceCoordinator:
        pass

    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.price_coordinator = AmberPriceCoordinator()
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(action="export", power_w=9000, timestamp=start),
        SimpleNamespace(
            action="self_consumption",
            power_w=1200,
            timestamp=start + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=7000,
            timestamp=start + timedelta(minutes=10),
        ),
    ]
    schedule = SimpleNamespace(actions=actions)

    coordinator._bridge_short_export_gaps(schedule, [0.45, 0.45, 0.45])

    assert [action.action for action in actions] == [
        "export",
        "self_consumption",
        "export",
    ]


def test_bridged_export_gap_keeps_optimizer_force_active(opt_module):
    now = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    actions = [
        SimpleNamespace(action="export", power_w=9000, timestamp=now),
        SimpleNamespace(
            action="self_consumption",
            power_w=1200,
            timestamp=now + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=7000,
            timestamp=now + timedelta(minutes=10),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._bridge_short_export_gaps(
        coordinator._current_schedule,
        [0.45, 0.45, 0.45],
    )
    coordinator._set_optimizer_force_state("discharge", 30, 5000)
    coordinator._last_executed_action = "export"

    asyncio.run(coordinator._execute_optimizer_action(actions[1]))

    assert battery.restore_normal_calls == 0
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._last_executed_action == "export"


@pytest.mark.parametrize("soc,held", [(0.80, True), (0.205, False)])
def test_bridged_gap_keeps_a_long_running_targetless_export(opt_module, soc, held):
    """After 20 minutes a one-slot gap must not cycle every Tesla setting."""
    now = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=soc)
    coordinator.battery_system = "tesla"
    coordinator._supports_target_export_power = lambda: False
    actions = [
        SimpleNamespace(action="export", power_w=9000, timestamp=now - timedelta(minutes=5)),
        SimpleNamespace(action="self_consumption", power_w=1200, timestamp=now),
        SimpleNamespace(action="export", power_w=7000, timestamp=now + timedelta(minutes=5)),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._bridge_short_export_gaps(coordinator._current_schedule, [0.45] * 3)
    if not held:
        actions[1].action = "export"
        actions[1]._optimizer_bridged_export_gap = True
    coordinator._set_optimizer_force_state("discharge", 60, 5000)
    coordinator._optimizer_force_state["started_at"] = now - timedelta(minutes=21)
    coordinator._last_executed_action = "export"

    asyncio.run(coordinator._execute_optimizer_action(actions[1]))

    assert (battery.restore_normal_calls == 0) is held


def _charge_plan(opt_module, actions, prices, now, car_w=0.0):
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.68)
    step = timedelta(minutes=5)
    coordinator._price_timestamps = lambda n: [now + step * i for i in range(n)]
    coordinator._last_import_prices = list(prices)
    coordinator._last_optimizer_price_valid_slots = None
    coordinator._current_schedule = SimpleNamespace(actions=[
        SimpleNamespace(action=name, power_w=0, timestamp=now + step * i,
                        ev_charge_w=car_w if i == 0 else 0.0)
        for i, name in enumerate(actions)
    ])
    return coordinator, battery


@pytest.mark.parametrize("gap,next_action,gap_price,car_w,held", [
    ("idle", "charge", 0.08, 0.0, True),
    ("self_consumption", "charge", 0.08, 0.0, True),
    ("idle", "idle", 0.08, 0.0, False),
    ("idle", "charge", 0.30, 0.0, False),
    ("idle", "charge", 0.08, 5000.0, False),
])
def test_one_slot_gap_keeps_a_long_running_tariff_charge(
    opt_module, gap, next_action, gap_price, car_w, held,
):
    """Ticket 480: at 04:20 a one-slot idle cancelled the charge until 04:25."""
    now = datetime(2026, 12, 29, 18, 20, tzinfo=timezone.utc)
    coordinator, battery = _charge_plan(
        opt_module, [gap, next_action, next_action, "idle"],
        [gap_price, 0.08, 0.08, 0.08], now, car_w,
    )
    coordinator._set_optimizer_force_state("charge", 30, 0)
    coordinator._optimizer_force_state["started_at"] = now - timedelta(minutes=25)
    coordinator._last_executed_action = "charge"

    asyncio.run(coordinator._execute_optimizer_action(
        coordinator._current_schedule.actions[0]))

    assert (battery.restore_normal_calls == 0) is held


@pytest.mark.parametrize("next_action,gap_price,car_w,preserve,held", [
    ("charge", 0.08, 0.0, True, True),
    ("charge", 0.08, 0.0, False, False),
    ("idle", 0.08, 0.0, True, False),
    ("charge", 0.30, 0.0, True, False),
    ("charge", 0.08, 5000.0, True, False),
])
@pytest.mark.parametrize("minutes_running", [5, 55])
def test_one_slot_gap_keeps_a_local_charge_beside_a_scheduled_car(
    opt_module, next_action, gap_price, car_w, preserve, held, minutes_running,
):
    """Ticket 480: at 03:45 a one-slot idle stopped a Local V1R charge until 03:50."""
    now = datetime(2026, 12, 30, 17, 45, tzinfo=timezone.utc)
    coordinator, battery = _charge_plan(
        opt_module, ["idle", next_action, next_action, "idle"],
        [gap_price, 0.08, 0.08, 0.08], now, car_w,
    )
    coordinator._set_optimizer_force_state("charge", 25, 9614)
    coordinator._optimizer_force_state["started_at"] = now - timedelta(minutes=minutes_running)
    coordinator._last_executed_action = "charge"
    coordinator._powerwall_force_on_local_dispatch = lambda direction: direction == "charge"
    coordinator._scheduled_ev_preserve_active = lambda: preserve
    released = []

    async def restore_normal(**kwargs):
        released.append(kwargs)
        return True

    battery.restore_normal = restore_normal

    asyncio.run(coordinator._execute_optimizer_action(
        coordinator._current_schedule.actions[0]))

    assert (not released) is held


@pytest.mark.parametrize("cheap_slots,valid_slots,expected", [
    (19, 36, 65),   # 04:25 to 05:30: the block to 04:55 plus the margin
    (9, 36, 35),    # cheap until 05:10: only the 05:00 half hour is safe
    (6, 36, 30),    # dearer as soon as the block ends
    (19, 8, 35),    # prices past 05:05 are not published yet
])
def test_charge_window_margin_stays_in_cheap_slots(
    opt_module, cheap_slots, valid_slots, expected,
):
    now = datetime(2026, 12, 29, 18, 25, tzinfo=timezone.utc)
    coordinator, _ = _charge_plan(
        opt_module, ["charge"] * 6 + ["idle"] * 30,
        [0.08] * cheap_slots + [0.32] * (36 - cheap_slots), now,
    )
    opt_module.dt_util.as_local = lambda value: value
    coordinator._get_current_action = lambda: coordinator._current_schedule.actions[0]
    coordinator._last_optimizer_price_valid_slots = [i < valid_slots for i in range(36)]
    assert coordinator.planned_charge_window_minutes(30) == expected


def test_bridged_sungrow_gap_preserves_committed_force_power(opt_module):
    """A bridged gap must not refresh a committed 10 kW export at LP gap power."""
    now = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "sungrow"
    coordinator._config.max_discharge_w = 10000
    coordinator._config.battery_capacity_wh = 30000
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=329,
            battery_charge_w=0,
            battery_discharge_w=329,
            timestamp=now,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=329,
            battery_charge_w=0,
            battery_discharge_w=329,
            timestamp=now + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=10000,
            battery_charge_w=0,
            battery_discharge_w=10000,
            timestamp=now + timedelta(minutes=10),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._bridge_short_export_gaps(
        coordinator._current_schedule,
        [0.45, 0.45, 0.45],
    )
    coordinator._last_export_prices = [0.45, 0.45, 0.45]
    coordinator._last_price_timestamps = [
        action.timestamp for action in actions
    ]
    coordinator._last_battery_export_allowed_slots = [True, True, True]
    coordinator._last_priority_export_slots = [True, True, True]
    coordinator._set_optimizer_force_state("discharge", 20, 10000)
    coordinator._last_executed_action = "export"

    asyncio.run(coordinator._execute_optimizer_action(actions[1]))

    assert battery.force_discharge_calls == []
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["power_w"] == 10000


def test_reconciled_bridged_sungrow_gap_preserves_committed_force_power(
    opt_module,
):
    """Reconciliation restamping must retain the bridge commitment marker."""
    now = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "sungrow"
    coordinator._config.max_discharge_w = 10000
    coordinator._config.battery_capacity_wh = 30000
    source_actions = [
        SimpleNamespace(
            action="export",
            power_w=329,
            battery_charge_w=0,
            battery_discharge_w=329,
            timestamp=now,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=329,
            battery_charge_w=0,
            battery_discharge_w=329,
            timestamp=now + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=10000,
            battery_charge_w=0,
            battery_discharge_w=10000,
            timestamp=now + timedelta(minutes=10),
        ),
    ]
    source_schedule = SimpleNamespace(actions=source_actions)
    coordinator._bridge_short_export_gaps(
        source_schedule,
        [0.45, 0.45, 0.45],
    )

    # Model reconcile_result_with_schedule's ScheduleAction restamping: the
    # rebuilt instances cannot carry dynamic attributes from the source.
    class _Reconciler:
        efficiency = 0.92

        def reconcile_result_with_schedule(self, result, schedule, **kwargs):
            return SimpleNamespace(
                schedule=SimpleNamespace(
                    actions=[
                        opt_module.ScheduleAction(
                            timestamp=action.timestamp,
                            action=action.action,
                            power_w=round(action.power_w, 1),
                            soc=getattr(action, "soc", None),
                            battery_charge_w=action.battery_charge_w,
                            battery_discharge_w=action.battery_discharge_w,
                        )
                        for action in schedule.actions
                    ]
                )
            )

    coordinator._optimizer = _Reconciler()
    reconciled_result = coordinator._optimizer.reconcile_result_with_schedule(
        SimpleNamespace(),
        source_schedule,
    )
    reconciled_schedule = reconciled_result.schedule
    coordinator._restore_bridged_export_gap_provenance(
        source_schedule,
        reconciled_schedule,
    )
    assert getattr(
        reconciled_schedule.actions[1],
        "_optimizer_bridged_export_gap",
        False,
    ) is True

    coordinator._current_schedule = reconciled_schedule
    coordinator._last_export_prices = [0.45, 0.45, 0.45]
    coordinator._last_price_timestamps = [
        action.timestamp for action in reconciled_schedule.actions
    ]
    coordinator._last_battery_export_allowed_slots = [True, True, True]
    coordinator._last_priority_export_slots = [True, True, True]
    coordinator._set_optimizer_force_state("discharge", 20, 10000)

    asyncio.run(
        coordinator._execute_optimizer_action(reconciled_schedule.actions[1])
    )

    assert battery.force_discharge_calls == []
    assert coordinator._optimizer_force_state["power_w"] == 10000


def test_bridged_sungrow_gap_releases_expired_commitment(opt_module):
    """Once the 20-minute hold expires, a bridged LP target may be applied."""
    now = datetime(2026, 5, 3, 18, 55, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "sungrow"
    coordinator._config.max_discharge_w = 10000
    actions = [
        SimpleNamespace(
            action="export",
            power_w=329,
            battery_charge_w=0,
            battery_discharge_w=329,
            timestamp=now,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=329,
            battery_charge_w=0,
            battery_discharge_w=329,
            timestamp=now + timedelta(minutes=5),
        ),
        SimpleNamespace(
            action="export",
            power_w=10000,
            battery_charge_w=0,
            battery_discharge_w=10000,
            timestamp=now + timedelta(minutes=10),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._bridge_short_export_gaps(
        coordinator._current_schedule,
        [0.45, 0.45, 0.45],
    )
    coordinator._last_export_prices = [0.45, 0.45, 0.45]
    coordinator._last_price_timestamps = [
        action.timestamp for action in actions
    ]
    coordinator._last_battery_export_allowed_slots = [True, True, True]
    coordinator._last_priority_export_slots = [True, True, True]
    coordinator._set_optimizer_force_state("discharge", 20, 10000)
    coordinator._optimizer_force_state["started_at"] = now - timedelta(minutes=21)
    coordinator._optimizer_force_state["expires_at"] = now + timedelta(minutes=5)
    coordinator._optimizer_force_state["hardware_expires_at"] = now + timedelta(minutes=5)

    asyncio.run(coordinator._execute_optimizer_action(actions[1]))

    assert battery.restore_normal_calls == 1
    assert battery.force_discharge_calls == [(10, 329, False, None)]
    assert coordinator._optimizer_force_state["power_w"] == 329


def test_export_command_power_respects_grid_export_cap(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "sigenergy"
    coordinator._config.max_discharge_w = 15000
    coordinator._config.max_grid_export_w = 5000
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=14000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 5000, False, None)]


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("solved_export_w", [100.1, 1100.1, 9000])
@pytest.mark.parametrize("export_cap_w", [None, 500])
def test_sungrow_export_command_preserves_solar_in_site_target(
    opt_module, native, solved_export_w, export_cap_w,
):
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.80)
    coordinator.battery_system = "sungrow"
    coordinator.energy_coordinator = SimpleNamespace(native_ihomemanager=native)
    coordinator._config.max_discharge_w = 5000
    coordinator._config.max_grid_export_w = export_cap_w
    action = SimpleNamespace(
        action="export", power_w=100.1, battery_discharge_w=100.1,
        timestamp=datetime(2026, 11, 8, 16, 50, tzinfo=timezone.utc),
    )
    coordinator._last_optimizer_result = SimpleNamespace(
        schedule=SimpleNamespace(actions=[action]), grid_export_w=[solved_export_w],
    )
    expected = 100.1 if native else solved_export_w
    if export_cap_w is not None:
        expected = min(expected, export_cap_w)
    assert coordinator._export_command_power_w(action) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("configured_cap_w", "expected_pcc_w"),
    [(None, 9000), (5000, 5000), (0, 0)],
)
def test_sigenergy_solved_pcc_target_respects_configured_export_cap(
    opt_module, configured_cap_w, expected_pcc_w,
):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "sigenergy"
    coordinator._config.max_grid_export_w = configured_cap_w
    action = SimpleNamespace(
        action="export",
        power_w=2000,
        battery_discharge_w=7000,
        timestamp=datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc),
    )
    coordinator._last_optimizer_result = SimpleNamespace(
        schedule=SimpleNamespace(actions=[action]),
        grid_export_w=[9000],
    )

    assert coordinator._sigenergy_grid_export_limit_w(action) == expected_pcc_w


def test_sigenergy_export_cap_keeps_separate_battery_target_for_home_load(
    opt_module,
):
    class _SigenergyBattery(_FakeBattery):
        async def force_discharge(self, **kwargs):
            self.force_discharge_calls.append(kwargs)
            return True

    battery = _SigenergyBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "sigenergy"
    coordinator._config.max_grid_export_w = 5000
    action = SimpleNamespace(
        action="export",
        power_w=2000,
        battery_discharge_w=7000,
        timestamp=datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc),
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_optimizer_result = SimpleNamespace(
        schedule=SimpleNamespace(actions=[action]),
        grid_export_w=[9000],
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert len(battery.force_discharge_calls) == 1
    assert battery.force_discharge_calls[0]["power_w"] == 5000
    assert battery.force_discharge_calls[0]["battery_discharge_w"] == 7000


def test_goodwe_export_command_uses_site_export_target_for_ems_limit(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_discharge_w = 15000
    coordinator._config.max_grid_export_w = 5000
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=5000,
            battery_discharge_w=7000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 5000, False, None)]


@pytest.mark.parametrize(
    "battery_system",
    [
        "goodwe",
        "sigenergy",
        "sungrow",
        "foxess",
        "alphaess",
        "solax",
        "saj_h2",
        "fronius_reserva",
        "neovolt",
    ],
)
def test_target_export_battery_uses_planned_action_power_without_spread(
    opt_module,
    battery_system,
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = battery_system
    coordinator._config.max_discharge_w = 5000
    coordinator._config.spread_export_enabled = False
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=1000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 1000, False, None)]


@pytest.mark.parametrize("battery_system", ["tesla", "esy_sunhome"])
def test_non_target_export_battery_keeps_max_discharge_command(opt_module, battery_system):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = battery_system
    coordinator._config.max_discharge_w = 5000
    coordinator._config.max_grid_export_w = 1000
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=1000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 5000, False, None)]


def test_grid_export_cap_resolves_from_sigenergy_config(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        sigenergy_export_limit_kw=5,
    )

    assert coordinator._resolve_max_grid_export_w() == 5000


def test_grid_export_cap_prefers_explicit_optimizer_config(opt_module):
    coordinator = _coordinator(
        opt_module,
        "amber",
        optimization_max_grid_export_w=0,
        sigenergy_export_limit_kw=5,
    )

    assert coordinator._resolve_max_grid_export_w() == 0


def test_grid_export_cap_resolves_from_energy_data(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.energy_coordinator = SimpleNamespace(data={"export_limit_kw": 4.6})

    assert coordinator._resolve_max_grid_export_w() == 4600


def _tesla_native_export_cap_coordinator(opt_module, software_cap=None):
    import time

    coordinator = _coordinator(
        opt_module, "amber", optimization_max_grid_export_w=software_cap,
    )
    coordinator._entry.data.update(
        powerwall_local_paired=True, powerwall_local_ip="gateway.local",
    )
    local = SimpleNamespace(
        data=SimpleNamespace(raw={"config": {"site_info": {
            "min_site_meter_power_ac": -5, "max_site_meter_power_ac": 1e9,
        }}}),
        last_success_monotonic=time.monotonic(),
    )
    coordinator.hass.data = {"power_sync": {coordinator.entry_id: {
        "powerwall_local": {"coordinator": local},
    }}}
    coordinator._powerwall_route = lambda _direction: "local"
    coordinator._optimizer = SimpleNamespace(max_grid_export_w=software_cap)
    return coordinator, local


@pytest.mark.parametrize("route", ["local", "tariff"])
@pytest.mark.parametrize("software_cap,native_kw,expected", [
    (None, -5, 5000), (8000, -5, 5000), (2000, -5, 2000),
    (None, 0, 0), (None, -1e9, None),
])
def test_tesla_native_export_cap_constrains_planning_without_persisting(
    opt_module, route, software_cap, native_kw, expected,
):
    coordinator, local = _tesla_native_export_cap_coordinator(opt_module, software_cap)
    coordinator._powerwall_route = lambda _direction: route
    local.data.raw["config"]["site_info"]["min_site_meter_power_ac"] = native_kw
    options = dict(coordinator._entry.options)
    data = dict(coordinator._entry.data)

    coordinator._sync_grid_export_cap_to_optimizer()

    assert coordinator._optimizer.max_grid_export_w == expected
    assert coordinator._config.max_grid_export_w == expected
    assert coordinator._entry.options == options
    assert coordinator._entry.data == data

    # A confirmed unset native limit must remove the old effective ceiling.
    local.data.raw["config"]["site_info"]["min_site_meter_power_ac"] = -1e9
    coordinator._sync_grid_export_cap_to_optimizer()
    assert coordinator._optimizer.max_grid_export_w == software_cap


@pytest.mark.parametrize("unusable", ["stale", "missing", "invalid", "other_brand"])
def test_tesla_native_export_cap_ignores_unusable_or_other_brand_snapshot(opt_module, unusable):
    coordinator, local = _tesla_native_export_cap_coordinator(opt_module, 8000)
    if unusable == "stale":
        local.last_success_monotonic -= 91
    elif unusable == "missing":
        local.data.raw["config"] = None
    elif unusable == "invalid":
        local.data.raw["config"]["site_info"]["min_site_meter_power_ac"] = 5
    else:
        coordinator.battery_system = "sigenergy"

    coordinator._sync_grid_export_cap_to_optimizer()
    assert coordinator._optimizer.max_grid_export_w == 8000


@pytest.fixture
def native_export_cap_model():
    # This file's coordinator fixture stubs the LP. Load the real LP under
    # an isolated package, including its real schedule dataclasses.
    prefix = "native_export_cap_regression"
    package = types.ModuleType(prefix)
    package.__path__ = [str(COMPONENT_ROOT)]
    sys.modules[prefix] = package
    optimization = types.ModuleType(f"{prefix}.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules[f"{prefix}.optimization"] = optimization
    try:
        yield importlib.import_module(f"{prefix}.optimization.battery_optimizer")
    finally:
        for name in list(sys.modules):
            if name == prefix or name.startswith(prefix + "."):
                sys.modules.pop(name, None)


@pytest.mark.parametrize("highs", [True, False])
def test_tesla_native_export_cap_prevents_sunny_battery_depletion_plan(
    opt_module, monkeypatch, native_export_cap_model, highs,
):
    model = native_export_cap_model
    assert not highs or model.HIGHS_AVAILABLE
    monkeypatch.setattr(model, "HIGHS_AVAILABLE", highs)
    coordinator, _ = _tesla_native_export_cap_coordinator(opt_module)
    coordinator._optimizer = model.BatteryOptimizer(
        capacity_wh=13500, max_charge_w=5000, max_discharge_w=5000,
        backup_reserve=.2, hardware_reserve=0, horizon_hours=1,
    )
    coordinator._sync_grid_export_cap_to_optimizer()
    result = coordinator._optimizer.optimize(
        import_prices=[.3] * 12, export_prices=[.5] * 6 + [.05] * 6,
        solar_forecast=[9.0] * 6 + [0.0] * 6, load_forecast=[1.0] * 12,
        current_soc=.6, allow_battery_export=True, allow_grid_charge=False,
        initial_solar_energy_kwh=8.1,
    )

    assert result.feasible
    assert result.solver_used == ("highs" if highs else "greedy")
    assert max(result.grid_export_w) <= 5000.1
    first = result.schedule.actions[0]
    assert first.battery_discharge_w == 0
    assert first.battery_charge_w >= 2999.9
    assert first.soc > .6


def test_curtailed_sigenergy_zero_export_limit_is_not_planning_cap(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator.energy_coordinator = SimpleNamespace(
        data={"export_limit_kw": 0, "is_curtailed": True}
    )

    assert coordinator._resolve_max_grid_export_w() is None


def test_target_export_sync_uses_physical_discharge_and_user_export_cap(opt_module):
    coordinator = _coordinator(opt_module, "globird")
    coordinator.battery_system = "goodwe"
    coordinator._config.max_discharge_w = 1000
    coordinator.energy_coordinator = SimpleNamespace(data={"rated_power_w": 16384})
    updates = {}

    class _Optimizer:
        def update_config(self, **kwargs):
            updates.update(kwargs)

    coordinator._optimizer = _Optimizer()

    coordinator._sync_optimizer_discharge_limits()

    assert updates["max_discharge_w"] == 16384
    assert updates["max_battery_export_w"] == 1000


def test_target_export_sync_uses_grid_export_cap_as_command_cap(opt_module):
    coordinator = _coordinator(opt_module, "globird")
    coordinator.battery_system = "goodwe"
    coordinator._config.max_discharge_w = 10600
    coordinator._config.max_grid_export_w = 5500
    coordinator.energy_coordinator = SimpleNamespace(data={"rated_power_w": 16384})
    updates = {}

    class _Optimizer:
        def update_config(self, **kwargs):
            updates.update(kwargs)

    coordinator._optimizer = _Optimizer()

    coordinator._sync_optimizer_discharge_limits()

    assert updates["max_discharge_w"] == 16384
    assert updates["max_battery_export_w"] == 5500


def test_spread_export_schedule_flattens_planned_energy_across_allowed_window(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 2 else "self_consumption",
            power_w=5000 if idx < 2 else 0,
            battery_discharge_w=5000 if idx < 2 else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(schedule, [True] * 6)

    assert {action.action for action in spread.actions} == {"export"}
    assert [action.power_w for action in spread.actions] == [1666.6] * 6
    original_wh = sum(action.battery_discharge_w for action in actions) * (5 / 60)
    spread_wh = sum(action.battery_discharge_w for action in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)


def test_spread_export_schedule_stops_at_export_price_boundary(opt_module):
    coordinator = _coordinator(opt_module, "agl")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 7, 25, 17, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 2 else "self_consumption",
            power_w=5000 if idx < 2 else 0,
            battery_discharge_w=5000 if idx < 2 else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [True] * 6,
        export_prices=[0.27, 0.27, 0.27, 0.02, 0.02, 0.02],
    )

    assert [action.action for action in spread.actions] == [
        "export",
        "export",
        "export",
        "self_consumption",
        "self_consumption",
        "self_consumption",
    ]
    assert [action.power_w for action in spread.actions] == [
        3333.3,
        3333.3,
        3333.3,
        0,
        0,
        0,
    ]


def test_spread_export_schedule_preserves_covau_bonus_price_window(opt_module):
    coordinator = _coordinator(opt_module, "covau")
    coordinator.battery_system = "saj_h2"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    coordinator._last_zerohero_bonus_prices = [
        0.0,
        0.0,
        0.0,
        0.10,
        0.10,
        0.10,
        0.0,
        0.0,
        0.0,
        0.50,
    ]
    start = datetime(2026, 7, 26, 17, 45, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx in (3, 4) else "self_consumption",
            power_w=5000 if idx in (3, 4) else 0,
            battery_discharge_w=5000 if idx in (3, 4) else 0,
        )
        for idx in range(9)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread_prices = coordinator._spread_export_prices_for_run([0.05] * 9)
    spread = coordinator._spread_export_schedule(
        schedule,
        [True] * 9,
        export_prices=spread_prices,
    )

    assert spread_prices == pytest.approx(
        [0.05] * 3 + [0.15] * 3 + [0.05] * 3
    )
    assert [action.action for action in spread.actions] == [
        "self_consumption",
        "self_consumption",
        "self_consumption",
        "export",
        "export",
        "export",
        "self_consumption",
        "self_consumption",
        "self_consumption",
    ]
    assert [action.power_w for action in spread.actions] == [
        0,
        0,
        0,
        3333.3,
        3333.3,
        3333.3,
        0,
        0,
        0,
    ]


def test_spread_export_schedule_falls_back_for_non_finite_prices(opt_module):
    coordinator = _coordinator(opt_module, "agl")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 7, 25, 17, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx == 0 else "self_consumption",
            power_w=3000 if idx == 0 else 0,
            battery_discharge_w=3000 if idx == 0 else 0,
        )
        for idx in range(3)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [True] * 3,
        export_prices=[0.27, float("nan"), 0.02],
    )

    assert [action.action for action in spread.actions] == ["export"] * 3
    assert [action.power_w for action in spread.actions] == [1000.0] * 3


def test_spread_export_schedule_caps_target_at_grid_export_limit(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 10000
    coordinator._config.max_grid_export_w = 1000
    start = datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 2 else "self_consumption",
            power_w=5000 if idx < 2 else 0,
            battery_discharge_w=5000 if idx < 2 else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(schedule, [True] * 6)

    assert {action.action for action in spread.actions} == {"export"}
    assert [action.power_w for action in spread.actions] == [1000.0] * 6


def test_spread_export_schedule_respects_auto_reserve_export_floor(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 3 else "self_consumption",
            power_w=5000 if idx < 3 else 0,
            soc=[0.74, 0.65, 0.56, 0.42, 0.25, 0.05][idx],
            battery_discharge_w=5000 if idx < 3 else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [True] * 6,
        export_reserve_floor=0.56,
    )

    assert [action.action for action in spread.actions] == ["export"] * 6
    assert [action.power_w for action in spread.actions] == [2500.0] * 6
    assert min(
        action.soc for action in spread.actions if action.action == "export"
    ) >= 0.56
    original_wh = sum(action.power_w for action in actions) * (5 / 60)
    spread_wh = sum(action.power_w for action in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)


def test_spread_export_uses_full_window_when_lp_soc_already_reached_floor(opt_module):
    coordinator = _coordinator(opt_module, "globird", profit_max=True)
    coordinator.battery_system = "sigenergy"
    coordinator._config.spread_export_enabled = True
    coordinator._config.battery_capacity_wh = 32200
    coordinator._config.max_discharge_w = 5000
    coordinator._config.max_grid_export_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 7, 14, 18, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start - timedelta(minutes=5),
            action="self_consumption",
            power_w=0,
            soc=0.99,
            battery_discharge_w=0,
        )
    ]
    actions.extend(
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 18 else "self_consumption",
            power_w=5000 if idx < 18 else 0,
            soc=(0.99 - (0.48 * idx / 17)) if idx < 18 else 0.51,
            battery_discharge_w=5000 if idx < 18 else 0,
        )
        for idx in range(36)
    )
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [False] + [True] * 36,
        export_reserve_floor=0.51,
    )

    assert [action.action for action in spread.actions[1:]] == ["export"] * 36
    assert [action.power_w for action in spread.actions[1:]] == [2500.0] * 36
    assert min(action.soc for action in spread.actions[1:]) >= 0.51
    original_wh = sum(action.power_w for action in actions[1:]) * (5 / 60)
    spread_wh = sum(action.power_w for action in spread.actions[1:]) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)


@pytest.mark.parametrize(
    "auto_apply,profit_max,disable_idle",
    [
        (False, False, False),
        (False, False, True),
        (False, True, False),
        (False, True, True),
        (True, False, False),
        (True, False, True),
        (True, True, False),
        (True, True, True),
    ],
)
def test_spread_export_reserve_and_home_load_use_full_window_in_all_modes(
    opt_module,
    auto_apply,
    profit_max,
    disable_idle,
):
    coordinator = _coordinator(opt_module, "globird", profit_max=profit_max)
    coordinator.battery_system = "sungrow"
    coordinator._auto_apply_reserve_enabled = auto_apply
    coordinator._config.auto_apply_reserve_enabled = auto_apply
    coordinator._config.profit_max_enabled = profit_max
    coordinator._config.disable_idle_enabled = disable_idle
    coordinator._config.spread_export_enabled = True
    coordinator._config.battery_capacity_wh = 20000
    coordinator._config.max_discharge_w = 7900
    coordinator._config.max_grid_export_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    start = datetime(2026, 7, 18, 18, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start - timedelta(minutes=5),
            action="self_consumption",
            power_w=0,
            soc=0.72,
            battery_discharge_w=0,
        )
    ]
    actions.extend(
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 18 else "self_consumption",
            power_w=3000 if idx < 18 else 1500,
            soc=max(0.20, 0.72 - idx * 0.02),
            battery_discharge_w=4500 if idx < 18 else 1500,
        )
        for idx in range(24)
    )
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)

    spread = coordinator._spread_export_schedule(
        schedule,
        [False] + [True] * 24,
        export_reserve_floor=0.39,
    )

    window = spread.actions[1:]
    assert [action.action for action in window] == ["export"] * 24
    assert [action.power_w for action in window] == [1536.0] * 24
    assert [action.battery_discharge_w for action in window] == [3036.0] * 24
    assert min(action.soc for action in window) >= 0.39
    assert window[-1].soc == pytest.approx(0.39, abs=0.0001)
    spread_export_wh = sum(action.power_w for action in window) * (5 / 60)
    original_export_wh = sum(action.power_w for action in actions[1:19]) * (5 / 60)
    assert spread_export_wh == pytest.approx(3072.0, abs=0.1)
    assert spread_export_wh < original_export_wh


def test_spread_export_emits_none_when_home_load_alone_crosses_floor(opt_module):
    coordinator = _coordinator(opt_module, "globird", profit_max=True)
    coordinator.battery_system = "sigenergy"
    coordinator._config.spread_export_enabled = True
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 5000
    coordinator._config.max_grid_export_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 7, 18, 18, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start - timedelta(minutes=5),
            action="self_consumption",
            power_w=0,
            soc=0.42,
            battery_discharge_w=0,
        )
    ]
    actions.extend(
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 2 else "self_consumption",
            power_w=500 if idx < 2 else 1000,
            soc=0.40,
            battery_discharge_w=1500 if idx < 2 else 1000,
        )
        for idx in range(4)
    )
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)

    spread = coordinator._spread_export_schedule(
        schedule,
        [False] + [True] * 4,
        export_reserve_floor=0.39,
    )

    window = spread.actions[1:]
    assert [action.action for action in window] == ["self_consumption"] * 4
    assert [action.power_w for action in window] == [1000.0] * 4
    assert [action.battery_discharge_w for action in window] == [1000.0] * 4
    assert window[-1].soc == pytest.approx(0.3867, abs=0.0001)


def test_spread_export_soc_cursor_includes_charge_before_first_export(opt_module):
    coordinator = _coordinator(opt_module, "globird", profit_max=True)
    coordinator.battery_system = "sigenergy"
    coordinator._config.spread_export_enabled = True
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_charge_w = 6000
    coordinator._config.max_discharge_w = 5000
    coordinator._config.max_grid_export_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 7, 14, 17, 55, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="self_consumption",
            power_w=0,
            soc=0.30,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5),
            action="charge",
            power_w=6000,
            soc=0.35,
            battery_charge_w=6000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=10),
            action="export",
            power_w=3000,
            soc=0.325,
            battery_discharge_w=3000,
        ),
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [False, True, True],
        export_reserve_floor=0.30,
    )

    assert spread.actions[1].action == "charge"
    assert spread.actions[1].battery_charge_w == 6000
    assert spread.actions[2].action == "export"
    assert spread.actions[2].power_w == 3000
    assert spread.actions[2].soc == pytest.approx(0.325)


def test_spread_export_schedule_defaults_to_configured_reserve_floor(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.backup_reserve = 0.30
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 10000
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    start = datetime(2026, 5, 3, 17, 25, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="self_consumption",
            power_w=0,
            soc=0.45,
            battery_discharge_w=0,
        )
    ]
    actions.extend(
        opt_module.ScheduleAction(
            timestamp=start + (idx + 1) * timedelta(minutes=5),
            action="export" if idx < 4 else "self_consumption",
            power_w=10000 if idx < 4 else 0,
            soc=[0.42, 0.34, 0.25, 0.12, 0.05, 0.05][idx],
            battery_discharge_w=10000 if idx < 4 else 0,
        )
        for idx in range(6)
    )
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [False] + [True] * 6,
    )

    export_actions = [action for action in spread.actions if action.action == "export"]
    assert export_actions
    assert min(action.soc for action in export_actions) >= 0.30 - 1e-6
    assert all(
        action.action != "export" or action.soc >= 0.30
        for action in spread.actions
    )
    assert sum(action.battery_discharge_w for action in spread.actions) < sum(
        action.battery_discharge_w for action in actions
    )


def test_spread_export_schedule_spreads_reserve_limited_energy_across_window(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.backup_reserve = 0.30
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 6000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export",
            power_w=6000,
            soc=[0.40, 0.35, 0.30, 0.25, 0.20, 0.05][idx],
            battery_discharge_w=6000,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(schedule, [True] * 6)

    assert [action.action for action in spread.actions] == ["export"] * 6
    assert [action.power_w for action in spread.actions] == [2000.0] * 6
    assert min(action.soc for action in spread.actions) >= 0.30 - 1e-6
    assert spread.actions[-1].soc == pytest.approx(0.30, abs=0.0001)


def test_export_reserve_floor_bridges_after_contiguous_export_run(opt_module):
    coordinator = _coordinator(opt_module, "globird", profit_max=True)
    coordinator._config.backup_reserve = 0.0
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.interval_minutes = 5
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 7, 7, 18, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 3 else "self_consumption",
            power_w=5000 if idx < 3 else 0,
            soc=0.9,
            battery_discharge_w=5000 if idx < 3 else 0,
        )
        for idx in range(5)
    ]
    actions.append(
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=25),
            action="charge",
            power_w=5000,
            soc=0.7,
            battery_charge_w=5000,
        )
    )
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    floors, metadata = coordinator._post_processed_export_reserve_floor_slots(
        schedule,
        solar_forecast=[0.0] * 6,
        load_forecast=[6.0] * 6,
    )

    assert floors is not None
    assert floors[:3] == pytest.approx([0.1, 0.1, 0.1])
    assert floors[3:] == [0.0, 0.0, 0.0]
    assert metadata["home_load_bridge_kwh"] == pytest.approx(1.0)
    assert metadata["home_load_bridge_start"] == actions[3].timestamp.isoformat()
    assert metadata["home_load_bridge_until"] == actions[5].timestamp.isoformat()


def test_schedule_display_grid_export_uses_post_processed_battery_export(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    coordinator._last_solar_forecast = [0.0, 0.0, 1.5]
    coordinator._last_load_forecast = [0.0, 0.0, 0.5]
    api_response = {
        "timestamps": ["a", "b", "c"],
        "charge_w": [0.0, 0.0, 0.0],
        "battery_consume_w": [0.0, 0.0, 0.0],
        "battery_export_w": [23000.0, 0.0, 0.0],
    }

    _grid_import, grid_export = coordinator._display_grid_arrays_from_schedule(
        api_response,
        raw_grid_import_w=[0.0, 0.0, 0.0],
        raw_grid_export_w=[23000.0, 23000.0, 13075.0],
    )

    assert grid_export == [23000.0, 0.0, 1000.0]


@pytest.mark.parametrize(
    ("solar_kw", "house_kw", "ev_w", "consume_w", "export_w", "expected_export_w"),
    [
        (0.2627, 1.6063, 0.0, 1343.6, 5000.0, 5000.0),
        (0.2627, 1.4610, 0.0, 1198.3, 5000.0, 5000.0),
        (0.2627, 1.4610, 0.0, 1198.3, 198.4, 198.4),
        (0.0, 2.0, 0.0, 2000.0, 5000.0, 5000.0),
        (0.5, 1.0, 2000.0, 2500.0, 500.0, 500.0),
    ],
)
def test_schedule_display_grid_export_includes_battery_serving_home(
    opt_module, solar_kw, house_kw, ev_w, consume_w, export_w, expected_export_w,
):
    """Serving the home and EV must not subtract from battery-to-grid export."""
    coordinator = _coordinator(opt_module, "amber")
    coordinator._last_solar_forecast = [solar_kw]
    coordinator._last_load_forecast = [house_kw]
    api_response = {
        "timestamps": ["2026-10-14T17:00:00+10:00"],
        "charge_w": [0.0],
        "ev_charging_w": [ev_w],
        "battery_consume_w": [consume_w],
        "battery_export_w": [export_w],
    }

    grid_import, grid_export = coordinator._display_grid_arrays_from_schedule(
        api_response,
        raw_grid_import_w=[0.0],
        raw_grid_export_w=[expected_export_w],
    )

    assert grid_import == [0.0]
    assert grid_export == pytest.approx([expected_export_w])


def test_schedule_display_grid_import_includes_planned_ev_load(opt_module):
    """The final API flow rebuild must not drop the EV after the LP solve."""
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    coordinator._last_solar_forecast = [0.0]
    coordinator._last_load_forecast = [0.375]
    api_response = {
        "timestamps": ["2026-08-21T01:30:00+10:00"],
        "charge_w": [0.0],
        "ev_charging_w": [7360.0],
        "battery_consume_w": [375.0],
        "battery_export_w": [0.0],
    }

    grid_import, grid_export = coordinator._display_grid_arrays_from_schedule(
        api_response,
        raw_grid_import_w=[7360.0],
        raw_grid_export_w=[0.0],
    )

    assert grid_import == [7360.0]
    assert grid_export == [0.0]


def test_spread_export_schedule_uses_export_power_for_target_batteries(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 2 else "self_consumption",
            power_w=600 if idx < 2 else 1400,
            battery_discharge_w=2000 if idx < 2 else 1400,
        )
        for idx in range(4)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(schedule, [True] * 4)

    assert [action.power_w for action in spread.actions] == [300.0] * 4
    export_wh = sum(action.power_w for action in spread.actions) * (5 / 60)
    assert export_wh == pytest.approx(600 * 2 * (5 / 60), abs=0.1)
    assert [action.battery_discharge_w for action in spread.actions] == [1700.0] * 4


def test_spread_export_schedule_preserves_home_load_without_export_headroom(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="export",
                power_w=1000,
                battery_discharge_w=2000,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="self_consumption",
                power_w=5000,
                battery_discharge_w=5000,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=10),
                action="export",
                power_w=1000,
                battery_discharge_w=2000,
            ),
        ],
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(schedule, [True, True, True])

    assert [action.action for action in spread.actions] == ["self_consumption"] * 3
    assert [action.power_w for action in spread.actions] == [1000.0, 5000.0, 1000.0]
    assert [action.battery_discharge_w for action in spread.actions] == [
        1000.0,
        5000.0,
        1000.0,
    ]

    coordinator._bridge_short_export_gaps(spread, [0.45, 0.45, 0.45])

    assert spread.actions[1].action == "self_consumption"
    assert spread.actions[1].power_w == 5000.0
    assert spread.actions[1].battery_discharge_w == 5000.0


def test_spread_export_schedule_reallocates_around_variable_home_load(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 9, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="export" if idx < 2 else "self_consumption",
            power_w=600 if idx < 2 else 4900,
            battery_discharge_w=2000 if idx < 2 else 4900,
        )
        for idx in range(4)
    ]
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)

    spread = coordinator._spread_export_schedule(schedule, [True] * 4)

    assert [action.power_w for action in spread.actions] == [500.0, 500.0, 100.0, 100.0]
    assert [action.battery_discharge_w for action in spread.actions] == [
        1900.0,
        1900.0,
        5000.0,
        5000.0,
    ]
    export_wh = sum(action.power_w for action in spread.actions) * (5 / 60)
    assert export_wh == pytest.approx(600 * 2 * (5 / 60), abs=0.1)


def test_spread_export_schedule_preserves_home_at_export_floor(opt_module):
    coordinator = _coordinator(opt_module, "flow_power", profit_max=True)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_discharge_w = 5000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="export",
                power_w=1000,
                soc=0.30,
                battery_discharge_w=2000,
            )
        ],
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [True],
        export_reserve_floor=0.30,
    )

    assert spread.actions[0].action == "self_consumption"
    assert spread.actions[0].power_w == 1000.0
    assert spread.actions[0].battery_discharge_w == 1000.0
    assert spread.actions[0].soc == pytest.approx(0.2917, abs=0.0001)


def test_spread_import_schedule_flattens_planned_energy_across_same_price_window(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 15000
    coordinator._config.battery_capacity_wh = 50000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge" if idx < 18 else "self_consumption",
            power_w=15000 if idx < 18 else 0,
            battery_charge_w=15000 if idx < 18 else 0,
        )
        for idx in range(36)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.12] * 36,
        [False] * 36,
        initial_soc=0.35,
    )

    assert {action.action for action in spread.actions} == {"charge"}
    assert [action.power_w for action in spread.actions] == [7500.0] * 36
    original_wh = sum(action.battery_charge_w for action in actions) * (5 / 60)
    spread_wh = sum(action.battery_charge_w for action in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)


def test_spread_import_preserves_solar_charge_needed_for_deadline(opt_module):
    """Spread Import must not discard LP-counted natural solar charging.

    Charge By Time applies its SOC floor inside the LP.  Solar-surplus slots are
    emitted as self_consumption with battery_charge_w, while deliberate grid
    charging is emitted as charge.  Rewriting the whole equal-price window from
    only the explicit charge energy makes the displayed and executable schedule
    miss that already-solved SOC floor.
    """
    coordinator = _coordinator(opt_module, "agl")
    coordinator.battery_system = "sungrow"
    coordinator._config.spread_import_enabled = True
    coordinator._config.interval_minutes = 5
    coordinator._config.max_charge_w = 5000
    coordinator._config.battery_capacity_wh = 10000
    coordinator._optimizer = SimpleNamespace(efficiency=1.0)
    start = datetime(2026, 5, 3, 12, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="charge",
            power_w=5000,
            battery_charge_w=5000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5),
            action="self_consumption",
            power_w=2000,
            battery_charge_w=2000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=10),
            action="self_consumption",
            power_w=2000,
            battery_charge_w=2000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=15),
            action="self_consumption",
            power_w=0,
            battery_charge_w=0,
        ),
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.066] * 4,
        [False] * 4,
        initial_soc=0.40,
        solar_forecast=[0.0, 3.0, 3.0, 0.0],
        load_forecast=[0.0, 1.0, 1.0, 0.0],
    )

    assert [action.action for action in spread.actions] == [
        "charge",
        "self_consumption",
        "self_consumption",
        "charge",
    ]
    assert [action.battery_charge_w for action in spread.actions] == [
        2500.0,
        2000,
        2000,
        2500.0,
    ]
    original_wh = sum(action.battery_charge_w for action in actions) * (5 / 60)
    spread_wh = sum(action.battery_charge_w for action in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)
    assert spread.actions[-1].soc == pytest.approx(0.475, abs=0.0001)
    assert [action.soc for action in schedule.actions] == [None] * 4


def test_spread_import_free_window_caps_to_available_battery_room(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 15000
    coordinator._config.battery_capacity_wh = 50000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge",
            power_w=15000,
            battery_charge_w=15000,
        )
        for idx in range(36)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.0] * 36,
        [False] * 36,
        initial_soc=0.80,
    )

    expected_power_w = round(((1.0 - 0.80) * 50000 / 0.92) / 3, 1)
    assert [action.power_w for action in spread.actions] == [expected_power_w] * 36
    spread_wh = sum(action.battery_charge_w for action in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx((1.0 - 0.80) * 50000 / 0.92, abs=0.1)


def test_spread_import_schedule_respects_site_import_headroom(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 15000
    coordinator._config.max_grid_import_w = 11100
    coordinator._config.battery_capacity_wh = 50000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge",
            power_w=15000,
            battery_charge_w=15000,
        )
        for idx in range(36)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.12] * 36,
        [False] * 36,
        initial_soc=0.35,
        solar_forecast=[0.0] * 36,
        load_forecast=[1.0] * 36,
    )

    assert max(action.battery_charge_w for action in spread.actions) == pytest.approx(
        10100.0,
        abs=0.1,
    )
    assert all(
        action.battery_charge_w + 1000 <= 11100.1
        for action in spread.actions
        if action.action == "charge"
    )


def test_spread_import_schedule_uses_solar_headroom_above_site_import_cap(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 15000
    coordinator._config.max_grid_import_w = 11100
    coordinator._config.battery_capacity_wh = 50000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge",
            power_w=15000,
            battery_charge_w=15000,
        )
        for idx in range(36)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.12] * 36,
        [False] * 36,
        initial_soc=0.35,
        solar_forecast=[5.0] * 36,
        load_forecast=[1.0] * 36,
    )

    assert max(action.battery_charge_w for action in spread.actions) == pytest.approx(
        15000.0,
        abs=0.1,
    )


def test_spread_import_free_only_smooths_free_window(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "sungrow"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 6000
    coordinator._config.battery_capacity_wh = 20000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge" if idx in (0, 2, 4) else "self_consumption",
            power_w=6000 if idx in (0, 2, 4) else 0,
            battery_charge_w=6000 if idx in (0, 2, 4) else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.0] * 6,
        [False] * 6,
        initial_soc=0.20,
        free_only=True,
    )

    assert [action.action for action in spread.actions] == ["charge"] * 6
    assert [action.power_w for action in spread.actions] == [3000.0] * 6
    original_wh = sum(action.battery_charge_w for action in actions) * (5 / 60)
    spread_wh = sum(action.battery_charge_w for action in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)


def test_spread_import_free_only_leaves_paid_window_unchanged(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "sungrow"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 6000
    coordinator._config.battery_capacity_wh = 20000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge" if idx in (0, 2, 4) else "self_consumption",
            power_w=6000 if idx in (0, 2, 4) else 0,
            battery_charge_w=6000 if idx in (0, 2, 4) else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.12] * 6,
        [False] * 6,
        initial_soc=0.20,
        free_only=True,
    )

    assert [action.action for action in spread.actions] == [
        "charge",
        "self_consumption",
        "charge",
        "self_consumption",
        "charge",
        "self_consumption",
    ]
    assert [action.power_w for action in spread.actions] == [6000, 0, 6000, 0, 6000, 0]


def test_spread_import_schedule_ignores_malformed_price_forecast(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "sungrow"
    coordinator._config.max_charge_w = 6000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="charge",
            power_w=6000,
            battery_charge_w=6000,
        )
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [None],
        [False],
        initial_soc=0.20,
        free_only=True,
    )

    assert spread is schedule


def test_spread_import_schedule_does_not_cross_price_boundary(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 6000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge" if idx < 2 else "self_consumption",
            power_w=6000 if idx < 2 else 0,
            battery_charge_w=6000 if idx < 2 else 0,
        )
        for idx in range(12)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.10] * 6 + [0.20] * 6,
        [False] * 12,
        initial_soc=0.20,
    )

    assert [action.power_w for action in spread.actions[:6]] == [2000.0] * 6
    assert [action.action for action in spread.actions[6:]] == ["self_consumption"] * 6


def test_spread_import_schedule_splits_on_blocked_charge_slot(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 6000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="charge" if idx in (0, 1, 4) else "self_consumption",
            power_w=6000 if idx in (0, 1, 4) else 0,
            battery_charge_w=6000 if idx in (0, 1, 4) else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.10] * 6,
        [False, False, False, True, False, False],
        initial_soc=0.20,
    )

    assert [action.power_w for action in spread.actions[:3]] == [4000.0] * 3
    assert spread.actions[3].action == "self_consumption"
    assert [action.power_w for action in spread.actions[4:]] == [3000.0] * 2


def test_spread_import_schedule_preserves_export_actions(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = True
    coordinator._config.max_charge_w = 6000
    start = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action=(
                "charge"
                if idx in (0, 1, 4)
                else "export"
                if idx == 3
                else "self_consumption"
            ),
            power_w=(
                6000
                if idx in (0, 1, 4)
                else 5000
                if idx == 3
                else 0
            ),
            battery_charge_w=6000 if idx in (0, 1, 4) else 0,
            battery_discharge_w=5000 if idx == 3 else 0,
        )
        for idx in range(6)
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_import_schedule(
        schedule,
        [0.10] * 6,
        [False] * 6,
        initial_soc=0.20,
    )

    assert [action.power_w for action in spread.actions[:3]] == [4000.0] * 3
    assert spread.actions[3].action == "export"
    assert spread.actions[3].power_w == 5000
    assert [action.power_w for action in spread.actions[4:]] == [3000.0] * 2


def test_spread_import_schedule_requires_enabled_supported_battery(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_import_enabled = False

    assert coordinator._should_spread_import_schedule() is False

    coordinator._config.spread_import_enabled = True
    coordinator.battery_system = "tesla"

    assert coordinator._should_spread_import_schedule() is False


def test_free_import_smoothing_is_not_automatic_when_spread_import_is_disabled(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "sungrow"
    coordinator._config.spread_import_enabled = False
    coordinator._config.allow_grid_charge = True

    assert coordinator._should_spread_import_schedule() is False

    coordinator_source = (
        ROOT / "custom_components" / "power_sync" / "optimization" / "coordinator.py"
    ).read_text()
    assert "_should_smooth_free_import_schedule" not in coordinator_source
    assert "smooth_free_import" not in coordinator_source
    assert "if self._should_spread_import_schedule():" in coordinator_source

    coordinator._config.spread_import_enabled = True
    assert coordinator._should_spread_import_schedule() is True


def test_profit_max_spread_uses_flow_power_export_window(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        flow_power_state="NSW1",
    )
    coordinator.battery_system = "sigenergy"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start + idx * timedelta(minutes=5),
            action="self_consumption",
            power_w=0,
        )
        for idx in range(150)
    ]
    actions[108].action = "export"
    actions[108].power_w = 5000
    actions[108].battery_discharge_w = 5000
    actions[109].action = "export"
    actions[109].power_w = 5000
    actions[109].battery_discharge_w = 5000
    schedule = opt_module.OptimizationSchedule(actions, 0, 0, start)

    allowed = coordinator._battery_export_allowed_slots(150, [0.0] * 150)
    spread = coordinator._spread_export_schedule(schedule, allowed)

    export_window = spread.actions[108:132]
    assert all(action.action == "export" for action in export_window)
    assert all(action.power_w == pytest.approx(416.7, abs=0.1) for action in export_window)
    assert spread.actions[107].action == "self_consumption"
    assert spread.actions[132].action == "self_consumption"


def test_flow_power_export_override_replaces_happy_hour_rate(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        flow_power_state="NSW1",
        flow_power_export_rate=50,
    )
    original_now = opt_module.dt_util.now
    try:
        opt_module.dt_util.now = lambda *args, **kwargs: datetime(
            2026, 5, 3, 17, 30, tzinfo=timezone.utc
        )

        assert coordinator._apply_flow_power_export([0.0, 0.0]) == [0.5, 0.5]
    finally:
        opt_module.dt_util.now = original_now


def test_flow_power_zero_export_override_disables_profit_window(opt_module):
    coordinator = _coordinator(
        opt_module,
        "flow_power",
        profit_max=True,
        flow_power_state="NSW1",
        flow_power_export_rate=0,
    )

    assert coordinator._flow_power_export_window_slots(4) == [False] * 4


def test_supported_battery_spread_export_uses_action_power(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=2100,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(4)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(20, 2100, False, None)]


def test_unsupported_battery_spread_export_keeps_max_discharge(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "tesla"
    coordinator._config.spread_export_enabled = True
    start = datetime(2026, 5, 3, 18, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(action="export", power_w=2100, timestamp=start),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 5000, False, None)]


def test_tesla_export_near_tariff_boundary_extends_tariff_window(opt_module):
    boundary_now = datetime(2026, 5, 3, 8, 25, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: boundary_now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: boundary_now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    actions = [
        SimpleNamespace(action="export", power_w=4200, timestamp=boundary_now),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary_now + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 5000, False, 10)]


def test_tesla_export_away_from_tariff_boundary_uses_software_duration_only(opt_module):
    stable_now = datetime(2026, 5, 3, 8, 20, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: stable_now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: stable_now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    actions = [
        SimpleNamespace(action="export", power_w=4200, timestamp=stable_now),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=stable_now + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 5000, False, None)]


def test_export_duration_clips_at_next_non_export_boundary(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 9, 25, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 4200, False, None)]
    assert coordinator._last_executed_action == "export"


def test_export_price_gate_uses_action_timestamp(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._last_price_timestamps = [
        start - timedelta(minutes=5),
        start,
    ]
    coordinator._last_export_prices = [0.0, 0.15]

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 4200, False, None)]
    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "export"


@pytest.mark.parametrize("previous_action", ["charge", "export"])
@pytest.mark.parametrize("price", [0.08, None])
def test_global_export_floor_uses_real_settlement_price_at_execution(
    opt_module, previous_action, price
):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    coordinator._config.min_export_price = 0.10
    coordinator._last_executed_action = previous_action
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(action="export", power_w=4200, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_price_timestamps = [start]
    coordinator._last_export_prices = [0.50]
    coordinator._last_settlement_export_prices = [price]

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_planned_action == "export"
    assert coordinator._last_executed_action == "self_consumption"


def test_global_export_floor_allows_exact_boundary_price(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    coordinator._config.min_export_price = 0.10
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(action="export", power_w=4200, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_price_timestamps = [start]
    coordinator._last_settlement_export_prices = [0.10]

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == [(5, 4200, False, None)]


def test_cached_negative_export_is_blocked_without_configured_floor(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    coordinator._config.min_export_price = 0.0
    coordinator._last_executed_action = "export"
    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    action = SimpleNamespace(action="export", power_w=4200, timestamp=start)
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_price_timestamps = [start]
    coordinator._last_settlement_export_prices = [-0.0055]

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_planned_action == "export"
    assert coordinator._last_executed_action == "self_consumption"


def test_zerohero_export_price_gate_uses_bonus_value(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    coordinator._entry = SimpleNamespace(
        options={
            "electricity_provider": "globird",
            "globird_plan": "zerohero_jul_2026",
        },
        data={},
    )
    start = datetime(2026, 8, 4, 18, 0, tzinfo=timezone.utc)
    action = SimpleNamespace(
        action="export",
        power_w=4200,
        timestamp=start,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_price_timestamps = [start]
    coordinator._last_export_prices = [0.0]
    coordinator._last_zerohero_bonus_prices = [0.10]
    coordinator._last_zerohero_bonus_cap_kwh = 15.0

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == [(5, 4200, False, None)]
    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "export"


def test_zerohero_export_price_gate_blocks_without_remaining_bonus(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    coordinator._last_executed_action = "export"
    coordinator._entry = SimpleNamespace(
        options={
            "electricity_provider": "globird",
            "globird_plan": "zerohero_jul_2026",
            # Explicit 1c floor: the 0c default (8a22d151) would let a 0c
            # export through, and a cached curtailment_config may be bound to
            # either the real or this file's stub const.
            "curtailment_export_threshold_cents": 1.0,
        },
        data={},
    )
    start = datetime(2026, 8, 4, 18, 0, tzinfo=timezone.utc)
    action = SimpleNamespace(
        action="export",
        power_w=4200,
        timestamp=start,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_price_timestamps = [start]
    coordinator._last_export_prices = [0.0]
    coordinator._last_zerohero_bonus_prices = [0.10]
    coordinator._last_zerohero_bonus_cap_kwh = 0.0

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_zerohero_export_price_gate_uses_future_day_group_cap(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "foxess"
    coordinator._entry = SimpleNamespace(
        options={
            "electricity_provider": "globird",
            "globird_plan": "zerohero_jul_2026",
        },
        data={},
    )
    today = datetime(2026, 8, 6, 18, 0, tzinfo=timezone.utc)
    tomorrow = today + timedelta(days=1)
    action = SimpleNamespace(
        action="export",
        power_w=4200,
        timestamp=tomorrow,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_price_timestamps = [today, tomorrow]
    coordinator._last_export_prices = [0.0, 0.0]
    coordinator._last_zerohero_bonus_prices = [0.10, 0.10]
    coordinator._last_zerohero_bonus_cap_kwh = 0.0
    coordinator._last_export_bonus_group_ids = [None, "2026-08-07"]
    coordinator._last_export_bonus_caps_by_group = {"2026-08-07": 15.0}

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == [(5, 4200, False, None)]
    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "export"


def test_profit_max_export_floor_does_not_block_when_auto_apply_disabled(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.73)
    coordinator.battery_system = "goodwe"
    coordinator._config.profit_max_enabled = True
    coordinator._config.backup_reserve = 0.05
    coordinator._config.max_discharge_w = 6000
    coordinator._auto_apply_reserve_enabled = False
    coordinator._last_optimizer_result = SimpleNamespace(
        reserve_recommendation={"home_load_export_floor_percent": 84}
    )
    start = datetime(2026, 6, 4, 8, 25, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=6000,
            soc=0.706,
            timestamp=start,
        ),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=start + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 6000, False, None)]
    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "export"


def test_active_export_floor_does_not_block_when_auto_apply_disabled(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.38)
    coordinator.battery_system = "foxess"
    coordinator._config.backup_reserve = 0.16
    coordinator._config.max_discharge_w = 23000
    coordinator._auto_apply_reserve_enabled = False
    start = datetime(2026, 7, 8, 9, 0, tzinfo=timezone.utc)
    action = SimpleNamespace(
        action="export",
        power_w=21600,
        soc=0.326,
        timestamp=start,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._set_active_export_reserve_floor_slots(
        [0.35],
        coordinator._current_schedule,
    )

    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.force_discharge_calls == [(5, 21600, False, None)]
    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "export"


def test_foxess_export_at_optimizer_reserve_switches_to_self_consumption(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.20)
    coordinator.battery_system = "foxess"
    coordinator._last_executed_action = "export"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="export", power_w=4200)
        )
    )

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_export_near_reserve_switches_to_self_consumption(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.20)
    coordinator._last_executed_action = "export"

    asyncio.run(
        coordinator._execute_optimizer_action(
            SimpleNamespace(action="export", power_w=4200)
        )
    )

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._last_executed_action == "self_consumption"


def test_tesla_force_extension_reuploads_when_tariff_window_missing(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(4)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    force_state = {
        "active": True,
        "expires_at": start + timedelta(minutes=5),
        "source": "optimizer",
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_discharge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(20, 5000, True, None)]
    assert force_state["expires_at"] == datetime(2026, 5, 3, 8, 50, tzinfo=timezone.utc)


def test_external_force_charge_refresh_cancels_service_expiry_timer(opt_module):
    """A service timer created during refresh must not be orphaned."""
    boundary_now = datetime(2026, 7, 16, 3, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: boundary_now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: boundary_now
    force_state = {
        "active": True,
        "expires_at": boundary_now + timedelta(minutes=1),
        "hardware_expires_at": boundary_now + timedelta(minutes=1),
        "source": "optimizer",
    }
    service_timer_cancellations = []
    service_expiry = boundary_now + timedelta(minutes=10, seconds=3)

    class _RefreshingBattery(_FakeBattery):
        async def force_charge(
            self,
            duration_minutes=60,
            power_w=5000,
            _extend_hardware=False,
        ):
            await super().force_charge(
                duration_minutes=duration_minutes,
                power_w=power_w,
                _extend_hardware=_extend_hardware,
            )
            force_state["cancel_expiry_timer"] = (
                lambda: service_timer_cancellations.append("cancelled")
            )
            force_state["expires_at"] = service_expiry

    battery = _RefreshingBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=boundary_now + idx * timedelta(minutes=5),
        )
        for idx in range(2)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_charge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "charge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(10, 5000, True)]
    assert service_timer_cancellations == ["cancelled"]
    assert force_state["cancel_expiry_timer"] is not None
    assert coordinator.hass.scheduled[-1][1] == service_expiry


def test_external_force_extension_timer_ignores_stale_callback(opt_module):
    """A queued coordinator timer must honor the latest shared expiry."""
    now = [datetime(2026, 7, 16, 3, 30, tzinfo=timezone.utc)]
    opt_module.dt_util.now = lambda *args, **kwargs: now[0]
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now[0]
    force_state = {
        "active": True,
        "expires_at": now[0] + timedelta(minutes=1),
        "hardware_expires_at": now[0] + timedelta(minutes=60),
        "source": "optimizer",
    }
    restore_calls = []

    async def _record_restore(*args, **kwargs):
        restore_calls.append((args, kwargs))

    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.hass.services = SimpleNamespace(async_call=_record_restore)
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=now[0] + idx * timedelta(minutes=5),
        )
        for idx in range(2)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_charge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "charge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))
    stale_callback, stale_expiry = coordinator.hass.scheduled[-1]
    now[0] += timedelta(minutes=5)
    actions.append(
        SimpleNamespace(
            action="charge",
            power_w=5000,
            timestamp=now[0] + timedelta(minutes=5),
        )
    )
    asyncio.run(coordinator._execute_optimizer_action(actions[1]))

    assert force_state["expires_at"] > stale_expiry
    asyncio.run(stale_callback(stale_expiry))
    assert restore_calls == []


def test_spread_export_force_extension_reuploads_target_power(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=1800,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(4)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    force_state = {
        "active": True,
        "expires_at": start + timedelta(minutes=5),
        "source": "optimizer",
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_discharge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(20, 1800, True, None)]


def test_target_export_force_refreshes_when_optimizer_power_changes(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.max_discharge_w = 8000
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=8000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("discharge", 60, 2190)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 8000, True, None)]
    assert coordinator._optimizer_force_state["power_w"] == 8000


def _sigenergy_active_export_refresh_fixture(
    opt_module,
    monkeypatch,
    *,
    previous_grid_export_w=2680.0,
    current_grid_export_w=2326.0,
    force_discharge_result=None,
):
    now = datetime(2026, 10, 8, 6, 25, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda *args, **kwargs: now)
    monkeypatch.setattr(
        opt_module.dt_util,
        "utcnow",
        lambda *args, **kwargs: now,
    )
    battery = _FakeBattery(force_discharge_result=force_discharge_result)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.812)
    coordinator.battery_system = "sigenergy"
    coordinator.energy_coordinator = SimpleNamespace(
        data={"battery_power": 1.7183, "grid_power": -2.67}
    )
    action = SimpleNamespace(
        action="export",
        power_w=1718.3,
        timestamp=now,
    )
    coordinator._current_schedule = SimpleNamespace(actions=[action])
    coordinator._last_optimizer_result = SimpleNamespace(
        schedule=SimpleNamespace(actions=[action]),
        grid_export_w=[current_grid_export_w],
    )
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "discharge",
        "expires_at": now + timedelta(hours=1),
        "hardware_expires_at": now + timedelta(hours=1),
        "power_w": 1718.3,
        "grid_export_limit_w": previous_grid_export_w,
        "started_at": now - timedelta(minutes=5),
        "source": "optimizer",
        "scope": "optimizer",
    }
    return coordinator, battery


def test_sigenergy_refreshes_when_only_pcc_ceiling_decreases(opt_module, monkeypatch):
    coordinator, battery = _sigenergy_active_export_refresh_fixture(
        opt_module, monkeypatch
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            coordinator._current_schedule.actions[0]
        )
    )

    assert battery.force_discharge_calls == [(5, 2326.0, True, None)]
    assert coordinator._optimizer_force_state["power_w"] == 1718.3
    assert coordinator._optimizer_force_state["grid_export_limit_w"] == 2326.0


def test_sigenergy_refreshes_when_only_pcc_ceiling_increases(opt_module, monkeypatch):
    coordinator, battery = _sigenergy_active_export_refresh_fixture(
        opt_module,
        monkeypatch,
        previous_grid_export_w=2326.0,
        current_grid_export_w=2680.0,
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            coordinator._current_schedule.actions[0]
        )
    )

    assert battery.force_discharge_calls == [(5, 2680.0, True, None)]
    assert coordinator._optimizer_force_state["power_w"] == 1718.3
    assert coordinator._optimizer_force_state["grid_export_limit_w"] == 2680.0


def test_sigenergy_refresh_records_network_clamped_pcc_ceiling(
    opt_module,
    monkeypatch,
):
    coordinator, battery = _sigenergy_active_export_refresh_fixture(
        opt_module, monkeypatch
    )

    class _Guard:
        async def async_guard_write(self, requested_w, writer):
            assert requested_w == 2326.0
            return await writer(2000.0)

    coordinator._network_export_guard = lambda: _Guard()

    asyncio.run(
        coordinator._execute_optimizer_action(
            coordinator._current_schedule.actions[0]
        )
    )

    assert battery.force_discharge_calls == [(5, 2000.0, True, None)]
    assert coordinator._optimizer_force_state["grid_export_limit_w"] == 2000.0


def test_sigenergy_does_not_refresh_when_battery_and_pcc_targets_are_unchanged(
    opt_module,
    monkeypatch,
):
    coordinator, battery = _sigenergy_active_export_refresh_fixture(
        opt_module,
        monkeypatch,
        previous_grid_export_w=2326.0,
        current_grid_export_w=2326.0,
    )

    asyncio.run(
        coordinator._execute_optimizer_action(
            coordinator._current_schedule.actions[0]
        )
    )

    assert battery.force_discharge_calls == []


def test_sigenergy_failed_pcc_refresh_keeps_prior_applied_ceiling(
    opt_module,
    monkeypatch,
):
    coordinator, battery = _sigenergy_active_export_refresh_fixture(
        opt_module,
        monkeypatch,
        force_discharge_result=False,
    )
    prior_state = dict(coordinator._optimizer_force_state)

    asyncio.run(
        coordinator._execute_optimizer_action(
            coordinator._current_schedule.actions[0]
        )
    )

    assert battery.force_discharge_calls == [(5, 2326.0, True, None)]
    assert coordinator._optimizer_force_state["active"] is True
    assert coordinator._optimizer_force_state["grid_export_limit_w"] == (
        prior_state["grid_export_limit_w"]
    )
    assert coordinator._optimizer_force_state["hardware_expires_at"] == (
        prior_state["hardware_expires_at"]
    )


def test_sigenergy_legacy_active_state_without_pcc_ceiling_refreshes_once(
    opt_module,
    monkeypatch,
):
    coordinator, battery = _sigenergy_active_export_refresh_fixture(
        opt_module, monkeypatch
    )
    coordinator._optimizer_force_state.pop("grid_export_limit_w")

    asyncio.run(
        coordinator._execute_optimizer_action(
            coordinator._current_schedule.actions[0]
        )
    )

    assert battery.force_discharge_calls == [(5, 2326.0, True, None)]
    assert coordinator._optimizer_force_state["grid_export_limit_w"] == 2326.0


def test_spread_export_force_refresh_applies_higher_target_within_grid_cap(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 20000
    coordinator._config.max_grid_export_w = 9000
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=20000,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("discharge", 60, 8899)
    coordinator._optimizer_force_state["hardware_expires_at"] = opt_module.dt_util.utcnow()

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(15, 9000, True, None)]
    assert coordinator._optimizer_force_state["power_w"] == 9000


def test_non_target_export_force_ignores_power_change_when_window_is_valid(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "tesla"
    coordinator._config.max_discharge_w = 5000
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(3)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._set_optimizer_force_state("discharge", 60, 2000)

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == []


def test_tesla_force_extension_near_tariff_boundary_extends_tariff_window(opt_module):
    boundary_now = datetime(2026, 5, 3, 8, 25, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: boundary_now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: boundary_now
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    actions = [
        SimpleNamespace(action="export", power_w=4200, timestamp=boundary_now),
        SimpleNamespace(
            action="self_consumption",
            power_w=0,
            timestamp=boundary_now + timedelta(minutes=5),
        ),
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    force_state = {
        "active": True,
        "expires_at": boundary_now,
        "source": "optimizer",
        "hardware_expires_at": boundary_now + timedelta(minutes=5),
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_discharge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == [(5, 5000, True, 10)]
    assert force_state["expires_at"] == boundary_now + timedelta(minutes=5)


def test_tesla_force_extension_skips_reupload_when_tariff_window_covers_expiry(opt_module):
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(4)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    force_state = {
        "active": True,
        "expires_at": start + timedelta(minutes=5),
        "source": "optimizer",
        "hardware_expires_at": start + timedelta(minutes=30),
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_discharge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_discharge_calls == []
    assert force_state["expires_at"] == datetime(2026, 5, 3, 8, 50, tzinfo=timezone.utc)


def test_tesla_force_extension_reapplies_export_after_unfinished_restore(opt_module):
    """Ticket 463: a stop that could not finish already undid the force.

    The planned export ended, the stop handed the Powerwall to
    self-consumption and recorded an unfinished restore, then a newer plan
    kept exporting.  The old force tariff still covers the new expiry, so an
    expiry-only check used to just extend the timer and leave the Powerwall
    in self-consumption.  The export must be re-sent instead.
    """
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    start = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    actions = [
        SimpleNamespace(
            action="export",
            power_w=4200,
            timestamp=start + idx * timedelta(minutes=5),
        )
        for idx in range(4)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    retry_cancelled = []
    force_state = {
        "active": True,
        "expires_at": start + timedelta(minutes=5),
        "source": "optimizer",
        "scope": "external",
        "commitment_eligible": False,
        "hardware_expires_at": start + timedelta(minutes=30),
        "cancel_expiry_timer": lambda: retry_cancelled.append(True),
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_discharge_state": force_state,
                "pending_tesla_restore": {
                    "reason": "one or more Tesla restore writes failed",
                },
            }
        }
    }
    coordinator._force_state_getter = lambda: {
        "active": True,
        "type": "discharge",
        "source": "optimizer",
        "commitment_eligible": False,
    }

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert len(battery.force_discharge_calls) == 1
    assert battery.force_discharge_calls[0][2] is True



def test_tesla_force_charge_does_not_reupload_same_aligned_tariff_boundary(opt_module):
    """A solve seconds after the cached boundary command must reuse its tariff."""
    boundary = datetime(2026, 7, 20, 1, 0, tzinfo=timezone.utc)
    now = boundary + timedelta(seconds=5)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now

    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.41)
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=20000,
            timestamp=boundary + idx * timedelta(minutes=5),
        )
        for idx in range(36)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    tariff_boundary = boundary + timedelta(hours=3)
    force_state = {
        "active": True,
        "type": "charge",
        "source": "optimizer",
        "expires_at": tariff_boundary + timedelta(seconds=4),
        "hardware_expires_at": tariff_boundary,
        "power_w": 20000,
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_charge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: force_state

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == []
    assert force_state["hardware_expires_at"] == tariff_boundary


def test_tesla_force_charge_reuploads_when_plan_extends_tariff_by_one_slot(opt_module):
    """A real five-minute LP extension must still roll the Tesla tariff forward."""
    now = datetime(2026, 7, 20, 1, 30, tzinfo=timezone.utc)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now

    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.41)
    actions = [
        SimpleNamespace(
            action="charge",
            power_w=20000,
            timestamp=now + idx * timedelta(minutes=5),
        )
        for idx in range(7)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)

    force_state = {
        "active": True,
        "type": "charge",
        "source": "optimizer",
        "expires_at": now + timedelta(minutes=30),
        "hardware_expires_at": now + timedelta(minutes=30),
        "power_w": 20000,
    }
    coordinator.hass.data = {
        "power_sync": {
            "entry-1": {
                "force_charge_state": force_state,
            }
        }
    }
    coordinator._force_state_getter = lambda: force_state

    asyncio.run(coordinator._execute_optimizer_action(actions[0]))

    assert battery.force_charge_calls == [(35, 20000.0, True)]


def _solar_export_capability_coordinator(opt_module, capability):
    """Coordinator whose adapter reports exactly the supplied capability."""
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._solar_export_hold = SimpleNamespace(
        capability=lambda: dict(capability)
    )
    return coordinator


_SUPPORTED_WITHOUT_LIMIT = {
    "supported": True,
    "reason": "supported",
    "adapter": "fronius_reserva.entity.block_charging.v1",
}


def test_blank_export_limit_is_reported_as_an_unset_setting(opt_module):
    coordinator = _solar_export_capability_coordinator(
        opt_module, _SUPPORTED_WITHOUT_LIMIT
    )
    coordinator._config.max_grid_export_w = None

    status = coordinator._solar_export_capability()

    assert status["supported"] is False
    assert status["reason"] == "export_limit_not_configured"


def test_zero_export_site_is_not_reported_as_a_missing_setting(opt_module):
    coordinator = _solar_export_capability_coordinator(
        opt_module, _SUPPORTED_WITHOUT_LIMIT
    )
    coordinator._config.max_grid_export_w = 0

    status = coordinator._solar_export_capability()

    assert status["supported"] is False
    assert status["reason"] == "zero_export_site"


def test_configured_export_limit_satisfies_the_capability(opt_module):
    coordinator = _solar_export_capability_coordinator(
        opt_module, _SUPPORTED_WITHOUT_LIMIT
    )
    coordinator._config.max_grid_export_w = 5000

    status = coordinator._solar_export_capability()

    assert status["supported"] is True
    assert status["export_limit_kw"] == 5.0
    assert status["export_limit_source"] == "site_setting"


def test_inverter_reported_export_limit_needs_no_site_setting(opt_module):
    coordinator = _solar_export_capability_coordinator(
        opt_module,
        {**_SUPPORTED_WITHOUT_LIMIT, "export_limit_kw": 4.5},
    )
    coordinator._config.max_grid_export_w = None

    status = coordinator._solar_export_capability()

    assert status["supported"] is True
    assert status["export_limit_kw"] == 4.5
    assert status["export_limit_source"] == "inverter_reported"


def test_unset_export_limit_warns_once_and_clears_when_configured(
    opt_module, caplog
):
    coordinator = _solar_export_capability_coordinator(
        opt_module, _SUPPORTED_WITHOUT_LIMIT
    )
    coordinator._config.max_grid_export_w = None

    with caplog.at_level(logging.WARNING, logger=opt_module.__name__):
        coordinator._solar_export_capability()
        coordinator._solar_export_capability()

    warnings = [
        record
        for record in caplog.records
        if "Maximum grid export" in record.getMessage()
    ]
    assert len(warnings) == 1

    coordinator._config.max_grid_export_w = 5000
    assert coordinator._solar_export_capability()["supported"] is True
    assert coordinator._last_solar_export_limit_notice is None


def test_unset_export_limit_rejects_every_slot_with_that_reason(opt_module):
    coordinator = _solar_export_capability_coordinator(
        opt_module, _SUPPORTED_WITHOUT_LIMIT
    )
    coordinator._config.max_grid_export_w = None

    slots = coordinator._profit_max_solar_export_slots(
        [0.40, 0.05],
        [0.50, 0.05],
        [5.0, 0.0],
        [1.0, 1.0],
        0.5,
        [False, False],
        [True, True],
    )

    assert slots == [False, False]
    status = coordinator._solar_export_capability_status
    assert status["reason"] == "export_limit_not_configured"
    assert status["rejection_counts"] == {"export_limit_not_configured": 1}


def _hold_revision_result(opt_module, actions):
    """Minimal solved-result stand-in carrying only the labelled actions."""
    return SimpleNamespace(
        feasible=True,
        schedule=SimpleNamespace(
            actions=[
                SimpleNamespace(action=action, battery_charge_w=charge_w)
                for action, charge_w in actions
            ]
        ),
    )


def test_solar_export_hold_dropped_when_repaid_by_costlier_grid_charge(
    opt_module,
):
    """#383 variant: morning solar sold at 2.4c, replenished from 9.64c grid."""
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._config.interval_minutes = 5

    import_prices = [0.1001, 0.1001, 0.0964, 0.0964]
    export_prices = [0.0241, 0.0241, 0.0204, 0.0204]
    held = [True, True, False, False]
    result = _hold_revision_result(
        opt_module,
        [
            ("solar_export", 0.0),
            ("solar_export", 0.0),
            ("charge", 25000.0),
            ("charge", 25000.0),
        ],
    )

    revised = coordinator._revise_solar_export_holds(
        result, import_prices, export_prices, held
    )

    assert revised == [False, False, False, False]


def test_solar_export_hold_kept_when_replenishment_is_genuinely_cheaper(
    opt_module,
):
    """High feed-in morning funded by a genuinely cheap grid window survives."""
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._config.interval_minutes = 5

    import_prices = [0.35, 0.35, 0.05, 0.05]
    export_prices = [0.33, 0.33, 0.03, 0.03]
    held = [True, True, False, False]
    result = _hold_revision_result(
        opt_module,
        [
            ("solar_export", 0.0),
            ("solar_export", 0.0),
            ("charge", 25000.0),
            ("charge", 25000.0),
        ],
    )

    revised = coordinator._revise_solar_export_holds(
        result, import_prices, export_prices, held
    )

    assert revised == held


def test_solar_export_hold_ignores_grid_charging_before_the_hold(opt_module):
    """Deferred solar cannot displace grid charging already behind it."""
    coordinator = _sigenergy_profit_max_coordinator(opt_module)
    coordinator._config.interval_minutes = 5

    import_prices = [0.0964, 0.0964, 0.1001, 0.1001]
    export_prices = [0.0204, 0.0204, 0.0241, 0.0241]
    held = [False, False, True, True]
    result = _hold_revision_result(
        opt_module,
        [
            ("charge", 25000.0),
            ("charge", 25000.0),
            ("solar_export", 0.0),
            ("solar_export", 0.0),
        ],
    )

    revised = coordinator._revise_solar_export_holds(
        result, import_prices, export_prices, held
    )

    assert revised == held


def test_confirmed_no_solar_site_suppresses_missing_forecast_warning(opt_module):
    coordinator = _coordinator(opt_module, "octopus")
    coordinator._solar_forecaster = SimpleNamespace(
        no_solar_installed=True, last_forecast_source="no_solar_installed"
    )
    coordinator._has_solar_forecast = False
    assert coordinator._get_warnings() == []
    coordinator._record_solar_forecast_availability([0.0, 0.0])
    assert coordinator._get_warnings() == []

    coordinator._solar_forecaster.no_solar_installed = False
    coordinator._solar_forecaster.last_forecast_source = None
    coordinator._record_solar_forecast_availability([0.0, 0.0])
    assert [warning["type"] for warning in coordinator._get_warnings()] == ["no_solar_forecast"]


def _foxess_preserve_restore_handler(coordinator, energy, force_state, *, superseded=False):
    """Run the real FoxESS restore branch against the execution coordinator."""
    path = COMPONENT_ROOT / "__init__.py"
    tree = ast.parse(path.read_text())
    handler = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_restore_normal"
    )
    branch = next(
        node for node in handler.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name) and node.test.id == "is_foxess"
    )
    wrapper = ast.parse("async def restore():\n    pass\n")
    wrapper.body[0].body = branch.body
    ast.fix_missing_locations(wrapper)
    entry_data = coordinator.hass.data["power_sync"][coordinator.entry_id]
    entry_data.update(foxess_coordinator=energy, optimization_coordinator=coordinator)
    namespace = {
        "hass": coordinator.hass,
        "entry": SimpleNamespace(entry_id=coordinator.entry_id),
        "DOMAIN": "power_sync",
        "opt_coordinator": coordinator,
        "force_charge_state": force_state,
        "force_discharge_state": {"active": False, "expires_at": None},
        "_restore_superseded": lambda _stage: superseded,
        "_restore_completed": lambda: None,
        "_restore_not_completed": lambda _reason: None,
        "suppress_notification": True,
        "async_dispatcher_send": lambda *_args: None,
        "persist_force_mode_state": lambda: asyncio.sleep(0),
        "HomeAssistantError": RuntimeError,
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(wrapper, str(path), "exec"), namespace)
    return namespace["restore"]


class _FoxessPreserveEnergy(_FakeEnergyCoordinator):
    def __init__(self):
        super().__init__()
        self.work_mode = "Self Use"
        self.hold_result = True
        self.restore_result = True

    async def set_no_discharge_mode(self):
        self.no_discharge_calls += 1
        if isinstance(self.hold_result, Exception):
            raise self.hold_result
        if self.hold_result:
            self.work_mode = "Backup"
        return self.hold_result

    async def restore_normal(self):
        if self.restore_result:
            self.work_mode = "Self Use"
        return self.restore_result


@pytest.mark.parametrize("hold_failure", [None, False, TimeoutError("hold timed out")])
def test_foxess_ev_preserve_reapplied_after_manual_force_restore(opt_module, hold_failure):
    """A pre-force Backup acknowledgement cannot survive a Self Use restore."""
    async def run():
        battery = _FakeBattery()
        coordinator = _execution_coordinator(opt_module, battery, soc=0.83)
        coordinator.battery_system = "foxess"
        energy = _FoxessPreserveEnergy()
        coordinator.energy_coordinator = energy
        _enable_scheduled_ev_preserve(coordinator)
        action = SimpleNamespace(action="self_consumption", power_w=0)
        force_state = {"active": False, "source": "user", "type": "charge"}
        coordinator._force_state_getter = lambda: force_state
        restore = _foxess_preserve_restore_handler(coordinator, energy, force_state)

        await coordinator._execute_optimizer_action(action)
        assert energy.work_mode == "Backup"
        assert coordinator._last_executed_action == "no_discharge"

        # Manual charge owns hardware until its expiry/restore, even though
        # preservation remains requested throughout the charging session.
        force_state["active"] = True
        energy.work_mode = "Force Charge"
        await coordinator._execute_optimizer_action(action)
        assert energy.no_discharge_calls == 1
        assert energy.work_mode == "Force Charge"

        await restore()
        assert force_state["active"] is False
        assert energy.work_mode == "Self Use"
        assert coordinator._scheduled_ev_no_discharge_active is False
        assert coordinator._last_executed_action != "no_discharge"

        if hold_failure is not None:
            energy.hold_result = hold_failure
            await coordinator._execute_optimizer_action(action)
            assert energy.work_mode == "Self Use"
            assert coordinator._scheduled_ev_no_discharge_active is False
            assert coordinator._last_executed_action != "no_discharge"

        energy.hold_result = True
        await coordinator._execute_optimizer_action(action)
        assert energy.no_discharge_calls == (2 if hold_failure is None else 3)
        assert energy.work_mode == "Backup"
        assert coordinator._scheduled_ev_no_discharge_active is True
        assert coordinator._last_executed_action == "no_discharge"

    asyncio.run(run())


@pytest.mark.parametrize("superseded", [False, True])
def test_foxess_ev_preserve_restore_failure_or_supersession_keeps_state(opt_module, superseded):
    async def run():
        coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.83)
        coordinator.battery_system = "foxess"
        energy = _FoxessPreserveEnergy()
        coordinator.energy_coordinator = energy
        _enable_scheduled_ev_preserve(coordinator)
        await coordinator._execute_optimizer_action(
            SimpleNamespace(action="self_consumption", power_w=0)
        )
        force_state = {"active": True, "source": "user", "type": "charge"}
        restore = _foxess_preserve_restore_handler(
            coordinator, energy, force_state, superseded=superseded
        )
        energy.restore_result = superseded
        if superseded:
            await restore()
        else:
            with pytest.raises(RuntimeError, match="did not confirm"):
                await restore()
        assert force_state["active"] is True
        assert coordinator._scheduled_ev_no_discharge_active is True
        assert coordinator._last_executed_action == "no_discharge"

    asyncio.run(run())


def test_tesla_idle_refresh_never_pulses_the_restore_baseline(opt_module):
    class ReservePulseBattery(_FakeBattery):
        async def set_self_consumption_mode(self, *, idle_reserve=None):
            self.backup_reserve_calls.extend(
                (21, 20) if idle_reserve is None else (idle_reserve + 1, idle_reserve)
            )
            return True

        async def set_tesla_idle_hold(self, reserve):
            self.backup_reserve_calls.append(reserve)
            return await self.set_self_consumption_mode(idle_reserve=reserve)

    battery = ReservePulseBattery(backup_reserve=27)
    coordinator = _execution_coordinator(opt_module, battery, soc=0.265)
    coordinator._last_executed_action = "idle"
    coordinator._pre_idle_backup_reserve = 20
    coordinator._idle_hold_reserve = 27

    assert asyncio.run(coordinator._set_idle_hold_mode(battery))
    assert battery.backup_reserve_calls == [27, 28, 27]
    assert coordinator._idle_hold_reserve == 27
    assert coordinator._pre_idle_backup_reserve == 20

    assert asyncio.run(coordinator._restore_pre_idle_backup_reserve(battery))
    assert battery.backup_reserve_calls == [27, 28, 27, 20]
    assert coordinator._idle_hold_reserve is None
    assert coordinator._pre_idle_backup_reserve is None


def test_goodwe_ev_grid_hold_blocks_discharge_not_self_consumption(opt_module):
    """Ticket 477: a plain GoodWe IDLE is self-consumption, which lets the
    battery feed a car charging from the grid. The optimiser's EV hold must
    use the conserve (no-discharge) hold instead."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "goodwe"
    coordinator._config.backup_reserve = 0.20
    conserve_calls = []

    async def set_backup_mode():
        conserve_calls.append(True)
        return True

    coordinator.energy_coordinator = SimpleNamespace(set_backup_mode=set_backup_mode)

    action = SimpleNamespace(
        action="idle", power_w=0, reason=opt_module.EV_GRID_BATTERY_HOLD_REASON
    )
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert conserve_calls == [True]
    assert battery.self_consumption_calls == 0
    assert coordinator._last_executed_action == "idle"
    assert coordinator._idle_ev_grid_hold_applied is True


def test_idle_hold_kind_change_is_not_deduplicated(opt_module):
    """Both holds record "idle"; the cached-action dedup must still notice
    a switch between a plain IDLE and an EV-charging hold."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    ev_hold = SimpleNamespace(
        action="idle", reason=opt_module.EV_GRID_BATTERY_HOLD_REASON
    )
    plain = SimpleNamespace(action="idle", reason=None)

    coordinator._idle_ev_grid_hold_applied = False
    assert coordinator._idle_hold_kind_changed(ev_hold, "idle") is True
    assert coordinator._idle_hold_kind_changed(plain, "idle") is False
    coordinator._idle_ev_grid_hold_applied = True
    assert coordinator._idle_hold_kind_changed(plain, "idle") is True
    assert coordinator._idle_hold_kind_changed(ev_hold, "idle") is False
    assert coordinator._idle_hold_kind_changed(plain, "self_consumption") is False


# Ticket 483: owner-approved "Block battery export" control.


def _saving_session_export_coordinator(opt_module):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._config.min_export_price = 0.0
    coordinator._saving_session_coordinator = SimpleNamespace(
        data={
            "sessions": [
                SimpleNamespace(
                    joined=True,
                    session_type="saving",
                    start=datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc),
                    end=datetime(2026, 5, 3, 8, 35, tzinfo=timezone.utc),
                )
            ]
        }
    )
    return coordinator


def test_block_battery_export_removes_every_planned_export_slot_ticket_483(
    opt_module,
):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    prices = [0.0, 0.10, 0.50, 1.20]
    assert coordinator._battery_export_allowed_slots(4, prices) == [
        False, True, True, True,
    ]

    coordinator._config.block_battery_export = True

    assert coordinator._battery_export_allowed_slots(4, prices) == [False] * 4
    assert coordinator._priority_export_slots_for_run(4, prices) == [False] * 4


def test_block_battery_export_overrides_saving_session_export_ticket_483(
    opt_module,
):
    coordinator = _saving_session_export_coordinator(opt_module)
    assert coordinator._battery_export_allowed_slots(1, [0.0]) == [True]
    assert coordinator._priority_export_slots_for_run(1, [0.0]) == [True]

    coordinator._config.block_battery_export = True

    assert coordinator._battery_export_allowed_slots(1, [0.0]) == [False]
    assert coordinator._priority_export_slots_for_run(1, [0.0]) == [False]


def test_block_battery_export_defaults_off_ticket_483(opt_module):
    assert opt_module.OptimizationConfig().block_battery_export is False
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._config.block_battery_export = "true"  # never truthy-coerced
    assert coordinator._user_blocks_battery_export() is False


@pytest.mark.parametrize(
    ("payload", "expected"),
    [(True, True), ("true", True), (False, False), ("false", False)],
)
def test_set_settings_persists_block_battery_export_ticket_483(
    opt_module, payload, expected
):
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    coordinator._config.block_battery_export = not expected
    updates, _, background_tasks = _prepare_enabled_settings_coordinator(coordinator)

    result = asyncio.run(
        coordinator.set_settings({"block_battery_export": payload})
    )

    assert result["success"] is True
    assert coordinator._config.block_battery_export is expected
    assert coordinator._user_blocks_battery_export() is expected
    assert updates[-1]["options"]["optimization_block_battery_export"] is expected
    assert background_tasks == ["powersync_settings_reoptimize"]


@pytest.mark.parametrize(
    ("before", "payload", "expected"),
    [(False, True, True), (False, "true", False), (True, False, False), (True, True, True)],
)
def test_set_settings_persists_export_limit_enforced_ticket_244(
    opt_module, before, payload, expected
):
    """The dashboard saves through the running optimiser, not the entry."""
    key = "optimization_export_limit_enforced"
    sys.modules["power_sync.const"].CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED = key
    coordinator = _coordinator(opt_module, "octopus", profit_max=False)
    updates, _, background_tasks = _prepare_enabled_settings_coordinator(coordinator)
    coordinator._entry.options = {**coordinator._entry.options, key: before}

    result = asyncio.run(coordinator.set_settings({"export_limit_enforced": payload}))

    assert result["success"] is True
    if before is expected:
        assert updates == []
        assert background_tasks == []
    else:
        assert updates[-1]["options"][key] is expected
        assert background_tasks == ["powersync_settings_reoptimize"]


def test_block_battery_export_reports_blocked_price_policy_ticket_483(opt_module):
    coordinator = _execution_coordinator(opt_module, _FakeBattery(), soc=0.8)
    coordinator._config.min_export_price = 0.0
    coordinator._config.block_battery_export = True
    now = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    coordinator._last_settlement_export_prices = [1.50]
    coordinator._last_export_prices = [1.50]
    coordinator._last_price_timestamps = [now]

    status = coordinator._battery_export_price_status(SimpleNamespace(timestamp=now))

    assert status["price_allows_battery_export"] is False
    assert status["enabled"] is True
    assert status["reason"] == "blocked_by_setting"


def test_block_battery_export_restores_active_optimizer_export_ticket_483(
    opt_module, monkeypatch
):
    """A cached high-price export plan must not run once the block is on."""
    battery = _FakeBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.battery_system = "fronius_reserva"
    coordinator._enabled = True
    coordinator._config.min_export_price = 0.0
    coordinator._config.block_battery_export = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator.get_api_data = lambda: {"ok": True}
    coordinator._track_actual_cost = lambda: None
    boundary = datetime(2026, 5, 3, 11, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: boundary)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: boundary)
    coordinator._current_schedule = SimpleNamespace(actions=[
        SimpleNamespace(action="export", power_w=4000, timestamp=boundary),
        SimpleNamespace(
            action="self_consumption", power_w=0,
            timestamp=boundary + timedelta(minutes=5),
        ),
    ])
    coordinator._last_price_timestamps = [boundary]
    coordinator._last_settlement_export_prices = [1.50]
    coordinator._last_executed_action = "export"
    coordinator._boundary_execution = {
        "slot_start": boundary - timedelta(minutes=5),
        "slot_end": boundary, "action": "export", "was_forced": True,
    }
    coordinator._optimizer_force_state = {
        "active": True, "type": "discharge", "power_w": 4000,
        "expires_at": boundary + timedelta(minutes=3),
        "hardware_expires_at": boundary + timedelta(minutes=3),
        "started_at": boundary - timedelta(minutes=2),
        "source": "optimizer", "scope": "optimizer",
    }

    assert asyncio.run(coordinator._async_update_data()) == {"ok": True}

    assert battery.force_discharge_calls == []
    assert battery.self_consumption_calls == 1
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._last_executed_planned_action == "export"
    assert coordinator._last_executed_action == "self_consumption"


def test_zerohero_tariff_showing_super_export_prices_bucket_overflow_at_base(
    opt_module,
    monkeypatch,
):
    """A tariff with 10c across 18-21 must not value all window export at 10c."""
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 12, 13, 17, 0, tzinfo=aest)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: start)
    coordinator = _coordinator(opt_module, "globird")
    tariff = {
        "plan_name": "Zerohero",
        "buy_rates": {"PEAK": 0.53, "FREE": 0.0},
        "sell_rates": {"SUPER": 0.10, "PEAK_FIT": 0.02, "FREE": 0.0},
        "tou_periods": {
            "SUPER": [{"fromHour": 18, "fromMinute": 0, "toHour": 21, "toMinute": 0}],
            "PEAK_FIT": [
                {"fromHour": 16, "fromMinute": 0, "toHour": 18, "toMinute": 0},
                {"fromHour": 21, "fromMinute": 0, "toHour": 23, "toMinute": 0},
            ],
            "FREE": [{"fromHour": 11, "fromMinute": 0, "toHour": 14, "toMinute": 0}],
        },
    }
    coordinator._get_tou_tariff_schedule = lambda: tariff
    n = 6 * 12
    timestamps = [start + timedelta(minutes=5 * idx) for idx in range(n)]
    coordinator._last_price_timestamps = timestamps
    export_prices = [
        0.10 if 18 <= ts.hour < 21 else 0.02 for ts in timestamps
    ]
    settlement_prices = list(export_prices)

    coordinator._apply_zerohero_optimizer_inputs([0.53] * n, export_prices)
    coordinator._rebase_zerohero_inclusive_export_prices(settlement_prices)

    window = [idx for idx, ts in enumerate(timestamps) if 18 <= ts.hour < 21]
    assert window
    for idx in window:
        # Base 2c plus a capped 8c top-up: 10c only for the 15 kWh bucket.
        assert export_prices[idx] == pytest.approx(0.02)
        assert settlement_prices[idx] == pytest.approx(0.02)
        assert coordinator._last_zerohero_bonus_prices[idx] == pytest.approx(0.08)
    assert coordinator._last_zerohero_bonus_cap_kwh == pytest.approx(15.0)
    assert export_prices[0] == pytest.approx(0.02)

    # A 5c minimum export price must judge the payable 2c + 8c bucket price,
    # not the rebased 2c base, while the bucket has room.
    coordinator._config.min_export_price = 0.05
    allowed = coordinator._battery_export_allowed_slots(n, settlement_prices)
    assert all(allowed[idx] for idx in window)
    assert not any(allowed[idx] for idx in range(n) if idx not in window)
    priority = coordinator._priority_export_slots_for_run(n, settlement_prices)
    assert all(priority[idx] for idx in window)

    # Once today's bucket is spent the window still prices at the 2c base.
    coordinator._actual_zerohero_bonus_export_kwh_today = 15.0
    spent_prices = [0.10 if 18 <= ts.hour < 21 else 0.02 for ts in timestamps]
    coordinator._apply_zerohero_optimizer_inputs([0.53] * n, spent_prices)
    assert all(spent_prices[idx] == pytest.approx(0.02) for idx in window)
    assert not any(coordinator._last_zerohero_bonus_prices[idx] for idx in window)


def test_cost_neutral_daily_target_replaces_supply_charge_each_day(opt_module):
    """ZeroHero example: $1.64 supply less an expected $1 credit = $0.64."""
    coordinator = _cost_neutral_accounting_coordinator(
        opt_module,
        "globird",
        supply_charge=1.64,
    )
    local_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 12, 13, 22, 0, tzinfo=local_tz)
    timestamps = [now + timedelta(hours=idx) for idx in range(4)]

    def _caps():
        plan, status = coordinator._cost_neutral_solve_inputs(
            now=now,
            timestamps=timestamps,
            import_prices=[0.0] * 4,
            export_prices=[0.10] * 4,
            export_bonus_prices=None,
            export_bonus_cap_kwh=None,
            import_bonus_prices=None,
            import_bonus_cap_kwh=None,
            solar=[0.0] * 4,
            load=[0.0] * 4,
            current_soc=0.5,
        )
        return plan.earnings_caps_by_day, status

    caps, status = _caps()
    assert caps == pytest.approx({"2026-12-13": 1.64, "2026-12-14": 1.64})
    assert status["supply_charge"]["source"] == "configured_daily"

    coordinator._entry.options["cost_neutral_daily_target"] = 0.64
    caps, status = _caps()
    # Applies to every day independently; a missed credit never carries over.
    assert caps == pytest.approx({"2026-12-13": 0.64, "2026-12-14": 0.64})
    assert status["supply_charge"] == {
        "value": pytest.approx(0.64),
        "source": "cost_neutral_target",
    }

    coordinator._entry.options["cost_neutral_daily_target"] = 0.0
    caps, _status = _caps()
    assert caps == pytest.approx({"2026-12-13": 0.0, "2026-12-14": 0.0})

    coordinator._entry.options["cost_neutral_daily_target"] = None
    caps, status = _caps()
    assert caps == pytest.approx({"2026-12-13": 1.64, "2026-12-14": 1.64})
    assert status["supply_charge"]["source"] == "configured_daily"


def test_cost_neutral_daily_target_setting_persists_clears_and_validates(
    opt_module,
):
    coordinator = _coordinator(opt_module, "globird")
    updates, run_calls, background_tasks = _prepare_enabled_settings_coordinator(
        coordinator
    )

    result = asyncio.run(
        coordinator.set_settings({"cost_neutral_daily_target": 0.64})
    )
    assert result["success"] is True
    assert result["changes"] == ["cost_neutral_daily_target: 0.64"]
    assert updates[-1]["options"]["cost_neutral_daily_target"] == pytest.approx(0.64)
    assert updates[-1]["data"]["cost_neutral_daily_target"] == pytest.approx(0.64)
    assert background_tasks[-1] == "powersync_settings_reoptimize"

    result = asyncio.run(
        coordinator.set_settings({"cost_neutral_daily_target": None})
    )
    assert result["success"] is True
    assert result["changes"] == [
        "cost_neutral_daily_target: daily supply charge"
    ]
    assert updates[-1]["options"]["cost_neutral_daily_target"] is None

    writes_before = len(updates)
    for bad in (-0.5, 25, True, "abc"):
        result = asyncio.run(
            coordinator.set_settings({"cost_neutral_daily_target": bad})
        )
        assert result["success"] is False
        assert "Cost Neutral daily target" in result["error"]
    assert len(updates) == writes_before


@pytest.mark.parametrize('soc', [90, 100])
def test_plain_idle_renews_zero_hold_without_resuming(opt_module, soc):
    """Ticket 480: a repeat idle cycle must not cancel its own 0 W idle lease.

    It was treated as a stale optimizer force charge: "LP changed mind
    (charge → idle)" resumed normal operation, or the grid-charge cap
    cancelled it at 100%, so the battery discharged during every idle slot.
    """
    coordinator, battery, state, holds, runtime = _full_free_import_site(opt_module, price=0.30)
    coordinator._entry.entry_id = coordinator.entry_id
    runtime['powerwall_local']['coordinator'].data.soc = soc
    idle = SimpleNamespace(action='idle', power_w=0, timestamp=datetime.now(timezone.utc))
    run = lambda action: asyncio.run(coordinator._execute_optimizer_action(action))

    run(idle)
    run(idle)
    assert len(holds) == 2
    assert battery.restore_normal_calls == 0
    assert battery.self_consumption_calls == 0
    assert state['active'] is True
    assert coordinator._last_executed_action == 'idle'

    # Leaving idle still releases the lease.
    run(SimpleNamespace(action='self_consumption', power_w=0, timestamp=datetime.now(timezone.utc)))
    assert battery.restore_normal_calls == 1
    assert coordinator._last_executed_action == 'self_consumption'
    assert len(holds) == 2


@pytest.mark.parametrize('soc', [79.8, 90])
def test_ev_preserve_toggle_keeps_zero_watt_idle_hold(opt_module, soc):
    """Ticket 480: an EV preserve request must not release the 0 W idle hold.

    At 79.8% it was swapped for the backup-reserve hold. The Powerwall fed the
    car while the reserve was written, then the request cleared and it repeated.
    """
    coordinator, battery, state, holds, runtime = _full_free_import_site(opt_module, price=0.30)
    coordinator._entry.entry_id = coordinator.entry_id
    runtime['powerwall_local']['coordinator'].data.soc = soc
    coordinator._get_battery_state = lambda: _async_value((soc / 100, 13.5))
    reserve_holds = []
    zero_hold_mode = coordinator._set_idle_hold_mode

    async def hold_mode(target, preserve_charge=False):
        if preserve_charge:
            reserve_holds.append(soc)
            return True
        return await zero_hold_mode(target)

    coordinator._set_idle_hold_mode = hold_mode
    preserve = {'active': False}
    coordinator._scheduled_ev_preserve_active = lambda: preserve['active']
    idle = SimpleNamespace(action='idle', power_w=0, timestamp=datetime.now(timezone.utc))
    run = lambda action: asyncio.run(coordinator._execute_optimizer_action(action))

    run(idle)
    for active in (True, False, True, False, True):
        preserve['active'] = active
        run(idle)
        assert state['active'] is True
        assert coordinator._last_executed_action == 'idle'
    assert len(holds) == 6
    assert reserve_holds == []
    assert battery.restore_normal_calls == 0 and battery.self_consumption_calls == 0

    # A refused renewal still blocks discharge through the preserve hold.
    async def refused():
        return False

    runtime['async_zero_power_optimizer_idle'] = refused
    run(idle)
    assert reserve_holds == [soc]
    assert coordinator._last_executed_action == 'no_discharge'


def _tesla_optimizer_discharge_lease(opt_module, tariff_minutes: int):
    """Start an optimizer-owned Tesla discharge whose tariff runs past its timer."""
    start = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)
    shared_state = {"active": False, "type": "discharge", "source": "optimizer"}

    class TeslaSharedStateBattery(_FakeBattery):
        async def force_discharge(self, *args, **kwargs):
            result = await super().force_discharge(*args, **kwargs)
            minutes = kwargs.get("duration_minutes", args[0] if args else 0)
            now = opt_module.dt_util.utcnow()
            shared_state.update(
                {
                    "active": True,
                    "type": "discharge",
                    "source": "optimizer",
                    "scope": "optimizer",
                    "commitment_eligible": True,
                    "command_status": "accepted",
                    "started_at": start,
                    "expires_at": now + timedelta(minutes=minutes),
                    "hardware_expires_at": start + timedelta(minutes=tariff_minutes),
                }
            )
            return True if result is None else result

    battery = TeslaSharedStateBattery()
    coordinator = _execution_coordinator(opt_module, battery, soc=0.80)
    coordinator.hass.data = {
        "power_sync": {"entry-1": {"force_discharge_state": shared_state}}
    }
    coordinator._force_state_getter = lambda: shared_state
    coordinator._force_state_clearer = lambda: shared_state.update(active=False)
    return start, shared_state, battery, coordinator


def _export_slots(coordinator, first: datetime, count: int):
    actions = [
        SimpleNamespace(
            action="export", power_w=5_000, timestamp=first + idx * timedelta(minutes=5)
        )
        for idx in range(count)
    ]
    coordinator._current_schedule = SimpleNamespace(actions=actions)
    coordinator._last_price_timestamps = [a.timestamp for a in actions]
    coordinator._last_export_prices = [0.20] * count
    coordinator._last_battery_export_allowed_slots = [True] * count
    coordinator._last_priority_export_slots = [True] * count
    return actions


def _run_at(opt_module, when, coro_factory):
    original_now = opt_module.dt_util.now
    original_utcnow = opt_module.dt_util.utcnow
    try:
        opt_module.dt_util.now = lambda *args, **kwargs: when
        opt_module.dt_util.utcnow = lambda *args, **kwargs: when
        asyncio.run(coro_factory())
    finally:
        opt_module.dt_util.now = original_now
        opt_module.dt_util.utcnow = original_utcnow


def test_tesla_optimizer_discharge_moves_timer_inside_uploaded_tariff(opt_module):
    """Ticket 21: a later restore time inside the tariff must not re-send settings.

    Each 5-minute boundary moved the desired end a few minutes later. The
    optimizer lease held the service countdown rather than the uploaded
    tariff end, so every boundary re-sent the grid rule, operation mode,
    tariff and reserve pulse although the tariff already covered it.
    """
    start, shared_state, battery, coordinator = _tesla_optimizer_discharge_lease(
        opt_module, tariff_minutes=90
    )
    actions = _export_slots(coordinator, start, 6)
    _run_at(opt_module, start, lambda: coordinator._execute_optimizer_action(actions[0]))
    assert len(battery.force_discharge_calls) == 1
    first_expiry = shared_state["expires_at"]

    later = start + timedelta(minutes=5)
    actions = _export_slots(coordinator, later, 8)
    _run_at(opt_module, later, lambda: coordinator._execute_optimizer_action(actions[0]))

    assert len(battery.force_discharge_calls) == 1
    assert shared_state["expires_at"] > first_expiry + timedelta(minutes=1)
    assert shared_state["expires_at"] <= shared_state["hardware_expires_at"]
    assert callable(shared_state.get("cancel_expiry_timer"))
    assert coordinator._optimizer_force_state["expires_at"] == shared_state["expires_at"]


def test_tesla_optimizer_discharge_reuploads_when_tariff_ends_first(opt_module):
    """The timer-only path never stretches the restore time past the tariff."""
    start, shared_state, battery, coordinator = _tesla_optimizer_discharge_lease(
        opt_module, tariff_minutes=30
    )
    actions = _export_slots(coordinator, start, 6)
    _run_at(opt_module, start, lambda: coordinator._execute_optimizer_action(actions[0]))

    later = start + timedelta(minutes=5)
    actions = _export_slots(coordinator, later, 12)
    _run_at(opt_module, later, lambda: coordinator._execute_optimizer_action(actions[0]))

    assert len(battery.force_discharge_calls) == 2
    assert battery.force_discharge_calls[1][2] is True


def _ending_grid_charge(
    opt_module, *, soc=0.52, preserve=True, reserve_ok=True, restore_ok=True,
    lp_action="self_consumption", cap=None, native_pending=False, user_force=False,
):
    """Tesla grid charge ending while an EV preserve request may be active."""
    calls = []

    class Battery(_FakeBattery):
        async def restore_normal(self, *, force_restore=False, keep_reserve=False):
            calls.append(("restore", keep_reserve))
            return restore_ok

        async def set_backup_reserve(self, percent):
            calls.append(("reserve", percent, bool(state["active"])))
            if user_force:
                state.update(active=True, type="discharge", source="user")
            return reserve_ok

        async def set_tesla_idle_hold(self, reserve):
            calls.append(("hold", reserve))
            return True

    battery = Battery()
    coordinator = _execution_coordinator(opt_module, battery, soc=soc)
    coordinator._entry.entry_id = coordinator.entry_id
    coordinator._startup_backup_reserve = 6
    coordinator._last_executed_action = "charge"
    state = {"active": True, "type": "charge", "source": "optimizer", "scope": "external"}
    coordinator._force_state_getter = lambda: dict(state)
    coordinator._force_state_clearer = lambda: state.update(active=False)
    coordinator._scheduled_ev_preserve_active = lambda: preserve
    if native_pending:
        coordinator.hass.data["power_sync"] = {
            coordinator.entry_id: {"powerwall_native_max_charge": SimpleNamespace(pending=True)}
        }
    if cap is not None:
        coordinator._grid_charge_soc_cap_reached = lambda *_args: _async_value((True, soc, cap))
    action = SimpleNamespace(
        action=lp_action, power_w=0, timestamp=datetime.now(timezone.utc)
    )
    asyncio.run(coordinator._execute_optimizer_action(action))
    return coordinator, calls


def test_grid_charge_end_keeps_ev_hold_reserve(opt_module):
    """Ticket 480: the reserve fell to 6% between a grid charge and the EV hold."""
    coordinator, calls = _ending_grid_charge(opt_module)

    # The reserve is raised while the charge is still running, and stays there.
    assert calls == [("reserve", 52, True), ("restore", True), ("hold", 52)]
    assert coordinator._last_executed_action == "no_discharge"
    assert coordinator._pre_idle_backup_reserve == 6


def test_grid_charge_cap_keeps_ev_hold_reserve(opt_module):
    coordinator, calls = _ending_grid_charge(opt_module, lp_action="charge", cap=0.52)

    assert calls == [("reserve", 52, True), ("restore", True), ("hold", 52)]
    assert coordinator._last_executed_action == "no_discharge"


@pytest.mark.parametrize("kwargs", [{}, {"lp_action": "charge", "cap": 0.52}])
def test_user_force_during_reserve_write_is_not_cancelled(opt_module, kwargs):
    _coordinator_, calls = _ending_grid_charge(opt_module, user_force=True, **kwargs)

    assert calls == [("reserve", 52, True)]


@pytest.mark.parametrize(
    "kwargs", [{"preserve": False}, {"soc": 0.90}, {"soc": 0.06}, {"native_pending": True}]
)
def test_grid_charge_end_without_usable_reserve_hold_is_unchanged(opt_module, kwargs):
    _coordinator_, calls = _ending_grid_charge(opt_module, **kwargs)

    assert calls[0] == ("restore", False)


def test_grid_charge_end_falls_back_when_reserve_write_fails(opt_module):
    _coordinator_, calls = _ending_grid_charge(opt_module, reserve_ok=False)

    assert calls[:2] == [("reserve", 52, True), ("restore", False)]
    assert calls[-1] == ("hold", 52)


def test_failed_charge_release_keeps_normal_reserve_as_restore_target(opt_module):
    coordinator, calls = _ending_grid_charge(opt_module, restore_ok=False)

    assert calls == [("reserve", 52, True), ("restore", True)]
    assert coordinator._pre_idle_backup_reserve == 6
    # The next normal restore can still lower it again.
    assert asyncio.run(
        coordinator._restore_pre_idle_backup_reserve(coordinator._executor.battery_controller)
    )
    assert calls[-1][:2] == ("reserve", 6)


@pytest.mark.parametrize(
    ("tariff_minutes", "timer_offset", "safe_minutes", "expected_offset", "resends"),
    [
        # 31 Dec log: 65 min from 17:25:00.017 ends milliseconds after the tariff.
        (90, timedelta(minutes=88), 85, timedelta(minutes=90), 0),
        # 17:25:56: the service timer sat 9 s past the tariff end.
        (90, timedelta(minutes=90, seconds=9), 84, timedelta(minutes=89), 0),
        # 17:31:06: whole-minute rounding shortened the end by 4 s.
        (120, timedelta(minutes=92, seconds=4), 87, timedelta(minutes=92), 0),
        # 17:30:00: the tariff really is too short.
        (90, timedelta(minutes=90), 87, None, 1),
        # A real reserve-safe shortening still re-sends the command.
        (90, timedelta(minutes=80), 70, None, 1),
    ],
)
def test_tesla_optimizer_discharge_ignores_seconds_of_expiry_skew(
    opt_module, tariff_minutes, timer_offset, safe_minutes, expected_offset, resends
):
    """Ticket 21: seconds of rounding must not re-send every Tesla setting."""
    start, shared_state, battery, coordinator = _tesla_optimizer_discharge_lease(
        opt_module, tariff_minutes=tariff_minutes
    )
    actions = _export_slots(coordinator, start, 6)
    _run_at(opt_module, start, lambda: coordinator._execute_optimizer_action(actions[0]))
    assert len(battery.force_discharge_calls) == 1
    shared_state["expires_at"] = start + timer_offset
    coordinator._optimizer_force_state["expires_at"] = start + timer_offset
    coordinator._optimizer_force_state["hardware_expires_at"] = start + timer_offset

    later = start + timedelta(minutes=5, milliseconds=17)
    actions = _export_slots(coordinator, start + timedelta(minutes=5), 24)
    coordinator._targetless_export_safe_duration = lambda *args, **kwargs: (
        safe_minutes,
        0.2,
    )
    _run_at(opt_module, later, lambda: coordinator._execute_optimizer_action(actions[0]))

    assert len(battery.force_discharge_calls) == 1 + resends
    if expected_offset is not None:
        assert abs(shared_state["expires_at"] - (start + expected_offset)) < timedelta(
            seconds=1
        )
        assert shared_state["expires_at"] <= shared_state["hardware_expires_at"]


def _moved_tesla_charge(opt_module, plan, prices, *, ran=6, tariff_left=9, **state):
    """A confirmed tariff charge as the Tesla service records it (ticket 21)."""
    now = datetime(2026, 12, 31, 1, 21, tzinfo=timezone.utc)
    slot = now - timedelta(minutes=1)
    coordinator, battery = _charge_plan(opt_module, plan, prices, slot)
    opt_module.dt_util.now = lambda *args, **kwargs: now
    opt_module.dt_util.utcnow = lambda *args, **kwargs: now
    coordinator._last_grid_charge_pre_blackout_allowed = [True] * len(plan)
    coordinator._last_grid_charge_blackout_slots = [False] * len(plan)
    coordinator._config.max_charge_w = 20000
    coordinator._last_executed_action = "charge"
    force = {
        "active": True, "type": "charge", "source": "optimizer", "power_w": 20000,
        "command_status": "accepted", "readback_confirmed": True,
        "started_at": now - timedelta(minutes=ran),
        "expires_at": now + timedelta(minutes=tariff_left),
        "hardware_expires_at": now + timedelta(minutes=tariff_left),
        "cancel_expiry_timer": None, **state,
    }
    coordinator.hass.data = {"power_sync": {"entry-1": {"force_charge_state": force}}}
    # The service getter reports no commitment fields for a charge.
    coordinator._force_state_getter = lambda: {
        key: force[key] for key in ("active", "type", "source", "expires_at", "power_w")
    }
    coordinator._force_state_clearer = lambda: force.update(active=False)
    moved = []
    coordinator._extend_tesla_optimizer_force_timer = (
        lambda _state, expiry, kind: moved.append(((expiry - now).total_seconds() / 60, kind))
    )
    return coordinator, battery, moved


def _run_current(coordinator):
    asyncio.run(coordinator._execute_optimizer_action(
        coordinator._current_schedule.actions[0]))


_MOVED_PLAN = ["self_consumption"] * 3 + ["charge"] * 4 + ["self_consumption"] * 30


def test_moved_tesla_tariff_charge_keeps_its_minimum(opt_module):
    """12:21 on 31 Dec: the plan moved the charge to 12:30 and stopped it."""
    coordinator, battery, _ = _moved_tesla_charge(opt_module, _MOVED_PLAN, [0.1] * 37)
    _run_current(coordinator)
    assert battery.restore_normal_calls == 0
    # Started 6 minutes ago with 9 minutes of tariff left: re-send once, up to
    # a minute into the 12:35 slot that resumes the charge.
    assert battery.force_charge_calls == [(15, 20000, True)]


def test_moved_tesla_charge_only_moves_the_timer_inside_its_tariff(opt_module):
    coordinator, battery, moved = _moved_tesla_charge(
        opt_module, _MOVED_PLAN, [0.1] * 37, tariff_left=39)
    coordinator.hass.data["power_sync"]["entry-1"]["force_charge_state"][
        "expires_at"] -= timedelta(minutes=35)
    _run_current(coordinator)
    assert battery.restore_normal_calls == 0
    assert battery.force_charge_calls == []
    assert moved == [(15, "charge")]


@pytest.mark.parametrize("case", [
    "price_rise", "cheaper_later", "no_later_charge", "tomorrow", "blackout",
    "not_allowed", "twenty_minutes_done", "unconfirmed", "user_limit",
    "car", "demand", "restore_pending", "local",
])
def test_tesla_charge_still_stops_early(opt_module, case):
    plan, prices, state = list(_MOVED_PLAN), [0.1] * 37, {}
    if case == "price_rise":
        prices[0] = 0.3
    elif case == "cheaper_later":
        prices[3:7] = [0.05] * 4
    elif case == "no_later_charge":
        plan = ["self_consumption"] * 37
    elif case == "tomorrow":
        plan = ["self_consumption"] * 30 + ["charge"] * 7
    elif case == "unconfirmed":
        state["readback_confirmed"] = False
    elif case == "restore_pending":
        state["command_status"] = "restore_pending"
    elif case == "local":
        state["native_tariff_force"] = True
    coordinator, battery, _ = _moved_tesla_charge(
        opt_module, plan, prices, ran=21 if case == "twenty_minutes_done" else 6, **state)
    if case == "blackout":
        coordinator._last_grid_charge_blackout_slots[0] = True
    elif case == "not_allowed":
        coordinator._last_grid_charge_pre_blackout_allowed[0] = False
    elif case == "user_limit":
        coordinator._config.allow_grid_charge = False
    elif case == "car":
        coordinator._current_schedule.actions[0].ev_charge_w = 7000.0
    elif case == "demand":
        coordinator._minutes_to_demand_start = lambda: 1
    _run_current(coordinator)
    assert battery.restore_normal_calls == 1
    assert battery.force_charge_calls == []


@pytest.mark.parametrize("change, minutes", [
    ({"price": 2}, 9), ({"export": 1}, 4), ({"blackout": 2}, 9), ({"demand": 8}, 7),
])
def test_tesla_charge_hold_ends_before_the_next_limit(opt_module, change, minutes):
    prices = [0.1] * 37
    plan = list(_MOVED_PLAN)
    if "price" in change:
        prices[change["price"]] = 0.3
    if "export" in change:
        plan[change["export"]] = "export"
    coordinator, _, _ = _moved_tesla_charge(opt_module, plan, prices)
    if "blackout" in change:
        coordinator._last_grid_charge_blackout_slots[change["blackout"]] = True
    if "demand" in change:
        coordinator._minutes_to_demand_start = lambda: change["demand"]
    until = coordinator._tesla_tariff_charge_hold_until(
        coordinator._current_schedule.actions[0], 0.1, 1.0)
    assert (until - opt_module.dt_util.utcnow()).total_seconds() / 60 == minutes


def test_tesla_charge_hold_stays_below_the_charge_cap(opt_module):
    coordinator, _, _ = _moved_tesla_charge(opt_module, _MOVED_PLAN, [0.1] * 37)
    coordinator._config.battery_capacity_wh = 40000
    coordinator._supports_target_charge_power = lambda: False
    action = coordinator._current_schedule.actions[0]
    until = coordinator._tesla_tariff_charge_hold_until(action, 0.75, 0.80)
    assert until - opt_module.dt_util.utcnow() < timedelta(minutes=8)
    assert coordinator._tesla_tariff_charge_hold_until(action, 0.799, 0.80) is None


def test_tesla_charge_hold_moves_a_later_timer_back_to_the_cap(opt_module):
    coordinator, battery, moved = _moved_tesla_charge(
        opt_module, _MOVED_PLAN, [0.1] * 37, tariff_left=39)
    coordinator._config.battery_capacity_wh = 40000
    coordinator._supports_target_charge_power = lambda: False
    action = coordinator._current_schedule.actions[0]
    assert asyncio.run(coordinator._hold_tesla_tariff_charge(action, 0.75, 0.80))
    assert battery.force_charge_calls == []
    assert len(moved) == 1 and moved[0][0] < 8


def test_tesla_charge_hold_reaches_a_slot_that_resumes_as_it_ends(opt_module):
    plan = ["self_consumption"] * 3 + ["charge"] * 4 + ["self_consumption"] * 30
    coordinator, _, _ = _moved_tesla_charge(opt_module, plan, [0.1] * 37, ran=6)
    force = coordinator.hass.data["power_sync"]["entry-1"]["force_charge_state"]
    resumes = coordinator._current_schedule.actions[3].timestamp
    force["started_at"] = resumes - timedelta(minutes=20)
    until = coordinator._tesla_tariff_charge_hold_until(
        coordinator._current_schedule.actions[0], 0.1, 1.0)
    assert until == resumes + timedelta(minutes=1)
