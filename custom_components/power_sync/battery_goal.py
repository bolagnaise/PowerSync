"""Battery goal: one three-way choice stored as two mutually exclusive flags.

Standard is the optimizer's default objective (both flags off). Profit Max and
Cost Neutral each change that objective; Cost Neutral wins if both are set.
"""

from __future__ import annotations

from typing import Any

from .const import (
    BATTERY_GOAL_COST_NEUTRAL,
    BATTERY_GOAL_OPTIONS,
    BATTERY_GOAL_PROFIT_MAX,
    BATTERY_GOAL_STANDARD,
    CONF_BATTERY_GOAL,
    CONF_COST_NEUTRAL_ENABLED,
    CONF_PROFIT_MAX_ENABLED,
)


def battery_goal_from_flags(profit_max: Any, cost_neutral: Any) -> str:
    """Return the form goal for the stored flags (Cost Neutral wins)."""
    if cost_neutral:
        return BATTERY_GOAL_COST_NEUTRAL
    if profit_max:
        return BATTERY_GOAL_PROFIT_MAX
    return BATTERY_GOAL_STANDARD


def battery_goal_flags(user_input: dict[str, Any]) -> tuple[bool, bool]:
    """Return (profit_max, cost_neutral) for submitted form input.

    The Battery goal select wins. Legacy boolean input (older clients and
    stored form snapshots) keeps working, with Cost Neutral taking precedence.
    """
    goal = user_input.get(CONF_BATTERY_GOAL)
    if goal in BATTERY_GOAL_OPTIONS:
        return (
            goal == BATTERY_GOAL_PROFIT_MAX,
            goal == BATTERY_GOAL_COST_NEUTRAL,
        )
    cost_neutral = bool(user_input.get(CONF_COST_NEUTRAL_ENABLED, False))
    profit_max = bool(user_input.get(CONF_PROFIT_MAX_ENABLED, False))
    return profit_max and not cost_neutral, cost_neutral
