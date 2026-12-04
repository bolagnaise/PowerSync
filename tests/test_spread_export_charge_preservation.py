"""Regression tests for OB-6: _spread_export_schedule must not rewrite LP-planned
charge slots to export actions when they fall inside a contiguous export-allowed
run (a run driven purely by positive export price, not by the slot's original
LP action).
"""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass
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
    import importlib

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


def _coordinator(opt_module, provider: str, **options):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    base_options = {"electricity_provider": provider}
    base_options.update(options)
    coordinator._entry = SimpleNamespace(options=base_options, data={})
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=5,
        horizon_hours=24,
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


def test_spread_export_schedule_preserves_lp_charge_slot_inside_export_run(opt_module):
    """OB-6: a contiguous export-allowed run (driven by positive export price)
    that contains an LP-planned overnight grid-charge slot must leave that
    charge slot untouched — only the export/discharge slots are spread.
    """
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"  # target-export-power brand
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 10000
    coordinator._config.battery_capacity_wh = 10000

    start = datetime(2026, 5, 3, 2, 0, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="export",
            power_w=5000,
            soc=0.80,
            battery_charge_w=0.0,
            battery_discharge_w=5000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5),
            action="charge",
            power_w=5000,
            soc=0.60,
            battery_charge_w=5000,
            battery_discharge_w=0.0,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=10),
            action="export",
            power_w=5000,
            soc=0.50,
            battery_charge_w=0.0,
            battery_discharge_w=5000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=15),
            action="export",
            power_w=5000,
            soc=0.40,
            battery_charge_w=0.0,
            battery_discharge_w=5000,
        ),
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    # Entire 4-slot window is "export-allowed" purely by positive export price
    # (this is how _positive_price_export_slots feeds allowed_slots) — the
    # charge slot at index 1 is swept into the contiguous run even though it
    # is not itself export-eligible.
    spread = coordinator._spread_export_schedule(
        schedule,
        [True, True, True, True],
        export_reserve_floor=0.20,
    )

    charge_slot = spread.actions[1]
    assert charge_slot.action == "charge", (
        "LP-planned charge slot was rewritten to export by the spread — "
        f"got action={charge_slot.action!r}"
    )
    assert charge_slot.battery_charge_w == pytest.approx(5000)
    assert charge_slot.power_w == pytest.approx(5000)
    # The charge slot's SOC must also be untouched (proves it wasn't
    # recreated by the spread loop at all).
    assert charge_slot.soc == pytest.approx(0.60)

    # The three true export slots must still be spread to "export".
    export_slots = [spread.actions[0], spread.actions[2], spread.actions[3]]
    assert all(action.action == "export" for action in export_slots)
    assert all(action.battery_charge_w == 0.0 for action in export_slots)

    # Energy conservation: only the export/discharge slots' energy is
    # redistributed — since the charge slot is correctly excluded from the
    # denominator, the flattened power should equal the original per-slot
    # export power exactly (three equal 5000 W slots spread across three
    # eligible positions nets back to 5000 W each).
    assert export_slots[0].power_w == pytest.approx(5000.0, abs=0.1)
    assert export_slots[1].power_w == pytest.approx(5000.0, abs=0.1)
    assert export_slots[2].power_w == pytest.approx(5000.0, abs=0.1)


def test_spread_export_schedule_normal_run_without_charge_slot_still_spreads(opt_module):
    """Sanity check: a contiguous export-allowed run with no charge slot in it
    keeps spreading export energy evenly across all eligible slots, unchanged
    by the OB-6 fix.
    """
    coordinator = _coordinator(opt_module, "octopus")
    coordinator.battery_system = "goodwe"  # target-export-power brand
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 10000
    coordinator._config.battery_capacity_wh = 10000

    start = datetime(2026, 5, 3, 17, 30, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="export",
            power_w=4000,
            soc=0.90,
            battery_charge_w=0.0,
            battery_discharge_w=4000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5),
            action="export",
            power_w=6000,
            soc=0.80,
            battery_charge_w=0.0,
            battery_discharge_w=6000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=10),
            action="export",
            power_w=5000,
            soc=0.70,
            battery_charge_w=0.0,
            battery_discharge_w=5000,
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
        [True, True, True],
        export_reserve_floor=0.20,
    )

    assert {action.action for action in spread.actions} == {"export"}
    assert [action.power_w for action in spread.actions] == pytest.approx(
        [5000.0, 5000.0, 5000.0], abs=0.1
    )
    original_wh = sum(a.power_w for a in actions) * (5 / 60)
    spread_wh = sum(a.power_w for a in spread.actions) * (5 / 60)
    assert spread_wh == pytest.approx(original_wh, abs=0.1)


def test_spread_export_preserves_fixed_manual_discharge_and_solar_charge_island(
    opt_module,
):
    """A user-owned discharge is not discretionary spread-export energy."""
    coordinator = _coordinator(opt_module, "agl")
    coordinator.battery_system = "foxess"
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 22_000
    coordinator._config.battery_capacity_wh = 48_000

    start = datetime(2026, 10, 6, 6, 10, tzinfo=timezone.utc)
    actions = [
        opt_module.ScheduleAction(
            timestamp=start,
            action="export",
            power_w=22_000,
            soc=0.9792,
            battery_discharge_w=22_000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5),
            action="export",
            power_w=22_000,
            soc=0.9584,
            battery_discharge_w=22_000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=10),
            action="export",
            power_w=22_000,
            soc=0.9376,
            battery_discharge_w=22_000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=15),
            action="charge",
            power_w=5_000,
            soc=0.9472,
            battery_charge_w=5_000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=20),
            action="export",
            power_w=6_000,
            soc=0.9360,
            battery_discharge_w=6_000,
        ),
        opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=25),
            action="self_consumption",
            power_w=0.0,
            soc=0.9349,
            battery_discharge_w=1_000,
        ),
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )
    projection = SimpleNamespace(
        control_type="discharge",
        active_slots=[True, True, True, False, False, False],
    )
    coordinator._annotate_manual_control_schedule(schedule, projection)

    spread = coordinator._spread_export_schedule(
        schedule,
        [True] * len(actions),
        export_reserve_floor=0.80,
        export_prices=[0.28] * len(actions),
        manual_control_projection=projection,
    )

    for idx in range(3):
        assert spread.actions[idx].action == "export"
        assert spread.actions[idx].power_w == pytest.approx(22_000)
        assert spread.actions[idx].battery_discharge_w == pytest.approx(22_000)
        assert spread.actions[idx].soc == pytest.approx(actions[idx].soc)
        assert spread.actions[idx].control_source == "manual"
    assert spread.actions[3].action == "charge"
    assert spread.actions[3].battery_charge_w == pytest.approx(5_000)


def test_bridge_does_not_replace_fixed_manual_self_consumption_slot(opt_module):
    """The one-slot export bridge cannot take over an active user control."""
    coordinator = _coordinator(opt_module, "agl")
    coordinator.battery_system = "foxess"
    coordinator._config.max_discharge_w = 5_000
    start = datetime(2026, 10, 6, 6, 10, tzinfo=timezone.utc)
    schedule = opt_module.OptimizationSchedule(
        actions=[
            opt_module.ScheduleAction(
                timestamp=start,
                action="export",
                power_w=5_000,
                soc=0.80,
                battery_discharge_w=5_000,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=5),
                action="self_consumption",
                power_w=0.0,
                soc=0.79,
                battery_discharge_w=0.0,
            ),
            opt_module.ScheduleAction(
                timestamp=start + timedelta(minutes=10),
                action="export",
                power_w=5_000,
                soc=0.78,
                battery_discharge_w=5_000,
            ),
        ],
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )
    projection = SimpleNamespace(
        control_type="self_consumption",
        active_slots=[False, True, False],
    )
    coordinator._annotate_manual_control_schedule(schedule, projection)

    bridged = coordinator._bridge_short_export_gaps(
        schedule,
        export_prices=[0.28, 0.28, 0.28],
        authoritative_reserve_floor=0.05,
        manual_control_projection=projection,
    )

    assert bridged.actions[1].action == "self_consumption"
    assert bridged.actions[1].control_source == "manual"
    assert bridged.actions[1].battery_discharge_w == pytest.approx(0.0)


@pytest.mark.parametrize("overlay", ["spread", "bridge"])
def test_export_shaping_preserves_a_joint_ev_slot(opt_module, overlay):
    """A battery export overlay must leave the solver's EV power source intact."""
    coordinator = _coordinator(opt_module, "agl")
    coordinator.battery_system = "foxess"
    coordinator._config.interval_minutes = 5
    coordinator._config.battery_capacity_wh = 10_000
    coordinator._config.max_discharge_w = 7_000
    start = datetime(2026, 10, 6, 6, 10, tzinfo=timezone.utc)

    def make_schedule():
        return opt_module.OptimizationSchedule(
            actions=[
                opt_module.ScheduleAction(
                    timestamp=start + timedelta(minutes=5 * idx),
                    action="self_consumption" if idx == 1 else "export",
                    power_w=0.0 if idx == 1 else 4_500.0,
                    soc=0.8 - 0.04 * idx,
                    battery_discharge_w=0.0 if idx == 1 else 4_500.0,
                    ev_charge_w=3_600.0 if idx == 1 else 0.0,
                )
                for idx in range(3)
            ],
            predicted_cost=0.0,
            predicted_savings=0.0,
            last_updated=start,
        )

    def apply_overlay(preserve_ev_sources):
        schedule = make_schedule()
        if overlay == "spread":
            return coordinator._spread_export_schedule(
                schedule, [True] * 3, export_reserve_floor=0.2,
                export_prices=[0.28] * 3, preserve_ev_sources=preserve_ev_sources,
            )
        return coordinator._bridge_short_export_gaps(
            schedule, export_prices=[0.28] * 3, authoritative_reserve_floor=0.2,
            preserve_ev_sources=preserve_ev_sources,
        )

    assert apply_overlay(False).actions[1].battery_discharge_w > 0
    protected = apply_overlay(True)
    assert protected.actions[1] == make_schedule().actions[1]
    assert [action.power_w for action in protected.actions] == [4_500.0, 0.0, 4_500.0]


def test_spread_export_respects_different_confidence_values_across_source_intervals(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator._config.max_discharge_w = 10000
    coordinator._config.battery_capacity_wh = 10000
    start = datetime(2026, 5, 3, 2, 0, tzinfo=timezone.utc)
    actions = [opt_module.ScheduleAction(timestamp=start + timedelta(minutes=5*t), action="export", power_w=p, soc=0.9-t*0.05, battery_charge_w=0, battery_discharge_w=p) for t, p in enumerate([6000, 2000, 1000, 1000])]
    schedule = opt_module.OptimizationSchedule(actions=actions, predicted_cost=0, predicted_savings=0, last_updated=start)
    # Same scalar inside each source interval, distinct values between them.
    spread = coordinator._spread_export_schedule(schedule, True, export_reserve_floor=0.2, export_prices=[10, 10, 5, 5])
    assert [a.power_w for a in spread.actions] == pytest.approx([4000, 4000, 1000, 1000], abs=0.1)
    assert sum(a.power_w for a in spread.actions) == pytest.approx(sum(a.power_w for a in actions), abs=0.1)


def test_spread_export_does_not_move_pre_refill_export_past_a_grid_charge(opt_module):
    """Ticket 474: a flat export price spanning a free-import refill must not
    let Spread export carry pre-refill export energy into the afternoon.

    The LP exports just before a free-import charge (the energy is refilled
    for nothing). The same 5c base export rate continues after the refill,
    so the allowed window spans the charge. Spreading across it moved part of
    the pre-refill export to the late afternoon, after the battery was full,
    which drew down the energy reserved for the later premium-export window.
    """
    coordinator = _coordinator(opt_module, "covau")
    coordinator.battery_system = "goodwe"  # target-export-power brand
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    coordinator._config.battery_capacity_wh = 18000

    start = datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)

    def _slot(pos, action, *, soc, charge=0.0, discharge=0.0, power=None):
        return opt_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5 * pos),
            action=action,
            power_w=(charge or discharge) if power is None else power,
            soc=soc,
            battery_charge_w=charge,
            battery_discharge_w=discharge,
        )

    actions = [
        # LP: export before the free-import refill.
        _slot(0, "export", soc=0.62, discharge=5000),
        _slot(1, "export", soc=0.58, discharge=5000),
        # Free-import refill to full.
        _slot(2, "charge", soc=0.80, charge=5000),
        _slot(3, "charge", soc=1.00, charge=5000),
        # Afternoon: battery full, LP holds it for the later premium window.
        _slot(4, "self_consumption", soc=1.00),
        _slot(5, "self_consumption", soc=1.00),
        _slot(6, "self_consumption", soc=1.00),
        _slot(7, "self_consumption", soc=1.00),
    ]
    schedule = opt_module.OptimizationSchedule(
        actions=actions,
        predicted_cost=0,
        predicted_savings=0,
        last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule,
        [True] * len(actions),
        export_reserve_floor=0.48,
        export_prices=[0.05] * len(actions),
    )

    for pos in range(4, 8):
        assert spread.actions[pos].action == "self_consumption", (
            f"slot {pos} after the refill was turned into "
            f"{spread.actions[pos].action!r}"
        )
        assert spread.actions[pos].soc == pytest.approx(1.0)
    assert spread.actions[0].action == "export"
    assert spread.actions[1].action == "export"
    assert spread.actions[0].power_w + spread.actions[1].power_w == pytest.approx(
        10000.0, abs=0.2
    )
    assert spread.actions[2].action == "charge"
    assert spread.actions[3].action == "charge"
    assert spread.actions[3].soc == pytest.approx(1.0)
