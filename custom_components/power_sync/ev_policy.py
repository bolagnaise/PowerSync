"""Shared EV dashboard charging policy helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


EV_POLICY_SOLAR_ONLY = "solar_only"
EV_POLICY_LIMITED_GRID_SOLAR = "limited_grid_solar"
EV_POLICY_FULL_GRID_SOLAR = "full_grid_solar"
VALID_EV_CHARGING_POLICIES = (
    EV_POLICY_SOLAR_ONLY,
    EV_POLICY_LIMITED_GRID_SOLAR,
    EV_POLICY_FULL_GRID_SOLAR,
)
EV_POLICY_DURATION_MIN = 1
EV_POLICY_DURATION_MAX = 1440


@dataclass(frozen=True)
class EVPolicyAction:
    """Resolved backend action for a dashboard EV charging policy."""

    action_type: str
    params: dict[str, Any]
    label: str


def validate_ev_policy_duration(value: Any) -> int:
    """Validate and normalize dashboard EV charge duration."""
    try:
        duration = int(value)
    except (TypeError, ValueError):
        raise ValueError("Invalid duration_minutes value") from None

    if not EV_POLICY_DURATION_MIN <= duration <= EV_POLICY_DURATION_MAX:
        raise ValueError("duration_minutes must be 1-1440")
    return duration


def validate_ev_charging_policy(value: Any) -> str:
    """Validate and normalize a dashboard EV charging source policy."""
    policy = str(value or "").strip()
    if policy not in VALID_EV_CHARGING_POLICIES:
        valid = ", ".join(VALID_EV_CHARGING_POLICIES)
        raise ValueError(f"policy must be one of: {valid}")
    return policy


def validate_preserve_home_battery(value: Any) -> bool:
    """Validate the optional "Keep home battery for the house" flag."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ValueError("preserve_home_battery must be true or false")


def build_ev_policy_action(
    policy_value: Any,
    duration_value: Any,
    preserve_value: Any = None,
) -> EVPolicyAction:
    """Map a dashboard source policy to the existing EV action layer.

    ``preserve_value`` keeps the home battery for the house while the session
    runs. Solar Only already charges from spare solar alone, so it only
    applies to the grid policies.
    """
    policy = validate_ev_charging_policy(policy_value)
    duration_minutes = validate_ev_policy_duration(duration_value)
    preserve = validate_preserve_home_battery(preserve_value)
    common_params: dict[str, Any] = {
        "duration_minutes": duration_minutes,
        "quick_control": True,
        "source_mode": policy,
    }
    if preserve and policy != EV_POLICY_SOLAR_ONLY:
        common_params["preserve_home_battery"] = True

    if policy == EV_POLICY_SOLAR_ONLY:
        return EVPolicyAction(
            action_type="start_ev_charging_dynamic",
            params={
                **common_params,
                "dynamic_mode": "solar_surplus",
                "owner_mode": "manual_solar_surplus",
                "notify_on_start": False,
            },
            label="Solar-only EV charging request accepted",
        )

    if policy == EV_POLICY_LIMITED_GRID_SOLAR:
        return EVPolicyAction(
            action_type="start_ev_charging_dynamic",
            params={
                **common_params,
                "dynamic_mode": "battery_target",
                "owner_mode": "manual_limited_grid_solar",
                "notify_on_start": False,
            },
            label="Limited grid + solar EV charging request accepted",
        )

    return EVPolicyAction(
        action_type="start_ev_charging",
        params={
            **common_params,
            "source_mode": "grid_allowed",
            "source_policy": EV_POLICY_FULL_GRID_SOLAR,
        },
        label="Full grid + solar EV charging started",
    )
