"""Decide when Tesla's grid export rule 'never' must be sent again.

Tesla can keep reporting ``never`` while a Powerwall 3 has stopped enforcing
it. Read-back alone is therefore not proof of curtailment: measured export is
evidence that the gateway needs the command again.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

PERIODIC_REAPPLY_SECONDS = 900
# One re-send per five-minute check, even when the scheduled and WebSocket
# checks run back to back.
EXPORT_REAPPLY_SECONDS = 240
# Export that survives repeated re-sends (for example separate AC solar) is not
# something this command can stop, so fall back to the periodic cadence.
MAX_EXPORT_REAPPLIES = 2

LAST_REAPPLY_KEY = "_last_curtailment_reapply"
EXPORT_OBSERVED_KEY = "_tesla_dc_export_observed"
EXPORT_REAPPLY_COUNT_KEY = "_tesla_dc_export_reapply_count"


def record_export_observation(
    entry_data: MutableMapping[str, Any], exporting: bool
) -> None:
    """Record whether the latest live status measured site export."""
    entry_data[EXPORT_OBSERVED_KEY] = exporting


def never_reapply_reason(
    entry_data: MutableMapping[str, Any], now: float
) -> str | None:
    """Return why an already reported 'never' must be re-sent, if it must."""
    last = entry_data.get(LAST_REAPPLY_KEY)
    if now - (last or 0) >= PERIODIC_REAPPLY_SECONDS:
        return f"periodic enforcement, {PERIODIC_REAPPLY_SECONDS}s since last apply"
    if (
        entry_data.get(EXPORT_OBSERVED_KEY) is True
        and entry_data.get(EXPORT_REAPPLY_COUNT_KEY, 0) < MAX_EXPORT_REAPPLIES
        and (last is None or now - last >= EXPORT_REAPPLY_SECONDS)
    ):
        return "site still exporting while Tesla reports 'never'"
    return None


def record_never_applied(entry_data: MutableMapping[str, Any], now: float) -> None:
    """Record an accepted 'never' command and bound export-driven re-sends."""
    entry_data[LAST_REAPPLY_KEY] = now
    if entry_data.get(EXPORT_OBSERVED_KEY) is True:
        entry_data[EXPORT_REAPPLY_COUNT_KEY] = (
            entry_data.get(EXPORT_REAPPLY_COUNT_KEY, 0) + 1
        )
    else:
        entry_data.pop(EXPORT_REAPPLY_COUNT_KEY, None)
