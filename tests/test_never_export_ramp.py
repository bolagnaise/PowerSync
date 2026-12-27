"""EV rate search while a Tesla export rule hides spare solar (Discord #461, #244)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

from power_sync.never_export_ramp import never_export_rate  # noqa: E402

NOW = datetime(2026, 12, 26, 3, 0, tzinfo=timezone.utc)
FULL = {
    "tesla_export_blocked": True, "is_curtailed": True, "battery_soc": 99.5,
    "grid_power": 0.0, "battery_power": 0.0, "solar_power": 5000.0,
    "site_measured_at": NOW - timedelta(seconds=5),
}


def _rate(memory=None, *, amps=10, minimum=5, maximum=32, watts=240, draw=None,
          changed=60, now=NOW, **status):
    return never_export_rate(
        {} if memory is None else memory, {**FULL, **status},
        current_amps=amps, min_amps=minimum, max_amps=maximum, amp_watts=watts,
        ev_power_kw=amps * watts / 1000 if draw is None else draw,
        changed_at=None if changed is None else now - timedelta(seconds=changed), now=now,
    )


def test_goes_straight_to_the_highest_rate_when_settled_and_covered():
    assert _rate() == 32
    assert _rate(changed=None) == 32
    assert _rate(amps=32) == 32


@pytest.mark.parametrize(
    "case",
    [
        {"changed": 30},                                          # still settling
        {"changed": 3},                                           # reading predates the change
        {"changed": 12, "battery_power": 700.0, "is_curtailed": False},  # solar still catching up
        {"draw": 1.0},                                            # car limits itself
        {"is_curtailed": False, "battery_power": 100.0},          # small, tolerated draw
        {"grid_power": 150.0, "is_curtailed": False},
    ],
)
def test_holds_when_a_step_would_not_be_safe_or_informative(case):
    assert _rate(**case) == 10


def test_holds_when_the_car_reports_no_power():
    assert never_export_rate(
        {}, FULL, current_amps=10, min_amps=5, max_amps=32, amp_watts=240,
        ev_power_kw=None, changed_at=None, now=NOW,
    ) == 10


@pytest.mark.parametrize(
    "case",
    [
        {"tesla_export_blocked": False},
        {"battery_soc": 98.0},
        {"battery_soc": None},
        {"grid_power": None},
        {"grid_power": -2000.0},                                  # export is visible again
        {"battery_power": float("nan")},
        {"site_measured_at": NOW - timedelta(minutes=5)},
        {"site_measured_at": None},
        {"amps": 3, "changed": 30},                               # below minimum, not settled
        {"amps": 5, "battery_power": 100.0, "is_curtailed": False},
        {"amps": 5, "battery_power": 210.0, "is_curtailed": False},
    ],
)
def test_leaves_ordinary_control_in_charge(case):
    assert _rate(**case) is None


def test_steps_back_at_once_for_a_whole_amp_and_then_waits():
    memory = {}
    assert _rate(memory, battery_power=700.0, is_curtailed=False) == 7
    assert _rate(memory, amps=7, changed=30) == 7
    later = NOW + timedelta(minutes=21)
    assert _rate(memory, amps=7, now=later, site_measured_at=later) == 32


SHORT = {"battery_power": 1200.0, "is_curtailed": False}


def test_a_drop_that_went_too_far_is_recovered_in_growing_steps():
    memory = {}
    assert _rate(memory) == 32
    assert _rate(memory, amps=32, changed=20, battery_power=5000.0, is_curtailed=False) == 11
    # Still catching up on the next reading: another drop keeps the recovery.
    assert _rate(memory, amps=11, changed=20, **SHORT) == 6
    assert _rate(memory, amps=6) == 7
    assert _rate(memory, amps=6) == 7  # delayed by the caller: not a bigger step
    assert _rate(memory, amps=7) == 9
    assert _rate(memory, amps=9) == 13
    assert _rate(memory, amps=13, changed=20, **SHORT) == 8
    # One failed step ends the search until the cooldown has passed.
    assert _rate(memory, amps=8) == 8
    later = NOW + timedelta(minutes=21)
    assert _rate(memory, amps=8, now=later, site_measured_at=later) == 32


def test_recovery_stays_below_the_rate_that_fell_short():
    memory = {}
    assert _rate(memory, amps=12, **SHORT) == 7
    for amps, expected in ((7, 8), (8, 10), (10, 11), (11, 11)):
        assert _rate(memory, amps=amps) == expected


def test_a_trial_may_dip_the_battery_a_little_but_not_repeat_at_once():
    memory = {}
    assert _rate(memory) == 32
    assert _rate(memory, amps=32, battery_soc=98.0, battery_power=5000.0, is_curtailed=False) == 11
    assert _rate(memory, amps=11, battery_soc=98.0, is_curtailed=False) == 11
    assert _rate(memory, amps=11, battery_soc=96.0, is_curtailed=False) is None
    assert _rate(memory, amps=11, battery_soc=98.0) is None
    assert _rate(memory, amps=11) == 11


def test_a_small_shortfall_needs_two_readings_a_minute_apart():
    memory = {}
    draw = {"grid_power": 200.0, "is_curtailed": False}
    assert _rate(memory, **draw) == 10
    soon = NOW + timedelta(seconds=30)
    assert _rate(memory, now=soon, site_measured_at=soon, **draw) == 10
    later = NOW + timedelta(seconds=65)
    assert _rate(memory, now=later, site_measured_at=later, **draw) == 9

    memory = {}
    assert _rate(memory, **draw) == 10
    _rate(memory, now=soon, site_measured_at=soon)  # covered again: start over
    assert _rate(memory, now=later, site_measured_at=later, **draw) == 10


def test_steps_back_no_further_than_the_minimum_then_leaves_the_stop_delay():
    memory = {}
    draw = {"battery_power": 1500.0, "is_curtailed": False}
    assert _rate(memory, amps=7, **draw) == 5
    assert _rate(memory, amps=5, **draw) is None
    assert memory["stepped_back_at"] == NOW


def test_resumes_the_minimum_after_a_brief_dip_but_not_after_a_shortfall():
    assert _rate(amps=1) == 5
    assert _rate({"stepped_back_at": NOW - timedelta(minutes=2)}, amps=1) is None


def test_a_limited_recovery_step_that_falls_short_also_ends_the_search():
    memory = {}
    assert _rate(memory) == 32
    assert _rate(memory, amps=32, changed=20, battery_power=5000.0, is_curtailed=False) == 11
    assert _rate(memory, amps=11) == 12
    assert _rate(memory, amps=12) == 14
    # A shared circuit allowed only 13 A of that raise.
    assert _rate(memory, amps=13, changed=20, battery_power=300.0, is_curtailed=False) == 12
    assert _rate(memory, amps=12) == 12


def test_an_interrupted_trial_does_not_start_another_at_once():
    memory = {}
    assert _rate(memory) == 32
    assert _rate(memory, amps=32, changed=5, tesla_export_blocked=False) is None
    # Ordinary control cut the car meanwhile: recover in small steps instead.
    assert _rate(memory, amps=5) == 6
    assert _rate(memory, amps=6) == 8
    later = NOW + timedelta(minutes=21)
    assert _rate(memory, amps=8, now=later, site_measured_at=later) == 32


def test_a_trial_the_caller_delayed_is_asked_for_again():
    memory = {}
    assert _rate(memory) == 32
    assert _rate(memory) == 32


EARLY = {"battery_soc": 95.0, "is_curtailed": False, "battery_power": -400.0}


def _early(memory, seconds=0, *, soc_from=90.0, keep=500.0, amps=10, changed=60, **status):
    at = NOW + timedelta(seconds=seconds)
    return never_export_rate(
        memory, {**FULL, **EARLY, "site_measured_at": at, **status},
        current_amps=amps, min_amps=5, max_amps=32, amp_watts=240, ev_power_kw=amps * 0.24,
        changed_at=at - timedelta(seconds=changed), now=at, early_soc=soc_from, battery_keep_w=keep,
    )


def test_early_search_waits_for_a_minute_of_slow_charging():
    memory = {}
    assert _early(memory) is None
    assert _early(memory, 30, battery_power=-2500.0) is None  # still charging hard
    assert _early(memory, 60) is None
    assert _early(memory, 125) == 32


@pytest.mark.parametrize(
    "case",
    [
        {"soc_from": None}, {"battery_soc": 89.0}, {"battery_power": 0.0},
        {"battery_power": -1500.0}, {"grid_power": 200.0}, {"tesla_export_blocked": False},
    ],
)
def test_early_search_leaves_ordinary_control_in_charge(case):
    memory = {}
    assert _early(memory, **case) is None
    assert _early(memory, 90, **case) is None


def test_early_search_counts_charging_lost_to_the_car():
    memory = {}
    _early(memory)
    assert _early(memory, 60) == 32
    # 2400 W discharge plus the 400 W the battery was taking, less 180 W allowed.
    assert _early(memory, 80, amps=32, changed=20, battery_power=2400.0) == 21


def test_early_search_restores_the_rate_when_the_battery_limits_itself():
    memory = {"battery_floor_w": 500.0, "recovery_step": 0, "stepped_back_at": NOW}
    assert _early(memory, amps=20, battery_power=-250.0) == 19
    assert _early(memory, 30, amps=19, changed=30, battery_power=-240.0) == 19
    assert _early(memory, 60, amps=19, battery_power=-240.0) == 20
    assert _early(memory, 120, amps=20, battery_power=-240.0) == 20

    memory = {"battery_floor_w": 500.0, "recovery_step": 0, "stepped_back_at": NOW}
    assert _early(memory, amps=20, battery_power=-250.0) == 19
    assert _early(memory, 60, amps=19, battery_power=-490.0) == 19


def test_early_search_leaves_the_minimum_to_the_stop_delay():
    memory = {"battery_floor_w": 500.0, "stepped_back_at": NOW}
    assert _early(memory, amps=5, battery_power=-100.0) is None


def test_early_start_stays_clear_of_the_battery_minimum():
    from power_sync.never_export_ramp import early_start_soc

    assert early_start_soc(80) == 90
    assert early_start_soc(95) == 97


def test_early_search_forgets_what_it_saw_before_a_stop():
    memory = {"battery_floor_w": 500.0, "recovery_step": 0, "stepped_back_at": NOW}
    assert _early(memory, amps=20, battery_power=-100.0) == 19
    # An hour later the car is back at its minimum.
    assert _early(memory, 3600, amps=5, battery_power=-450.0) == 5
    assert _early(memory, 3665, amps=5, battery_power=-450.0) == 32


def test_early_trial_the_caller_delayed_is_asked_for_again():
    memory = {"trial_base": 9, "trial_best": 30, "stepped_back_at": NOW - timedelta(minutes=21)}
    _early(memory)
    assert _early(memory, 60) == 32
    assert _early(memory, 70) == 32


def test_only_a_failed_early_start_delays_the_next_one():
    from power_sync.never_export_ramp import early_start_allowed, record_failed_early_start

    assert early_start_allowed(None, 0)
    failed = record_failed_early_start(None, 0)
    assert not early_start_allowed(failed, 3599)
    assert early_start_allowed(failed, 3600)
    failed = record_failed_early_start(failed, 3600)
    assert not early_start_allowed(failed, 3600 + 7199)
    assert record_failed_early_start(failed, 3600 + 12 * 3600)["count"] == 1
