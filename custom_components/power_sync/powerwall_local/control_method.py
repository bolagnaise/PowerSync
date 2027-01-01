"""Tesla control preference and conservative actuator selection.

A preference applies to Max and optimiser actions. Explicit numeric requests
retain their local watt target. No preference overrides control admission.
"""
from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

CONF_CONTROL_METHOD = "tesla_control_method"
METHODS = ("tariff", "local", "auto")
LABELS = {"tariff": "Tariff", "local": "Local V1R", "auto": "Automatic"}
DEFAULT_METHOD = "tariff"
LOCAL_MAX_W = 10000
LOCAL_EXPORT_MIN_SOC_PERCENT = 20
# After the gateway fails during a local action, Automatic stays on Tariff for
# this long (each new failure restarts it) instead of returning to Local V1R as
# soon as one read succeeds. A tariff episode then keeps its route until it ends.
GATEWAY_FAULT_TARIFF_SECONDS = 3600
GATEWAY_FAULT_KEY = "powerwall_local_gateway_fault_until"
# Explicit Local V1R never falls back to Tariff. After a gateway fault the
# optimiser waits this long before it sends the gateway another local command.
LOCAL_FAULT_RETRY_SECONDS = 900
GATEWAY_FAULT_AT_KEY = "powerwall_local_gateway_fault_at"
# A gateway that refuses local battery commands as not permitted (firmware
# 27.2.0: "operation 1770 not granted") will refuse the next one too. Hold
# local commands until the gateway firmware changes, since only a firmware
# update can restore permission. When the firmware version is unknown, hold
# for a day and then try again.
LOCAL_REFUSED_SECONDS = 86400
LOCAL_REFUSED_UNTIL_KEY = "powerwall_local_dispatch_refused_until"
LOCAL_REFUSED_FIRMWARE_KEY = "powerwall_local_dispatch_refused_firmware"
# One poll can pair a new battery reading with an old grid reading. That is no
# evidence about the route, so Automatic keeps the route from the last reading
# that added up. Two plan slots, so one bad reading per slot cannot flip it.
ROUTE_MEMORY_SECONDS = 600
ROUTE_MEMORY_KEY = "powerwall_auto_route_memory"


class ControlTargetKind(str, Enum):
    """Physical quantity requested, independent of the control preference."""

    NATIVE_MAX = "native_max"
    BATTERY_WATTS = "battery_watts"
    GRID_EXPORT_WATTS = "grid_export_watts"
    SITE_IMPORT_WATTS = "site_import_watts"


@dataclass(frozen=True)
class ControlRoutePlan:
    route: str
    target_kind: ControlTargetKind


POLICY_DENIAL_REASONS = frozenset({
    "native_max_call_unavailable", "native_max_explicit_target_requires_local_control",
    "native_max_runtime_stale", "native_max_startup_pending",
    "native_max_dispatch_stopping", "native_max_control_method_changing",
    "native_max_local_recovery_pending", "native_max_settings_unresolved",
    "native_max_local_settings_suspended", "native_max_restart_restore_pending",
    "native_max_restore_pending", "native_max_max_backup_active",
    "native_max_monitoring_mode", "native_max_demand_charge_protection",
    "native_max_network_export_guard_active", "native_max_local_control_unconfigured",
    "native_max_license_denied", "native_max_policy_evidence_unavailable",
    "native_max_control_policy_denied",
})


@dataclass(frozen=True)
class ControlPolicyResult:
    """An admission decision, never an implicit truthy permission.

    Provider adapters validate the fields before accepting the result. A
    denial reason is selected from code-owned names to keep device-provided
    strings, credentials and identity values out of support diagnostics.
    """

    allowed: bool
    reason: str | None = None

    def __bool__(self):
        return self.allowed is True and self.reason is None


def control_policy_result(value: object) -> ControlPolicyResult:
    """Accept exact legacy booleans or a valid structured policy decision."""
    if value is True:
        return ControlPolicyResult(True)
    if isinstance(value, ControlPolicyResult) and type(value.allowed) is bool:
        if value.allowed and value.reason is None:
            return value
        if (not value.allowed and type(value.reason) is str
                and value.reason in POLICY_DENIAL_REASONS):
            return value
    return ControlPolicyResult(False, "native_max_control_policy_denied")


def native_control_policy(runtime: Mapping, *, call_present: bool, optimizer_call: bool,
                          targetless: bool, generation_current: bool,
                          monitoring_blocked: bool, demand_charge_protected: bool,
                          local_configured: bool, license_allowed: bool,
                          direction: str) -> ControlPolicyResult:
    """Explain current runtime admission without accessing HA or a device.

    Inputs are current synchronous checks, not saved authority. Restoration
    and signed-settings incidents remain blockers even after a supervised
    cloud handoff: that handoff does not restore local signed-write safety.
    """
    def denied(reason):
        return ControlPolicyResult(False, reason)

    decisions = (call_present, optimizer_call, targetless, generation_current,
                 monitoring_blocked, demand_charge_protected, local_configured,
                 license_allowed)
    if (not isinstance(runtime, Mapping) or direction not in ("charge", "discharge")
            or any(type(value) is not bool for value in decisions)):
        return denied("native_max_policy_evidence_unavailable")
    if not call_present:
        return denied("native_max_call_unavailable")
    if optimizer_call and not targetless:
        return denied("native_max_explicit_target_requires_local_control")
    if not generation_current:
        return denied("native_max_runtime_stale")
    for key, reason in (
        ("native_max_startup_pending", "native_max_startup_pending"),
        ("powerwall_local_dispatch_stopping", "native_max_dispatch_stopping"),
        ("tesla_control_method_changing", "native_max_control_method_changing"),
        ("powerwall_local_recovery_pending", "native_max_local_recovery_pending"),
    ):
        if runtime.get(key):
            return denied(reason)
    pending = runtime.get("powerwall_settings_pending") or runtime.get("tesla_settings_pending")
    if pending:
        return denied("native_max_local_settings_suspended" if isinstance(pending, Mapping)
                      and pending.get("resume_cloud") is True else "native_max_settings_unresolved")
    for key, reason in (
        ("optimizer_force_restart_restore_pending", "native_max_restart_restore_pending"),
        ("pending_tesla_restore", "native_max_restore_pending"),
        ("max_backup_end_ts", "native_max_max_backup_active"),
    ):
        if runtime.get(key):
            return denied(reason)
    if monitoring_blocked:
        return denied("native_max_monitoring_mode")
    if direction == "charge" and demand_charge_protected:
        return denied("native_max_demand_charge_protection")
    guard = runtime.get("network_export_guard")
    if direction == "discharge" and guard is not None:
        mode = getattr(getattr(getattr(guard, "manager", None), "snapshot", None), "mode", None)
        if not isinstance(mode, str):
            return denied("native_max_policy_evidence_unavailable")
        if mode != "off":
            return denied("native_max_network_export_guard_active")
    if not local_configured:
        return denied("native_max_local_control_unconfigured")
    if not license_allowed:
        return denied("native_max_license_denied")
    return ControlPolicyResult(True)


def control_method(config):
    value = config.get(CONF_CONTROL_METHOD)
    return value if value in METHODS else DEFAULT_METHOD


def validate_method(value):
    if not isinstance(value, str) or value not in METHODS:
        raise ValueError("Choose tariff, local or auto")
    return value


def flows_unbalanced(snapshot):
    """True for a connected site whose finite power readings do not add up."""
    flows = [getattr(snapshot, key, None) for key in ("load_w", "solar_w", "battery_w", "grid_w")]
    if (getattr(snapshot, "grid_status", None) != "SystemGridConnected"
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in flows)
            or flows[0] < 0):
        return False
    load, solar, battery, grid = flows
    return abs(grid + battery + solar - load) > max(250, .05 * max(abs(grid), abs(battery), load))


def _hold_route_through_unbalanced_reading(runtime, config, direction, snapshot, limit_w, route):
    """Keep the last balanced reading's route while a reading does not add up."""
    now = time.monotonic()
    # Callers can pass different limits; each keeps its own decision.
    key = (direction, limit_w, *(config.get(name) for name in (
        f"optimization_max_{direction}_w", "optimization_max_grid_import_w",
        "optimization_max_grid_export_w")))
    memory = runtime.get(ROUTE_MEMORY_KEY) or {}
    if flows_unbalanced(snapshot):
        held, at = memory.get(key, (None, None))
        return held if held is not None and 0 <= now - at <= ROUTE_MEMORY_SECONDS else route
    runtime[ROUTE_MEMORY_KEY] = {
        **{old: value for old, value in memory.items() if now - value[1] <= ROUTE_MEMORY_SECONDS},
        key: (route, now)}
    return route


def select_route(config, direction, snapshot=None, *, local_available=False, local_limit_w=None):
    """Select a pre-plan actuator; unknown Auto evidence uses tariff control."""
    method = control_method(config)
    if method != "auto":
        return method
    if not local_available or snapshot is None:
        return "tariff"
    try:
        from .battery_dispatch import site_grid_limits_w
        imported, exported = site_grid_limits_w(snapshot)
        load, solar, battery, grid = (getattr(snapshot, key) for key in
                                       ("load_w", "solar_w", "battery_w", "grid_w"))
        maximum = config.get(f"optimization_max_{direction}_w", 5000)
        values = (load, solar, battery, grid, maximum)
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
            return "tariff"
        if (snapshot.grid_status != "SystemGridConnected" or load < 0 or maximum <= 0
                or flows_unbalanced(snapshot)):
            return "tariff"
        ceiling = LOCAL_MAX_W
        if type(local_limit_w) in (int, float) and math.isfinite(local_limit_w) and local_limit_w > 0:
            ceiling = min(ceiling, local_limit_w)
        # A site can be restricted by the timed inverter envelope even when
        # the battery component alone is below its limit.
        if abs(solar) > ceiling:
            return "tariff"
        if direction == "discharge":
            configured = config.get("optimization_max_grid_export_w")
            bound = min(exported if exported is not None else math.inf,
                        configured if configured is not None else math.inf)
            if (exported is not None and 0 < exported == bound
                    and bound + load - solar > maximum):
                # A planned local export is held to the planning battery rate,
                # so home load would come out of the export. Tesla's full-rate
                # tariff exports to the gateway's own site limit, as Tariff
                # control does. A software-only cap still needs local watts.
                return "tariff"
            required = min(maximum, max(0, bound + load - solar))
            inverter_flow = min(bound + load, maximum + max(0, solar))
        elif direction == "charge":
            configured = config.get("optimization_max_grid_import_w")
            bound = min(imported if imported is not None else math.inf,
                        # A saved 0 W means no grid import; only blank is unset.
                        configured if configured is not None else math.inf)
            required = min(maximum, max(0, bound - load + solar))
            inverter_flow = required
        else:
            raise ValueError("Unknown battery direction")
        return "local" if 0 < required <= ceiling and inverter_flow <= ceiling else "tariff"
    except (ValueError, TypeError, AttributeError):
        return "tariff"


def optimizer_low_soc_export(runtime):
    """Use the newest fresh, normalized usable SOC for the route exception."""
    coordinator = runtime.get("powerwall_local", {}).get("coordinator")
    at = getattr(coordinator, "last_success_monotonic", None)
    observed = getattr(getattr(coordinator, "data", None), "observed_monotonic", None)
    if type(at) in (int, float) and type(observed) in (int, float) and math.isfinite(observed):
        at = min(at, observed)
    fresh = type(at) in (int, float) and 0 <= time.monotonic() - at <= 90
    # A renewal can observe the boundary before the regular poll publishes it.
    observation = runtime.get("powerwall_optimizer_export_observation", {})
    renewal_at = observation.get("at")
    if (type(renewal_at) in (int, float) and 0 <= time.monotonic() - renewal_at <= 90
            and (not fresh or renewal_at > at)):
        soc = observation.get("soc")
    else:
        soc = getattr(getattr(coordinator, "data", None), "soc", None) if fresh else None
    return (type(soc) in (int, float) and math.isfinite(soc)
            and 0 <= soc <= LOCAL_EXPORT_MIN_SOC_PERCENT)


def gateway_firmware(runtime):
    """Gateway firmware version from the local Common API diagnostics, or None."""
    local = runtime.get("powerwall_local") if isinstance(runtime, dict) else None
    coordinator = local.get("coordinator") if isinstance(local, dict) else None
    diagnostics = getattr(coordinator, "_v1r_diagnostics", None)
    info = diagnostics.get("system_info") if isinstance(diagnostics, dict) else None
    version = info.get("firmware_version") if isinstance(info, dict) else None
    if not isinstance(version, str):
        return None
    return version.strip() or None


def record_gateway_fault(runtime, now=None, *, refused=False):
    """Hold Automatic on Tariff after the gateway failed during a local action.

    ``refused``: the gateway refused the command as not permitted, so local
    control is held until the gateway firmware changes (see
    ``local_refusal_active``).
    """
    now = time.monotonic() if now is None else now
    runtime[GATEWAY_FAULT_KEY] = now + GATEWAY_FAULT_TARIFF_SECONDS
    runtime[GATEWAY_FAULT_AT_KEY] = now
    if refused:
        arm_local_refusal(runtime, gateway_firmware(runtime), now)


def arm_local_refusal(runtime, firmware, now=None):
    """Hold local control for the firmware that refused it (or a day if unknown)."""
    now = time.monotonic() if now is None else now
    runtime[LOCAL_REFUSED_UNTIL_KEY] = now + LOCAL_REFUSED_SECONDS
    if isinstance(firmware, str) and firmware.strip():
        runtime[LOCAL_REFUSED_FIRMWARE_KEY] = firmware.strip()
    else:
        runtime.pop(LOCAL_REFUSED_FIRMWARE_KEY, None)


def restore_local_refusal(runtime, firmware, until_epoch=None, *, now=None, wall=None):
    """Re-arm a refusal saved before a restart; False when it has expired.

    A firmware-keyed refusal holds until the firmware changes. One without a
    firmware version keeps its original wall-clock expiry.
    """
    if isinstance(firmware, str) and firmware.strip():
        arm_local_refusal(runtime, firmware, now)
        return True
    wall = time.time() if wall is None else wall
    remaining = (until_epoch - wall if type(until_epoch) in (int, float)
                 and math.isfinite(until_epoch) else 0)
    if remaining <= 0:
        return False
    now = time.monotonic() if now is None else now
    arm_local_refusal(runtime, None, now - (LOCAL_REFUSED_SECONDS - min(remaining, LOCAL_REFUSED_SECONDS)))
    return True


def clear_local_refusal(runtime):
    """A local command was accepted: the gateway permits local control again."""
    runtime.pop(LOCAL_REFUSED_FIRMWARE_KEY, None)
    return runtime.pop(LOCAL_REFUSED_UNTIL_KEY, None) is not None


def local_refusal_active(runtime, now=None):
    """True while the gateway is known to refuse local battery commands.

    With the refusing firmware recorded, the hold lasts until the gateway
    reports a different firmware (an unreadable version keeps it). Without
    it, the hold expires after ``LOCAL_REFUSED_SECONDS``.
    """
    until = runtime.get(LOCAL_REFUSED_UNTIL_KEY)
    if type(until) not in (int, float) or not math.isfinite(until):
        return False
    from .cloud_dispatch import relay_for
    relay = relay_for(runtime)
    if relay is not None and relay.available():
        # Optimiser subscribers: a refused local dispatch goes through
        # Tesla's cloud instead, so the refusal does not hold control.
        return False
    refused_on = runtime.get(LOCAL_REFUSED_FIRMWARE_KEY)
    if isinstance(refused_on, str) and refused_on:
        current = gateway_firmware(runtime)
        return current is None or current == refused_on
    now = time.monotonic() if now is None else now
    return now < until


def gateway_fault_active(runtime, now=None):
    until = runtime.get(GATEWAY_FAULT_KEY)
    now = time.monotonic() if now is None else now
    return ((type(until) in (int, float) and math.isfinite(until) and now < until)
            or local_refusal_active(runtime, now))


def local_retry_held(runtime, now=None):
    """True while an optimiser Local V1R start waits out a recent gateway fault."""
    at = runtime.get(GATEWAY_FAULT_AT_KEY)
    now = time.monotonic() if now is None else now
    return ((type(at) in (int, float) and math.isfinite(at)
             and 0 <= now - at < LOCAL_FAULT_RETRY_SECONDS)
            or local_refusal_active(runtime, now))


def idle_lease_held(runtime, method, now=None):
    """True while an optimiser 0 W idle lease waits out a recent gateway fault.

    Automatic sends power requests to Tariff for an hour after a fault, but
    Tariff cannot hold the battery at 0 W, and the reserve fallback cannot stop
    discharge above 80% (ticket-480). The lease therefore waits the same 15
    minutes as Local V1R. Automatic also needs a current battery reading, so a
    gateway that is still failing is not sent another command.
    """
    now = time.monotonic() if now is None else now
    if method not in ("local", "auto"):
        return False
    if local_retry_held(runtime, now):
        return True
    if method != "auto" or not gateway_fault_active(runtime, now):
        return False
    coordinator = (runtime.get("powerwall_local") or {}).get("coordinator")
    at = getattr(coordinator, "last_success_monotonic", None)
    soc = getattr(getattr(coordinator, "data", None), "soc", None)
    return not (type(at) in (int, float) and 0 <= now - at <= 90
                and type(soc) in (int, float) and math.isfinite(soc))


def is_permission_refusal(err):
    """True when a local dispatch failure was the gateway refusing it as not permitted."""
    seen = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        if getattr(err, "permission_refused", False) is True:
            return True
        err = err.__cause__ or err.__context__
    return False


def runtime_route(runtime, config, direction, *, optimizer=False):
    """Select control; optimizer low-SOC export uses a stable tariff episode."""
    from ..powerwall_host import local_battery_dispatch_configured
    method = control_method(config)
    state = runtime.get(f"force_{direction}_state", {})
    if getattr(runtime.get("powerwall_native_max_charge"), "parked", False):
        # Tesla has not confirmed the normal tariff and Self-Powered holds the
        # stuck one inert. Tariff forcing would stack on it; only Local V1R
        # runs (its own fences still refuse low-SOC export).
        return "local"
    if method == "auto" and state.get("active") and state.get("native_tariff_force"):
        return "tariff"
    if method == "auto" and gateway_fault_active(runtime):
        return "tariff"
    if optimizer and direction == "discharge" and (
            (state.get("active") and state.get("source") == "optimizer"
             and state.get("native_tariff_force")) or optimizer_low_soc_export(runtime)):
        return "tariff"
    local = runtime.get("powerwall_local", {})
    coordinator = local.get("coordinator")
    at = getattr(coordinator, "last_success_monotonic", None)
    fresh = type(at) in (int, float) and 0 <= time.monotonic() - at <= 90
    client = local.get("client") or getattr(runtime.get("powerwall_battery_dispatch"), "client", None)
    snapshot = getattr(coordinator, "data", None) if fresh else None
    available = local_battery_dispatch_configured(config)
    limit_w = getattr(client, f"dispatch_{direction}_limit_w", None)
    route = select_route(config, direction, snapshot,
                         local_available=available, local_limit_w=limit_w)
    if method != "auto" or not available or snapshot is None:
        return route
    return _hold_route_through_unbalanced_reading(
        runtime, config, direction, snapshot, limit_w, route)


def plan_route(config, direction, snapshot=None, *,
               target_kind: ControlTargetKind = ControlTargetKind.NATIVE_MAX,
               local_available=False, local_limit_w=None) -> ControlRoutePlan:
    """Plan the actuator while retaining the requested physical quantity.

    Numeric watt targets require the local actuator regardless of preference;
    native tariff control cannot promise a battery, export or site-input watt
    target. This selects a route only; admission still belongs to its fences.
    """
    if not isinstance(target_kind, ControlTargetKind):
        raise ValueError("Unknown Powerwall control target kind")
    route = (select_route(config, direction, snapshot, local_available=local_available,
                          local_limit_w=local_limit_w)
             if target_kind is ControlTargetKind.NATIVE_MAX else "local")
    return ControlRoutePlan(route, target_kind)


def runtime_route_plan(runtime, config, direction, *,
                       target_kind: ControlTargetKind = ControlTargetKind.NATIVE_MAX) -> ControlRoutePlan:
    """Typed companion to the legacy string-returning runtime route API."""
    if not isinstance(target_kind, ControlTargetKind):
        raise ValueError("Unknown Powerwall control target kind")
    return ControlRoutePlan(runtime_route(runtime, config, direction)
                            if target_kind is ControlTargetKind.NATIVE_MAX else "local",
                            target_kind)


async def set_control_method(hass, entry, method):
    """One mutation boundary shared by the entity and authenticated API."""
    from homeassistant.exceptions import HomeAssistantError
    from ..const import DOMAIN
    method = validate_method(method)
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    change = runtime.get("set_tesla_control_method")
    if change is None:
        raise HomeAssistantError("Tesla battery control is unavailable")
    await change(method)
