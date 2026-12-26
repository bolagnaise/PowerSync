"""Chargers that share one supply circuit must stay within its limit together.

Scenario: two 32 A chargers wired to one circuit whose load-sharing limit is
32 A. Each car's own maximum (32 A) is allowed alone, but never both at once.
"""

from __future__ import annotations

import asyncio
import importlib
import random
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_ocpp_actions import _Entry, _Hass, _State, actions
from test_optimizer_ev_cooptimization import (  # noqa: F401  (fixture import)
    _staged_kwargs,
    _staged_optimizer,
    optimizer_module,
)

circuit = importlib.import_module("power_sync.automations.ev_shared_circuit")
ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
allocator = importlib.import_module("power_sync.automations.ev_phase_allocator")
CircuitLoad = circuit.CircuitLoad


# ---------------------------------------------------------------------------
# Settings


def test_shared_circuit_defaults_off_at_32a_and_round_trips():
    settings = allocator.normalize_home_power_settings()
    assert settings["shared_circuit_enabled"] is False
    assert settings["shared_circuit_limit_amps"] == 32
    assert circuit.shared_circuit_limit_amps(settings) is None

    settings = allocator.normalize_home_power_settings(
        {"shared_circuit_enabled": "true", "shared_circuit_limit_amps": "40"}
    )
    assert settings["shared_circuit_enabled"] is True
    assert settings["shared_circuit_limit_amps"] == 40
    assert allocator.validate_home_power_settings(settings) is None
    assert circuit.shared_circuit_limit_amps(settings) == 40
    assert circuit.shared_circuit_limit_kw(settings) == pytest.approx(9.6)
    assert circuit.shared_circuit_limit_kw(settings, phases=3) == pytest.approx(28.8)


@pytest.mark.parametrize("bad", [0, 5, 401, "abc", float("nan"), True])
def test_enabled_shared_circuit_rejects_unusable_limits(bad):
    settings = allocator.normalize_home_power_settings(
        {"shared_circuit_enabled": True, "shared_circuit_limit_amps": bad}
    )
    assert allocator.validate_home_power_settings(settings)
    # A stored bad value still limits, at the smallest legal limit.
    assert circuit.shared_circuit_limit_amps(settings) in (6.0, 400.0)


def test_disabled_shared_circuit_ignores_its_limit_value():
    settings = allocator.normalize_home_power_settings(
        {"shared_circuit_enabled": False, "shared_circuit_limit_amps": 2}
    )
    assert allocator.validate_home_power_settings(settings) is None


# ---------------------------------------------------------------------------
# Pure allocation


def _load(load_id, requested=32, committed=0.0, *, min_amps=5, max_amps=32, priority=1):
    return CircuitLoad(
        loadpoint_id=load_id,
        requested_amps=requested,
        min_amps=min_amps,
        max_amps=max_amps,
        committed_amps=committed,
        charging=committed > 0.5,
        priority=priority,
    )


def test_two_cars_split_32a_evenly():
    assert circuit.fair_shares(32, [_load("a"), _load("b")]) == {"a": 16, "b": 16}


def test_unused_share_goes_to_the_other_car():
    shares = circuit.fair_shares(32, [_load("a", requested=10), _load("b")])
    assert shares == {"a": 10, "b": 22}


def test_a_charging_car_keeps_its_minimum_when_both_minimums_do_not_fit():
    shares = circuit.fair_shares(
        8, [_load("new", min_amps=6), _load("running", committed=10, min_amps=6)]
    )
    assert shares == {"running": 8, "new": 0}


def test_a_car_above_its_share_must_yield_before_the_other_rises():
    loads = [_load("a", committed=32), _load("b")]
    decision = circuit.decide_shared_circuit_amps("b", 32, loads)
    assert decision.fair_share_amps == 16
    assert decision.amps == 0
    assert decision.reason == "waiting_for_headroom"

    loads = [_load("a", committed=16), _load("b")]
    assert circuit.decide_shared_circuit_amps("b", 32, loads).amps == 16


def test_one_car_alone_may_use_the_whole_circuit():
    decision = circuit.decide_shared_circuit_amps("a", 32, [_load("a")])
    assert decision.amps == 32


def test_random_requests_never_exceed_the_limit():
    rng = random.Random(7)
    for _ in range(500):
        limit = rng.choice([16, 24, 32, 40])
        count = rng.randint(1, 4)
        loads = [
            _load(
                f"car{i}",
                requested=rng.randint(0, 40),
                min_amps=rng.choice([5, 6, 8]),
                max_amps=rng.choice([16, 32]),
                committed=rng.choice([0, 6, 16]),
            )
            for i in range(count)
        ]
        shares = circuit.fair_shares(limit, loads)
        assert sum(shares.values()) <= limit
        for load in loads:
            amps = shares[load.loadpoint_id]
            assert amps == 0 or amps >= load.min_amps
            assert amps <= min(load.requested_amps, load.max_amps)
            decision = circuit.decide_shared_circuit_amps(
                load.loadpoint_id, limit, loads
            )
            others = sum(
                other.committed_amps for other in loads if other is not load
            )
            assert decision.amps <= max(0, limit - others)
            assert decision.amps <= shares[load.loadpoint_id]


# ---------------------------------------------------------------------------
# Live command path


@pytest.fixture(autouse=True)
def _reset_shared_circuit_state():
    mutable_state = (
        actions._dynamic_ev_state,
        actions._phase_load_management_locks,
        actions._phase_load_management_targets,
        actions._shared_circuit_locks,
        actions._shared_circuit_commands,
        actions._shared_circuit_demands,
    )
    for state in mutable_state:
        state.clear()
    yield
    for state in mutable_state:
        state.clear()


def _circuit_hass(states=(), **settings):
    hass = _Hass(list(states))
    hass.data["power_sync"]["entry-1"]["automation_store"] = SimpleNamespace(
        _data={
            "home_power_settings": {
                "shared_circuit_enabled": True,
                "shared_circuit_limit_amps": 32,
                **settings,
            }
        },
        async_save=AsyncMock(return_value=None),
    )
    return hass


def _params(**extra):
    return {
        "owner_mode": "smart_schedule",
        "charger_type": "generic",
        "phases": 1,
        "min_charge_amps": 5,
        "max_charge_amps": 32,
        **extra,
    }


class _Chargers:
    """Fake chargers that record every command and the circuit's total."""

    def __init__(self):
        self.amps: dict[str, int] = {}
        self.commands: list[tuple[str, int]] = []
        self.peak_total = 0

    async def __call__(self, hass, entry, vehicle_id, amps, params):
        self.commands.append((vehicle_id, amps))
        self.amps[vehicle_id] = amps
        self.peak_total = max(self.peak_total, sum(self.amps.values()))
        return True


def _active(vehicle_id, amps, params):
    actions._dynamic_ev_state.setdefault("entry-1", {})[vehicle_id] = {
        "active": True,
        "current_amps": amps,
        "target_amps": amps,
        "params": params,
    }


def test_second_car_makes_the_first_yield_then_both_share(monkeypatch):
    hass = _circuit_hass()
    chargers = _Chargers()
    chargers.amps["car-a"] = 32
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    params_a = _params()
    _active("car-a", 32, params_a)

    params_b = _params()
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, params_b)
    ) is True

    # Car A is lowered first, so the circuit never carries more than 32 A.
    assert chargers.commands == [("car-a", 16), ("car-b", 16)]
    assert chargers.peak_total <= 32
    assert actions._dynamic_ev_state["entry-1"]["car-a"]["current_amps"] == 16
    assert actions._phase_applied_amps(params_b, 32) == 16
    status = hass.data["power_sync"]["entry-1"]["shared_circuit_status"]
    assert status["limit_amps"] == 32
    assert status["allocated_amps"] == 16

    # Car A's own controller asking for 32 A again is held at its share.
    ceiling = asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-a", 32, params_a
    ))
    assert ceiling == 16


def test_a_car_held_at_zero_by_its_controller_still_gets_a_share(monkeypatch):
    """Car B's controller is capped to 0 A, so it never sends a command.

    Its request must still make car A yield on A's next cycle, after which
    B's ceiling opens to its share.
    """
    hass = _circuit_hass()
    params_a = _params()
    params_b = _params()
    _active("car-a", 32, params_a)
    _active("car-b", 0, params_b)

    assert asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-b", 32, params_b
    )) == 0
    # Car A's next cycle sees B's request and drops to its share.
    assert asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-a", 32, params_a
    )) == 16
    actions._dynamic_ev_state["entry-1"]["car-a"]["current_amps"] = 16
    assert asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-b", 32, params_b
    )) == 16


def test_disabled_setting_leaves_commands_untouched(monkeypatch):
    hass = _circuit_hass(shared_circuit_enabled=False)
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    _active("car-a", 32, _params())

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, _params())
    ) is True
    assert chargers.commands == [("car-b", 32)]


def test_start_is_refused_when_another_charger_cannot_be_lowered(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _circuit_hass([
        _State(
            "sensor.car_a_current",
            "30",
            {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=5),
        )
    ])
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    # Car A charges at 30 A outside PowerSync's control: only a demand from
    # an earlier request and a live current reading are known.
    actions._shared_circuit_demands["entry-1"] = {
        "car-a": {
            "requested": 30,
            "params": _params(charger_current_entity="sensor.car_a_current"),
            "at": __import__("time").time(),
        }
    }

    params_b = _params()
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 16, params_b)
    ) is False
    assert chargers.commands == []
    assert "shared charger circuit" in params_b["_rate_refusal_reason"]


def test_a_running_car_stops_rather_than_overload_the_circuit(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _circuit_hass([
        _State(
            "sensor.car_a_current",
            "30",
            {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=5),
        )
    ], shared_circuit_limit_amps=32)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    actions._shared_circuit_demands["entry-1"] = {
        "car-a": {
            "requested": 30,
            "params": _params(charger_current_entity="sensor.car_a_current"),
            "at": __import__("time").time(),
        }
    }
    params_b = _params()
    _active("car-b", 10, params_b)

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 10, params_b)
    ) is True
    assert chargers.commands == [("car-b", 0)]
    assert params_b["_amps_zero_reason"] == "shared charger circuit limit reached"


def test_stop_command_frees_the_circuit_for_the_other_car(monkeypatch):
    hass = _circuit_hass()
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)

    params_a = _params()
    params_b = _params()
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "car-a", 32, params_a))
    assert chargers.commands[-1] == ("car-a", 32)
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "car-a", 0, params_a))
    assert asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, params_b))
    assert chargers.commands[-1] == ("car-b", 32)
    assert chargers.peak_total <= 32


def test_random_command_sequences_keep_the_circuit_within_its_limit(monkeypatch):
    rng = random.Random(11)
    for limit in (16, 24, 32):
        actions._dynamic_ev_state.clear()
        actions._shared_circuit_commands.clear()
        actions._shared_circuit_demands.clear()
        hass = _circuit_hass(shared_circuit_limit_amps=limit)
        chargers = _Chargers()
        monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
        cars = {name: _params() for name in ("car-a", "car-b", "car-c")}
        for name, params in cars.items():
            _active(name, 0, params)
        for _ in range(120):
            name = rng.choice(list(cars))
            amps = rng.choice([0, 5, 8, 16, 24, 32])
            ok = asyncio.run(
                actions._set_vehicle_amps(hass, _Entry(), name, amps, cars[name])
            )
            if ok:
                # The controller records what the charger actually took.
                actions._dynamic_ev_state["entry-1"][name]["current_amps"] = (
                    chargers.amps.get(name, 0)
                )
            assert sum(chargers.amps.values()) <= limit, chargers.commands[-6:]
        assert chargers.peak_total <= limit


def test_group_planner_targets_are_split_within_the_circuit(monkeypatch):
    hass = _circuit_hass()
    params_a = _params()
    params_b = _params()
    _active("car-a", 0, params_a)
    _active("car-b", 0, params_b)
    sessions = sorted(actions._dynamic_ev_state["entry-1"].items())

    targets = asyncio.run(actions._shared_circuit_group_targets(
        hass, _Entry(), sessions, {"car-a": 32, "car-b": 32}
    ))
    assert targets == {"car-a": 16, "car-b": 16}


def test_automation_amps_actions_are_admitted_against_each_other(monkeypatch):
    """Two direct automation actions in a row must not both get 32 A."""
    hass = _circuit_hass()
    sent: list[tuple[str, int]] = []

    async def direct_action(hass, entry, params):
        sent.append((params["vehicle_vin"], params["amps"]))
        return True

    monkeypatch.setattr(actions, "_action_set_ev_charging_amps", direct_action)
    results = [
        asyncio.run(actions._shared_circuit_set_ev_charging_amps_action(
            hass, _Entry(),
            {"vehicle_vin": vin, "amps": 32, "charger_type": "generic"},
        ))
        for vin in ("car-a", "car-b")
    ]
    # Car B is refused rather than sent 0 A (Tesla treats 0 A as its minimum).
    assert results == [True, False]
    assert sent == [("car-a", 32)]
    assert actions._shared_circuit_commands["entry-1"]["car-a"]["amps"] == 32
    # A 0 A action is not proof the charger stopped (Tesla raises 0 A to its
    # minimum), so car A keeps its 32 A reservation and car B still waits.
    assert asyncio.run(actions._shared_circuit_set_ev_charging_amps_action(
        hass, _Entry(), {"vehicle_vin": "car-a", "amps": 0, "charger_type": "tesla"},
    ))
    assert actions._shared_circuit_commands["entry-1"]["car-a"]["amps"] == 32
    assert asyncio.run(actions._shared_circuit_set_ev_charging_amps_action(
        hass, _Entry(), {"vehicle_vin": "car-b", "amps": 32, "charger_type": "generic"},
    )) is False


def test_generic_chargers_without_a_vehicle_are_accounted_separately(monkeypatch):
    hass = _circuit_hass()
    sent: list[tuple[str, int]] = []

    async def direct_action(hass, entry, params):
        sent.append((params["charger_amps_entity"], params["amps"]))
        return True

    monkeypatch.setattr(actions, "_action_set_ev_charging_amps", direct_action)
    results = [
        asyncio.run(actions._shared_circuit_set_ev_charging_amps_action(
            hass, _Entry(),
            {"charger_amps_entity": entity, "amps": 32, "charger_type": "generic"},
        ))
        for entity in ("number.a", "number.b")
    ]
    assert results == [True, False]
    assert sent == [("number.a", 32)]


def test_sigenergy_evdc_without_a_power_limit_is_full_rate_only(monkeypatch):
    hass = _circuit_hass()
    monkeypatch.setattr(
        actions, "_resolve_sigenergy_evdc_power_limit_entity",
        lambda *args, **kwargs: None,
    )
    evdc = {"charger_type": "sigenergy", "sigenergy_charger_type": "evdc"}
    assert actions._shared_circuit_full_rate_only(hass, _Entry(), evdc)
    monkeypatch.setattr(
        actions, "_resolve_sigenergy_evdc_power_limit_entity",
        lambda *args, **kwargs: "number.evdc_charge_limit",
    )
    assert not actions._shared_circuit_full_rate_only(hass, _Entry(), evdc)
    assert not actions._shared_circuit_full_rate_only(hass, _Entry(), _params())


def test_switch_only_charger_counts_at_full_rate_and_is_not_turned_down(monkeypatch):
    hass = _circuit_hass()
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    switch_params = _params(charger_switch_entity="switch.charger_a")
    _active("car-a", 16, switch_params)
    chargers.amps["car-a"] = 32  # a switch draws its full rate when on

    params_b = _params()
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, params_b)
    ) is False
    assert chargers.commands == []
    assert chargers.peak_total <= 32


def test_shared_circuit_applies_before_phase_management(monkeypatch):
    now = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)
    hass = _circuit_hass(
        [
            _State(
                "sensor.grid_l1_current",
                "10",
                {"unit_of_measurement": "A"},
                last_updated=now - timedelta(seconds=1),
            )
        ],
        phase_type="single",
        max_grid_import_amps=63,
        phase_load_management_enabled=True,
        phase_current_entity_l1="sensor.grid_l1_current",
        phase_current_safety_margin_amps=2,
    )
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    _active("car-a", 20, _params())
    chargers.amps["car-a"] = 20

    params_b = _params()
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, params_b)
    ) is True
    # Phase room (61 A) is ample; the 32 A circuit is the binding limit.
    assert chargers.commands == [("car-a", 16), ("car-b", 16)]


# ---------------------------------------------------------------------------
# Planning


def test_optimizer_never_plans_both_cars_above_the_circuit(optimizer_module):
    n = 24
    module = optimizer_module
    kwargs = _staged_kwargs(n)
    plans = [
        module.EVChargePlan(
            vehicle_id="CAR_A",
            max_power_kw=(7.68,) * n,
            energy_needed_kwh=30.0,
            charge_efficiency=0.9,
        ),
        module.EVChargePlan(
            vehicle_id="CAR_B",
            max_power_kw=(7.68,) * n,
            energy_needed_kwh=30.0,
            charge_efficiency=0.9,
        ),
    ]

    unlimited = _staged_optimizer(module, n).optimize(**kwargs, ev_plan=plans)
    assert unlimited.feasible
    unlimited_peak = max(
        sum(series[i] for series in unlimited.ev_charge_by_vehicle_w.values())
        for i in range(n)
    )
    # Without the setting both cars are planned at full rate together.
    assert unlimited_peak > 7.68 * 1000 + 1

    limited_optimizer = _staged_optimizer(module, n)
    limited_optimizer.ev_shared_circuit_kw = 7.68
    limited = limited_optimizer.optimize(**kwargs, ev_plan=plans)
    assert limited.feasible
    by_vehicle = limited.ev_charge_by_vehicle_w
    for i in range(n):
        assert sum(series[i] for series in by_vehicle.values()) <= 7.68 * 1000 + 1
    delivered = sum(sum(series) for series in by_vehicle.values()) / 1000.0 * 0.9
    assert delivered == pytest.approx(60.0, abs=0.2)


def test_charging_planner_takes_other_cars_reservations_out_of_the_circuit(monkeypatch):
    import sys
    import types

    # Import the planner without running optimization/__init__.py (it pulls
    # in Home Assistant coordinator modules this harness does not stub).
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [
        str(Path(actions.__file__).resolve().parents[1] / "optimization")
    ]
    monkeypatch.setitem(sys.modules, "power_sync.optimization", optimization)
    planner_module = importlib.import_module(
        "power_sync.automations.ev_charging_planner"
    )
    hass = _circuit_hass()
    planner = SimpleNamespace(hass=hass, config_entry=_Entry())
    cap = planner_module.ChargingPlanner._shared_circuit_charger_max_kw
    hour = "2026-12-08T01:00:00"

    assert cap(planner, 7.68, hour, {hour: 3.84}, 0.24, None) == pytest.approx(3.84)
    assert cap(planner, 7.68, hour, {}, 0.24, None) == pytest.approx(7.68)
    assert cap(planner, 7.68, hour, {hour: 7.68}, 0.24, None) == 0.0

    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ]["shared_circuit_enabled"] = False
    assert cap(planner, 7.68, hour, {hour: 7.68}, 0.24, None) == 7.68


def test_an_idle_session_claims_no_share(monkeypatch):
    hass = _circuit_hass()
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    _active("car-a", 0, _params())

    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, _params())
    ) is True
    assert chargers.commands == [("car-b", 32)]


def test_a_finished_car_stops_counting_once_its_command_is_old(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _circuit_hass([
        _State(
            "sensor.car_a_current",
            "0",
            {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=5),
        )
    ])
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    chargers = _Chargers()
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    params_a = _params(charger_current_entity="sensor.car_a_current")
    _active("car-a", 32, params_a)
    state_a = actions._dynamic_ev_state["entry-1"]["car-a"]

    # Commanded 10 s ago: the 0 A reading may just be the ramp, so it counts.
    state_a["rate_command_at"] = __import__("time").time() - 10
    assert asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-b", 32, _params()
    )) == 0
    # Commanded 10 minutes ago and drawing nothing: the car is done.
    state_a["rate_command_at"] = __import__("time").time() - 600
    assert asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-b", 32, _params()
    )) == 32


def test_group_members_held_at_zero_make_an_outside_charger_yield(monkeypatch):
    hass = _circuit_hass()
    params_c = _params(owner_mode="scheduled", fixed_charge_amps=32)
    _active("car-c", 32, params_c)
    actions._dynamic_ev_state["entry-1"]["car-c"]["rate_command_at"] = (
        __import__("time").time()
    )
    _active("car-a", 0, _params())
    _active("car-b", 0, _params())
    sessions = [
        (vid, state)
        for vid, state in sorted(actions._dynamic_ev_state["entry-1"].items())
        if vid != "car-c"
    ]

    targets = asyncio.run(actions._shared_circuit_group_targets(
        hass, _Entry(), sessions, {"car-a": 32, "car-b": 32}
    ))
    assert targets == {"car-a": 0, "car-b": 0}
    demands = actions._shared_circuit_demands["entry-1"]
    assert demands["car-a"]["requested"] == 32
    assert demands["car-b"]["requested"] == 32
    # The outside charger's next cycle sees both requests and drops to its share.
    assert asyncio.run(actions._shared_circuit_ceiling_amps(
        hass, _Entry(), "car-c", 32, params_c
    )) == 10


def test_a_start_is_admitted_and_reserved_before_its_physical_start(monkeypatch):
    hass = _circuit_hass()
    chargers = _Chargers()
    chargers.amps["car-a"] = 32
    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", chargers)
    _active("car-a", 32, _params())

    admitted = asyncio.run(actions._shared_circuit_admit_start(
        hass, _Entry(), "car-b", 32, _params()
    ))
    # Car A yields first; car B's room is reserved before any Start is sent.
    assert admitted == 16
    assert chargers.commands == [("car-a", 16)]
    reservation = actions._shared_circuit_commands["entry-1"]["car-b"]
    assert reservation["amps"] == 16 and reservation["admission"] is True

    # A second start in flight cannot spend the same room.
    admitted_c = asyncio.run(actions._shared_circuit_admit_start(
        hass, _Entry(), "car-c", 32, _params()
    ))
    reserved_b = actions._shared_circuit_commands["entry-1"]["car-b"]["amps"]
    assert 0 < admitted_c <= 11
    assert chargers.amps["car-a"] + reserved_b + admitted_c <= 32

    # A start that did not go ahead frees its reservation and request.
    actions._shared_circuit_release_admission(_Entry(), "car-b")
    assert "car-b" not in actions._shared_circuit_commands["entry-1"]
    assert "car-b" not in actions._shared_circuit_demands["entry-1"]
    # A rate command since then is a real command and is kept.
    asyncio.run(actions._set_vehicle_amps(hass, _Entry(), "car-c", 10, _params()))
    actions._shared_circuit_release_admission(_Entry(), "car-c")
    assert "car-c" in actions._shared_circuit_commands["entry-1"]


def test_a_start_gets_no_admission_when_the_circuit_is_held(monkeypatch):
    now = datetime.now(timezone.utc)
    hass = _circuit_hass([
        _State(
            "sensor.car_a_current",
            "32",
            {"unit_of_measurement": "A"},
            last_updated=now - timedelta(seconds=5),
        )
    ])
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    actions._shared_circuit_demands["entry-1"] = {
        "car-a": {
            "requested": 32,
            "params": _params(charger_current_entity="sensor.car_a_current"),
            "at": __import__("time").time(),
        }
    }
    assert asyncio.run(actions._shared_circuit_admit_start(
        hass, _Entry(), "car-b", 16, _params()
    )) == 0
    assert "car-b" not in actions._shared_circuit_commands.get("entry-1", {})
    # With the setting off there is nothing to admit.
    hass = _circuit_hass(shared_circuit_enabled=False)
    assert asyncio.run(actions._shared_circuit_admit_start(
        hass, _Entry(), "car-b", 16, _params()
    )) is None


def test_home_battery_windows_count_against_the_circuit_only(monkeypatch):
    import sys
    import types

    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [
        str(Path(actions.__file__).resolve().parents[1] / "optimization")
    ]
    monkeypatch.setitem(sys.modules, "power_sync.optimization", optimization)
    planner_module = importlib.import_module(
        "power_sync.automations.ev_charging_planner"
    )
    cls = planner_module.AutoScheduleExecutor
    window = planner_module.PlannedChargingWindow(
        start_time="2026-12-08T01:00:00+00:00",
        end_time="2026-12-08T02:00:00+00:00",
        source="home_battery",
        estimated_power_kw=7.68,
        estimated_energy_kwh=7.68,
        price_cents_kwh=0.0,
        reason="home_battery",
    )
    planner = SimpleNamespace(
        hass=_circuit_hass(),
        config_entry=_Entry(),
        _state={"car-a": SimpleNamespace(
            last_decision=None,
            current_plan=SimpleNamespace(windows=[window], charging_power_step_kw=0.24),
        )},
        _settings={"car-a": SimpleNamespace(enabled=True)},
    )
    planner._sum_other_ev_windows = types.MethodType(cls._sum_other_ev_windows, planner)
    reservations = cls._other_planned_ev_power_schedule(planner, "car-b")
    instant = datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc)

    # Battery draw does not use the site's import budget ...
    assert reservations.power_at(instant) == 0.0
    # ... but it does flow through the shared charger circuit, as 32 A.
    assert reservations.circuit.power_at(instant) == pytest.approx(32)
    cap = planner_module.ChargingPlanner._shared_circuit_charger_max_kw
    assert cap(planner, 7.68, "2026-12-08T01:30:00", reservations, 0.24, instant) == 0.0
    # A three-phase charger on the same circuit is held by amps, not kW.
    assert cap(planner, 22.0, "2026-12-08T01:30:00", reservations, 0.72, instant) == 0.0
    half = planner_module._EVPowerReservations(
        (), (), circuit=planner_module._EVPowerReservations((instant,), (16.0,)),
    )
    assert cap(planner, 22.0, "2026-12-08T01:30:00", half, 0.72, instant) == pytest.approx(11.52)
    later = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
    assert cap(planner, 7.68, "2026-12-08T03:00:00", reservations, 0.24, later) == 7.68


def test_a_rejected_lower_limit_frees_no_room(monkeypatch):
    """A HA-native charger can start while keeping its old limit."""
    hass = _circuit_hass()
    chargers = _Chargers()
    chargers.amps["car-a"] = 32

    async def native(hass_, entry, vehicle_id, amps, params):
        if vehicle_id == "car-a":
            # The start succeeded but the limit write did not.
            params["_charger_rate_unconfirmed"] = True
            chargers.commands.append((vehicle_id, amps))
            return True
        return await chargers(hass_, entry, vehicle_id, amps, params)

    monkeypatch.setattr(actions, "_set_vehicle_amps_unchecked", native)
    params_a = _params(charger_type="wallbox")
    _active("car-a", 32, params_a)
    actions._dynamic_ev_state["entry-1"]["car-a"]["rate_command_at"] = (
        __import__("time").time()
    )

    params_b = _params()
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-b", 32, params_b)
    ) is False
    assert ("car-b", 16) not in chargers.commands
    assert actions._dynamic_ev_state["entry-1"]["car-a"]["current_amps"] == 32

    # Its own command keeps counting the higher limit it may still draw.
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "car-a", 16, params_a)
    ) is True
    assert actions._shared_circuit_commands["entry-1"]["car-a"]["amps"] == 32


def test_ha_native_chargers_without_a_vehicle_are_accounted_separately():
    ids = {
        actions._shared_circuit_action_vehicle_id({"charger_entity_id": "wallbox.a"}),
        actions._shared_circuit_action_vehicle_id({"charger_entity_id": "wallbox.b"}),
        actions._shared_circuit_action_vehicle_id({"entity_id": "easee.c"}),
    }
    assert len(ids) == 3 and actions.DEFAULT_VEHICLE_ID not in ids


def test_ha_native_start_is_refused_when_its_limit_write_fails(monkeypatch):
    hass = _circuit_hass()
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_ha_native_charging_amps", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_run_pre_charge_wake_sequence", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_start_ha_native_charger", start)
    params = _params(charger_type="wallbox", charger_entity_id="wallbox.b")
    assert asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "wallbox.b", 16, params)
    ) is False
    start.assert_not_awaited()
    assert "wallbox.b" not in actions._shared_circuit_commands.get("entry-1", {})


def test_fallback_schedules_keep_both_cars_within_the_circuit(optimizer_module):
    def vehicle(vehicle_id):
        return {
            "vehicle_id": vehicle_id,
            "load_kw": [7.68],
            "battery_floor_soc": [0.0],
            "stop_at_battery_floor": [False],
            "allow_min_start_solar_exception": [False],
            "solar_battery_reserve_kw": [0.0],
            "min_start_soc": [0.0],
            "allow_solar": [True],
            "allow_battery": [False],
            "preserve_home_battery": [False],
            "allow_grid": [True],
            "limit_grid_import": [False],
        }

    common = dict(
        soc=0.5, solar_kw=0.0, house_load_kw=0.0, capacity_kwh=13.5,
        efficiency=0.95, dt_hours=0.5, max_discharge_kw=5.0,
    )
    policy = optimizer_module._fallback_ev_slot_policy
    vehicles = [vehicle("CAR_A"), vehicle("CAR_B")]
    unlimited = policy(vehicles, [False, False], 0, **common)
    assert unlimited["load_kw"] == pytest.approx(15.36)
    limited = policy(vehicles, [False, False], 0, circuit_kw=7.68, **common)
    assert limited["load_kw"] == pytest.approx(7.68)
    assert sum(v["load"] for v in limited["vehicles"].values()) <= 7.68 + 1e-9


# ---------------------------------------------------------------------------
# Spare solar leaves the circuit to another car's Boost


@pytest.mark.parametrize("other_params, other_amps, circuit_on, waits", [
    ({"owner_mode": "boost", "dynamic_mode": "battery_target"}, 26, True, True),
    ({"owner_mode": "manual", "dynamic_mode": "battery_target"}, 26, True, True),
    ({"owner_mode": "manual", "dynamic_mode": "solar_surplus"}, 26, True, False),
    ({"owner_mode": "smart_schedule", "dynamic_mode": "battery_target"}, 26, True, False),
    ({"owner_mode": "boost", "dynamic_mode": "battery_target"}, 0, True, False),
    ({"owner_mode": "boost", "dynamic_mode": "battery_target"}, 26, False, False),
])
def test_only_another_cars_running_boost_holds_spare_solar(
    other_params, other_amps, circuit_on, waits,
):
    hass = _circuit_hass(shared_circuit_enabled=circuit_on)
    _active("car_a", other_amps, _params(**other_params))

    reason = actions._shared_circuit_boost_reason(hass, _Entry(), "car_b")

    assert bool(reason) is waits
    assert actions._shared_circuit_boost_reason(hass, _Entry(), "car_a") is None

    # A boosted car that is already full keeps its session but draws nothing.
    actions._dynamic_ev_state["entry-1"]["car_a"]["charge_complete_hold"] = {}
    assert actions._shared_circuit_boost_reason(hass, _Entry(), "car_b") is None


@pytest.mark.parametrize("owner_mode, dynamic_mode, waits", [
    ("smart_schedule_solar_surplus", "solar_surplus", True),
    ("solar_surplus", "solar_surplus", True),
    ("smart_schedule", "battery_target", False),
    ("manual", "solar_surplus", False),
])
def test_solar_start_waits_for_another_cars_boost(
    monkeypatch, owner_mode, dynamic_mode, waits,
):
    """Live 2026-12-27: a solar start woke a second car and halved a Boost."""
    hass = _circuit_hass()
    entry = _Entry()
    _active("car_a", 26, _params(owner_mode="boost", dynamic_mode="battery_target"))
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.get_ev_location = AsyncMock(return_value="home")
    planner.get_ev_battery_level = AsyncMock(return_value=60)
    planner.is_ev_plugged_in = AsyncMock(return_value=True)
    monkeypatch.setitem(
        sys.modules, "power_sync.automations.ev_charging_planner", planner
    )

    asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, {
        "dynamic_mode": dynamic_mode, "owner_mode": owner_mode,
        "vehicle_vin": "car_b", "charger_type": "generic",
        "fixed_charge_amps": 16, "start_amps": 16,
    }))

    refusal = ev_ownership.latest_ev_refusal(hass, entry, "car_b") or {}
    waited = str(refusal.get("reason") or "").endswith("on the shared circuit")
    assert waited is waits
    assert actions._dynamic_ev_state["entry-1"]["car_a"]["current_amps"] == 26
