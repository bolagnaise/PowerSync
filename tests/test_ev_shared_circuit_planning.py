"""Plans for Teslas whose Wall Connectors power-share one circuit.

Live case, 2026-12-26: two parked Teslas on one 32 A circuit were each offered
16 A, so one car's whole night was planned at 16 A although the other car had
nothing planned until after its departure.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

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


def test_a_must_reach_plan_keeps_spare_time_only_above_an_even_split(monkeypatch):
    site = _Site(monkeypatch)
    lead = timedelta(seconds=SOLO_PROOF_SECONDS)
    assert site.plan()["deadline_lead"] == lead
    preview = asyncio.run(site.executor.charger_sharing_inputs(CAR))
    assert preview["deadline_lead"] == lead
    # The offer can still fall back to a split after it has been raised.
    site.offers[CAR] = _live_capability(32)
    assert site.plan()["deadline_lead"] == lead

    site.offers[CAR] = _live_capability(10)
    assert site.plan()["deadline_lead"] == timedelta(0)
    site.offers[CAR] = _live_capability(16)
    site.locations[OTHER] = "not_home"
    assert site.plan()["deadline_lead"] == timedelta(0)


@pytest.mark.parametrize(("now", "need_hours", "expected"), [
    # Time to spare: done 25 minutes before 05:00.
    ("01:00", 1.0, ("03:35", "04:35")),
    # Too little: keep every minute up to 04:35, then run on without a gap.
    ("02:00", 2.75, ("02:00", "04:45")),
    # Inside the last 25 minutes: charge now, not at the last moment.
    ("04:45", 0.1, ("04:45", "04:51")),
    # Out of reach: charge right up to the deadline.
    ("03:00", 5.0, ("03:00", "05:00")),
])
def test_spare_time_before_a_must_reach_deadline(monkeypatch, now, need_hours, expected):
    at = datetime.fromisoformat(f"2026-12-27T{now}:00")
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: at)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: at)
    planner = ev_planner.ChargingPlanner(_Hass(), _ConfigEntry())
    windows = asyncio.run(planner._plan_time_critical(
        CAR, 50, 100, datetime(2026, 12, 27, 5, 0), need_hours * 7.36, 7.36, [],
        [
            ev_planner.PriceForecast(
                hour=f"2026-12-27T{hour:02d}:00:00", import_cents=31.0,
                export_cents=0.0, period="offpeak",
            )
            for hour in range(1, 6)
        ],
        deadline_lead=timedelta(minutes=25),
    )).windows

    assert windows[0].start_time[11:16] == expected[0]
    assert windows[-1].end_time[11:16] == expected[1]
    assert all(a.end_time == b.start_time for a, b in zip(windows, windows[1:]))
    start, end = (datetime.fromisoformat(f"2026-12-27T{t}") for t in expected)
    assert sum(w.estimated_energy_kwh for w in windows) == pytest.approx(
        7.36 * (end - start).total_seconds() / 3600
    )


def test_spare_time_counts_real_minutes_when_the_clocks_go_back(monkeypatch):
    zone = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    # 01:10 comes round again 40 minutes after the first 01:30.
    deadline = datetime(2026, 11, 1, 1, 10, fold=1)
    early = ev_planner._early_finish(
        now.replace(tzinfo=None), deadline, timedelta(minutes=25)
    )
    assert (early.hour, early.minute, early.fold) == (1, 45, 0)
