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


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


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
    """
    grid_w, battery_w = _number(status.get("grid_power")), _number(status.get("battery_power"))
    soc = _number(status.get("battery_soc"))
    if current_amps > memory.get("trial_from", math.inf):
        # The trial was applied. Start the cooldown now, so that losing the
        # readings before a shortfall shows cannot allow another one at once.
        memory.pop("trial_from")
        memory["stepped_back_at"] = now
    searching = "ceiling" in memory
    soc_floor = BATTERY_FULL_RESERVE_BYPASS_SOC - (SEARCH_SOC_MARGIN if searching else 0.0)
    if (
        status.get("tesla_export_blocked") is not True
        or current_amps <= 0
        or amp_watts <= 0
        or grid_w is None or battery_w is None or soc is None
        or soc < soc_floor
        or grid_w < -_EXPORT_VISIBLE_W
    ):
        memory.pop("deficit_at", None)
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

    covered = status.get("is_curtailed") is True
    hold = min(current_amps, max_amps)
    if (
        changed_at is not None
        and (sampled_at - changed_at).total_seconds() < RESPONSE_SECONDS
    ):
        # This reading cannot show what the last change did yet.
        return hold if current_amps >= min_amps else None
    settled = changed_at is None or (now - changed_at).total_seconds() >= SETTLE_SECONDS

    deficit_w = max(0.0, grid_w) + max(0.0, battery_w)
    tolerated_w = min(MAX_TOLERATED_DEFICIT_W, amp_watts * TOLERATED_STEP_RATIO)
    if current_amps <= min_amps and not covered:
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
        if deficit_w < amp_watts:
            # Less than one amp can be balancing noise. Two readings a minute
            # apart must agree before it costs the car a step.
            if not settled:
                return hold
            first_at = memory.setdefault("deficit_at", sampled_at)
            if (sampled_at - first_at).total_seconds() < SOFT_DEFICIT_CONFIRM_SECONDS:
                return hold
        memory.pop("deficit_at", None)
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
