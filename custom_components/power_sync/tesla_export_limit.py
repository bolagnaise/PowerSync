"""Infer when a Tesla gateway is clamping solar at its site export limit.

Tesla publishes no curtailment flag or curtailment reason, locally (TEDAPI
v1r) or in the cloud. When grid export reaches the native site-meter export
limit (``site_info.min_site_meter_power_ac``), the gateway throttles PV and
reports nothing. This module infers the clamp from power flows instead:

* the gateway's configured export limit is known;
* the site is grid-connected;
* export is at the limit (for a zero-export site, the grid sits near 0);
* an export rule of ``never`` blocks export whatever the configured limit is,
  so the grid sitting near 0 is then the evidence instead;
* the Powerwall is full and not discharging, so it cannot absorb more;
* solar is producing.

The result is evidence that solar is being withheld, never a measurement of
how much. Callers that act on it (the Solar Surplus minimum-amp probe) still
verify the outcome from fresh telemetry.
"""
from __future__ import annotations

import math
from typing import Any

from .solar_surplus_config import BATTERY_FULL_RESERVE_BYPASS_SOC

# Gateway limits at or above this are "unlimited" sentinels, not real caps.
_UNLIMITED_KW = 1e6
# Export within this much of the limit counts as at the limit. The floor
# matches the Solar Surplus grid import tolerance used for zero-export sites.
_MIN_TOLERANCE_KW = 0.1
_RELATIVE_TOLERANCE = 0.05
_MIN_SOLAR_KW = 0.1
# Positive battery power is discharge. A full Powerwall idles near zero.
_MAX_BATTERY_DISCHARGE_KW = 0.05


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def native_export_limit_kw(snapshot: Any) -> float | None:
    """Return the gateway's site export limit in kW, or None when unknown.

    Reads ``min_site_meter_power_ac`` (signed, negative for export) from the
    config.json that the local client fetched alongside this snapshot. A
    missing, malformed, wrong-signed or unlimited value is unknown, never 0.
    """
    raw = getattr(snapshot, "raw", None)
    config = raw.get("config") if isinstance(raw, dict) else None
    info = config.get("site_info") if isinstance(config, dict) else None
    if not isinstance(info, dict):
        return None
    value = _finite(info.get("min_site_meter_power_ac"))
    if value is None or value > 0:
        return None
    limit_kw = abs(value)
    if limit_kw >= _UNLIMITED_KW:
        return None
    return round(limit_kw, 3)


def powerwall_limit_covers(
    coordinator: Any, configured_kw: float | None
) -> float | None:
    """Return the Powerwall's own export limit if it covers the setting.

    None means no such limit was found, so the user may need to confirm that
    their network or inverter enforces the configured value instead.
    """
    read_limit = getattr(coordinator, "_powerwall_gateway_export_limit_kw", None)
    gateway_kw = read_limit() if callable(read_limit) else None
    if gateway_kw is None or (
        configured_kw is not None and gateway_kw > configured_kw + 0.001
    ):
        return None
    return gateway_kw


def export_limit_confirmation_settings(entry: Any, coordinator: Any) -> dict[str, Any]:
    """Return the export limit confirmation for settings clients.

    Empty for anything but a Powerwall. The saved value is always reported, so
    a client can confirm a save; ``powerwall_export_limit_kw`` tells it when the
    Powerwall's own limit already does the job.
    """
    from .const import (
        BATTERY_SYSTEM_TESLA,
        CONF_BATTERY_SYSTEM,
        CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED,
        CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
    )

    if entry is None:
        return {}
    saved = {**entry.data, **entry.options}
    if saved.get(CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA) != BATTERY_SYSTEM_TESLA:
        return {}
    limit_w = saved.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
    return {
        "export_limit_enforced": saved.get(CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED)
        is True,
        "powerwall_export_limit_kw": powerwall_limit_covers(
            coordinator, None if limit_w is None else float(limit_w) / 1000.0
        ),
    }


def export_limit_clamped(
    *,
    limit_kw: float | None,
    grid_kw: Any,
    battery_kw: Any,
    solar_kw: Any,
    soc_pct: Any,
    grid_connected: bool | None,
    export_blocked: bool = False,
) -> bool:
    """Return True when the export limit or rule is withholding solar.

    ``export_blocked`` means the export rule is ``never``. The rule can be out
    of date, so it counts only while the meter shows no real export.
    """
    limit_kw = 0.0 if export_blocked else _finite(limit_kw)
    grid_kw, battery_kw = _finite(grid_kw), _finite(battery_kw)
    solar_kw, soc_pct = _finite(solar_kw), _finite(soc_pct)
    if None in (limit_kw, grid_kw, battery_kw, solar_kw, soc_pct):
        return False
    if grid_connected is not True or limit_kw < 0:
        return False
    if solar_kw <= _MIN_SOLAR_KW:
        return False
    if battery_kw > _MAX_BATTERY_DISCHARGE_KW:
        return False
    if soc_pct < BATTERY_FULL_RESERVE_BYPASS_SOC:
        return False
    tolerance_kw = max(_MIN_TOLERANCE_KW, limit_kw * _RELATIVE_TOLERANCE)
    export_kw = -grid_kw  # grid_kw is positive for import
    if export_blocked and export_kw > tolerance_kw:
        return False
    return export_kw >= limit_kw - tolerance_kw


def export_limit_fields(
    snapshot: Any,
    *,
    grid_kw: Any,
    battery_kw: Any,
    solar_kw: Any,
    soc_pct: Any,
    grid_connected: bool | None,
    export_rule: str | None = None,
) -> dict[str, Any]:
    """Coordinator fields for the native export limit and the inferred clamp.

    Uses Tesla-specific keys rather than ``export_limit_kw``: that key is the
    optimizer's planning cap for other brands, and PowerSync's own force
    discharge temporarily rewrites the gateway limit.

    ``export_rule`` is the rule PowerSync's curtailment holds, when it manages
    one. Either that or the gateway's own rule being ``never`` blocks export.
    """
    limit_kw = native_export_limit_kw(snapshot) if snapshot is not None else None
    export_blocked = "never" in (
        export_rule, getattr(snapshot, "grid_export_rule", None),
    )
    clamped = export_limit_clamped(
        limit_kw=limit_kw,
        grid_kw=grid_kw,
        battery_kw=battery_kw,
        solar_kw=solar_kw,
        soc_pct=soc_pct,
        grid_connected=grid_connected,
        export_blocked=export_blocked,
    )
    return {
        "native_export_limit_kw": limit_kw,
        "export_limit_clamped": clamped,
        # The rule alone, so it stays known while the battery briefly discharges.
        "tesla_export_blocked": export_blocked and grid_connected is True,
        # Lets the Solar Surplus minimum-amp probe reveal the withheld solar.
        "is_curtailed": clamped,
    }
