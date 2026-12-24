"""Regression tests for home-battery import reservation during EV charging.

Covers the case where the optimizer grid-charges the home battery while a
managed EV session is live: the EV must not consume the import headroom the
battery's plan needs, and no branch may command EV load that pushes site import
past the meter limit.
"""

from __future__ import annotations

import ast
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"


def _install_ha_stubs() -> None:
    ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    ha_config_entries = sys.modules.setdefault(
        "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
    )
    ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
    ha_exceptions = sys.modules.setdefault(
        "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
    )
    ha_helpers = sys.modules.setdefault(
        "homeassistant.helpers", types.ModuleType("homeassistant.helpers")
    )
    ha_storage = sys.modules.setdefault(
        "homeassistant.helpers.storage", types.ModuleType("homeassistant.helpers.storage")
    )
    ha_update = sys.modules.setdefault(
        "homeassistant.helpers.update_coordinator",
        types.ModuleType("homeassistant.helpers.update_coordinator"),
    )
    ha_er = sys.modules.setdefault(
        "homeassistant.helpers.entity_registry",
        types.ModuleType("homeassistant.helpers.entity_registry"),
    )
    ha_dr = sys.modules.setdefault(
        "homeassistant.helpers.device_registry",
        types.ModuleType("homeassistant.helpers.device_registry"),
    )
    ha_event = sys.modules.setdefault(
        "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
    )
    ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
    ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))

    ha_core.HomeAssistant = type("HomeAssistant", (), {})
    ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
    ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
    ha_er.async_get = lambda hass: getattr(hass, "entity_registry", SimpleNamespace(entities={}))
    ha_dr.async_get = lambda hass: getattr(hass, "device_registry", SimpleNamespace(devices={}))
    ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
    ha_update.DataUpdateCoordinator = type(
        "DataUpdateCoordinator",
        (),
        {
            "__class_getitem__": classmethod(lambda cls, item: cls),
            "__init__": lambda self, *args, **kwargs: None,
        },
    )
    ha_event.async_track_time_interval = lambda *args, **kwargs: (lambda: None)
    ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
    ha_event.async_track_point_in_time = lambda *args, **kwargs: (lambda: None)
    ha_dt.now = getattr(ha_dt, "now", lambda *args, **kwargs: datetime.now())
    ha_dt.utcnow = getattr(ha_dt, "utcnow", lambda *args, **kwargs: datetime.utcnow())

    ha_helpers.entity_registry = ha_er
    ha_helpers.device_registry = ha_dr
    ha_helpers.storage = ha_storage
    ha_helpers.update_coordinator = ha_update
    ha_helpers.event = ha_event
    ha_util.dt = ha_dt
    ha_root.helpers = ha_helpers
    ha_root.util = ha_util


_install_ha_stubs()

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

if not hasattr(sys.modules.get("power_sync.const"), "CONF_EV_PROVIDER"):
    sys.modules.pop("power_sync.const", None)
sys.modules.pop("power_sync.automations.actions", None)
actions = importlib.import_module("power_sync.automations.actions")


class _Entry:
    entry_id = "entry-1"
    data = {}
    options = {}


def _hass(coordinator=None):
    entry_data = {}
    if coordinator is not None:
        entry_data["optimization_coordinator"] = coordinator
    return SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})


def _coordinator(*, battery_charge_w=0.0, action="charge", power_w=0.0, enabled=True):
    scheduled = SimpleNamespace(
        action=action,
        power_w=power_w,
        battery_charge_w=battery_charge_w,
    )
    return SimpleNamespace(
        _enabled=enabled,
        _get_current_action=lambda: scheduled,
    )


# ---------------------------------------------------------------------------
# Reservation resolution
# ---------------------------------------------------------------------------


def test_planned_charge_power_outranks_the_session_hardware_maximum():
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=20.0,
        planned_charge_kw=14.7,
    )

    assert reservation == pytest.approx(14.7)


def test_planned_charge_arms_a_session_that_started_with_no_target():
    # Regression: a session started outside a grid window carries 0, which left
    # the EV free to spend the battery's planned grid-charge headroom.
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=0.0,
        planned_charge_kw=14.7,
    )

    assert reservation == pytest.approx(14.7)


def test_planned_zero_releases_the_whole_envelope_to_the_ev():
    # The optimizer answered: no battery charge scheduled this interval.
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=20.0,
        planned_charge_kw=0.0,
    )

    assert reservation == 0.0


def test_reservation_falls_back_to_session_target_without_a_plan():
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=11.0,
        planned_charge_kw=None,
    )

    assert reservation == pytest.approx(11.0)


def test_reservation_clamped_to_the_battery_charge_rate():
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=0.0,
        planned_charge_kw=25.0,
        max_battery_charge_rate_kw=14.7,
    )

    assert reservation == pytest.approx(14.7)


def test_unusable_session_target_is_treated_as_no_reservation():
    assert (
        actions._resolve_battery_reservation_kw(
            session_target_kw="not-a-number",
            planned_charge_kw=None,
        )
        == 0.0
    )


# ---------------------------------------------------------------------------
# Reading the plan off the optimization coordinator
# ---------------------------------------------------------------------------


def test_planned_charge_read_from_the_current_schedule_action():
    hass = _hass(_coordinator(battery_charge_w=14700.0))

    assert actions._optimizer_planned_battery_charge_kw(
        hass, _Entry()
    ) == pytest.approx(14.7)


def test_planned_charge_falls_back_to_command_power_for_charge_actions():
    hass = _hass(_coordinator(battery_charge_w=0.0, action="charge", power_w=9000.0))

    assert actions._optimizer_planned_battery_charge_kw(
        hass, _Entry()
    ) == pytest.approx(9.0)


def test_idle_action_reports_no_planned_charge():
    hass = _hass(_coordinator(battery_charge_w=0.0, action="idle", power_w=9000.0))

    assert actions._optimizer_planned_battery_charge_kw(hass, _Entry()) == 0.0


def test_missing_or_disabled_optimizer_reports_unknown():
    assert actions._optimizer_planned_battery_charge_kw(_hass(), _Entry()) is None
    assert (
        actions._optimizer_planned_battery_charge_kw(
            _hass(_coordinator(battery_charge_w=14700.0, enabled=False)),
            _Entry(),
        )
        is None
    )


def test_stale_schedule_reports_unknown():
    coordinator = SimpleNamespace(_enabled=True, _get_current_action=lambda: None)

    assert actions._optimizer_planned_battery_charge_kw(
        _hass(coordinator), _Entry()
    ) is None


# ---------------------------------------------------------------------------
# Composition with the live acceptance learner
# ---------------------------------------------------------------------------


def test_ev_caused_shortfall_is_not_learned_as_battery_taper():
    # Site pinned at the 16.1 kW meter limit: the battery only reaches 10.6 kW
    # of its planned 14.7 kW because the EV holds the difference. With no spare
    # headroom that is an EV-caused shortfall, so the full reserve is protected
    # and the EV is the side that must yield.
    learner: dict = {}
    for _sample in range(4):
        reserve_kw, acceptance_learned = actions._effective_battery_charge_reserve_kw(
            learner,
            battery_power_kw=-10.6,
            battery_soc=48.0,
            target_battery_charge_kw=actions._resolve_battery_reservation_kw(
                session_target_kw=0.0,
                planned_charge_kw=14.7,
            ),
            grid_headroom_kw=0.0,
        )

    assert reserve_kw == pytest.approx(14.7)
    assert acceptance_learned is False


def test_genuine_taper_still_releases_headroom_to_the_ev():
    # Same shortfall, but with real spare import headroom, so the battery is
    # tapering rather than being starved. Two consistent samples confirm it.
    learner: dict = {}
    for _sample in range(2):
        reserve_kw, acceptance_learned = actions._effective_battery_charge_reserve_kw(
            learner,
            battery_power_kw=-10.6,
            battery_soc=48.0,
            target_battery_charge_kw=14.7,
            grid_headroom_kw=3.0,
        )

    assert acceptance_learned is True
    assert reserve_kw == pytest.approx(10.9)


# ---------------------------------------------------------------------------
# Import-limit clamp and planner arming
# ---------------------------------------------------------------------------


def test_available_power_is_clamped_to_grid_headroom():
    # The battery-surplus branch spends the battery's own grid-charging draw,
    # which is not spare capacity. Guards the clamp that bounds every branch.
    source = (ROOT / "automations" / "actions.py").read_text()

    assert "available_power_kw = min(available_power_kw, grid_headroom_kw)" in source


def _extract_planner_function(name: str):
    """Load one pure planner function without its optimization import chain."""
    source = (ROOT / "automations" / "ev_charging_planner.py").read_text()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            namespace: dict = {}
            exec(compile(ast.Module([node], []), "<planner>", "exec"), namespace)
            return namespace[name]
    raise AssertionError(f"{name} not found in ev_charging_planner.py")


def test_battery_target_control_arms_for_every_non_solar_source():
    should_control = _extract_planner_function("_should_control_battery_target")

    assert should_control("grid_offpeak", False) is True
    assert should_control("price_level_charging", False) is True
    assert should_control("solar_surplus", False) is False
    assert should_control("grid_offpeak", True) is False


def test_start_path_uses_the_shared_arming_helper():
    # Guards against the condition drifting back inline in _start_charging.
    source = (ROOT / "automations" / "ev_charging_planner.py").read_text()

    assert "control_battery_target = _should_control_battery_target(" in source


# ---------------------------------------------------------------------------
# Following the optimizer's co-planned EV power
# ---------------------------------------------------------------------------


def _ev_coordinator(
    *,
    now,
    ev_charge_w=0.0,
    enabled=True,
    vehicle_id="car",
    include_vehicle=True,
    schedule_updated=None,
    adopted_updated=None,
):
    schedule_updated = schedule_updated or now
    adopted_updated = adopted_updated or schedule_updated
    action = SimpleNamespace(
        action="charge",
        power_w=0.0,
        battery_charge_w=0.0,
        timestamp=now,
        ev_charge_w=ev_charge_w,
    )
    schedule = SimpleNamespace(actions=[action], last_updated=schedule_updated)
    return SimpleNamespace(
        _enabled=enabled,
        _config=SimpleNamespace(interval_minutes=5),
        _current_schedule=schedule,
        _last_ev_charge_schedule_updated=adopted_updated,
        _last_ev_charge_by_vehicle_w=(
            {vehicle_id: [ev_charge_w]} if include_vehicle else {"other": [9000.0]}
        ),
        _get_current_action=lambda: action,
    )


def test_planned_ev_power_is_read_from_the_current_action(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    hass = _hass(_ev_coordinator(now=now, ev_charge_w=7000.0))

    assert actions._optimizer_planned_ev_charge_kw(
        hass, _Entry(), "car"
    ) == pytest.approx(7.0)


def test_fresh_exact_vehicle_zero_is_an_authoritative_pause(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)

    assert (
        actions._optimizer_planned_ev_charge_kw(
            _hass(_ev_coordinator(now=now, ev_charge_w=0.0)),
            _Entry(),
            "car",
        )
        == 0.0
    )


def test_per_vehicle_plan_never_falls_back_to_the_fleet_total(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    coordinator = _ev_coordinator(
        now=now,
        vehicle_id="car-a",
        ev_charge_w=1380.0,
    )
    coordinator._last_ev_charge_by_vehicle_w = {
        "car-a": [0.0],
        "car-b": [230.0],
    }
    hass = _hass(coordinator)

    assert actions._optimizer_planned_ev_charge_kw(
        hass, _Entry(), "car-a"
    ) == 0.0
    assert actions._optimizer_planned_ev_charge_kw(
        hass, _Entry(), "car-b"
    ) == pytest.approx(0.230)


def test_disabled_vehicle_schedule_releases_only_its_own_ceiling(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    coordinator = _ev_coordinator(now=now, vehicle_id="car-a", ev_charge_w=0)
    coordinator._last_ev_charge_by_vehicle_w["car-b"] = [2300.0]
    hass = _hass(coordinator)
    hass.data["power_sync"]["entry-1"]["auto_schedule_executor"] = SimpleNamespace(
        _settings={
            "car-a": SimpleNamespace(enabled=False),
            "car-b": SimpleNamespace(enabled=True),
        }
    )

    assert actions._optimizer_planned_ev_charge_kw(hass, _Entry(), "car-a") is None
    assert actions._optimizer_planned_ev_charge_kw(hass, _Entry(), "car-b") == 2.3


def test_historical_visit_cannot_reuse_a_live_vehicle_ceiling(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    coordinator = _ev_coordinator(now=now, vehicle_id="car", ev_charge_w=7000.0)
    hass = _hass(coordinator)
    assert actions._optimizer_planned_ev_charge_kw(hass, _Entry(), "car") == 7.0
    coordinator._historical_ev_plans = {"car": object()}
    assert actions._optimizer_planned_ev_charge_kw(hass, _Entry(), "car") is None
    coordinator._historical_ev_plans = {}
    assert actions._optimizer_planned_ev_charge_kw(hass, _Entry(), "car") == 7.0


def test_absent_or_unmodelled_ev_plan_leaves_no_ceiling(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)

    assert (
        actions._optimizer_planned_ev_charge_kw(
            _hass(_ev_coordinator(now=now, include_vehicle=False)),
            _Entry(),
            "car",
        )
        is None
    )
    assert (
        actions._optimizer_planned_ev_charge_kw(_hass(), _Entry(), "car")
        is None
    )


def test_mismatched_or_stale_ev_plan_falls_back_to_smart_schedule(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)

    mismatch = _ev_coordinator(
        now=now,
        ev_charge_w=0.0,
        adopted_updated=now - timedelta(seconds=1),
    )
    stale = _ev_coordinator(
        now=now,
        ev_charge_w=0.0,
        schedule_updated=now - timedelta(minutes=11),
    )

    assert (
        actions._optimizer_planned_ev_charge_kw(
            _hass(mismatch), _Entry(), "car"
        )
        is None
    )
    assert (
        actions._optimizer_planned_ev_charge_kw(
            _hass(stale), _Entry(), "car"
        )
        is None
    )


def test_disabled_optimizer_offers_no_ev_ceiling(monkeypatch):
    now = datetime(2026, 8, 21, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    assert (
        actions._optimizer_planned_ev_charge_kw(
            _hass(
                _ev_coordinator(
                    now=now,
                    ev_charge_w=7000.0,
                    enabled=False,
                )
            ),
            _Entry(),
            "car",
        )
        is None
    )


def test_optimizer_power_ceiling_quantizes_down_and_preserves_tesla_one_amp():
    assert actions._optimizer_ev_ceiling_amps(
        0.230,
        voltage=230,
        phases=1,
        min_amps=1,
        max_amps=32,
    ) == 1
    assert actions._optimizer_ev_ceiling_amps(
        0.459,
        voltage=230,
        phases=1,
        min_amps=1,
        max_amps=32,
    ) == 1
    assert actions._optimizer_ev_ceiling_amps(
        1.150,
        voltage=230,
        phases=1,
        min_amps=6,
        max_amps=32,
    ) == 0


def test_planned_ev_power_is_applied_as_a_ceiling_not_a_setpoint():
    source = (ROOT / "automations" / "actions.py").read_text()

    assert "planned_ev_charge_kw - commanded_ev_power_kw," in source
    assert "available_power_kw = min(" in source


# ---------------------------------------------------------------------------
# The import-limited ratchet
# ---------------------------------------------------------------------------


def test_speculative_margin_never_walks_the_car_down():
    # The live failure: 16.1 kW limit with the site pinned at 15.9, battery
    # accepting 13.9 against a learned reserve of 14.2. The 0.3 kW shortfall is
    # entirely the learner's growth margin, which on an import-limited site
    # never fills — so every cycle shed an amp, forever.
    available = actions._battery_target_available_kw(
        16.1 - 15.9, 14.2, 13.9, acceptance_learned=True
    )

    assert available == 0.0


def test_margin_may_still_absorb_spare_headroom():
    # With real headroom the margin is funded from it rather than from the car,
    # so the EV simply gets less of the surplus - it is not pushed down.
    available = actions._battery_target_available_kw(
        5.0, 10.3, 10.0, acceptance_learned=True
    )

    assert available == pytest.approx(4.7)


def test_a_real_shortfall_still_reduces_the_ev():
    # 2.7 kW short is far beyond the speculative margin: genuine competition,
    # and the car must yield.
    available = actions._battery_target_available_kw(
        0.2, 14.7, 12.0, acceptance_learned=True
    )

    assert available == pytest.approx(-2.5)


def test_unlearned_reserve_is_never_treated_as_speculative():
    # Before acceptance is learned the target is the real plan, not intake plus
    # a margin, so even a small gap is genuine and still reduces the EV.
    available = actions._battery_target_available_kw(
        0.2, 14.2, 13.9, acceptance_learned=False
    )

    assert available == pytest.approx(-0.1)


def test_battery_over_its_reserve_leaves_the_ev_the_whole_headroom():
    available = actions._battery_target_available_kw(
        1.5, 14.0, 14.6, acceptance_learned=True
    )

    assert available == pytest.approx(1.5)


@pytest.mark.parametrize(
    "planned, expected",
    [(10.0, 15.7), (0.5, 15.7), (25.0, 15.7), (0.0, 0.0), (None, 11.0)],
)
def test_battery_first_protects_the_full_charge_rate_while_grid_charging(planned, expected):
    # Battery first (Ben, 2026-12-22): a planned grid charge reserves the
    # battery's full rate, not the LP's split with the car. No plan keeps the
    # session target; a plan of 0 releases the envelope.
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=11.0,
        planned_charge_kw=planned,
        max_battery_charge_rate_kw=15.7,
        battery_grid_charge=True,
    )
    assert reservation == pytest.approx(expected)


def test_a_solar_only_battery_charge_keeps_the_planned_reservation():
    # A self_consumption action can carry battery_charge_w from solar; that is
    # not a grid charge and must not reserve the full rate against the car.
    reservation = actions._resolve_battery_reservation_kw(
        session_target_kw=11.0,
        planned_charge_kw=2.0,
        max_battery_charge_rate_kw=15.7,
        battery_grid_charge=False,
    )
    assert reservation == pytest.approx(2.0)


@pytest.mark.parametrize("action, expected", [("charge", True), ("self_consumption", False), ("idle", False)])
def test_battery_grid_charge_planned_reads_the_action_type(action, expected):
    coordinator = _coordinator(battery_charge_w=5000.0, action=action)
    assert actions._battery_grid_charge_planned(_hass(coordinator), _Entry()) is expected


# ---------------------------------------------------------------------------
# A battery PowerSync itself holds below its plan (ticket 478)
# ---------------------------------------------------------------------------


def _import_limited_coordinator(*, planned_w, command_w, age_s=0.0, action="charge"):
    coordinator = _coordinator(battery_charge_w=planned_w, power_w=planned_w, action=action)
    coordinator._charge_command_import_limit = (
        actions.time.monotonic() - age_s, planned_w, command_w,
    )
    return coordinator


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"planned_w": 8000.0, "command_w": 2400.0}, 8.0),
        ({"planned_w": 8000.0, "command_w": 8000.0}, None),
        # Free import without Spread Import raises the command above the plan.
        ({"planned_w": 8000.0, "command_w": 11000.0}, None),
        ({"planned_w": 8000.0, "command_w": 2400.0, "age_s": 900.0}, None),
        ({"planned_w": 8000.0, "command_w": 2400.0, "action": "self_consumption"}, None),
    ],
)
def test_import_limited_battery_plan_needs_a_recent_lowered_charge_command(kwargs, expected):
    hass = _hass(_import_limited_coordinator(**kwargs))
    assert actions._import_limited_battery_charge_plan_kw(hass, _Entry()) == expected


def test_import_limited_battery_plan_is_unknown_without_a_command():
    hass = _hass(_coordinator(battery_charge_w=8000.0))
    assert actions._import_limited_battery_charge_plan_kw(hass, _Entry()) is None
    assert actions._import_limited_battery_charge_plan_kw(_hass(), _Entry()) is None


def test_car_gives_room_back_when_the_battery_plan_rises_in_a_free_window():
    # 12.1 kW import limit, 2.5 kW of house load after solar. The plan charges
    # the battery at 2 kW, then 8 kW. The battery's command is cut to the room
    # beside the car; that must not be learned as taper, or the car keeps 7 kW.
    limit_kw, house_kw, hardware_kw, amp_kw = 12.1, 2.5, 21.0, 0.24
    learner: dict = {}
    amps = 5
    battery_kw = 0.0
    history = []
    for tick in range(60):  # 30 s EV updates, 5 min battery commands
        planned_kw = 2.0 if tick < 10 else 8.0
        car_kw = amps * amp_kw
        if tick % 10 == 0:
            battery_kw = max(0.0, min(planned_kw, limit_kw - house_kw - car_kw))
            coordinator = _import_limited_coordinator(
                planned_w=planned_kw * 1000, command_w=battery_kw * 1000
            )
        headroom_kw = limit_kw - house_kw - car_kw - battery_kw
        reserve_kw, learned = actions._effective_battery_charge_reserve_kw(
            learner,
            battery_power_kw=-battery_kw,
            battery_soc=40.0,
            target_battery_charge_kw=actions._resolve_battery_reservation_kw(
                session_target_kw=hardware_kw,
                planned_charge_kw=planned_kw,
                max_battery_charge_rate_kw=hardware_kw,
                battery_grid_charge=True,
            ),
            grid_headroom_kw=headroom_kw,
            import_limited_plan_kw=actions._import_limited_battery_charge_plan_kw(
                _hass(coordinator), _Entry()
            ),
        )
        available_kw = min(headroom_kw, actions._battery_target_available_kw(
            headroom_kw, reserve_kw, battery_kw, acceptance_learned=learned,
        ))
        new_amps = amps + available_kw / amp_kw
        amps = 0 if new_amps + 1e-9 < 5 else round(min(32, new_amps))
        history.append((battery_kw, amps * amp_kw))

    assert history[9][1] > 6.5  # the car may use the room while the plan is low
    assert history[-1][0] == pytest.approx(8.0, abs=0.2)
    assert history[-1][1] < 2.0
