"""Suggest Smart Schedule settings from the car's own observed routine.

Pure and stdlib-only: the caller supplies the EV history points the optimizer
already records (``optimization.ev_history.EVHistoryPoint``: timestamp, SOC,
home presence) and the saved settings. Nothing here changes settings; callers
decide whether to show a suggestion or apply it (only on explicit opt-in).

Rules
-----
* Departure: the first home -> away transition of each local day. Unknown
  home readings between them (a sleeping car often reports no location
  overnight) do not hide the departure when the last known state was home
  within ``MAX_TRIP_HOURS``. A weekday
  gets a suggestion from at least ``MIN_DEPARTURE_DAYS`` matching days whose
  median absolute spread is at most ``MAX_SPREAD_MINUTES``. The median time is
  rounded down to 15 minutes so the car is ready a little early. It is only
  suggested when it differs from the saved time by ``MIN_CHANGE_MINUTES``.
* No regular departure: a weekday observed on at least ``MIN_DEPARTURE_DAYS``
  dates with no departure at all is suggested for removal when one is saved.
* Target SOC: a trip's use is the departure SOC minus the SOC on the next
  return. When the car charged after its last home reading, the first reading
  after leaving is the departure SOC. Daily use is the total of all trips that
  started on one local day; a day with any trip that cannot be measured (no
  return, unknown SOC, charging while away) is left out rather than
  undercounted. The suggestion is the 80th percentile of daily use plus
  ``RESERVE_SOC``, rounded up to 5 and clamped to [``MIN_TARGET_SOC``, 100],
  from at least ``MIN_USE_SAMPLES`` days, and only when it is at least
  ``MIN_TARGET_CHANGE`` above the saved target. Learning only ever raises the
  target: the saved target is the owner's floor (a learned 50% left a car at
  61% uncharged overnight, Dec 2026), so a lower routine is never suggested.
* Policy conflict: "Solar + home battery" without grid after the floor has no
  grid fallback. When even a full home battery above its floor cannot lift
  the car from its typical plug-in SOC to the target, the conflict is
  reported for the saved departure days with two choices: a reachable target,
  or allowing grid after the floor. Conflicts are never applied automatically.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
import math
from statistics import median
from typing import Any, Iterable, Mapping

MIN_DEPARTURE_DAYS = 3
MAX_SPREAD_MINUTES = 60
MIN_CHANGE_MINUTES = 30
MIN_USE_SAMPLES = 5
MIN_TARGET_CHANGE = 10
MIN_TARGET_SOC = 30
RESERVE_SOC = 15
MAX_TRIP_HOURS = 18
MAX_SOC_AGE = timedelta(hours=12)
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class _Point:
    at: datetime
    soc: float | None
    home: bool | None


def _soc(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and 0 <= number <= 100 else None


def _points(points: Iterable[Any]) -> list[_Point]:
    result = []
    for point in points or ():
        stamp = getattr(point, "timestamp", None)
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            continue
        home = getattr(point, "home", None)
        result.append(_Point(stamp, _soc(getattr(point, "soc", None)),
                             home if isinstance(home, bool) else None))
    return sorted(result, key=lambda p: p.at.timestamp())


def _round_down_15(minute: float) -> str:
    total = int(minute // 15) * 15
    return f"{total // 60:02d}:{total % 60:02d}"


def _minutes(value: Any) -> int | None:
    try:
        hours, minutes = str(value).split(":")[:2]
        return int(hours) * 60 + int(minutes)
    except (TypeError, ValueError):
        return None


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    rank = fraction * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def learn_routine(points: Iterable[Any], tz: tzinfo) -> dict[str, Any]:
    """Return observed departures, daily use and plug-in SOC per local weekday."""
    history = _points(points)
    departures: dict[int, dict[str, float]] = {day: {} for day in range(7)}
    observed: dict[int, set[str]] = {day: set() for day in range(7)}
    trip_uses: list[float] = []
    day_uses: dict[str, float] = {}
    unmeasured_days: set[str] = set()
    arrival_socs: list[float] = []
    for point in history:
        if point.home is not None:
            local = point.at.astimezone(tz)
            observed[local.weekday()].add(local.date().isoformat())
    last_known: int | None = None
    for index, point in enumerate(history):
        if point.home is None:
            continue
        previous_index, last_known = last_known, index
        if (point.home is not False or previous_index is None
                or history[previous_index].home is not True
                or point.at - history[previous_index].at > timedelta(hours=MAX_TRIP_HOURS)):
            continue
        local = point.at.astimezone(tz)
        key = local.date().isoformat()
        day = departures[local.weekday()]
        if key not in day:  # first departure of that local day
            day[key] = local.hour * 60 + local.minute + local.second / 60
        # Departure SOC: last measured SOC while home, not older than 12 h.
        start_soc = next(
            (p.soc for p in reversed(history[:index])
             if p.home is True and p.soc is not None
             and point.at - p.at <= MAX_SOC_AGE),
            None,
        )
        if point.soc is not None and (start_soc is None or point.soc > start_soc + 1):
            # Charged after the last home reading (typically overnight while
            # the sleeping car reported no location): the first reading after
            # leaving is the level the trip started from.
            start_soc = point.soc
        # Next return within the trip window, with every SOC known and no rise.
        trip_socs: list[float] = []
        returned: _Point | None = None
        for later in history[index:]:
            if later.at - point.at > timedelta(hours=MAX_TRIP_HOURS):
                break
            if later.home is True:
                returned = later
                break
            if later.soc is not None:
                trip_socs.append(later.soc)
        if returned is None or returned.soc is None:
            unmeasured_days.add(key)
            continue
        arrival_socs.append(returned.soc)
        if start_soc is None:
            unmeasured_days.add(key)
            continue
        chain = [start_soc, *trip_socs, returned.soc]
        if any(b > a + 1 for a, b in zip(chain, chain[1:])):
            unmeasured_days.add(key)
            continue  # charged while away: not the car's daily use
        use = max(0.0, start_soc - returned.soc)
        trip_uses.append(use)
        day_uses[key] = day_uses.get(key, 0.0) + use
    return {
        "departures": departures,
        "observed_days": {day: len(dates) for day, dates in observed.items()},
        # One total per local day: several short trips are one day's use.
        "daily_use_soc": [
            day_uses[key] for key in sorted(day_uses) if key not in unmeasured_days
        ],
        "trip_use_soc": trip_uses,
        "arrival_socs": arrival_socs,
    }


def _saved_departures(settings: Mapping[str, Any]) -> dict[int, str]:
    raw = settings.get("departure_times") or {}
    saved: dict[int, str] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            try:
                day = int(key)
            except (TypeError, ValueError):
                continue
            if 0 <= day <= 6 and _minutes(value) is not None:
                saved[day] = str(value)[:5]
    return saved


def suggest_settings(
    points: Iterable[Any],
    settings: Mapping[str, Any],
    *,
    tz: tzinfo,
    car_capacity_kwh: float | None,
    home_battery_capacity_kwh: float | None = None,
    charge_efficiency: float = 0.9,
    min_target_soc: int = MIN_TARGET_SOC,
) -> dict[str, Any]:
    """Return per-vehicle suggestions; never mutates ``settings``.

    ``min_target_soc`` is the lowest target the car accepts (Tesla charge
    limits start at 50%); no suggestion or conflict option goes below it.
    """
    routine = learn_routine(points, tz)
    saved = _saved_departures(settings)
    suggestions: list[dict[str, Any]] = []
    proposed_departures: dict[int, str | None] = {}

    for day in range(7):
        dates = routine["departures"][day]
        if len(dates) >= MIN_DEPARTURE_DAYS:
            minutes = list(dates.values())
            centre = median(minutes)
            spread = median(abs(value - centre) for value in minutes)
            if spread > MAX_SPREAD_MINUTES:
                continue
            proposed = _round_down_15(centre)
            current = saved.get(day)
            current_minutes = _minutes(current) if current else None
            if current_minutes is None or abs(current_minutes - _minutes(proposed)) >= MIN_CHANGE_MINUTES:
                proposed_departures[day] = proposed
                suggestions.append({
                    "kind": "departure_time",
                    "weekday": day,
                    "weekday_name": WEEKDAY_NAMES[day],
                    "current": current,
                    "suggested": proposed,
                    "sample_days": len(dates),
                    "spread_minutes": round(spread),
                    "auto_applicable": True,
                })
        elif not dates and day in saved and routine["observed_days"][day] >= MIN_DEPARTURE_DAYS:
            proposed_departures[day] = None
            suggestions.append({
                "kind": "remove_departure",
                "weekday": day,
                "weekday_name": WEEKDAY_NAMES[day],
                "current": saved[day],
                "suggested": None,
                "sample_days": routine["observed_days"][day],
                "auto_applicable": True,
            })

    uses = routine["daily_use_soc"]
    try:
        saved_target = int(settings.get("target_soc"))
    except (TypeError, ValueError):
        saved_target = None
    if len(uses) >= MIN_USE_SAMPLES:
        need = _percentile(uses, 0.8) + RESERVE_SOC
        target = int(min(100, max(min_target_soc, math.ceil(need / 5) * 5)))
        # Only raise: the owner's saved target is a floor learning never lowers.
        if saved_target is None or target - saved_target >= MIN_TARGET_CHANGE:
            suggestions.append({
                "kind": "target_soc",
                "current": saved_target,
                "suggested": target,
                "typical_daily_use_soc": round(median(uses), 1),
                "high_daily_use_soc": round(_percentile(uses, 0.8), 1),
                "sample_days": len(uses),
                "sample_trips": len(routine["trip_use_soc"]),
                "auto_applicable": True,
            })

    arrivals = routine["arrival_socs"]
    plug_in_soc = median(arrivals) if arrivals else None
    conflicts: list[dict[str, Any]] = []
    try:
        car_cap = float(car_capacity_kwh or 0)
        home_cap = float(home_battery_capacity_kwh or 0)
        efficiency = max(1e-6, float(charge_efficiency))
    except (TypeError, ValueError):
        car_cap = home_cap = 0.0
        efficiency = 1.0
    no_grid_fallback = (
        settings.get("charge_from") == "solar_battery" and not settings.get("grid_after_floor")
    )
    if (no_grid_fallback and saved and plug_in_soc is not None and car_cap > 0
            and home_cap > 0 and saved_target is not None):
        try:
            floor = float(settings.get("home_battery_floor") or 0)
        except (TypeError, ValueError):
            floor = 0.0
        available_kwh = max(0.0, (100.0 - floor) / 100.0 * home_cap)
        needed_kwh = max(0.0, saved_target - plug_in_soc) / 100.0 * car_cap / efficiency
        if needed_kwh > available_kwh + 1e-6:
            reachable = plug_in_soc + available_kwh * efficiency / car_cap * 100.0
            reachable = int(max(0, min(100, math.floor(reachable / 5) * 5)))
            conflict_days = sorted(saved)
            conflicts.append({
                "kind": "target_unreachable_without_grid",
                "weekdays": conflict_days,
                "weekday_names": [WEEKDAY_NAMES[day] for day in conflict_days],
                "target_soc": saved_target,
                "typical_plug_in_soc": round(plug_in_soc, 1),
                "message": (
                    f"{saved_target}% is not reachable without grid: even a full "
                    f"home battery above its floor lifts the car from about "
                    f"{round(plug_in_soc)}% to about {reachable}%."
                ),
                "options": [
                    *([{"action": "set_target_soc", "target_soc": reachable}]
                      if reachable >= min_target_soc else []),
                    {"action": "allow_grid_after_floor", "grid_after_floor": True},
                ],
                "auto_applicable": False,
            })

    return {
        "suggestions": suggestions,
        "conflicts": conflicts,
        "proposed_departure_times": {str(k): v for k, v in proposed_departures.items()},
        "history_days": sum(1 for count in routine["observed_days"].values() if count),
        "typical_plug_in_soc": round(plug_in_soc, 1) if plug_in_soc is not None else None,
    }


def apply_suggestions(settings: Mapping[str, Any], result: Mapping[str, Any],
                      kinds: Iterable[str] | None = None) -> dict[str, Any]:
    """Return the settings update for accepted auto-applicable suggestions.

    The result is an update dict for the existing settings save path; it is
    empty when nothing applies. Conflicts are never included.
    """
    wanted = set(kinds) if kinds is not None else None
    update: dict[str, Any] = {}
    departures = dict(_saved_departures(settings))
    changed_departures = False
    for item in result.get("suggestions") or ():
        kind = item.get("kind")
        if not item.get("auto_applicable") or (wanted is not None and kind not in wanted):
            continue
        if kind == "departure_time":
            departures[int(item["weekday"])] = str(item["suggested"])
            changed_departures = True
        elif kind == "remove_departure":
            departures.pop(int(item["weekday"]), None)
            changed_departures = True
        elif kind == "target_soc":
            update["target_soc"] = int(item["suggested"])
    if changed_departures:
        update["departure_times"] = {str(day): value for day, value in sorted(departures.items())}
    return update


__all__ = [
    "apply_suggestions",
    "learn_routine",
    "suggest_settings",
]
