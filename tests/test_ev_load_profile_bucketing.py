"""Regression tests for OB-23: EV load profile must bucket by LOCAL hour/weekday.

`LoadProfileEstimator.update_from_history` builds a 24-hour weekday/weekend
load profile from Home Assistant history. `State.last_updated` is UTC-aware,
so bucketing directly off it (pre-fix) rotates the learned curve by the
local UTC offset on any non-UTC install. Consumers (`estimate_load_at_hour`
and friends) query the profile using the LOCAL hour, so the buckets must be
built in local time too.
"""

from __future__ import annotations

import asyncio
import ast
import importlib
import math
import sys
import textwrap
import types
from typing import Any
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import pin_power_sync_clock, pinned_sys_modules


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

# --- Home Assistant stub environment -----------------------------------
# Mirrors the proven-working stub set from tests/test_ev_price_level_ownership.py
# (confirmed to import power_sync.automations.ev_charging_planner standalone),
# plus a recorder/recorder.history stub (mirroring tests/test_load_estimator.py)
# since update_from_history() does a function-local
# `from homeassistant.components.recorder import get_instance` import.

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
)
_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_exceptions = sys.modules.setdefault(
    "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
)
_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_storage = sys.modules.setdefault(
    "homeassistant.helpers.storage", types.ModuleType("homeassistant.helpers.storage")
)
_ha_update = sys.modules.setdefault(
    "homeassistant.helpers.update_coordinator",
    types.ModuleType("homeassistant.helpers.update_coordinator"),
)
_ha_er = sys.modules.setdefault(
    "homeassistant.helpers.entity_registry",
    types.ModuleType("homeassistant.helpers.entity_registry"),
)
_ha_dr = sys.modules.setdefault(
    "homeassistant.helpers.device_registry",
    types.ModuleType("homeassistant.helpers.device_registry"),
)
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
)
_ha_aiohttp_client = sys.modules.setdefault(
    "homeassistant.helpers.aiohttp_client",
    types.ModuleType("homeassistant.helpers.aiohttp_client"),
)
_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_components = sys.modules.setdefault(
    "homeassistant.components", types.ModuleType("homeassistant.components")
)
_ha_recorder = sys.modules.setdefault(
    "homeassistant.components.recorder", types.ModuleType("homeassistant.components.recorder")
)
_ha_recorder_history = sys.modules.setdefault(
    "homeassistant.components.recorder.history",
    types.ModuleType("homeassistant.components.recorder.history"),
)

_ha_core.HomeAssistant = type("HomeAssistant", (), {})
_ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
_ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
_ha_er.async_get = lambda hass: getattr(hass, "entity_registry", None)
_ha_dr.async_get = lambda hass: getattr(hass, "device_registry", None)
_ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
_ha_update.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "__init__": lambda self, *args, **kwargs: None,
    },
)
_ha_event.async_track_time_interval = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_point_in_time = lambda *args, **kwargs: (lambda: None)

# The fixture under test converts UTC -> a fixed local offset of +10h
# (e.g. Australia/Sydney, AEST) to make the bug's rotation observable.
LOCAL_OFFSET = timedelta(hours=10)
_ha_dt.now = lambda *args, **kwargs: datetime.now(timezone.utc) + LOCAL_OFFSET
_ha_dt.utcnow = lambda *args, **kwargs: datetime.now(timezone.utc)
_ha_dt.as_local = lambda value: value + LOCAL_OFFSET
_ha_dt.DEFAULT_TIME_ZONE = timezone(LOCAL_OFFSET)

_ha_recorder.get_instance = lambda hass: getattr(hass, "_fake_recorder", None)
_ha_recorder_history.get_significant_states = object()  # never actually called by the fake recorder

_ha_helpers.entity_registry = _ha_er
_ha_helpers.device_registry = _ha_dr
_ha_helpers.storage = _ha_storage
_ha_helpers.update_coordinator = _ha_update
_ha_helpers.event = _ha_event
_ha_helpers.aiohttp_client = _ha_aiohttp_client
_ha_root.helpers = _ha_helpers
_ha_util.dt = _ha_dt
_ha_root.util = _ha_util
_ha_root.components = _ha_components
_ha_components.recorder = _ha_recorder
_ha_recorder.history = _ha_recorder_history

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_optimization = types.ModuleType("power_sync.optimization")
_optimization.__path__ = [str(ROOT / "optimization")]
sys.modules["power_sync.optimization"] = _optimization

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

if not hasattr(sys.modules.get("power_sync.const"), "TESLA_INTEGRATIONS"):
    sys.modules.pop("power_sync.const", None)

ev_planner = importlib.import_module("power_sync.automations.ev_charging_planner")


@pytest.fixture(autouse=True)
def _pin_local_offset_clock():
    """Hold this module's +10h local clock regardless of collection order."""
    _ha_recorder.get_instance = lambda hass: getattr(hass, "_fake_recorder", None)
    with pinned_sys_modules(
        {
            "homeassistant.util.dt": _ha_dt,
            "homeassistant.components.recorder": _ha_recorder,
            "homeassistant.components.recorder.history": _ha_recorder_history,
        }
    ), pin_power_sync_clock(
        ev_planner,
        now=lambda *args, **kwargs: datetime.now(timezone.utc) + LOCAL_OFFSET,
        utcnow=lambda *args, **kwargs: datetime.now(timezone.utc),
        as_local=lambda value: value + LOCAL_OFFSET,
    ):
        yield


# --- Fakes ---------------------------------------------------------------


class _FakeState:
    def __init__(
        self,
        entity_id: str,
        state: str,
        last_updated: datetime,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.state = state
        self.last_updated = last_updated
        self.attributes = attributes or {}


class _FakeStates:
    """Minimal hass.states stub supporting async_entity_ids()."""

    def __init__(self, entity_ids: list[str]) -> None:
        self._entity_ids = entity_ids

    def async_entity_ids(self, domain: str | None = None):
        if domain is None:
            return list(self._entity_ids)
        return [e for e in self._entity_ids if e.startswith(f"{domain}.")]


class _FakeRecorder:
    """Returns canned history without touching get_significant_states."""

    def __init__(self, history: dict) -> None:
        self._history = history

    async def async_add_executor_job(self, func, hass, start_time, end_time, entity_ids):
        return self._history


class _FakeHass:
    def __init__(self, load_entity: str, history_states: list[_FakeState]) -> None:
        self.states = _FakeStates([load_entity])
        self._fake_recorder = _FakeRecorder({load_entity: history_states})


LOAD_ENTITY = "sensor.home_load_power"


def _run(coro):
    return asyncio.run(coro)


# --- Tests -----------------------------------------------------------------


def test_load_profile_bucketed_by_local_hour_not_utc():
    """08:00 UTC == 18:00 local (+10h). The reading must land in local bucket 18."""
    utc_instant = datetime(2026, 7, 8, 8, 0, tzinfo=timezone.utc)  # Wed both UTC and local
    state = _FakeState(LOAD_ENTITY, "3500", utc_instant)  # 3500 W -> 3.5 kW
    hass = _FakeHass(LOAD_ENTITY, [state])

    estimator = ev_planner.LoadProfileEstimator(hass)
    _run(estimator.update_from_history(days=14))

    weekday_profile = estimator._load_history["weekday"]

    # Fixed (local-hour) behaviour: the learned reading lands at local hour 18.
    assert weekday_profile[18] == pytest.approx(3.5)
    # Bucket 8 (the UTC hour) must NOT have been touched by this reading -
    # it should still hold the untouched default for that hour.
    assert weekday_profile[8] == pytest.approx(
        ev_planner.LoadProfileEstimator.DEFAULT_WEEKDAY_PROFILE[8]
    )
    assert weekday_profile[8] != pytest.approx(3.5)


def test_load_profile_weekend_flag_uses_local_weekday():
    """Sun 23:00 UTC == Mon 09:00 local (+10h): must bucket as WEEKDAY hour 9."""
    utc_instant = datetime(2026, 7, 12, 23, 0, tzinfo=timezone.utc)  # Sunday in UTC
    state = _FakeState(LOAD_ENTITY, "2500", utc_instant)  # 2500 W -> 2.5 kW
    hass = _FakeHass(LOAD_ENTITY, [state])

    estimator = ev_planner.LoadProfileEstimator(hass)
    _run(estimator.update_from_history(days=14))

    weekday_profile = estimator._load_history["weekday"]
    weekend_profile = estimator._load_history["weekend"]

    # Fixed behaviour: local time is Monday 09:00 -> weekday bucket 9.
    assert weekday_profile[9] == pytest.approx(2.5)
    # The weekend bucket for hour 23 must remain the untouched default -
    # the UTC-Sunday reading must not have landed there.
    assert weekend_profile[23] == pytest.approx(
        ev_planner.LoadProfileEstimator.DEFAULT_WEEKEND_PROFILE[23]
    )
    assert weekend_profile[23] != pytest.approx(2.5)


@pytest.mark.parametrize(
    ("home_entity", "home_reading", "expected_kw"),
    [
        ("sensor.power_sync_home_load", "1", 1),
        ("sensor.renamed_household_demand", "1", 1),
        ("sensor.renamed_household_demand", "unavailable", 8),
    ],
)
def test_standalone_forecast_prefers_recorded_household_load(
    monkeypatch, home_entity, home_reading, expected_kw,
):
    instant = datetime(2026, 7, 8, 8, 0, tzinfo=timezone.utc)
    raw = "sensor.inverter_load_power"
    hass = _FakeHass(raw, [_FakeState(raw, "8000", instant)])
    hass.states = _FakeStates([raw, home_entity])
    hass._fake_recorder._history[home_entity] = [
        _FakeState(home_entity, home_reading, instant, {"unit_of_measurement": "kW", "home_load_basis": "excludes_ev"})
    ]
    registry = SimpleNamespace(async_get_entity_id=lambda domain, platform, unique_id: (
        home_entity if (domain, platform, unique_id) == ("sensor", "power_sync", "entry-1_home_load") else None
    ))
    monkeypatch.setattr(sys.modules["homeassistant.helpers"], "entity_registry", _ha_er, raising=False)
    monkeypatch.setattr(_ha_er, "async_get", lambda _hass: registry)
    estimator = ev_planner.SurplusForecaster(hass, SimpleNamespace(entry_id="entry-1")).load_estimator
    _run(estimator.update_from_history())
    assert estimator._load_history["weekday"][18] == pytest.approx(expected_kw)


def test_load_profile_preserves_kw_sensor_units():
    """Recorder states already expressed in kW must not be divided twice."""
    utc_instant = datetime(2026, 8, 17, 22, 0, tzinfo=timezone.utc)
    state = _FakeState(
        LOAD_ENTITY,
        "1.514",
        utc_instant,
        {"unit_of_measurement": "kW"},
    )
    hass = _FakeHass(LOAD_ENTITY, [state])

    estimator = ev_planner.LoadProfileEstimator(hass)
    _run(estimator.update_from_history(days=14))

    # 22:00 UTC is 08:00 local on the following weekday. Before the fix this
    # became 0.001514 kW, fabricating early-morning solar surplus for EV plans.
    assert estimator._load_history["weekday"][8] == pytest.approx(1.514)


# --- HD-16: dual EV-load overlays must not stack ---------------------------
#
# `OptimizationCoordinator._run_optimization` overlays EV charging demand
# onto the LP load forecast from two independent sources: the external
# `planned_ev_load_entity` sensor (`_get_planned_ev_load_forecast`) and the
# internal AutoScheduleExecutor plan (`_get_ev_planned_load`). Pre-fix, both
# overlays are added unconditionally with no mutual exclusion, so a user who
# configures both for the same vehicle double-counts EV demand in the LP
# load forecast. The overlay block is extracted straight from
# coordinator.py's source (AST/text-slice, per the AGENTS.md source-extraction
# pattern) and exec'd against a fake coordinator, so the test runs the real
# production logic rather than a re-implementation.

COORDINATOR_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "optimization"
    / "coordinator.py"
)


def _ev_overlay_block_source() -> str:
    source = COORDINATOR_PATH.read_text()
    marker = "# Overlay EV charging plan onto load forecast"
    marker_idx = source.index(marker)
    line_start = source.rindex("\n", 0, marker_idx) + 1
    end_marker = "import_prices = prices[0] if prices else []"
    end_idx = source.index(end_marker, marker_idx)
    return textwrap.dedent(source[line_start:end_idx])


class _FakeOverlayCoordinator:
    """Stands in for `self` inside the extracted overlay block."""

    def __init__(
        self,
        *,
        external_forecast: list[float] | None,
        internal_forecast: list[float] | None,
        ev_integration_enabled: bool,
    ) -> None:
        self._external_forecast = external_forecast
        self._internal_forecast = internal_forecast
        self._ev_integration_enabled = ev_integration_enabled
        self._config = SimpleNamespace(interval_minutes=5)
        self.hass = SimpleNamespace(config=SimpleNamespace(time_zone="Australia/Brisbane"))
        self._last_planned_ev_load_forecast_w = None
        self._last_effective_ev_load_forecast_w = None
        self._last_smart_schedule_ev_load_w = None
        self._last_price_level_expected_ev_load_w = None
        self._last_price_level_projection = None
        self._last_ev_optimizer_policy = None
        self._planned_ev_load_entity_id = "sensor.external" if external_forecast else None
        self._warned_dual_ev_overlay = False
        self._ev_charge_plan = None
        self._price_components = {}
        self._policy_loadpoints = []

    def _get_planned_ev_load_forecast(self, n_intervals: int) -> list[float] | None:
        return self._external_forecast

    def _incorporate_tesla_schedule_forecasts(self, n_intervals, smart, price):
        from power_sync.optimization.tesla_schedules import merge_native_schedules

        native = getattr(self, '_native_forecasts', {})
        smart, price, self._pending_ev_charge_plan = merge_native_schedules(
            native=native, smart=smart, price=price, plans=self._pending_ev_charge_plan,
            canonical={}, interval_minutes=self._config.interval_minutes,
        )
        return smart, price, set(native)

    def _price_timestamps(self, n: int) -> list:
        return [None] * n

    def _build_ev_charge_plan(self, schedule_timestamps):
        # These cases cover the overlay's own internal/external merge, so LP
        # co-optimization is off; when it is on the overlay is superseded and
        # there is nothing here to merge.
        self._last_ev_optimizer_policy = {
            identifier: {} for identifier in self._policy_loadpoints
        }
        return self._ev_charge_plan

    async def _build_price_level_projection(self, n_intervals: int):
        return SimpleNamespace(
            expected_w=tuple(0.0 for _ in range(n_intervals)),
            expected_by_loadpoint=self._price_components,
            conditional_cap_w=tuple(0.0 for _ in range(n_intervals)),
            windows=(),
            warnings=(),
            with_suppressed_expected=lambda **_kwargs: self._empty_projection(n_intervals),
        )

    def _empty_projection(self, n_intervals: int):
        return SimpleNamespace(
            expected_w=tuple(0.0 for _ in range(n_intervals)),
            expected_by_loadpoint={},
            conditional_cap_w=tuple(0.0 for _ in range(n_intervals)),
            windows=(),
            warnings=(),
        )

    def _get_ev_planned_load_components(self, n_intervals: int):
        return {"ev": self._internal_forecast} if self._internal_forecast else {}

    def _canonical_ev_loadpoint_ids(self, identifiers):
        return {str(identifier): str(identifier) for identifier in identifiers}

    def _merge_internal_ev_load_components(
        self,
        *,
        n_intervals,
        smart_components,
        price_components,
        suppressed_loadpoints=None,
    ):
        suppressed = set(suppressed_loadpoints or ())
        by_loadpoint = {}
        for source in (smart_components, price_components):
            for identifier, values in source.items():
                if identifier in suppressed:
                    continue
                target = by_loadpoint.setdefault(
                    identifier,
                    {
                        "smart": [0.0] * n_intervals,
                        "price": [0.0] * n_intervals,
                    },
                )
                key = "smart" if source is smart_components else "price"
                for index in range(min(n_intervals, len(values))):
                    target[key][index] = max(
                        target[key][index], float(values[index] or 0.0)
                    )
        effective = [0.0] * n_intervals
        smart = [0.0] * n_intervals
        marginal = [0.0] * n_intervals
        for values in by_loadpoint.values():
            for index in range(n_intervals):
                smart_value = values["smart"][index]
                selected = max(smart_value, values["price"][index])
                effective[index] += selected
                smart[index] += smart_value
                marginal[index] += max(0.0, selected - smart_value)
        self._last_ev_optimizer_policy = {
            identifier: {} for identifier in self._policy_loadpoints
        }
        return effective, smart, marginal

    def _price_level_projection_payload(self, **_kwargs):
        return {"schema_version": 1, "components": {}, "windows": []}

    def _with_solar_surplus_ev_plans(self, plans, **_kwargs):
        # No standalone Solar Surplus car in these scenarios.
        return plans


def _run_overlay(coordinator: _FakeOverlayCoordinator, load: list[float]) -> list[float]:
    source = _ev_overlay_block_source()
    wrapped = "async def _run(load):\n" + textwrap.indent(source, "    ") + "\n    return load\n"
    namespace = {
        "self": coordinator,
        "_LOGGER": SimpleNamespace(
            warning=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        ),
    }
    exec(compile(wrapped, "<ev_overlay_block>", "exec"), namespace)
    return asyncio.run(namespace["_run"](list(load)))


def test_inflight_ev_replan_keeps_committed_vehicle_ceiling(monkeypatch):
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None, internal_forecast=None, ev_integration_enabled=True
    )
    committed_at = datetime(2026, 8, 21, tzinfo=timezone.utc)
    coordinator._last_ev_charge_by_vehicle_w = {"car": [0.0]}
    coordinator._last_ev_charge_schedule_updated = committed_at

    async def interrupt_projection(_n):
        # The EV loop can run here, even if the replacement solve never finishes.
        assert coordinator._last_ev_charge_by_vehicle_w == {"car": [0.0]}
        assert coordinator._last_ev_charge_schedule_updated == committed_at
        raise asyncio.CancelledError

    monkeypatch.setattr(coordinator, "_build_price_level_projection", interrupt_projection)
    with pytest.raises(asyncio.CancelledError):
        _run_overlay(coordinator, [1500.0])


def test_ev_overlay_external_entity_only_applies_external_forecast():
    coordinator = _FakeOverlayCoordinator(
        external_forecast=[1000.0, 1000.0, 1000.0, 1000.0],
        internal_forecast=None,
        ev_integration_enabled=False,
    )
    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])
    assert result == [3000.0, 3000.0, 3000.0, 3000.0]


def test_ev_overlay_internal_plan_only_applies_internal_forecast():
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[500.0, 500.0, 500.0, 500.0],
        ev_integration_enabled=True,
    )
    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])
    assert result == [2500.0, 2500.0, 2500.0, 2500.0]


def test_ev_overlay_both_configured_does_not_double_count_ev_demand():
    """HD-16 regression: external planned_ev_load_entity AND an internal
    AutoScheduleExecutor plan configured for the same vehicle must not both
    land in the load forecast. External wins (it is the user's explicit,
    most current configuration) - the internal overlay must be skipped."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=[1000.0, 1000.0, 1000.0, 1000.0],
        internal_forecast=[500.0, 500.0, 500.0, 500.0],
        ev_integration_enabled=True,
    )
    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    # Only the external overlay should be applied (2000 + 1000 = 3000).
    # Pre-fix this stacks both overlays: 2000 + 1000 + 500 = 3500.
    assert result == [3000.0, 3000.0, 3000.0, 3000.0]


def test_ev_overlay_external_entity_suppresses_internal_lp_plan():
    """External EV demand and the internal LP variable are mutually exclusive."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=[1000.0, 1000.0, 1000.0, 1000.0],
        internal_forecast=[500.0, 500.0, 500.0, 500.0],
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = [object()]

    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert result == [3000.0, 3000.0, 3000.0, 3000.0]
    assert coordinator._pending_ev_charge_plan is None


def _extract_coordinator_method(name: str):
    tree = ast.parse(COORDINATOR_PATH.read_text())
    method = next(
        node
        for class_node in tree.body
        if isinstance(class_node, ast.ClassDef)
        and class_node.name == "OptimizationCoordinator"
        for node in class_node.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    namespace = {
        "__name__": "power_sync.optimization._ev_plan_test",
        "__package__": "power_sync.optimization",
        "datetime": datetime,
        "timedelta": timedelta,
        "dt_util": _ha_dt,
        "math": math,
        "Any": Any,
        "_LOGGER": SimpleNamespace(debug=lambda *args, **kwargs: None),
    }
    ast.fix_missing_locations(method)
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(COORDINATOR_PATH), "exec"), namespace)
    return namespace[name]


def test_solved_ev_series_keeps_exact_vehicle_zeroes_and_schedule_identity():
    """Execution may trust only the per-vehicle series from this exact solve."""
    adopt = _extract_coordinator_method("_adopt_solved_ev_series")
    updated = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    schedule = SimpleNamespace(
        last_updated=updated,
        actions=[
            SimpleNamespace(ev_charge_w=1380.0),
            SimpleNamespace(ev_charge_w=230.0),
        ],
    )
    result = SimpleNamespace(
        schedule=schedule,
        ev_charge_by_vehicle_w={
            "car-a": [0.0, 230.0],
            "car-b": [1380.0, 0.0],
        },
        ev_source_by_vehicle_w={},
    )
    coordinator = SimpleNamespace(
        _last_ev_charge_by_vehicle_w=None,
        _last_ev_charge_schedule_updated=None,
        _last_ev_source_by_vehicle_w=None,
        _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None,
    )

    adopt(coordinator, result)

    assert coordinator._last_ev_charge_by_vehicle_w == {
        "car-a": [0.0, 230.0],
        "car-b": [1380.0, 0.0],
    }
    assert coordinator._last_ev_charge_schedule_updated is updated
    assert coordinator._last_planned_ev_load_forecast_w == [1380.0, 230.0]
    assert coordinator._last_effective_ev_load_forecast_w == [1380.0, 230.0]


def test_internal_ev_forecast_prorates_trimmed_time_critical_window():
    """Optimizer demand must start at the trimmed boundary and conserve energy."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 7, 24, 2, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    plan = ev_planner.ChargingPlan(
        vehicle_id="ev",
        current_soc=57,
        target_soc=80,
        target_time="2026-07-24T05:00:00",
        energy_needed_kwh=19.1666666667,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-07-24T02:23:45",
                end_time="2026-07-24T03:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.36,
                estimated_energy_kwh=4.4466666667,
                price_cents_kwh=50.0,
                reason="target_deadline",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-07-24T03:00:00",
                end_time="2026-07-24T04:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.36,
                estimated_energy_kwh=7.36,
                price_cents_kwh=50.0,
                reason="target_deadline",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-07-24T04:00:00",
                end_time="2026-07-24T05:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.36,
                estimated_energy_kwh=7.36,
                price_cents_kwh=50.0,
                reason="target_deadline",
            ),
        ],
    )
    settings = SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )
    executor = SimpleNamespace(
        _state={"ev": SimpleNamespace(current_plan=plan)},
        _settings={"ev": settings},
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(
            coordinator,
            36,
        )
        ev_load = [
            sum(values[index] for values in components.values())
            for index in range(36)
        ] if components else None
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert ev_load is not None
    assert ev_load[:4] == [0.0, 0.0, 0.0, 0.0]
    assert ev_load[4] == pytest.approx(1840.0)
    assert max(ev_load) == pytest.approx(7360.0)
    assert sum(ev_load) / 1000 * (5 / 60) == pytest.approx(
        plan.energy_needed_kwh
    )


def test_internal_ev_forecast_ignores_disabled_vehicle_beside_enabled_vehicle():
    """Only the enabled vehicle may contribute to a multi-EV optimiser overlay."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 11, 12, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    disabled_plan = ev_planner.ChargingPlan(
        vehicle_id="tessy",
        current_soc=50,
        target_soc=80,
        target_time="2026-08-11T14:00:00",
        energy_needed_kwh=4.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-11T12:00:00+10:00",
                end_time="2026-08-11T14:00:00+10:00",
                source="grid_peak",
                estimated_power_kw=2.0,
                estimated_energy_kwh=4.0,
                price_cents_kwh=31.0,
                reason="cached_disabled_plan",
            ),
        ],
    )
    enabled_plan = ev_planner.ChargingPlan(
        vehicle_id="w3rt1e",
        current_soc=64,
        target_soc=80,
        target_time="2026-08-11T14:00:00",
        energy_needed_kwh=4.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-11T12:00:00+10:00",
                end_time="2026-08-11T14:00:00+10:00",
                source="grid_peak",
                estimated_power_kw=2.0,
                estimated_energy_kwh=4.0,
                price_cents_kwh=31.0,
                reason="enabled_plan",
            ),
        ],
    )
    executor = SimpleNamespace(
        _state={
            "tessy": SimpleNamespace(current_plan=disabled_plan),
            "w3rt1e": SimpleNamespace(current_plan=enabled_plan),
        },
        _settings={
            "tessy": SimpleNamespace(
                enabled=False,
                max_charge_amps=10,
                voltage=230,
                phases=1,
            ),
            "w3rt1e": SimpleNamespace(
                enabled=True,
                max_charge_amps=10,
                voltage=230,
                phases=1,
            ),
        },
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(
            coordinator,
            24,
        )
        ev_load = [
            sum(values[index] for values in components.values())
            for index in range(24)
        ] if components else None
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert ev_load == pytest.approx([2000.0] * 24)


def test_internal_ev_forecast_suppresses_price_blocked_plan_but_keeps_deadline():
    """Cached non-executable windows must not become optimiser household load."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 16, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    def plan(vehicle_id, priority):
        return ev_planner.ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=60,
            target_soc=80,
            target_time=None,
            energy_needed_kwh=2.3,
            windows=[
                ev_planner.PlannedChargingWindow(
                    start_time=now.isoformat(),
                    end_time=(now + timedelta(hours=1)).isoformat(),
                    source="grid_peak",
                    estimated_power_kw=2.3,
                    estimated_energy_kwh=2.3,
                    price_cents_kwh=31.0,
                    reason="cached_plan",
                )
            ],
            priority=priority,
            # Deliberately stale: current settings below are authoritative.
            max_grid_price_cents=40.0,
        )

    def settings(priority):
        return SimpleNamespace(
        enabled=True,
        max_charge_amps=10,
        voltage=230,
        phases=1,
        priority=priority,
        max_grid_price_cents=25.0,
        )
    executor = SimpleNamespace(
        _state={
            "w3rt1e": SimpleNamespace(
                current_plan=plan("w3rt1e", "cost_optimized")
            ),
            "tessy": SimpleNamespace(
                current_plan=plan("tessy", "time_critical")
            ),
        },
        _settings={
            "w3rt1e": settings("cost_optimized"),
            "tessy": settings("time_critical"),
        },
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(coordinator, 12)
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert set(components) == {"tessy"}
    assert components["tessy"] == pytest.approx([2300.0] * 12)


def test_internal_ev_forecast_suppresses_grid_slots_blocked_by_demand_window():
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 16, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now
    plan = ev_planner.ChargingPlan(
        vehicle_id="car",
        current_soc=60,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=2.3,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.isoformat(),
                end_time=(now + timedelta(hours=1)).isoformat(),
                source="grid_peak",
                estimated_power_kw=2.3,
                estimated_energy_kwh=2.3,
                price_cents_kwh=10.0,
                reason="cached_plan",
            )
        ],
        priority="time_critical",
        max_grid_price_cents=25.0,
    )
    settings = SimpleNamespace(
        enabled=True,
        max_charge_amps=10,
        voltage=230,
        phases=1,
    )
    executor = SimpleNamespace(
        _state={"car": SimpleNamespace(current_plan=plan)},
        _settings={"car": settings},
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
        planner=SimpleNamespace(
            _is_grid_charging_blocked_at=lambda _timestamp: True
        ),
    )
    ev_planner.set_auto_schedule_executor(executor)
    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(coordinator, 12)
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert components == {}


def test_internal_ev_arbitration_uses_max_for_one_loadpoint_and_sum_for_distinct():
    """Smart and Price-Level candidates share a charger without stacking."""
    merge = _extract_coordinator_method("_merge_internal_ev_load_components")
    coordinator = SimpleNamespace(
        _canonical_ev_loadpoint_ids=lambda identifiers: {
            "fleet_vin": "physical_a",
            "ble_alias": "physical_a",
            "other": "physical_b",
        },
    )

    effective, smart, price = merge(
        coordinator,
        n_intervals=2,
        smart_components={"fleet_vin": [7000, 0]},
        price_components={
            "ble_alias": (3600, 7200),
            "other": (2000, 2000),
        },
    )

    assert effective == pytest.approx([9000, 9200])
    assert smart == pytest.approx([7000, 0])
    assert price == pytest.approx([2000, 9200])

    suppressed_effective, suppressed_smart, suppressed_price = merge(
        coordinator,
        n_intervals=2,
        smart_components={"fleet_vin": [7000, 0]},
        price_components={
            "ble_alias": (3600, 7200),
            "other": (2000, 2000),
        },
        suppressed_loadpoints={"physical_a"},
    )

    assert suppressed_effective == pytest.approx([2000, 2000])
    assert suppressed_smart == pytest.approx([0, 0])
    assert suppressed_price == pytest.approx([2000, 2000])


def test_price_level_projection_payload_is_versioned_and_array_aligned():
    payload_method = _extract_coordinator_method("_price_level_projection_payload")
    now = datetime(2026, 8, 17, 8, 0, tzinfo=timezone.utc)
    old_now = _ha_dt.now
    _ha_dt.now = lambda: now
    try:
        projection = SimpleNamespace(
            conditional_cap_w=(0.0, 7400.0),
            windows=(SimpleNamespace(to_dict=lambda: {"id": "window"}),),
            warnings=("diagnostic",),
        )
        coordinator = SimpleNamespace(
            hass=SimpleNamespace(config=SimpleNamespace(time_zone="Australia/Brisbane")),
            _config=SimpleNamespace(interval_minutes=5),
        )
        payload = payload_method(
            coordinator,
            projection=projection,
            effective_source="internal",
            external_w=[0.0, 0.0],
            smart_w=[7000.0, 0.0],
            price_expected_w=[0.0, 7200.0],
        )
    finally:
        _ha_dt.now = old_now

    assert payload["schema_version"] == 1
    assert payload["timezone"] == "Australia/Brisbane"
    assert payload["interval_minutes"] == 5
    assert payload["effective_source"] == "internal"
    assert payload["components"] == {
        "external_w": [0.0, 0.0],
        "smart_schedule_w": [7000.0, 0.0],
        "price_level_expected_w": [0.0, 7200.0],
        "price_level_conditional_cap_w": [0.0, 7400.0],
    }
    assert payload["windows"] == [{"id": "window"}]
    assert payload["warnings"] == ["diagnostic"]


def test_ev_overlay_is_suppressed_when_the_lp_co_optimizes():
    """The decision variable supersedes the overlay; counting both doubles EV."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[3000.0, 3000.0, 0.0, 0.0],
        ev_integration_enabled=True,
    )
    # _build_ev_charge_plan returns one plan per vehicle.
    coordinator._ev_charge_plan = [
        SimpleNamespace(
            energy_needed_kwh=6.0,
            vehicle_id="ev",
        )
    ]

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    # Load is untouched: the car is now the solver's decision variable.
    assert load == [2000.0, 2000.0, 2000.0, 2000.0]
    assert coordinator._last_planned_ev_load_forecast_w is None


def test_policy_blocked_empty_ev_plan_suppresses_internal_overlay():
    """An empty authoritative plan means every managed EV slot is blocked."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[3000.0, 3000.0, 0.0, 0.0],
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = []

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [2000.0, 2000.0, 2000.0, 2000.0]
    assert coordinator._last_planned_ev_load_forecast_w is None


def test_empty_smart_plan_preserves_unrelated_price_level_demand():
    """A blocked/no-op Smart plan must not erase another EV loadpoint."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=None,
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = []
    coordinator._price_components = {
        "price-level-ev": [6800.0, 6800.0, 0.0, 0.0]
    }

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [8800.0, 8800.0, 2000.0, 2000.0]


def test_blocked_smart_loadpoint_still_suppresses_price_level_takeover():
    """A blocked Smart owner protects its loadpoint, not unrelated EVs."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=None,
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = []
    coordinator._policy_loadpoints = ["smart-ev"]
    coordinator._price_components = {
        "smart-ev": [6800.0, 6800.0, 0.0, 0.0],
        "other-ev": [1200.0, 1200.0, 0.0, 0.0],
    }

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [3200.0, 3200.0, 2000.0, 2000.0]


@pytest.mark.parametrize('smart_enabled', [False, True])
def test_tesla_schedules_enter_actual_overlay_with_smart_off_or_on(smart_enabled):
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[7000.0, 7000.0, 0.0, 0.0],
        ev_integration_enabled=smart_enabled,
    )
    coordinator._native_forecasts = {
        'ev': SimpleNamespace(power_w=(7000.0, 7000.0, 0.0, 0.0), energy_needed_kwh=10.0)
    }
    if smart_enabled:
        coordinator._ev_charge_plan = [SimpleNamespace(
            vehicle_id='ev', energy_needed_kwh=10.0, charge_efficiency=1.0)]
        coordinator._policy_loadpoints = ['ev']
    load = _run_overlay(coordinator, [2000.0] * 4)
    assert load == [9000.0, 9000.0, 2000.0, 2000.0]
    assert coordinator._pending_ev_charge_plan == ([] if smart_enabled else None)
    assert coordinator._fixed_ev_load_forecast_w == [7000.0, 7000.0, 0.0, 0.0]


def test_fixed_tesla_and_solved_other_vehicle_are_both_published_once():
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    coordinator = SimpleNamespace(
        _fixed_ev_load_forecast_w=[7000.0, 0.0],
        _last_planned_ev_load_forecast_w=[7000.0, 0.0],
        _last_effective_ev_load_forecast_w=[7000.0, 0.0],
    )
    result = SimpleNamespace(
        schedule=SimpleNamespace(actions=[SimpleNamespace(ev_charge_w=2000.0), SimpleNamespace(ev_charge_w=3000.0)]),
        ev_charge_by_vehicle_w={'other': [2000.0, 3000.0]},
    )
    adopt(coordinator, result)
    assert coordinator._last_planned_ev_load_forecast_w == [9000.0, 3000.0]
    adopt(coordinator, result)
    assert coordinator._last_effective_ev_load_forecast_w == [9000.0, 3000.0]


def test_lp_plan_suppresses_only_its_loadpoint_overlay():
    """Co-optimizing one EV must retain independent Price-Level demand."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[3000.0, 3000.0, 0.0, 0.0],
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = [
        SimpleNamespace(
            energy_needed_kwh=6.0,
            vehicle_id="ev",
        )
    ]
    coordinator._price_components = {
        "ev": [6800.0, 6800.0, 0.0, 0.0],
        "other-ev": [1200.0, 1200.0, 0.0, 0.0],
    }

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [3200.0, 3200.0, 2000.0, 2000.0]


def test_historical_jobs_are_displayed_but_never_published_as_ev_directives():
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    updated = datetime(2026, 11, 16, 10, tzinfo=timezone.utc)
    coordinator = SimpleNamespace(
        _pending_ev_charge_plan=[SimpleNamespace(vehicle_id='away-car', forecast_only=True),
                                 SimpleNamespace(vehicle_id='home-car', forecast_only=False)],
    )
    result = SimpleNamespace(
        schedule=SimpleNamespace(last_updated=updated,
            actions=[SimpleNamespace(ev_charge_w=1000), SimpleNamespace(ev_charge_w=7000)]),
        ev_charge_by_vehicle_w={'away-car': [0, 7000], 'home-car': [1000, 0]},
        ev_source_by_vehicle_w={},
    )
    adopt(coordinator, result)
    assert coordinator._last_ev_charge_by_vehicle_w == {'home-car': [1000, 0]}
    assert coordinator._last_planned_ev_load_forecast_w == [1000, 7000]
    assert coordinator._last_ev_charge_schedule_updated is updated


@pytest.mark.parametrize(("stored", "expected_kw"), [
    (None, 2.5),  # defaults: 0.5 kW household buffer, no parallel reserve
    ({"household_buffer_kw": 1.0}, 2.0),
    ({"allow_parallel_charging": True, "max_battery_charge_rate_kw": 2.0}, 0.5),
    ({"allow_parallel_charging": True, "max_battery_charge_rate_kw": 9.0}, 0.0),
])
def test_forecast_surplus_withholds_what_live_solar_surplus_withholds(stored, expected_kw):
    """The Smart Schedule forecast uses the stored Solar Surplus reserves, not a fixed 1 kW."""
    entry_data = {"solar_surplus_config": stored} if stored else {}
    forecaster = object.__new__(ev_planner.SurplusForecaster)
    forecaster.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    forecaster.config_entry = SimpleNamespace(entry_id="entry-1")

    async def no_history():
        return None

    async def solar(hours):
        return [{"pv_estimate_kw": 4.0, "confidence": 1.0}] * hours

    forecaster.load_estimator = SimpleNamespace(
        update_from_history=no_history,
        estimate_load_at_hour=lambda _hour: (1.0, 1.0),
    )
    forecaster.solar_forecaster = SimpleNamespace(get_solar_forecast=solar)

    forecasts = _run(forecaster.forecast_surplus(2))

    assert [f.surplus_kw for f in forecasts] == [expected_kw, expected_kw]


def _planned_battery_forecaster(actions):
    stored = {"household_buffer_kw": 1.0, "allow_parallel_charging": True,
              "max_battery_charge_rate_kw": 15.0}
    coordinator = SimpleNamespace(current_schedule=SimpleNamespace(actions=actions))
    forecaster = object.__new__(ev_planner.SurplusForecaster)
    forecaster.hass = SimpleNamespace(data={"power_sync": {"entry-1": {
        "solar_surplus_config": stored, "optimization_coordinator": coordinator,
    }}})
    forecaster.config_entry = SimpleNamespace(entry_id="entry-1")

    async def no_history():
        return None

    async def solar(hours):
        return [{"pv_estimate_kw": 14.0, "confidence": 1.0}] * hours

    forecaster.load_estimator = SimpleNamespace(
        update_from_history=no_history,
        estimate_load_at_hour=lambda _hour: (1.0, 1.0),
    )
    forecaster.solar_forecaster = SimpleNamespace(get_solar_forecast=solar)
    return forecaster


def test_forecast_surplus_withholds_battery_reserve_only_when_the_optimizer_plans_charging(monkeypatch):
    """Live 2026-12-02: a flat 15 kW parallel reserve forecast no solar for a car
    charging on 13 kW of real surplus. The planned battery charge is withheld instead."""
    from datetime import datetime as _dt

    now = _dt(2026, 12, 2, 11, 0)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now)
    monkeypatch.setattr(ev_planner, "_as_ha_local_naive", lambda ts: ts.replace(tzinfo=None))
    actions = [
        # 11:00 hour: battery full, takes nothing.
        SimpleNamespace(timestamp="2026-12-02T11:00:00", battery_charge_w=0.0),
        SimpleNamespace(timestamp="2026-12-02T11:30:00", battery_charge_w=0.0),
        # 12:00 hour: battery plans to charge.
        SimpleNamespace(timestamp="2026-12-02T12:00:00", battery_charge_w=6000.0),
        SimpleNamespace(timestamp="2026-12-02T12:30:00", battery_charge_w=2000.0),
        # 13:00 hour: battery plans to charge.
        {"timestamp": "2026-12-02T13:00:00", "battery_charge_w": 20000.0},
    ]
    forecasts = _run(_planned_battery_forecaster(actions).forecast_surplus(4))

    # pv 14 - load 1 - buffer 1 = 12 kW; an hour with planned battery charge
    # withholds its mean (4 kW at 12:00), up to the 15 kW parallel rate, as
    # live control does with a planned share, and the 14:00 hour beyond the
    # optimizer plan keeps the full-reserve fallback.
    assert [f.surplus_kw for f in forecasts] == [12.0, 8.0, 0.0, 0.0]


def test_forecast_surplus_keeps_flat_reserve_without_an_optimizer_plan():
    forecaster = _planned_battery_forecaster(None)
    forecasts = _run(forecaster.forecast_surplus(1))
    assert [f.surplus_kw for f in forecasts] == [0.0]
