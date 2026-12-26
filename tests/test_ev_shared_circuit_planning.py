"""Plans for Teslas whose Wall Connectors power-share one circuit.

Live case, 2026-12-26: two parked Teslas on one 32 A circuit were each offered
16 A, so one car's whole night was planned at 16 A although the other car had
nothing planned until after its departure.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from test_ev_away_plan_capacity import (
    _ConfigEntry,
    _Hass,
    _RecordingPlanner,
    _live_capability,
    _plan_with_window,
    _safe_fallback_capability,
    _settings,
    ev_planner,
)

# The module object the planner calls; other test files re-import the package.
resolver_globals = ev_planner.resolve_circuit_planning_limit.__globals__
SOLO_PROOF_SECONDS = resolver_globals["SOLO_PROOF_SECONDS"]
CAR = "5YJTEST0000000001"
OTHER = "5YJTEST0000000002"
START = datetime(2026, 12, 27, 1, 0)


class _Site:
    """Two enabled Teslas with settable offers, locations and charging state."""

    def __init__(self, monkeypatch, **home_power):
        # Resolved now, as the planning code does at call time.
        from power_sync.automations import actions

        hass = _Hass()
        hass.data["power_sync"] = {"entry-1": {"automation_store": SimpleNamespace(
            _data={"home_power_settings": {
                "shared_circuit_enabled": True,
                "shared_circuit_limit_amps": 32,
                **home_power,
            }}
        )}}
        self.planner = _RecordingPlanner()
        self.executor = ev_planner.AutoScheduleExecutor(
            hass, _ConfigEntry(), planner=self.planner
        )
        self.offers = {CAR: _live_capability(16), OTHER: _live_capability(16)}
        self.locations = {CAR: "home", OTHER: "home"}
        self.charging: set[str] = set()
        for vin in (CAR, OTHER):
            self.executor._settings[vin] = _settings(vin)
            self.executor._state[vin] = ev_planner.AutoScheduleState(vehicle_id=vin)

        async def capability(vehicle_id, _settings):
            return self.offers[vehicle_id]

        async def location(vehicle_id):
            return self.locations[vehicle_id]

        monkeypatch.setattr(
            self.executor, "_resolve_effective_charger_capability", capability
        )
        monkeypatch.setattr(self.executor, "_get_vehicle_location", location)
        monkeypatch.setattr(self.executor, "_resolve_vehicle_vin", lambda vin: vin)
        monkeypatch.setattr(
            actions, "_tesla_physical_charging_snapshot",
            lambda _hass, _entry, vin, _params: {"charging": vin in self.charging},
        )
        self.sessions: dict[str, dict] = {}
        monkeypatch.setattr(
            actions, "_dynamic_ev_state", {"entry-1": self.sessions}
        )

    def plan(self) -> dict:
        """Plan CAR and return what the planner was asked for."""
        asyncio.run(self.executor._regenerate_plan(
            CAR, self.executor._settings[CAR], self.executor._state[CAR],
            current_soc=56, charger_capability=self.offers[CAR],
        ))
        return self.planner.calls[-1]

    def planned_amps(self) -> float:
        return self.plan()["charger_power_kw"] / 0.23

    def charge_alone(self, amps):
        self.charging = {CAR}
        self.sessions[CAR] = {"active": True, "current_amps": amps}


@pytest.mark.parametrize("offered", [15, 16, 18])
def test_a_parked_split_offer_plans_the_whole_circuit(monkeypatch, offered):
    site = _Site(monkeypatch)
    site.offers[CAR] = _live_capability(offered)
    assert site.planned_amps() == pytest.approx(32)


@pytest.mark.parametrize("change", [
    "setting_off", "other_unplugged", "other_away", "own_car_away", "own_small_charger",
    "other_charged_outside_the_schedule",
])
def test_the_live_offer_stands_when_sharing_does_not_explain_it(monkeypatch, change):
    site = _Site(monkeypatch, shared_circuit_enabled=change != "setting_off")
    expected = 16
    if change == "other_unplugged":
        site.offers[OTHER] = _safe_fallback_capability()
    elif change == "other_away":
        site.locations[OTHER] = "not_home"
    elif change == "own_car_away":
        site.locations[CAR] = "not_home"
    elif change == "own_small_charger":
        site.offers[CAR] = _live_capability(10)
        expected = 10
    elif change == "other_charged_outside_the_schedule":
        site.charging = {OTHER}
    assert site.planned_amps() == pytest.approx(expected)


def test_circuit_car_and_site_limits_still_cap_the_plan(monkeypatch):
    site = _Site(monkeypatch, shared_circuit_limit_amps=30)
    assert site.planned_amps() == pytest.approx(30)
    site.executor._settings[CAR].max_charge_amps = 24
    assert site.planned_amps() == pytest.approx(24)
    site = _Site(
        monkeypatch, max_charge_speed_enabled=True, max_amps_per_phase=20,
    )
    assert site.planned_amps() == pytest.approx(20)


def test_another_cars_plan_never_takes_more_than_its_split(monkeypatch):
    """Whichever car plans first cannot squeeze the other out of its half."""
    site = _Site(monkeypatch)
    site.executor._state[OTHER].current_plan = _plan_with_window(
        OTHER, START, START + timedelta(hours=2), 32 * 0.23
    )
    reserved = site.plan()["reserved_ev_power_schedule"]
    assert reserved.circuit.power_at(START) == pytest.approx(16)
    assert reserved.power_at(START) == pytest.approx(16 * 0.23)
    assert reserved.circuit.power_at(START + timedelta(hours=2)) == 0

    # A preview for another target counts the same reservation.
    site.offers[CAR] = _live_capability(16, phases=3)
    preview = asyncio.run(site.executor.charger_sharing_inputs(CAR))
    assert preview["charging_power_step_kw"] == pytest.approx(0.69)
    preview = preview["reserved_ev_power_schedule"]
    assert preview.circuit.power_at(START) == pytest.approx(16)
    assert preview.power_at(START) == pytest.approx(16 * 0.23)
    site.offers[CAR] = _live_capability(16)

    # A smaller plan is reserved as it is.
    site.executor._state[OTHER].current_plan = _plan_with_window(
        OTHER, START, START + timedelta(hours=2), 6 * 0.23
    )
    assert site.plan()["reserved_ev_power_schedule"].circuit.power_at(
        START
    ) == pytest.approx(6)


def test_a_charger_that_stays_slow_while_alone_is_believed(monkeypatch):
    site = _Site(monkeypatch)
    clock = [1000.0]
    monkeypatch.setitem(
        resolver_globals, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    site.charge_alone(16)
    assert site.planned_amps() == pytest.approx(32)
    for _ in range(SOLO_PROOF_SECONDS // 300 - 1):
        clock[0] += 300
        assert site.planned_amps() == pytest.approx(32)
    clock[0] += 300
    assert site.planned_amps() == pytest.approx(16)

    # Stopping does not forget it; a higher offer does.
    site.charging = set()
    site.sessions.clear()
    assert site.planned_amps() == pytest.approx(16)
    site.offers[CAR] = _live_capability(32)
    assert site.planned_amps() == pytest.approx(32)
    site.offers[CAR] = _live_capability(16)
    assert site.planned_amps() == pytest.approx(32)


def test_an_interrupted_solo_charge_proves_nothing(monkeypatch):
    """Unplugging stops the plan refreshes, so the wait must start again."""
    site = _Site(monkeypatch)
    clock = [1000.0]
    monkeypatch.setitem(
        resolver_globals, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    site.charge_alone(16)
    site.plan()
    clock[0] += SOLO_PROOF_SECONDS * 2
    assert site.planned_amps() == pytest.approx(32)
    clock[0] += 300
    assert site.planned_amps() == pytest.approx(32)


def test_a_start_that_never_charged_proves_nothing(monkeypatch):
    site = _Site(monkeypatch)
    clock = [1000.0]
    monkeypatch.setitem(
        resolver_globals, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    site.charge_alone(16)
    site.charging = set()
    for _ in range(SOLO_PROOF_SECONDS // 300 + 1):
        assert site.planned_amps() == pytest.approx(32)
        clock[0] += 300


def test_a_slow_charger_leaves_the_other_car_the_rest(monkeypatch):
    site = _Site(monkeypatch)
    site.offers[CAR] = _live_capability(10)
    site.executor._state[OTHER].current_plan = _plan_with_window(
        OTHER, START, START + timedelta(hours=1), 32 * 0.23
    )
    reserved = site.plan()["reserved_ev_power_schedule"]
    assert reserved.circuit.power_at(START) == pytest.approx(22)
    assert reserved.power_at(START) == pytest.approx(22 * 0.23)


def test_a_capped_reservation_keeps_the_other_cars_wiring(monkeypatch):
    site = _Site(monkeypatch)
    plan = _plan_with_window(
        OTHER, START, START + timedelta(hours=1), 32 * 0.69
    )
    plan.charging_power_step_kw = 0.69
    site.executor._state[OTHER].current_plan = plan
    reserved = site.plan()["reserved_ev_power_schedule"]
    assert reserved.circuit.power_at(START) == pytest.approx(16)
    assert reserved.power_at(START) == pytest.approx(16 * 0.69)


def test_a_slow_solar_rate_proves_nothing_about_the_charger(monkeypatch):
    site = _Site(monkeypatch)
    clock = [1000.0]
    monkeypatch.setitem(
        resolver_globals, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    site.charge_alone(6)
    site.plan()
    clock[0] += SOLO_PROOF_SECONDS * 2
    assert site.planned_amps() == pytest.approx(32)
