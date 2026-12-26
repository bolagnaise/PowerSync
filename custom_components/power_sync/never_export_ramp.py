"""Raise an EV's rate in small steps while a Tesla export rule hides solar.

With the export rule at ``never`` the inverter follows the site load, so the
meter stays at 0 and never shows spare solar. The only way to find it is to
draw a little more and watch: raise by one amp, wait for a reading taken after
the change, and step back when the grid or the home battery supplies the car.

This follows PowerSync Cloud's ``computeExportCurtailedSurplusAmps`` policy and
keeps its timing and tolerances. It is stricter in one way: a step up also
needs the inferred clamp (``is_curtailed``), which allows no real grid import
or battery discharge. It only chooses a rate; the caller applies every limit.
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
    step back and of the first reading of a small, unconfirmed deficit.
    ``ev_power_kw`` is the car's measured draw, or None when it reports none.
    """
    grid_w, battery_w = _number(status.get("grid_power")), _number(status.get("battery_power"))
    soc = _number(status.get("battery_soc"))
    if (
        status.get("tesla_export_blocked") is not True
        or current_amps <= 0
        or amp_watts <= 0
        or grid_w is None or battery_w is None or soc is None
        or soc < BATTERY_FULL_RESERVE_BYPASS_SOC
        or grid_w < -_EXPORT_VISIBLE_W
    ):
        memory.pop("deficit_at", None)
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
        step = max(1, math.ceil((deficit_w - tolerated_w) / amp_watts))
        return min(max(current_amps - step, min_amps), max_amps)
    memory.pop("deficit_at", None)

    stepped_back_at = memory.get("stepped_back_at")
    can_step_up = (
        settled
        and covered
        and (
            stepped_back_at is None
            or (now - stepped_back_at).total_seconds() >= ROLLBACK_COOLDOWN_SECONDS
        )
        # A car drawing well below its limit is limiting itself, so a higher
        # limit would show nothing.
        and ev_power_kw is not None
        and ev_power_kw * 1000 >= (0.8 * current_amps - 0.5) * amp_watts
    )
    if current_amps < min_amps:
        # The stop delay had cut the car below its minimum: resume the minimum.
        return min(min_amps, max_amps) if can_step_up else None
    return min(current_amps + 1, max_amps) if can_step_up else hold
