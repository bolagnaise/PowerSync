"""Solplanet custom-schedule slot geometry, free of Home Assistant imports."""

from __future__ import annotations

from datetime import datetime, timedelta

MAX_SLOT_HOURS = 4


def solplanet_slot_end(now: datetime) -> datetime:
    """When the longest schedule slot startable at ``now`` ends (local time).

    Mirrors the controller: a slot starts at the last half-hour boundary
    (23:00 after 23:30), holds at most MAX_SLOT_HOURS and ends by midnight.
    """
    start = now.replace(
        minute=0 if now.hour == 23 or now.minute < 30 else 30,
        second=0,
        microsecond=0,
    )
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    fit_hours = min(MAX_SLOT_HOURS, int((midnight - start).total_seconds()) // 3600)
    return start + timedelta(hours=fit_hours)
