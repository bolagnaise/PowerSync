"""Regression tests for grid_charge_soc_cap slot eligibility.

The coordinator's `_grid_charge_allowed_slots` helper is only a source
eligibility mask: price caps and provider import-credit windows can make a slot
unavailable before the LP runs. The SOC cap is an energy constraint inside the
LP so the optimizer can still compare all eligible slots by price instead of
assuming earliest-possible charging fills the cap first.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import sys
import time
import types
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"

_SENTINEL = object()

_STUB_MODULE_NAMES = (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.aiohttp_client",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.event",
    "homeassistant.helpers.storage",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.const",
    # optimization.coordinator imports normalize_custom_power_kw from here.
    # Without it in this list a stub left by another test file survives and
    # the real symbol cannot be imported.
    "power_sync.coordinator",
    "power_sync.optimization",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.coordinator",
    "power_sync.optimization.ev_coordinator",
    "power_sync.optimization.executor",
    "power_sync.optimization.load_estimator",
    "power_sync.optimization.schedule_reader",
)


def _load_real_const() -> types.ModuleType:
    """Load the real const module; the stub assignments below then override it.

    const.py is stdlib-only, so it loads without the Home Assistant import
    chain.  Starting from the real module means a newly imported constant
    cannot silently break collection here, while the hand-written values below
    still win where these tests need different ones.
    """
    spec = importlib.util.spec_from_file_location(
        "power_sync.const", COMPONENT_ROOT / "const.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_ha_stubs() -> None:
    ha_root = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_exceptions = types.ModuleType("homeassistant.exceptions")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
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
    # coordinator.py imports this at module scope; without it the whole
    # module fails to import and every test here errors at fixture setup.
    ha_exceptions.ConfigEntryAuthFailed = type(
        "ConfigEntryAuthFailed", (Exception,), {}
    )
    ha_storage.Store = _Store
    ha_update.DataUpdateCoordinator = _DataUpdateCoordinator
    ha_update.UpdateFailed = type("UpdateFailed", (Exception,), {})
    ha_dispatcher.async_dispatcher_send = lambda *args, **kwargs: None
    ha_event.async_track_point_in_utc_time = (
        lambda hass, callback, when: getattr(hass, "scheduled", []).append((callback, when)) or (lambda: None)
    )
    ha_dt.now = lambda *args, **kwargs: datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    ha_dt.utcnow = lambda *args, **kwargs: datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
    ha_dt.UTC = timezone.utc
    # coordinator.py imports async_get_clientsession at module scope, so the
    # submodule has to exist as a real sys.modules entry, not just an attribute.
    ha_aiohttp_client.async_get_clientsession = lambda hass: None
    ha_helpers.aiohttp_client = ha_aiohttp_client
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
    sys.modules["homeassistant.helpers.aiohttp_client"] = ha_aiohttp_client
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

    optimization_module = types.ModuleType("power_sync.optimization")
    optimization_module.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync.optimization"] = optimization_module

    const_module = _load_real_const()
    const_module.DOMAIN = "power_sync"
    const_module.CONF_SOLAR_NOWCAST_ENABLED = "solar_nowcast_enabled"
    const_module.DEFAULT_SOLAR_NOWCAST_ENABLED = False
    const_module.TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS = 30
    const_module.CONF_ELECTRICITY_PROVIDER = "electricity_provider"
    const_module.CONF_MONITORING_MODE = "monitoring_mode"
    const_module.CONF_FLOW_POWER_STATE = "flow_power_state"
    const_module.CONF_FLOW_POWER_EXPORT_RATE = "flow_power_export_rate"
    const_module.CONF_FP_TWAP_OVERRIDE = "fp_twap_override"
    const_module.CONF_HARDWARE_BACKUP_RESERVE = "hardware_backup_reserve"
    const_module.CONF_OPTIMIZATION_BACKUP_RESERVE = "optimization_backup_reserve"
    const_module.CONF_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"
    const_module.CONF_OPTIMIZATION_MANUAL_RESERVE = "optimization_manual_reserve"
    const_module.CONF_GENERIC_CHARGER_POWER_ENTITY = "generic_charger_power_entity"
    const_module.CONF_OPTIMIZATION_HORIZON = "optimization_horizon"
    const_module.CONF_OPTIMIZATION_BATTERY_CAPACITY_WH = "battery_capacity_wh"
    const_module.CONF_OPTIMIZATION_ALLOW_GRID_CHARGE = "allow_grid_charge"
    const_module.CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED = "optimization_spread_export_enabled"
    const_module.CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED = "optimization_spread_import_enabled"
    const_module.CONF_OPTIMIZATION_DISABLE_IDLE = "optimization_disable_idle"
    const_module.NO_IDLE_MODE_PROVIDERS = frozenset({
        "flow_power",
        "globird",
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
    const_module.CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP = "optimization_grid_charge_soc_cap"
    const_module.CONF_SIGENERGY_EXPORT_LIMIT_KW = "sigenergy_export_limit_kw"
    const_module.CONF_ALPHAESS_EXPORT_LIMIT_KW = "alphaess_export_limit_kw"
    const_module.CONF_CHARGE_BY_TIME_ENABLED = "charge_by_time_enabled"
    const_module.CONF_CHARGE_BY_TIME_TARGET_TIME = "charge_by_time_target_time"
    const_module.CONF_CHARGE_BY_TIME_TARGET_SOC = "charge_by_time_target_soc"
    const_module.CONF_PROFIT_MAX_TARGET_TIME = "profit_max_target_time"
    const_module.CONF_PROFIT_MAX_TARGET_SOC = "profit_max_target_soc"
    const_module.CONF_PROFIT_MAX_ENABLED = "profit_max_enabled"
    const_module.DEFAULT_CHARGE_BY_TIME_TARGET_TIME = "17:15"
    const_module.DEFAULT_CHARGE_BY_TIME_TARGET_SOC = 1.0
    const_module.DEFAULT_PROFIT_MAX_TARGET_TIME = "17:15"
    const_module.DEFAULT_PROFIT_MAX_TARGET_SOC = 1.0
    const_module.DEFAULT_OPTIMIZATION_INTERVAL = 5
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


def _coordinator(opt_module, provider: str = "flow_power", **options):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    base_options = {"electricity_provider": provider}
    base_options.update(options)
    coordinator._entry = SimpleNamespace(options=base_options, data={})
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=5,
        horizon_hours=24,
        profit_max_enabled=False,
        charge_by_time_enabled=False,
        charge_by_time_target_time="17:15",
        charge_by_time_target_soc=1.0,
    )
    coordinator._saving_session_coordinator = None
    coordinator._last_export_boost_allowed_slots = []
    coordinator._last_price_timestamps = None
    coordinator._last_zerohero_bonus_cap_kwh = None
    coordinator._last_zerohero_bonus_prices = None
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
    return coordinator


def _powerwall_permission_coordinator(opt_module, *, method='local', permission=None, age=0):
    coordinator = _coordinator(opt_module, tesla_control_method=method)
    coordinator.battery_system = 'tesla'
    coordinator.entry_id = 'one'
    gateway = SimpleNamespace(data=SimpleNamespace(grid_charging_enabled=permission),
                              last_success_monotonic=time.monotonic() - age)
    coordinator.hass = SimpleNamespace(data={'power_sync': {'one': {
        'powerwall_local': {'coordinator': gateway}}}})
    return coordinator, gateway


@pytest.mark.parametrize('method,permission,age,expected', [
    ('local', None, 0, False), ('auto', None, 0, False),
    ('tariff', None, 0, True), ('local', True, 0, True),
    ('local', False, 0, True), ('auto', False, 0, True), ('auto', True, 0, True),
    ('local', None, 91, False), ('auto', None, 91, False),
    ('local', True, 91, False), ('auto', False, 91, False),
    ('tariff', None, 91, True),
])
def test_grid_charge_plan_requires_current_readable_native_permission(opt_module, method, permission, age, expected):
    coordinator, gateway = _powerwall_permission_coordinator(
        opt_module, method=method, permission=permission, age=age)
    configured = coordinator._config.allow_grid_charge
    assert coordinator._grid_charge_allowed_slots([0.0] * 6, [], [], .2) == [expected] * 6
    assert coordinator._config.allow_grid_charge is configured
    if not expected:
        gateway.data.grid_charging_enabled = False
        gateway.last_success_monotonic = time.monotonic()
        assert coordinator._grid_charge_allowed_slots([0.0] * 6, [], [], .2) == [True] * 6


@pytest.mark.parametrize('missing', ['coordinator', 'snapshot', 'timestamp', 'future_timestamp'])
def test_missing_native_readback_never_reenables_grid_refills(opt_module, missing):
    coordinator, gateway = _powerwall_permission_coordinator(opt_module, permission=True)
    if missing == 'coordinator':
        coordinator.hass.data['power_sync']['one']['powerwall_local'].clear()
    elif missing == 'snapshot':
        gateway.data = None
    elif missing == 'timestamp':
        gateway.last_success_monotonic = None
    else:
        gateway.last_success_monotonic = time.monotonic() + 20
    assert coordinator._grid_charge_allowed_slots([0.0] * 6, [], [], .2) == [False] * 6


@pytest.mark.parametrize('solver', ['highs', 'unavailable', 'exception'])
def test_unreadable_permission_removes_grid_refills_but_preserves_solar(opt_module, monkeypatch, solver):
    # This file normally stubs the solver for source-mask tests. Load the real
    # solver and schedule types for this energy/dispatch regression.
    for name in ('power_sync.optimization.schedule_reader',
                 'power_sync.optimization.battery_optimizer'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    battery_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    if solver == 'unavailable':
        monkeypatch.setattr(battery_module, 'HIGHS_AVAILABLE', False)
    elif solver == 'exception':
        monkeypatch.setattr(battery_module, 'HIGHS_AVAILABLE', True)
        monkeypatch.setattr(battery_module, '_solve_lp_highs',
                            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('solver unavailable')))
    coordinator, gateway = _powerwall_permission_coordinator(opt_module)
    imports, exports = [0.0] * 6 + [1.0] * 6, [0.0] * 6 + [.8] * 6

    def solve(permission, solar=0.0):
        gateway.data.grid_charging_enabled = permission
        optimizer = battery_module.BatteryOptimizer(
            capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
            backup_reserve=.05, interval_minutes=5, horizon_hours=1, terminal_weight=0.0)
        return optimizer.optimize(
            import_prices=imports, export_prices=exports,
            solar_forecast=[solar] * 6 + [0.0] * 6, load_forecast=[0.0] * 12,
            current_soc=.1, allow_grid_charge=True, allow_battery_export=True,
            grid_charge_allowed=coordinator._grid_charge_allowed_slots(imports, [], [], .1))

    available, blocked, solar = solve(True), solve(None), solve(None, solar=5.0)
    assert available.feasible and blocked.feasible and solar.feasible
    assert max(available.grid_import_w[:6]) > 1000
    assert max(blocked.grid_import_w[:6]) < 1
    assert max(a.soc for a in blocked.schedule.actions[:6]) <= .1001
    assert sum(blocked.grid_export_w[6:]) < sum(available.grid_export_w[6:])
    assert max(a.soc for a in solar.schedule.actions[:6]) > .2
    assert max(solar.grid_import_w[:6]) < 1


def test_grid_charge_soc_cap_does_not_prune_future_cheaper_slots(opt_module):
    """The SOC cap must not make earliest allowed slots win before the LP runs."""
    coordinator = _coordinator(opt_module)
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_charge_w = 5000
    coordinator._config.grid_charge_soc_cap = 0.50
    coordinator._config.max_grid_charge_price = None

    n = 12
    allowed = coordinator._grid_charge_allowed_slots(
        import_prices=[0.30] * 6 + [0.10] * 6,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=0.20,
    )

    assert allowed == [True] * n


def test_grid_charge_soc_cap_full_cap_stays_allowed(opt_module):
    """Existing behavior preserved: cap at 100% never restricts grid charging."""
    coordinator = _coordinator(opt_module)
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_charge_w = 5000
    coordinator._config.grid_charge_soc_cap = 1.0
    coordinator._config.max_grid_charge_price = None

    n = 12
    allowed = coordinator._grid_charge_allowed_slots(
        import_prices=[0.10] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=0.20,
    )

    assert allowed == [True] * n


def test_grid_charge_soc_cap_soc_already_at_cap_keeps_price_eligible_slots(opt_module):
    """The LP, not the pre-solve slot mask, blocks grid energy at/above the cap."""
    coordinator = _coordinator(opt_module)
    coordinator._config.battery_capacity_wh = 10000
    coordinator._config.max_charge_w = 5000
    coordinator._config.grid_charge_soc_cap = 0.50
    coordinator._config.max_grid_charge_price = None

    n = 12
    allowed = coordinator._grid_charge_allowed_slots(
        import_prices=[0.10] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[0.0] * n,
        current_soc=0.50,
    )

    assert allowed == [True] * n


def test_grid_charge_price_cap_still_prunes_slots(opt_module):
    """Price caps remain a pre-solve eligibility mask."""
    coordinator = _coordinator(opt_module)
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


def test_grid_charge_blackout_windows_normalize_and_reject_invalid(opt_module):
    assert opt_module.normalize_grid_charge_blackout_windows(
        '[{"start":"22:00","end":"06:00"}, {"start":"22:00","end":"06:00"}]'
    ) == [{"start": "22:00", "end": "06:00"}]
    with pytest.raises(ValueError):
        opt_module.normalize_grid_charge_blackout_windows([{"start": "6:00", "end": "07:00"}])
    with pytest.raises(ValueError):
        opt_module.normalize_grid_charge_blackout_windows([{"start": "06:00", "end": "06:00"}])


def test_grid_charge_blackout_intersects_price_cap_and_crosses_midnight(opt_module):
    coordinator = _coordinator(opt_module)
    coordinator._config.max_grid_charge_price = 0.30
    coordinator._config.grid_charge_blackout_windows = [
        {"start": "22:00", "end": "06:00"}
    ]
    coordinator._pending_price_timestamps = [
        datetime(2026, 5, 3, 21, 55, tzinfo=timezone.utc) + timedelta(minutes=5 * idx)
        for idx in range(5)
    ]

    allowed = coordinator._apply_grid_charge_blackout_limit(
        coordinator._grid_charge_allowed_slots(
            import_prices=[0.20, 0.20, 0.40, 0.20, 0.20],
            solar_forecast=[0.0] * 5,
            load_forecast=[0.0] * 5,
            current_soc=0.2,
        )
    )

    assert allowed == [True, False, False, False, False]
    assert coordinator._last_grid_charge_pre_blackout_allowed == [True, True, False, True, True]
    assert coordinator._grid_charge_blackout_status["blocked_slots"] == 4


def test_grid_charge_blackout_evaluates_both_fall_back_occurrences(opt_module):
    coordinator = _coordinator(opt_module)
    coordinator._config.grid_charge_blackout_windows = [
        {"start": "01:00", "end": "02:00"}
    ]
    local_tz = ZoneInfo("America/New_York")
    coordinator._pending_price_timestamps = [
        datetime(2026, 11, 1, 1, 30, tzinfo=local_tz, fold=0),
        datetime(2026, 11, 1, 1, 30, tzinfo=local_tz, fold=1),
        datetime(2026, 11, 1, 2, 0, tzinfo=local_tz),
    ]

    assert coordinator._grid_charge_blackout_slots(3) == [True, True, False]


def test_runtime_blackout_cancels_only_optimizer_owned_force_charge(opt_module):
    class Battery:
        def __init__(self):
            self.restored = 0

        async def restore_normal(self):
            self.restored += 1
            return True

    battery = Battery()
    coordinator = _coordinator(opt_module)
    coordinator._enabled = True
    coordinator._executor = SimpleNamespace(battery_controller=battery)
    coordinator._optimizer_restore_in_progress = False
    coordinator._effective_runtime_action = lambda action: action
    coordinator._solar_export_hold = None
    coordinator._monitoring_mode_active = lambda: False
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    coordinator.battery_system = "custom"
    coordinator._scheduled_ev_preserve_active = lambda: False
    coordinator._grid_charge_blackout_active_now = lambda: True
    coordinator._optimizer_force_state = {"active": True, "scope": "optimizer"}
    coordinator._clear_optimizer_force_state = lambda: coordinator._optimizer_force_state.clear()
    coordinator._force_state_clearer = None
    coordinator._last_executed_action = None
    coordinator._last_executed_planned_action = None
    action = SimpleNamespace(action="charge", power_w=1000)

    coordinator._get_active_force_state = lambda: {
        "active": True,
        "type": "charge",
        "source": "optimizer",
        "scope": "optimizer",
    }
    asyncio.run(coordinator._execute_optimizer_action(action))

    assert battery.restored == 1
    assert coordinator._last_executed_action == "self_consumption"

    coordinator._last_executed_action = None
    coordinator._get_active_force_state = lambda: {
        "active": True,
        "type": "charge",
        "source": "user",
    }
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restored == 1
    assert coordinator._last_executed_action is None


def _goodwe_full_coordinator(opt_module, **overrides):
    """GoodWe site charging at 100% while negative-priced solar exports."""
    coordinator = _coordinator(
        opt_module,
        provider="amber",
        battery_system="goodwe",
        battery_curtailment_enabled=overrides.get("curtailment", True),
    )
    coordinator.battery_system = "goodwe"
    coordinator.entry_id = "entry-1"
    coordinator._supports_local_powerwall_target_power = lambda: False
    coordinator._powerwall_service_power = lambda *_a, **_k: 1
    goodwe = SimpleNamespace(
        _controller=SimpleNamespace(
            uses_ems_load_following=overrides.get("load_following", True)
        ),
        last_update_success=True,
        data={
            "battery_level": overrides.get("soc", 100),
            "grid_power": overrides.get("grid", -6.7),
            "last_update": opt_module.dt_util.utcnow()
            - timedelta(seconds=overrides.get("age", 10)),
        },
    )
    runtime = {
        "goodwe_coordinator": goodwe,
        "goodwe_curtail_export_uneconomic": overrides.get("uneconomic", True),
    }
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": runtime}})
    return coordinator, goodwe, runtime


@pytest.mark.parametrize("overrides,expected", [
    ({}, True),
    ({"soc": 99}, False),
    ({"grid": 0.5}, False),
    ({"uneconomic": False}, False),
    ({"load_following": False}, False),
    ({"curtailment": False}, False),
    ({"age": 300}, False),
    ({"soc": None}, False),
])
def test_goodwe_full_charge_yields_to_load_following(opt_module, overrides, expected):
    """#29: a charge at 100% suspended BuyPower while 6.7 kW exported at -27c."""
    coordinator, _goodwe, _runtime = _goodwe_full_coordinator(opt_module, **overrides)
    reached, _soc, _cap = asyncio.run(coordinator._grid_charge_soc_cap_reached())
    assert reached is expected


@pytest.mark.parametrize("eligible", [True, False])
def test_goodwe_full_charge_yields_to_the_negative_import_hold(opt_module, eligible):
    """#503: export is already 0 W, but the charge still owns the EMS mode."""
    coordinator, _goodwe, runtime = _goodwe_full_coordinator(
        opt_module, load_following=False, grid=0.0
    )
    runtime["goodwe_import_hold"] = SimpleNamespace(eligible=lambda: eligible)
    runtime["goodwe_curtailment_state"] = "curtailed"
    coordinator._last_executed_action = "self_consumption"
    assert asyncio.run(coordinator._grid_charge_soc_cap_reached())[0] is eligible
    assert coordinator._goodwe_load_following_hold_active() is eligible


def test_goodwe_full_charge_yield_does_not_alternate(opt_module):
    """Working curtailment removes the export; that must not resume charging."""
    coordinator, goodwe, runtime = _goodwe_full_coordinator(opt_module)

    def reached():
        return asyncio.run(coordinator._grid_charge_soc_cap_reached())[0]

    assert reached()
    goodwe.data.update(grid_power=0.0, battery_level=98)
    assert reached()
    goodwe.data["battery_level"] = 96
    assert not reached()
    goodwe.data["battery_level"] = 98
    assert not reached()
    goodwe.data.update(grid_power=-6.7, battery_level=100)
    assert reached()
    runtime["goodwe_curtail_export_uneconomic"] = False
    assert not reached()


def test_goodwe_full_charge_execution_releases_only_optimizer_charge(opt_module):
    """The charge is released once, then left alone so curtailment can hold."""
    coordinator, _goodwe, _runtime = _goodwe_full_coordinator(opt_module)
    calls = []

    class Battery:
        async def restore_normal(self):
            calls.append("restore")
            return True

        async def force_charge(self, **_kwargs):
            calls.append("charge")
            return True

    force = {"active": True, "type": "charge", "source": "user"}
    coordinator._enabled = True
    coordinator._executor = SimpleNamespace(battery_controller=Battery())
    coordinator._optimizer_restore_in_progress = False
    coordinator._effective_runtime_action = lambda action: action
    coordinator._solar_export_hold = None
    coordinator._monitoring_mode_active = lambda: False
    coordinator._scheduled_ev_preserve_active = lambda: False
    coordinator._scheduled_ev_no_discharge_active = False
    coordinator._grid_charge_blackout_active_now = lambda: False
    coordinator._amber_spike_protected_slots = lambda *_a: [False]
    coordinator._optimizer_force_state = {"active": True, "scope": "optimizer"}
    coordinator._clear_optimizer_force_state = lambda: force.update(active=False)
    coordinator._force_state_clearer = None
    coordinator._get_active_force_state = lambda: dict(force)
    coordinator._last_executed_action = "charge"
    coordinator._last_executed_planned_action = "charge"
    action = SimpleNamespace(action="charge", power_w=0)

    asyncio.run(coordinator._execute_optimizer_action(action))
    assert calls == []

    force.update(source="optimizer", scope="optimizer")
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert calls == ["restore"]
    assert force["active"] is False
    assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(coordinator._execute_optimizer_action(action))
    assert calls == ["restore"]

    # The plan leaves charge and returns to it while the hold is working.
    coordinator._last_executed_planned_action = "self_consumption"
    _runtime["goodwe_curtailment_state"] = "curtailed"
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert calls == ["restore"]
    assert coordinator._last_executed_planned_action == "charge"

    # A hold that is not in place still gets the normal restore.
    coordinator._last_executed_planned_action = "self_consumption"
    _runtime["goodwe_curtailment_state"] = "pending"
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert calls == ["restore", "restore"]


@pytest.mark.parametrize("source", ["optimizer", "user", None])
@pytest.mark.parametrize("restore_success", [True, False])
def test_runtime_amber_spike_blocks_cached_charge_and_retries_restore(
    opt_module, source, restore_success,
):
    class Battery:
        restored = 0

        async def restore_normal(self):
            self.restored += 1
            return restore_success

    battery = Battery()
    coordinator = _coordinator(opt_module)
    coordinator._entry = SimpleNamespace(
        options={"electricity_provider": "amber", "spike_protection_enabled": True}, data={},
    )
    now = opt_module.dt_util.now()
    coordinator.price_coordinator = SimpleNamespace(data={"current": [{
        "channelType": "general", "spikeStatus": "spike",
        "valid_from": now.isoformat(), "valid_to": (now + timedelta(minutes=5)).isoformat(),
    }]})
    coordinator._executor = SimpleNamespace(battery_controller=battery)
    coordinator._effective_runtime_action = lambda action: action
    coordinator._monitoring_mode_active = lambda: False
    coordinator._solar_export_hold = None
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {}}})
    coordinator.entry_id = "entry-1"
    state = {"active": True, "type": "charge", "source": source, "scope": "optimizer"} if source else None
    coordinator._get_active_force_state = lambda: state
    coordinator._optimizer_force_state = dict(state or {})
    coordinator._clear_optimizer_force_state = lambda: coordinator._optimizer_force_state.clear()
    coordinator._force_state_clearer = None
    coordinator._last_executed_action = None
    coordinator._last_executed_planned_action = None
    # A cached plan predates the newly flagged live interval.
    action = SimpleNamespace(action="charge", power_w=1000, timestamp=now - timedelta(minutes=5))
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert battery.restored == (0 if source == "user" else 1)
    if source == "user" or not restore_success:
        assert coordinator._last_executed_action is None
        assert coordinator._optimizer_force_state == dict(state or {})
    else:
        assert coordinator._last_executed_action == "self_consumption"
        assert not coordinator._optimizer_force_state


@pytest.mark.parametrize(
    "calibration, expect_charge",
    [
        ({"calibration_export_refused": True}, True),
        ({"calibration_suspected": True}, False),
    ],
    ids=["export_refusal_keeps_charging", "full_calibration_pause"],
)
def test_calibration_export_refusal_never_pauses_charging(opt_module, calibration, expect_charge):
    """A gateway refusing forced export still follows charge commands."""
    calls = []

    class Battery:
        async def force_charge(self, **kwargs):
            calls.append(("charge", kwargs))
            return True

        async def restore_normal(self):
            calls.append(("restore", None))
            return True

        async def set_self_consumption_mode(self):
            calls.append(("self_consumption", None))
            return True

    coordinator = _coordinator(opt_module)
    coordinator._enabled = True
    coordinator._executor = SimpleNamespace(battery_controller=Battery())
    coordinator._optimizer_restore_in_progress = False
    coordinator._effective_runtime_action = lambda action: action
    coordinator._solar_export_hold = None
    coordinator._monitoring_mode_active = lambda: False
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": dict(calibration)}})
    coordinator.entry_id = "entry-1"
    coordinator.battery_system = "custom"
    coordinator._scheduled_ev_preserve_active = lambda: False
    coordinator._grid_charge_blackout_active_now = lambda: False
    coordinator._scheduled_ev_no_discharge_active = False
    coordinator._optimizer_force_state = None
    coordinator._force_state_clearer = None
    coordinator._get_active_force_state = lambda: {"active": False}
    coordinator._last_executed_action = None
    coordinator._last_executed_planned_action = None
    action = SimpleNamespace(
        action="charge", power_w=5000.0, soc=0.3,
        battery_charge_w=5000.0, battery_discharge_w=0.0,
        timestamp=opt_module.dt_util.now(),
    )
    asyncio.run(coordinator._execute_optimizer_action(action))
    assert bool([c for c in calls if c[0] == "charge"]) is expect_charge, calls


def _controlled_calibration_coordinator(opt_module, entry_data, *, enabled=True):
    coordinator = _coordinator(opt_module)
    coordinator.battery_system = "tesla"
    coordinator.entry_id = "entry-1"
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    coordinator._config.battery_capacity_wh = 54000
    coordinator._config.max_charge_w = 20000
    coordinator._config.max_discharge_w = 20000
    coordinator._config.backup_reserve = 0.05
    coordinator._config.controlled_calibration_enabled = enabled
    return coordinator


def _controlled_calibration_call(opt_module, coordinator, soc=0.7):
    start = opt_module.dt_util.now()
    n = 48
    stamps = [start + timedelta(minutes=30 * (i + 1)) for i in range(n)]
    return coordinator._controlled_calibration_targets(
        schedule_timestamps=stamps,
        import_prices=[0.3] * n,
        export_prices=[0.1] * n,
        solar_forecast=[0.0] * n,
        load_forecast=[1.0] * n,
        soc=soc,
        battery_export_allowed=[True] * n,
        grid_charge_allowed=[True] * n,
    )


@pytest.mark.parametrize(
    ("entry_data", "enabled", "battery_system", "reason"),
    [
        ({"calibration_request_raised": True}, False, "tesla", None),
        ({"calibration_request_raised": True}, True, "sigenergy", None),
        ({}, True, "tesla", "no_calibration_request"),
        (
            {"calibration_request_raised": True, "calibration_suspected": True},
            True,
            "tesla",
            "tesla_calibration_running",
        ),
    ],
)
def test_controlled_calibration_only_plans_eligible_requests(
    opt_module, entry_data, enabled, battery_system, reason
):
    coordinator = _controlled_calibration_coordinator(
        opt_module, entry_data, enabled=enabled
    )
    coordinator.battery_system = battery_system
    assert _controlled_calibration_call(opt_module, coordinator) == (None, None)
    status = coordinator._last_controlled_calibration
    assert status["active"] is False
    assert status.get("reason") == reason


def test_controlled_calibration_plans_drain_and_refill_for_request(opt_module):
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    ceilings, floors = _controlled_calibration_call(opt_module, coordinator)
    assert ceilings is not None and floors is not None
    assert min(v for v in ceilings if v is not None) == pytest.approx(0.10)
    assert coordinator._last_controlled_calibration["phase"] == "draining"

    # Tesla taking over (BatteryCalibration or takeover latch) clears it.
    coordinator.hass.data["power_sync"]["entry-1"]["calibration_suspected"] = True
    assert _controlled_calibration_call(opt_module, coordinator) == (None, None)
    assert coordinator._controlled_calibration_state.phase == "idle"


def test_controlled_calibration_drain_lowers_optimizer_reserve(opt_module):
    """Owner choice 2026-12-01: the 25% optimiser reserve drops to the 10%
    drain target while draining, then returns. Live, the drain target sat
    below the reserve and every cycle's first solve was infeasible."""
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._config.backup_reserve = 0.25
    coordinator._optimizer = SimpleNamespace(
        hardware_reserve_known=True, hardware_reserve=0.0, efficiency=0.9
    )
    ceilings, _ = _controlled_calibration_call(opt_module, coordinator, soc=0.77)
    assert min(v for v in ceilings if v is not None) == pytest.approx(0.10)
    status = coordinator._last_controlled_calibration
    assert status["reserve_override_active"] is True
    assert status["override_reserve_percent"] == 10
    assert status["normal_reserve_percent"] == 25
    assert status["drain_target_percent"] == 10
    assert status["refill_start"] and status["refill_end"]
    assert coordinator._calibration_capped_reserve(None) == pytest.approx(0.10)
    assert coordinator._calibration_capped_reserve(0.30) == pytest.approx(0.10)
    assert coordinator._calibration_capped_reserve(0.05) == pytest.approx(0.05)
    # Runtime export guard follows the lowered reserve (Codex P2).
    assert coordinator._force_discharge_reserve_floor() == pytest.approx(0.10)

    # Drained: the normal reserve applies again.
    coordinator._controlled_calibration_state.drained_at = opt_module.dt_util.now()
    _controlled_calibration_call(opt_module, coordinator, soc=0.10)
    status = coordinator._last_controlled_calibration
    assert status["reserve_override_active"] is False
    assert coordinator._calibration_capped_reserve(None) is None
    assert coordinator._calibration_capped_reserve(0.25) == pytest.approx(0.25)
    assert coordinator._force_discharge_reserve_floor() == pytest.approx(0.25)


def test_controlled_calibration_never_raises_a_lower_reserve(opt_module):
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._config.backup_reserve = 0.05
    _controlled_calibration_call(opt_module, coordinator, soc=0.77)
    assert coordinator._last_controlled_calibration["reserve_override_active"] is False
    assert coordinator._calibration_capped_reserve(None) is None


def test_controlled_calibration_reserve_notice_once_per_transition(opt_module, monkeypatch):
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._config.backup_reserve = 0.25
    coordinator._optimizer = SimpleNamespace(
        hardware_reserve_known=True, hardware_reserve=0.0, efficiency=0.9
    )
    sent, saved, tasks = [], {}, []

    class FakeStore:
        def __init__(self, _hass, _version, key):
            self.key = key

        async def async_load(self):
            return saved.get(self.key)

        async def async_save(self, data):
            saved[self.key] = dict(data)

    async def fake_push(_hass, title, message, **kwargs):
        sent.append((title, message, kwargs.get("notification_type")))

    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.Store = FakeStore
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    actions = types.ModuleType("power_sync.automations.actions")
    actions._send_expo_push = fake_push
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions)
    monkeypatch.setitem(sys.modules, "power_sync.automations", types.ModuleType("power_sync.automations"))
    coordinator.hass.async_create_task = lambda coro: tasks.append(coro)
    monkeypatch.setattr(opt_module.dt_util, "as_local", lambda value: value, raising=False)

    def run_tasks():
        while tasks:
            asyncio.run(tasks.pop(0))

    _controlled_calibration_call(opt_module, coordinator, soc=0.77)
    run_tasks()
    _controlled_calibration_call(opt_module, coordinator, soc=0.76)
    run_tasks()
    assert len(sent) == 1
    assert "Reserve lowered to 10%" in sent[0][1]
    assert sent[0][2] == "controlled_calibration"

    # A restart keeps the persisted transition: no repeat.
    coordinator._calibration_reserve_notice_state = None
    _controlled_calibration_call(opt_module, coordinator, soc=0.75)
    run_tasks()
    assert len(sent) == 1

    coordinator.hass.data["power_sync"]["entry-1"]["calibration_request_raised"] = False
    _controlled_calibration_call(opt_module, coordinator, soc=0.40)
    run_tasks()
    assert len(sent) == 2 and "back to 25%" in sent[1][1]


def test_controlled_calibration_keeps_reserve_without_a_refill_window(opt_module):
    """Codex P2: no refill in the forecast means no lowered reserve."""
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._config.backup_reserve = 0.25
    coordinator._config.allow_grid_charge = False
    coordinator._optimizer = SimpleNamespace(
        hardware_reserve_known=True, hardware_reserve=0.0, efficiency=0.9
    )
    ceilings, floors = _controlled_calibration_call(opt_module, coordinator, soc=0.77)
    assert (ceilings, floors) == (None, None)
    status = coordinator._last_controlled_calibration
    assert status["phase"] == "draining"
    assert status["reserve_override_active"] is False
    assert coordinator._force_discharge_reserve_floor() == pytest.approx(0.25)


def test_controlled_calibration_drain_reserve_wins_over_auto_applied_reserve(opt_module):
    """Owner report 2026-12-02: with Auto-Apply on, calibration showed the
    10% drain override while the applied optimiser reserve stayed at the 42%
    forecast floor. Auto-Apply keeps its floor as the normal reserve, but the
    applied/active reserve must be the drain target until the drain ends."""
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.10
    coordinator._config.backup_reserve = 0.42
    coordinator._startup_backup_reserve = 0
    coordinator._startup_backup_reserve_source = "hardware backup reserve config"
    coordinator._last_update_time = opt_module.dt_util.now()
    update_calls = []
    coordinator._optimizer = SimpleNamespace(
        hardware_reserve_known=True,
        hardware_reserve=0.0,
        efficiency=0.9,
        update_config=lambda **kwargs: update_calls.append(kwargs),
    )
    _controlled_calibration_call(opt_module, coordinator, soc=0.94)
    status = coordinator._last_controlled_calibration
    assert status["reserve_override_active"] is True
    assert status["normal_reserve_percent"] == 42

    # Auto-Apply re-applies its forecast floor: the normal reserve follows it,
    # the applied reserve reported with the plan is the drain target.
    result = SimpleNamespace(
        feasible=True,
        reserve_recommendation={"suggested_optimizer_reserve_percent": 43},
    )
    assert coordinator._apply_auto_reserve_recommendation(result) is True
    assert coordinator._config.backup_reserve == pytest.approx(0.43)
    assert result.reserve_recommendation["applied_optimizer_reserve_percent"] == 10
    assert coordinator.active_optimizer_reserve == pytest.approx(0.10)
    visibility = coordinator._reserve_visibility(
        result.reserve_recommendation, schedule_age_s=60, stale_after_s=900
    )
    assert visibility["active_software_floor_percent"] == 10.0
    assert visibility["recommended_percent"] == 43.0

    # The next cycle still sees the 43% normal reserve, so the override holds.
    _controlled_calibration_call(opt_module, coordinator, soc=0.90)
    assert coordinator._last_controlled_calibration["reserve_override_active"] is True
    assert coordinator._last_controlled_calibration["normal_reserve_percent"] == 43

    # Drained: the auto-applied floor is the active reserve again.
    coordinator._controlled_calibration_state.drained_at = opt_module.dt_util.now()
    _controlled_calibration_call(opt_module, coordinator, soc=0.10)
    assert coordinator._last_controlled_calibration["reserve_override_active"] is False
    assert coordinator.active_optimizer_reserve == pytest.approx(0.43)
    visibility = coordinator._reserve_visibility(
        result.reserve_recommendation, schedule_age_s=60, stale_after_s=900
    )
    assert visibility["active_software_floor_percent"] == 43.0


@pytest.mark.parametrize("profit_max", [False, True])
def test_calibration_reserve_and_export_guard_follow_drain_in_each_goal(
    opt_module, profit_max,
):
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._config.profit_max_enabled = profit_max
    coordinator._config.backup_reserve = 0.25
    coordinator._optimizer = SimpleNamespace(
        hardware_reserve_known=True, hardware_reserve=0.0, efficiency=0.9
    )
    _controlled_calibration_call(opt_module, coordinator, soc=0.77)
    assert coordinator._last_controlled_calibration["reserve_override_active"] is True
    assert coordinator.active_optimizer_reserve == pytest.approx(0.10)
    assert coordinator._force_discharge_reserve_floor() == pytest.approx(0.10)

    coordinator._controlled_calibration_state.drained_at = opt_module.dt_util.now()
    _controlled_calibration_call(opt_module, coordinator, soc=0.10)
    assert coordinator.active_optimizer_reserve == pytest.approx(0.25)
    assert coordinator._force_discharge_reserve_floor() == pytest.approx(0.25)


class _MemoryStore:
    def __init__(self, data=None):
        self.data = data
        self.saves = 0

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data
        self.saves += 1


def test_controlled_calibration_cycle_survives_restart(opt_module):
    """Owner report 2026-12-03: a restart dropped the planned refill window
    and the drained battery was refilled from the grid at 31c from 03:00."""
    store = _MemoryStore()
    before = _coordinator(opt_module)
    before._config.controlled_calibration_enabled = True
    before._controlled_calibration_store = store
    before._controlled_calibration_saved = None
    state = before._controlled_calibration_state = (
        opt_module.ControlledCalibrationState(
            phase="refilling",
            started_at=datetime(2026, 12, 2, 8, 9, tzinfo=timezone.utc),
            drained_at=datetime(2026, 12, 2, 11, 55, tzinfo=timezone.utc),
            refill_start=datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc),
            refill_end=datetime(2026, 12, 4, 3, 25, tzinfo=timezone.utc),
        )
    )
    asyncio.run(before._async_save_controlled_calibration_state())
    asyncio.run(before._async_save_controlled_calibration_state())
    assert store.saves == 1  # unchanged state is not rewritten

    after = _coordinator(opt_module)
    after._config.controlled_calibration_enabled = True
    after._controlled_calibration_store = store
    after._controlled_calibration_loaded = False
    after._controlled_calibration_state = opt_module.ControlledCalibrationState()
    asyncio.run(after._async_load_controlled_calibration_state())
    assert after._controlled_calibration_state.to_dict() == state.to_dict()

    disabled = _coordinator(opt_module)
    disabled._controlled_calibration_store = store
    disabled._controlled_calibration_loaded = False
    disabled._controlled_calibration_state = opt_module.ControlledCalibrationState()
    asyncio.run(disabled._async_load_controlled_calibration_state())
    assert disabled._controlled_calibration_state.phase == "idle"


def test_controlled_calibration_never_follows_teslas_own_calibration(opt_module):
    """Tesla takes over once per request; the request then lingers for days
    while commands work (owner site 2026-11-26..12-04).  A takeover seen
    with the switch off still stops a later controlled cycle."""
    entry = {"calibration_request_raised": True, "calibration_suspected": True}
    coordinator = _controlled_calibration_coordinator(opt_module, entry, enabled=False)
    assert _controlled_calibration_call(opt_module, coordinator) == (None, None)
    assert coordinator._controlled_calibration_state.tesla_took_over_at is not None

    entry["calibration_suspected"] = False
    coordinator._config.controlled_calibration_enabled = True
    assert _controlled_calibration_call(opt_module, coordinator) == (None, None)
    status = coordinator._last_controlled_calibration
    assert status["reason"] == "request_lingering_after_tesla_calibration"
    assert status["active"] is False

    # Clearing the request forgets it; the next request may be planned.
    entry["calibration_request_raised"] = False
    _controlled_calibration_call(opt_module, coordinator)
    entry["calibration_request_raised"] = True
    ceilings, floors = _controlled_calibration_call(opt_module, coordinator)
    assert ceilings is not None and floors is not None


def test_controlled_calibration_toggle_does_not_restart_a_finished_cycle(opt_module):
    coordinator = _controlled_calibration_coordinator(
        opt_module, {"calibration_request_raised": True}
    )
    coordinator._entry = None
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry-1": {"calibration_request_raised": True}}})
    coordinator._controlled_calibration_state = opt_module.ControlledCalibrationState(
        phase="completed", cycles_this_request=1,
    )
    coordinator.set_controlled_calibration_enabled(False)
    coordinator.set_controlled_calibration_enabled(True)
    assert _controlled_calibration_call(opt_module, coordinator) == (None, None)
    assert (
        coordinator._last_controlled_calibration["reason"]
        == "request_lingering_after_cycle"
    )
