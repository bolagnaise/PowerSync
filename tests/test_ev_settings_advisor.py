"""History-driven Smart Schedule suggestions (pure advisor, stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys

import pytest

_PATH = (Path(__file__).parents[1]
         / "custom_components/power_sync/automations/ev_settings_advisor.py")
_SPEC = importlib.util.spec_from_file_location("power_sync_ev_settings_advisor", _PATH)
advisor = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = advisor
_SPEC.loader.exec_module(advisor)
sys.modules.pop(_SPEC.name, None)

BRISBANE = timezone(timedelta(hours=10))


@dataclass(frozen=True)
class Point:
    timestamp: datetime
    soc: float | None
    home: bool | None


def _commutes(weeks=4, *, leave=(7, 40), back=(18, 0), start_soc=70.0,
              use=20.0, weekend=False, jitter=(0, 10, -5, 5, -10)):
    """Weekday commutes from Mon 2026-11-02 (Brisbane), home overnight."""
    points = []
    monday = datetime(2026, 11, 2, tzinfo=BRISBANE)
    for offset in range(weeks * 7):
        day = monday + timedelta(days=offset)
        if day.weekday() >= 5 and not weekend:
            points.append(Point(day.replace(hour=9), start_soc, True))
            points.append(Point(day.replace(hour=20), start_soc, True))
            continue
        shift = jitter[offset % len(jitter)]
        out = day.replace(hour=leave[0], minute=leave[1]) + timedelta(minutes=shift)
        points += [
            Point(out - timedelta(hours=1), start_soc, True),
            Point(out, start_soc - 2, False),
            Point(out + timedelta(hours=4), start_soc - use / 2, False),
            Point(day.replace(hour=back[0], minute=back[1]), start_soc - use, True),
        ]
    return points


def _settings(**overrides):
    base = {
        "target_soc": 80,
        "departure_times": {str(d): "06:00" for d in range(7)},
        "charge_from": "cheapest",
        "home_battery_floor": 0,
        "grid_after_floor": False,
    }
    base.update(overrides)
    return base


def test_learns_weekday_departures_and_drops_idle_weekend():
    result = advisor.suggest_settings(
        _commutes(), _settings(), tz=BRISBANE, car_capacity_kwh=86,
    )
    by_day = {s["weekday"]: s for s in result["suggestions"] if s.get("weekday") is not None}
    for day in range(5):
        assert by_day[day]["kind"] == "departure_time"
        # Median 07:40 rounds down to 07:30 so the car is ready a little early.
        assert by_day[day]["suggested"] == "07:30"
        assert by_day[day]["current"] == "06:00"
    for day in (5, 6):
        assert by_day[day]["kind"] == "remove_departure"


def test_no_departure_suggestion_when_saved_time_is_close_or_data_is_thin():
    close = advisor.suggest_settings(
        _commutes(), _settings(departure_times={str(d): "07:15" for d in range(5)}),
        tz=BRISBANE, car_capacity_kwh=86,
    )
    assert not [s for s in close["suggestions"] if s["kind"] == "departure_time"]
    thin = advisor.suggest_settings(
        _commutes(weeks=1)[:8], _settings(), tz=BRISBANE, car_capacity_kwh=86,
    )
    assert not [s for s in thin["suggestions"] if s["kind"] == "departure_time"]


def test_irregular_departures_are_not_suggested():
    result = advisor.suggest_settings(
        _commutes(jitter=(0, 180, -150, 120, -90)), _settings(),
        tz=BRISBANE, car_capacity_kwh=86,
    )
    assert not [s for s in result["suggestions"] if s["kind"] == "departure_time"]


def test_target_soc_follows_real_daily_use_with_reserve():
    result = advisor.suggest_settings(
        _commutes(use=20.0), _settings(target_soc=20), tz=BRISBANE, car_capacity_kwh=86,
    )
    target = next(s for s in result["suggestions"] if s["kind"] == "target_soc")
    # 20% daily use + 15% reserve = 35% -> rounded up to 5.
    assert target["suggested"] == 35
    assert target["typical_daily_use_soc"] == pytest.approx(20.0)
    assert target["sample_trips"] >= 5


def test_several_trips_in_one_day_are_one_days_use():
    """Live 2026-12-01: errands split a day into short trips (median 1-3.5%).

    The owner's cars use about 20% a day, but each home -> away -> home leg
    was counted as a separate "day", so the suggestion said 3.5%.
    """
    points = []
    monday = datetime(2026, 11, 2, tzinfo=BRISBANE)
    for offset in range(10):
        day = monday + timedelta(days=offset)
        soc = 80.0
        points.append(Point(day.replace(hour=6), soc, True))
        for leave, back, use in ((7, 8, 6.0), (12, 13, 4.0), (17, 19, 10.0)):
            points.append(Point(day.replace(hour=leave), soc - 1, False))
            soc -= use
            points.append(Point(day.replace(hour=back), soc, True))

    result = advisor.suggest_settings(
        points, _settings(target_soc=20), tz=BRISBANE, car_capacity_kwh=86,
    )

    target = next(s for s in result["suggestions"] if s["kind"] == "target_soc")
    assert target["typical_daily_use_soc"] == pytest.approx(20.0)
    assert target["sample_days"] == 10
    assert target["sample_trips"] == 30
    # 20% daily use + 15% reserve = 35%.
    assert target["suggested"] == 35


def test_departure_after_unknown_overnight_location_counts_with_charged_soc():
    """A sleeping car reports no location overnight, then leaves charged.

    The home -> unknown -> away sequence is still that morning's departure,
    and the trip starts from the overnight-charged level, not the previous
    evening's reading.
    """
    points = []
    monday = datetime(2026, 11, 2, tzinfo=BRISBANE)
    for offset in range(7):
        day = monday + timedelta(days=offset)
        points += [
            Point(day.replace(hour=20), 60.0, True),
            Point(day.replace(hour=23), None, None),
            Point(day.replace(hour=5, minute=40) + timedelta(days=1), 80.0, False),
            Point(day.replace(hour=11) + timedelta(days=1), 72.0, False),
            Point(day.replace(hour=15, minute=30) + timedelta(days=1), 63.0, True),
        ]

    routine = advisor.learn_routine(points, BRISBANE)

    assert routine["daily_use_soc"] == [pytest.approx(17.0)] * 7
    departures = [len(dates) for dates in routine["departures"].values()]
    assert sum(departures) == 7
    assert all(
        minute == pytest.approx(5 * 60 + 40)
        for dates in routine["departures"].values()
        for minute in dates.values()
    )


def test_a_day_with_an_unmeasurable_trip_is_not_undercounted():
    """A missing return for one leg must not leave the day's other legs."""
    monday = datetime(2026, 11, 2, tzinfo=BRISBANE)
    points = [
        Point(monday.replace(hour=6), 80.0, True),
        Point(monday.replace(hour=7), 79.0, False),
        Point(monday.replace(hour=8), 77.0, True),
        Point(monday.replace(hour=9), 77.0, False),
        Point(monday.replace(hour=10), 70.0, False),
        Point(monday.replace(hour=12), None, True),
    ]

    routine = advisor.learn_routine(points, BRISBANE)

    assert routine["daily_use_soc"] == []
    assert routine["trip_use_soc"] == [pytest.approx(3.0)]


def test_away_charging_trips_do_not_count_as_daily_use():
    points = _commutes(weeks=2)
    # Insert a top-up while away into every trip: SOC rises before return.
    topped = []
    for p in points:
        topped.append(p)
        if p.home is False and p.soc is not None and p.timestamp.hour < 12:
            topped.append(Point(p.timestamp + timedelta(minutes=30), p.soc + 15, False))
    routine = advisor.learn_routine(topped, BRISBANE)
    assert routine["daily_use_soc"] == []


def test_w3rt1e_conflict_target_unreachable_without_grid():
    """Solar + home battery, 30% floor; plug-in ~33%, 86 kWh car, 46 kWh home."""
    points = _commutes(start_soc=70.0, use=37.0)
    result = advisor.suggest_settings(
        points,
        _settings(target_soc=70, charge_from="solar_battery", home_battery_floor=30),
        tz=BRISBANE, car_capacity_kwh=86, home_battery_capacity_kwh=46,
        charge_efficiency=0.9,
    )
    [conflict] = result["conflicts"]
    assert conflict["kind"] == "target_unreachable_without_grid"
    assert conflict["auto_applicable"] is False
    assert conflict["typical_plug_in_soc"] == pytest.approx(33.0)
    reachable = next(o for o in conflict["options"] if o["action"] == "set_target_soc")
    # 33% + 0.7 * 46 kWh * 0.9 / 86 kWh = 66.7% -> rounded down to 65%.
    assert reachable["target_soc"] == 65
    assert {"action": "allow_grid_after_floor", "grid_after_floor": True} in conflict["options"]
    assert conflict["weekdays"] == list(range(7))


@pytest.mark.parametrize("overrides", [
    {"charge_from": "cheapest"},           # grid allowed
    {"charge_from": "solar_only"},         # no home battery to run out
    {"grid_after_floor": True},            # grid fallback after the floor
    {"target_soc": 60},                    # reachable from the home battery
    {"departure_times": {}},               # no departure to miss
])
def test_no_conflict_when_grid_is_allowed_or_target_is_reachable(overrides):
    settings = _settings(target_soc=70, charge_from="solar_battery", home_battery_floor=30)
    settings.update(overrides)
    result = advisor.suggest_settings(
        _commutes(use=37.0), settings, tz=BRISBANE, car_capacity_kwh=86,
        home_battery_capacity_kwh=46, charge_efficiency=0.9,
    )
    assert result["conflicts"] == []


def test_apply_builds_an_update_without_touching_saved_settings():
    settings = _settings(target_soc=20)
    snapshot = {k: (dict(v) if isinstance(v, dict) else v) for k, v in settings.items()}
    result = advisor.suggest_settings(_commutes(), settings, tz=BRISBANE, car_capacity_kwh=86)
    update = advisor.apply_suggestions(settings, result)
    assert settings == snapshot
    assert update["target_soc"] == 35
    assert update["departure_times"] == {str(d): "07:30" for d in range(5)}
    only_target = advisor.apply_suggestions(settings, result, kinds=["target_soc"])
    assert set(only_target) == {"target_soc"}


def test_conflicts_are_never_applied():
    settings = _settings(target_soc=70, charge_from="solar_battery", home_battery_floor=30,
                         departure_times={str(d): "07:30" for d in range(5)})
    result = advisor.suggest_settings(
        _commutes(use=37.0), settings, tz=BRISBANE, car_capacity_kwh=86,
        home_battery_capacity_kwh=46,
    )
    assert result["conflicts"]
    update = advisor.apply_suggestions(settings, result)
    assert set(update) <= {"departure_times", "target_soc"}


def test_bad_inputs_are_ignored():
    points = [Point(datetime(2026, 11, 2, 7), 50, False),  # naive timestamp
              Point(datetime(2026, 11, 2, 8, tzinfo=BRISBANE), float("nan"), True),
              object()]
    result = advisor.suggest_settings(points, {"target_soc": "x"}, tz=BRISBANE,
                                      car_capacity_kwh=None)
    assert result["suggestions"] == [] and result["conflicts"] == []


def test_tesla_target_suggestion_never_goes_below_its_50_percent_limit():
    """Live 2026-11-30: a 35% suggestion failed every day on both Teslas."""
    result = advisor.suggest_settings(
        _commutes(use=20.0), _settings(target_soc=30), tz=BRISBANE,
        car_capacity_kwh=86, min_target_soc=50,
    )
    target = next(s for s in result["suggestions"] if s["kind"] == "target_soc")
    assert target["suggested"] == 50
    assert advisor.apply_suggestions(_settings(target_soc=30), result)["target_soc"] == 50


@pytest.mark.parametrize("saved", [80, 90, 50, 45])
def test_learning_never_lowers_the_saved_target(saved):
    """Live 2026-12-16: Learn set TESSY 80 -> 50% and it sat at 61% all night.

    The owner's saved target is a floor. A lighter routine than the target
    allows (or a raise smaller than MIN_TARGET_CHANGE) suggests nothing.
    """
    result = advisor.suggest_settings(
        _commutes(use=16.0), _settings(target_soc=saved), tz=BRISBANE,
        car_capacity_kwh=86, min_target_soc=50,
    )
    assert not [s for s in result["suggestions"] if s["kind"] == "target_soc"]
    assert "target_soc" not in advisor.apply_suggestions(_settings(target_soc=saved), result)


def test_learning_still_raises_a_target_below_daily_use():
    result = advisor.suggest_settings(
        _commutes(use=50.0, start_soc=90.0), _settings(target_soc=50), tz=BRISBANE,
        car_capacity_kwh=86, min_target_soc=50,
    )
    target = next(s for s in result["suggestions"] if s["kind"] == "target_soc")
    # 50% daily use + 15% reserve = 65%, above the saved 50%.
    assert target["current"] == 50 and target["suggested"] == 65


def test_tesla_conflict_does_not_offer_an_unsettable_target():
    points = _commutes(start_soc=40.0, use=37.0)  # plug-in ~3%: reachable well below 50%
    result = advisor.suggest_settings(
        points,
        _settings(target_soc=70, charge_from="solar_battery", home_battery_floor=30),
        tz=BRISBANE, car_capacity_kwh=86, home_battery_capacity_kwh=46,
        charge_efficiency=0.9, min_target_soc=50,
    )
    [conflict] = result["conflicts"]
    assert all(option["action"] != "set_target_soc" for option in conflict["options"])
    assert {"action": "allow_grid_after_floor", "grid_after_floor": True} in conflict["options"]
