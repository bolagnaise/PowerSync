"""Find an EV's best rate while a Tesla export rule hides spare solar.

With the export rule at ``never`` the inverter follows the site load, so the
meter stays at 0 and never shows spare solar. The only way to find it is to
draw more and watch. The car goes straight to its highest rate, and the power
the grid and home battery then supply shows how far to drop. If the inverter was
still catching up and the drop went too far, steps of 1, 2, 4... A recover it.
The first of those to fall short ends the search until the cooldown has passed.

Timing and tolerances match PowerSync Cloud's
``computeExportCurtailedSurplusAmps``, which climbs 1 A at a time instead; the
owner chose the faster search here (ticket 244). A raise also needs the inferred
clamp (``is_curtailed``), which allows no real grid import or battery discharge.

Below a full battery the clamp is never inferred, because the battery may be
taking all the solar there is. Once its charging has slowed near the top it may
instead be limiting itself, so the same search can start there. It then also
counts charging the battery loses to the car as a shortfall.
This only chooses a rate; the caller applies every limit.
"""
from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import datetime
import math
from typing import Any

from .solar_surplus_config import BATTERY_FULL_RESERVE_BYPASS_SOC

SETTING_KEY = "raise_rate_when_export_blocked"
STATE_KEY = "_never_export_ramp"

SETTLE_SECONDS = 45.0
# Time the inverter gets to follow a change before a shortfall is believed.
RESPONSE_SECONDS = 15.0
SAMPLE_MAX_AGE_SECONDS = 120.0
SOFT_DEFICIT_CONFIRM_SECONDS = 60.0
ROLLBACK_COOLDOWN_SECONDS = 20 * 60.0
MAX_TOLERATED_DEFICIT_W = 500.0
TOLERATED_STEP_RATIO = 0.75
# Real export means the rule is not holding, so the meter can be trusted again.
_EXPORT_VISIBLE_W = 100.0
# A trial at the highest rate can take a full battery just below the threshold.
# Leaving then would hand the car back mid-trial and start another once full.
SEARCH_SOC_MARGIN = 2.0
# Below a full battery the search needs at least this level, and charging that
# has stayed between these rates: enough to show the battery is not short, but
# too little for ordinary surplus control to have much left to give the car.
EARLY_START_SOC = 90.0
SLOW_CHARGE_MIN_W = 50.0
SLOW_CHARGE_MAX_W = 1000.0
SLOW_CHARGE_CONFIRM_SECONDS = 60.0
# Slow charging can also just mean little sun, so tries that find nothing are
# spaced further apart: the cooldown at most quadruples while charging, and an
# idle car is started after 1, 2, 4... hours until half a day has passed.
MAX_FRUITLESS_DOUBLINGS = 2
EARLY_START_RETRY_SECONDS = 3600.0
EARLY_START_FORGET_SECONDS = 12 * 3600.0
_GRID_BALANCED_W = 100.0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def early_start_soc(min_battery_soc: float) -> float:
    """Return the lowest level for a search, clear of the user's battery minimum."""
    return max(EARLY_START_SOC, min_battery_soc + SEARCH_SOC_MARGIN)


def slow_charge_hides_solar(status: Mapping[str, Any], early_soc: float | None) -> bool:
    """Return True when a nearly full battery's slow charging may hide solar."""
    grid_w, battery_w = _number(status.get("grid_power")), _number(status.get("battery_power"))
    soc, solar_w = _number(status.get("battery_soc")), _number(status.get("solar_power"))
    if early_soc is None or None in (grid_w, battery_w, soc, solar_w):
        return False
    return (
        status.get("tesla_export_blocked") is True
        and early_soc <= soc < BATTERY_FULL_RESERVE_BYPASS_SOC
        and abs(grid_w) <= _GRID_BALANCED_W
        and SLOW_CHARGE_MIN_W <= -battery_w <= SLOW_CHARGE_MAX_W
        and solar_w > SLOW_CHARGE_MIN_W
    )


def early_start_allowed(attempts: Mapping[str, float] | None, now: float) -> bool:
    """Return True when an idle car may be started again before the battery is full."""
    if not attempts:
        return True
    wait = EARLY_START_RETRY_SECONDS * 2 ** (attempts["count"] - 1)
    return now - attempts["at"] >= min(wait, EARLY_START_FORGET_SECONDS)


def record_failed_early_start(attempts: Mapping[str, float] | None, now: float) -> dict[str, float]:
    """Return the attempts to remember after an early start found no spare solar."""
    if not attempts or now - attempts["at"] >= EARLY_START_FORGET_SECONDS:
        return {"count": 1, "at": now}
    return {"count": attempts["count"] + 1, "at": now}


def never_export_rate(
    memory: MutableMapping[str, Any],
    status: Mapping[str, Any],
    *,
    current_amps: int,
    min_amps: int,
    max_amps: int,
    amp_watts: float,
    ev_power_kw: float | None,
    changed_at: datetime | None,
    now: datetime,
    early_soc: float | None = None,
    battery_keep_w: float = 0.0,
) -> int | None:
    """Return the rate to use, or None to leave ordinary surplus control in charge.

    While this returns a rate, that rate is also the ceiling: with the meter at
    0, ordinary surplus is only the car's own draw at a nominal voltage.

    ``memory`` belongs to the charging session. It holds the time of the last
    step back and of the first small, unconfirmed deficit, plus the search:
    ``ceiling`` is the rate that fell short, ``recovery_step`` the size of the
    next raise after a drop (0 once the search is over), ``target`` the last such
    raise and ``raise_from`` the rate before it. ``trial_from`` is the rate before
    a trial at the highest rate. The caller may delay or limit any raise.
    ``ev_power_kw`` is the car's measured draw, or None when it reports none.

    ``early_soc`` is the level from which a search may start before the battery
    is full, or None to wait until it is. ``battery_keep_w`` is the charging that
    ordinary control would leave to the battery. Below full, ``battery_floor_w``
    holds the charging to protect, and ``charge_lost`` the rate, charging and
    time of the last drop made only because charging fell. ``trial_base`` is the
    rate before the last such trial, ``trial_best`` the best rate covered since
    and ``fruitless`` how many in a row found nothing. A search begun at full keeps its own rules until it ends.
    """
    grid_w, battery_w = _number(status.get("grid_power")), _number(status.get("battery_power"))
    soc = _number(status.get("battery_soc"))
    if current_amps > memory.get("trial_from", math.inf):
        # The trial was applied. Start the cooldown now, so that losing the
        # readings before a shortfall shows cannot allow another one at once.
        memory.pop("trial_from")
        memory["stepped_back_at"] = now
    searching = "ceiling" in memory
    engaged = "battery_floor_w" in memory
    early = (
        early_soc is not None and soc is not None and soc < BATTERY_FULL_RESERVE_BYPASS_SOC
        and (engaged or not searching)
    )
    if early:
        soc_floor = early_soc - (SEARCH_SOC_MARGIN if engaged else 0.0)
    else:
        soc_floor = BATTERY_FULL_RESERVE_BYPASS_SOC - (SEARCH_SOC_MARGIN if searching else 0.0)
        for key in ("battery_floor_w", "charge_lost", "slow_at", "trial_base", "trial_best", "fruitless"):
            memory.pop(key, None)
    if (
        status.get("tesla_export_blocked") is not True
        or current_amps <= 0
        or amp_watts <= 0
        or grid_w is None or battery_w is None or soc is None
        or soc < soc_floor
        or grid_w < -_EXPORT_VISIBLE_W
    ):
        for key in ("deficit_at", "slow_at"):
            memory.pop(key, None)
        if soc is not None and soc < soc_floor:
            memory.pop("battery_floor_w", None)
        if searching and soc is not None and soc < soc_floor:
            # The trials used that much battery: wait before the next search.
            _end_search(memory)
            memory["stepped_back_at"] = now
        return None

    sampled_at = status.get("site_measured_at") or status.get("site_observed_at")
    if not isinstance(sampled_at, datetime) or sampled_at.tzinfo is None:
        return None
    if not -5 <= (now - sampled_at).total_seconds() <= SAMPLE_MAX_AGE_SECONDS:
        return None

    tolerated_w = min(MAX_TOLERATED_DEFICIT_W, amp_watts * TOLERATED_STEP_RATIO)
    covered = status.get("is_curtailed") is True
    charge_floor_w = 0.0
    slow = False
    if early:
        if -battery_w > SLOW_CHARGE_MAX_W:
            # The battery is visibly taking solar that ordinary control can use.
            memory.pop("slow_at", None)
            memory.pop("deficit_at", None)
            return None
        covered = slow_charge_hides_solar(status, soc_floor)
        if covered:
            slow_from, seen_at = memory.get("slow_at", (sampled_at, sampled_at))
            if (sampled_at - seen_at).total_seconds() > SAMPLE_MAX_AGE_SECONDS:
                slow_from = sampled_at  # Not watched in between, such as after a stop.
            memory["slow_at"] = (slow_from, sampled_at)
            slow = (sampled_at - slow_from).total_seconds() >= SLOW_CHARGE_CONFIRM_SECONDS
        else:
            memory.pop("slow_at", None)
        if not engaged and not slow:
            return None
        # Some charging must always remain: a battery below full that takes
        # nothing means the solar has run out.
        smallest_floor_w = tolerated_w + SLOW_CHARGE_MIN_W
        charge_floor_w = (
            max(memory.get("battery_floor_w", 0.0), smallest_floor_w) if engaged else 0.0
        )
    hold = min(current_amps, max_amps)
    if (
        changed_at is not None
        and (sampled_at - changed_at).total_seconds() < RESPONSE_SECONDS
    ):
        # This reading cannot show what the last change did yet.
        return hold if current_amps >= min_amps else None
    settled = changed_at is None or (now - changed_at).total_seconds() >= SETTLE_SECONDS

    if early and settled and "charge_lost" in memory:
        lost_rate, lost_charge_w, lost_at = memory.pop("charge_lost")
        if (
            covered
            and (now - lost_at).total_seconds() <= SETTLE_SECONDS + SAMPLE_MAX_AGE_SECONDS
            and min_amps <= current_amps < lost_rate
            and -battery_w < lost_charge_w + 0.5 * amp_watts
        ):
            # Slowing the car did not give the battery more, so the battery is
            # limiting itself as it fills. Protect only what it still takes.
            memory["battery_floor_w"] = -battery_w
            memory.pop("deficit_at", None)
            return min(lost_rate, max_amps)

    deficit_w = max(0.0, grid_w) + max(0.0, battery_w + charge_floor_w)
    if current_amps <= min_amps and (not covered or (early and deficit_w > tolerated_w)):
        # There is no step left to take back. The ordinary stop delay decides
        # whether to stop, and holding here would keep restarting it.
        memory.pop("deficit_at", None)
        if deficit_w > tolerated_w:
            memory["stepped_back_at"] = now
            if settled:
                # Even the minimum is too much, so there is nothing to recover.
                _end_search(memory)
        return None
    if deficit_w > tolerated_w:
        if early and covered and not settled:
            # The battery is still charging, so there is time to see whether it
            # takes back what the last drop freed before dropping again.
            return hold
        if deficit_w < amp_watts:
            # Less than one amp can be balancing noise. Two readings a minute
            # apart must agree before it costs the car a step.
            if not settled:
                return hold
            first_at = memory.setdefault("deficit_at", sampled_at)
            if (sampled_at - first_at).total_seconds() < SOFT_DEFICIT_CONFIRM_SECONDS:
                return hold
        memory.pop("deficit_at", None)
        if covered and early:
            memory["charge_lost"] = (current_amps, -battery_w, now)
        memory["stepped_back_at"] = now
        if "recovery_step" not in memory:
            memory["recovery_step"] = 1
            memory["ceiling"] = current_amps
        elif current_amps > memory.get("raise_from", math.inf):
            # A recovery step fell short, even if a limit applied only part of it.
            memory["recovery_step"] = 0
        memory.pop("target", None)
        memory.pop("raise_from", None)
        step = max(1, math.ceil((deficit_w - tolerated_w) / amp_watts))
        return min(max(current_amps - step, min_amps), max_amps)
    memory.pop("deficit_at", None)
    if settled and "trial_base" in memory:
        memory["trial_best"] = max(current_amps, memory.get("trial_best", 0))

    stepped_back_at = memory.get("stepped_back_at")
    cooled_down = (
        stepped_back_at is None
        or (now - stepped_back_at).total_seconds() >= ROLLBACK_COOLDOWN_SECONDS
    )
    can_raise = (
        settled
        and covered
        # A car drawing well below its limit is limiting itself, so a higher
        # limit would show nothing.
        and ev_power_kw is not None
        and ev_power_kw * 1000 >= (0.8 * current_amps - 0.5) * amp_watts
    )
    if current_amps < min_amps:
        # The stop delay had cut the car below its minimum: resume the minimum.
        return min(min_amps, max_amps) if can_raise and cooled_down else None
    if not can_raise or current_amps >= max_amps:
        return hold
    if cooled_down:
        if early:
            if not slow:
                return hold
            # A trial that was asked for but not applied yet is simply asked for again.
            waiting = "trial_from" in memory
            best = memory.get("trial_best", 0)
            if "trial_base" in memory and not waiting:
                found = best > memory.pop("trial_base") + 1
                memory["fruitless"] = 0 if found else memory.get("fruitless", 0) + 1
            if current_amps < best - 1:
                # A cloud has since lowered the car, so there is more to find.
                memory["fruitless"] = 0
            waits = 2 ** min(memory.get("fruitless", 0), MAX_FRUITLESS_DOUBLINGS)
            if (
                stepped_back_at is not None
                and not waiting
                and (now - stepped_back_at).total_seconds() < ROLLBACK_COOLDOWN_SECONDS * waits
            ):
                return hold
            memory["trial_base"] = memory["trial_best"] = current_amps
            memory["battery_floor_w"] = min(battery_keep_w, -battery_w)
        memory.pop("recovery_step", None)
        memory.pop("target", None)
        memory.pop("raise_from", None)
        memory["trial_from"] = current_amps
        memory["ceiling"] = max_amps + 1
        return max_amps
    # No recovery step yet means a trial was limited or interrupted without a
    # shortfall, so the same careful steps apply.
    step = memory.get("recovery_step", 1)
    if step and current_amps >= memory.get("target", math.inf):
        step *= 2  # The last step was applied and solar covered it.
    target = min(current_amps + step, memory.get("ceiling", 0) - 1, max_amps)
    if target <= current_amps:
        return hold
    memory["recovery_step"] = step
    memory["target"] = target
    memory["raise_from"] = current_amps
    return target


def _end_search(memory: MutableMapping[str, Any]) -> None:
    """Allow no further raise until the cooldown has passed."""
    for key in ("ceiling", "target", "raise_from", "trial_from"):
        memory.pop(key, None)
    memory["recovery_step"] = 0
