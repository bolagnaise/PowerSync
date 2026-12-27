"""Final PowerSync Tesla service admission against shared prospective demand.

This fences the handoff to HA. Provider integrations may queue internally;
their outstanding demand remains reserved until fresh observed settlement.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from contextvars import ContextVar
from functools import wraps

from .const import HA_TESLA_BLE_DOMAIN
from .native_rate_budget import RUNTIME_KEY, native_max_ev_coexistence, site_identity, vin_label
from .native_battery_flexibility import native_battery_flexibility
from .teslemetry_solar import _EV_SUBMISSION_CONTEXT, ev_owner_snapshot

_LOGGER = logging.getLogger(__name__)

# Why the latest admission in this task returned False. A plain False from
# admission used to leave the caller with no reason to report.
_ADMISSION_REFUSAL: ContextVar[str | None] = ContextVar(
    "power_sync_ev_admission_refusal", default=None
)


def last_ev_submission_refusal() -> str | None:
    """Return why the latest prepare_ev_submission in this task said no."""
    return _ADMISSION_REFUSAL.get()


def _refuse(reason: str) -> bool:
    _ADMISSION_REFUSAL.set(reason)
    return False


class SiteImportAdmissionDenied(RuntimeError):
    site_import_admission_denied = True


def native_coexistence_reason(hass, site, budget):
    """Existing sessions need tickets; unsupported chargers cannot share authority."""
    for entry_id, runtime in hass.data.get("power_sync", {}).items():
        if not isinstance(runtime, dict):
            continue
        entry = runtime.get("entry")
        if entry is not None and site_identity(entry) not in (site, None):
            continue
        if (runtime.get("native_rate_battery_transitions", 0)
                or runtime.get("powerwall_dispatch_fallback_pending")
                or any(state.get("active") and not state.get("powerwall_local_dispatch")
                    for state in (runtime.get("force_charge_state", {}), runtime.get("force_discharge_state", {})))):
            return "Waiting for local battery control and tariff restoration to settle"
        store = getattr(runtime.get("automation_store"), "_data", {}) or {}
        profiles = store.get("vehicle_charging_configs", [])
        if isinstance(profiles, list) and any(isinstance(profile, dict)
                and str(profile.get("charger_type") or "tesla").lower() != "tesla" for profile in profiles):
            return "Native Tesla rate management cannot yet share a site with a PowerSync charger controller"
        for key in ("ev_ownership", "ev_recovered_ownership"):
            for vin, lease in (runtime.get(key) or {}).items():
                if (not isinstance(lease, dict) or lease.get("owner") != "powersync"
                        or lease.get("owner_mode") == "native_schedule_rate"):
                    continue
                record = budget.managed.get(str(vin).upper())
                if record is None or record.get("entry_id") != entry_id or record.get("site") != site:
                    return "Waiting for existing managed EV charging demand to be reconciled"
    return None


def _max_backup_conflicting_control(runtime):
    """Existing force/recovery must finish before a new backup commitment."""
    if any((runtime.get(key) or {}).get("active") for key in (
            "force_charge_state", "force_discharge_state", "hold_soc_state", "self_consumption_state")):
        return True
    if any(getattr(runtime.get(key), "pending", False) for key in (
            "powerwall_native_max_charge", "powerwall_battery_dispatch")):
        return True
    return any(runtime.get(key) for key in (
        "pending_tesla_restore", "optimizer_force_restart_restore_pending", "native_max_recovery_unavailable",
        "powerwall_local_recovery_pending", "powerwall_dispatch_fallback_pending", "powerwall_settings_pending",
        "tesla_settings_pending", "powerwall_settings_recovering", "max_backup_restore_attempts",
        "max_backup_recovery_unavailable"))


def guard_battery_transition(hass, entry, handler):
    """Exclude new native authority throughout a battery service handoff."""
    bound_runtime = hass.data.get("power_sync", {}).get(entry.entry_id)
    @wraps(handler)
    async def guarded(call):
        runtime = hass.data.get("power_sync", {}).get(entry.entry_id)
        if bound_runtime is not None and runtime is not bound_runtime:
            raise SiteImportAdmissionDenied("Battery service belongs to a replaced setup generation")
        if runtime is None:
            return await handler(call)
        runtime["native_rate_battery_transitions"] = runtime.get("native_rate_battery_transitions", 0)+1
        requested_at = time.time()
        async def run():
            if hass.data.get("power_sync", {}).get(entry.entry_id) is not runtime:
                raise SiteImportAdmissionDenied("Battery setup changed while awaiting route ownership")
            previous = runtime.get("battery_route_requested_at")
            runtime["battery_route_requested_at"] = requested_at
            try:
                if runtime.get("native_max_startup_pending"):
                    raise SiteImportAdmissionDenied("Waiting for native Max startup restoration")
                name = handler.__name__
                direction = "charge" if "force_charge" in name else "discharge" if "force_discharge" in name else None
                episode = direction or name in ("handle_hold_battery_soc", "handle_set_self_consumption")
                max_backup = name == "handle_schedule_max_backup"
                if episode and (runtime.get("max_backup_end_ts") is not None or runtime.get("max_backup_recovery_unavailable")):
                    raise SiteImportAdmissionDenied("Max Backup window or cleanup still owns this site; wait for cleanup before forcing battery power")
                if max_backup and runtime.get("max_backup_restore_attempts"):
                    raise SiteImportAdmissionDenied("Existing Max Backup cleanup must resolve before another window; reloading the integration retries cleanup")
                if max_backup and _max_backup_conflicting_control(runtime):
                    raise SiteImportAdmissionDenied("Stop or restore existing battery control before scheduling Max Backup")
                site_control = runtime.get("powerwall_site_control")
                if site_control is None:
                    return await handler(call)
                from .powerwall_control import (
                    NativeMaxTarget, BatteryPowerTarget, GridExportTarget, SiteImportTarget,
                    foreign_site_owner, control_obligations,
                )
                if foreign_site_owner(hass, entry.entry_id, site_control.site_id) is not None:
                    raise SiteImportAdmissionDenied("Another PowerSync entry owns this Tesla site's control or recovery")
                data = getattr(call, "data", {}) or {}
                restoring = "restore_normal" in name
                target = None
                deadline = None
                backup_end = None
                if direction:
                    power = data.get("power_w", 0)
                    imported = data.get("grid_import_target_w")
                    if type(imported) in (int, float) and math.isfinite(imported) and imported > 0:
                        target = SiteImportTarget(imported)
                    elif type(power) in (int, float) and math.isfinite(power) and power > 0:
                        target = BatteryPowerTarget(-power) if direction == "charge" else GridExportTarget(power)
                    elif type(power) in (int, float) and power == 0:
                        target = NativeMaxTarget(direction)
                    # Optimizer durations are already validated by the service
                    # contract; waiting for ownership cannot extend the window.
                    duration = data.get("duration")
                    if data.get("source") == "optimizer" and type(duration) is int and 1 <= duration <= 1440:
                        deadline = time.monotonic() + max(0, requested_at + duration * 60 - time.time())
                elif max_backup:
                    duration = data.get("duration_minutes")
                    try:
                        duration = int(duration)
                    except (TypeError, ValueError):
                        duration = 0
                    if 1 <= duration <= 1440:
                        backup_end = requested_at + duration * 60
                        deadline = time.monotonic() + max(0, backup_end - time.time())
                def request_allowed():
                    admission = runtime.get("powerwall_control_admission")
                    return (foreign_site_owner(hass, entry.entry_id, site_control.site_id) is None
                            and (backup_end is None or time.time() < backup_end)
                            and not (episode and (runtime.get("max_backup_end_ts") is not None
                                                    or runtime.get("max_backup_recovery_unavailable")))
                            and not (max_backup and _max_backup_conflicting_control(runtime))
                            and (admission is None or admission(call, restoring=restoring) is True))
                site_control.set_obligations(entry.entry_id, control_obligations(runtime))
                try:
                    async with site_control.operation(
                            label=name, target=target, entry_id=entry.entry_id,
                            deadline=deadline, restoring=restoring,
                            is_current=lambda: hass.data.get("power_sync", {}).get(entry.entry_id) is runtime,
                            apply_guard=request_allowed,
                            identity=lambda: site_identity(entry)):
                        return await handler(call)
                finally:
                    site_control.set_obligations(entry.entry_id, control_obligations(runtime))
            finally:
                if previous is None:
                    runtime.pop("battery_route_requested_at", None)
                else:
                    runtime["battery_route_requested_at"] = previous
        async def take_route():
            if site_control := runtime.get("powerwall_site_control"):
                async with site_control.route_scope(entry.entry_id):
                    return await run()
            if route_lock := runtime.get("powerwall_battery_dispatch_route_lock"):
                async with route_lock:
                    return await run()
            return await run()
        try:
            # Optimizer calls already own the licensing control lock. Manual
            # handlers relinquish optimizer ownership while holding the route,
            # so they must drain optimizer writes before taking that route too.
            manager = hass.data.get("power_sync_license_manager")
            manual_scope = getattr(manager, "manual_command_scope", None)
            data = getattr(call, "data", {}) or {}
            if data.get("source") != "optimizer" and manual_scope is not None:
                async with manual_scope(entry.entry_id):
                    return await take_route()
            return await take_route()
        finally:
            runtime["native_rate_battery_transitions"] -= 1
    return guarded


def managed_borrowable_w(hass, entry, vin, profile):
    """Planning allowance; final admission verifies native or dispatch yielding."""
    budget = hass.data.get(RUNTIME_KEY)
    site = site_identity(entry)
    if budget is None or not budget.site_armed(site) or native_coexistence_reason(hass, site, budget):
        return 0.0
    runtime = hass.data.get("power_sync", {}).get(entry.entry_id)
    if not isinstance(runtime, dict):
        return 0.0
    try:
        evidence = _site_evidence(hass, entry, runtime, str(vin).upper(), profile)
        now = time.time()
        if (evidence["unit_w"] <= 0
                or not 0 <= now-evidence["vehicle_at"] <= 15
                or not 0 <= now-evidence["meter_at"] <= 15
                or abs(evidence["vehicle_at"]-evidence["meter_at"]) > 5):
            return 0.0
        pending = budget.unobserved_w(site, exclude_vin=str(vin).upper())
        value = evidence["borrowable_battery_w"]+evidence["native_flexible_battery_w"]-pending-evidence["battery_pending_w"]
        return max(0.0, value) if math.isfinite(value) else 0.0
    except (AttributeError, TypeError, ValueError):
        return 0.0


def bind_vehicle(vin):
    context = _EV_SUBMISSION_CONTEXT.get()
    if context is not None:
        if str(context.get("vin") or "").upper() != str(vin).upper():
            context["owner_snapshot"] = ev_owner_snapshot(context["hass"], context["entry"], vin)
        context["vin"] = vin


def _fresh_at(state):
    stamp = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    return stamp.timestamp() if stamp else 0.0


def _setting_fresh_at(hass, registry, state):
    """When a charge-current setting was last read from the car.

    ESPHome does not republish an unchanged number, so a Tesla BLE bridge's
    charging-amps setting looked stale however recently the car reported it,
    and every BLE start needed a cloud read (live 2026-11-30: TESSY could not
    start while Teslemetry was out of credits). The bridge's paired
    ``current_limit`` sample is the car's own report of the same setting; it
    counts when it shows the same value.
    """
    at = _fresh_at(state)
    entity_id = str(getattr(state, "entity_id", ""))
    from .ha_tesla_ble import setting_observed_at
    observed_at = setting_observed_at(hass, registry.async_get(entity_id))
    if observed_at is not None:
        # ha-tesla-ble rewrites every entity on any update, so HA's own
        # timestamps would make an old setting look current.
        return observed_at
    match = re.fullmatch(r"number\.(.+)_charging_amps", entity_id)
    registration = registry.async_get(entity_id) if match else None
    if getattr(registration, "platform", None) != "esphome":
        return at
    from .tesla_ble import get_tesla_ble_native_sample_time, tesla_ble_states_share_bridge
    reported = hass.states.get(f"sensor.{match.group(1)}_current_limit")
    # The setting, the reading and its sample must all be this bridge's own.
    if reported is None or not tesla_ble_states_share_bridge(hass, match.group(1), state, reported):
        return at
    value = _number(getattr(reported, "state", None))
    if not math.isfinite(value) or value != _number(getattr(state, "state", None)):
        return at
    sampled = get_tesla_ble_native_sample_time(hass, reported)
    return max(at, sampled.timestamp()) if sampled is not None else at


def _number(value):
    if isinstance(value, bool):
        return math.nan
    try:
        return float(value)
    except (ValueError, TypeError):
        return math.nan


def _identity(registration):
    if not registration or not registration.device_id or not registration.unique_id:
        return None
    return f"{registration.platform}:{registration.config_entry_id}:{registration.device_id}:{registration.unique_id}"


def _current_setting(hass, registry, registration, entity_id, operation, *, max_age=90):
    if (registration is not None and registration.platform == "teslemetry_bluetooth"
            and operation in ("start", "rate")):
        from .teslemetry_bluetooth_commands import native_current_entity
        native_entity_id = native_current_entity(hass, entity_id)
        state = hass.states.get(native_entity_id) if native_entity_id else None
        return (state if state is not None
                and str(getattr(state, "state", "")).strip()
                not in ("unknown", "unavailable") else None)
    if operation == "rate":
        return hass.states.get(entity_id)
    candidates = []
    if registration is not None:
        for candidate in registry.entities.values():
            if (candidate.device_id == registration.device_id
                    and candidate.config_entry_id == registration.config_entry_id
                    and candidate.platform == registration.platform
                    and not getattr(candidate, "disabled_by", None)
                    and (re.search(r"^number\..*(charging_amps|charge_current)(?:_\d+)?$", candidate.entity_id)
                         or (candidate.platform == HA_TESLA_BLE_DOMAIN
                             and str(candidate.unique_id).endswith("_number_charge_amps")))):
                state = hass.states.get(candidate.entity_id)
                value = _number(getattr(state, "state", None))
                if math.isfinite(value) and 0 <= value <= 80 and (max_age is None or 0 <= time.time()-_setting_fresh_at(hass, registry, state) <= max_age):
                    candidates.append(state)
    # Duplicate provider entities must never make a start reserve less than
    # any of their current settings. Missing setting blocks an armed start.
    return max(candidates, key=lambda s: float(s.state)) if candidates else None


def site_import_cap_w(entry, runtime):
    """Return the site's import cap in W, ``math.inf`` when none, or None if unknown.

    A gateway snapshot whose config.json read failed (``config: None``)
    carries no limit evidence.
    """
    from .powerwall_local.battery_dispatch import site_grid_limits_w
    local = (runtime.get("powerwall_local") or {}).get("coordinator")
    snapshot = getattr(local, "data", None)
    cap = None
    if snapshot is not None:
        config = (getattr(snapshot, "raw", None) or {}).get("config")
        info = config.get("site_info") if isinstance(config, dict) else None
        if isinstance(info, dict) and info.get("max_site_meter_power_ac") is not None:
            cap = site_grid_limits_w(snapshot)[0]
            configured = {**entry.data, **entry.options}.get("optimization_max_grid_import_w")
            # A saved 0 W is a real limit (no grid import); blank is unset.
            if configured not in (None, ""):
                cap = min(cap if cap is not None else math.inf, _number(configured))
            elif cap is None:
                # The gateway explicitly reports no import limit and PowerSync
                # has none: the owner manages imports, so there is no headroom
                # to enforce. A recorded PowerSync site cap below still applies.
                cap = math.inf
    if recorded := runtime.get("native_site_limits_state"):
        from .powerwall_local.native_site_limits import recorded_limits_w, identity_for_entry
        imported, _ = recorded_limits_w(recorded, identity_for_entry(entry))
        if imported is not None:
            cap = imported if cap is None else min(cap, imported)
    return cap


def tariff_charge_needs_no_ev_headroom(entry, runtime):
    """Whether cloud tariff charging has no PowerSync-held import limit to protect.

    Shared EV headroom only matters below an import limit that PowerSync must
    hold itself. Cloud tariff charging cannot lower battery watts for a car,
    so it refuses while EV demand is reserved (ticket 240). Ben, 2026-12-12: a
    site with no grid import limit must never have charging blocked.

    The Tesla gateway holds its own site import limit: it slows battery grid
    charging to keep the site meter under it, with the car's draw counted.
    Native Max already relies on that (``_site_ev_coexistence``). So only a
    limit the gateway does not enforce refuses: the Home Power mains limit,
    or PowerSync's Maximum grid import or recorded site cap when the gateway's
    last config reading shows no limit at or below it. An unreachable or
    unpaired gateway, or a failed config read, is not itself a limit.
    """
    if not isinstance(runtime, dict):
        return False
    stored = getattr(runtime.get("automation_store"), "_data", None)
    home_power = (stored.get("home_power_settings") if isinstance(stored, dict) else None) or {}
    if isinstance(home_power, dict) and _limit_set(home_power.get("max_grid_import_amps")):
        return False
    software = []
    configured = {**entry.data, **entry.options}.get("optimization_max_grid_import_w")
    # A saved 0 W is a real limit (no grid import); blank is unset.
    if configured not in (None, ""):
        software.append(_number(configured))
    if recorded := runtime.get("native_site_limits_state"):
        from .powerwall_local.native_site_limits import recorded_limits_w, identity_for_entry
        try:
            imported, _ = recorded_limits_w(recorded, identity_for_entry(entry))
        except (ValueError, TypeError, AttributeError):
            imported = 0
        if imported is not None:
            software.append(_number(imported))
    if not software:
        return True
    limit = min(software)
    if not math.isfinite(limit):
        return False
    local = (runtime.get("powerwall_local") or {}).get("coordinator")
    snapshot = getattr(local, "data", None)
    raw_config = (getattr(snapshot, "raw", None) or {}).get("config") if snapshot is not None else None
    info = raw_config.get("site_info") if isinstance(raw_config, dict) else None
    if not isinstance(info, dict) or info.get("max_site_meter_power_ac") is None:
        return False
    from .powerwall_local.battery_dispatch import site_grid_limits_w
    try:
        gateway = site_grid_limits_w(snapshot)[0]
    except (ValueError, TypeError, AttributeError):
        return False
    return gateway is not None and gateway <= limit


def _limit_set(value):
    """A configured limit counts unless it is empty or 0 (unset)."""
    if value in (None, "", 0):
        return False
    try:
        return float(value) != 0
    except (TypeError, ValueError):
        return False


def _site_evidence(hass, entry, runtime, vin, profile, *, native_entity_id=None, native_setting=None):
    from .native_rate_telemetry import vehicle_report_for_entry, charging_unit_w
    from .optimization.tesla_schedules import _section, _timestamp
    local = (runtime.get("powerwall_local") or {}).get("coordinator")
    snapshot = getattr(local, "data", None)
    at = getattr(local, "last_success_ts", None) or 0
    if native_entity_id is not None:
        from .native_rate_telemetry import native_charge_setting, native_charge_setting_current
        native = native_setting
        if native is None:
            native = native_charge_setting(hass, vin, native_entity_id)
        elif not native_charge_setting_current(hass, vin, native_entity_id, native):
            native = None
        data = {"charge_state": native["charge"]} if native is not None else {}
    else:
        data = vehicle_report_for_entry(hass, entry, vin, measured_draw=True) or {}
    charge = _section(data, "charge_state")
    unit = charging_unit_w(charge, profile)
    actual_ev = _number(charge.get("charger_actual_current")) * unit
    cap = site_import_cap_w(entry, runtime)
    controller = runtime.get("powerwall_battery_dispatch")
    battery_w = _number(getattr(snapshot, "battery_w", None))
    actual_battery = max(0.0, -battery_w) if math.isfinite(battery_w) else math.nan
    committed = getattr(controller, "prospective_charge_w", None)
    if committed is None:
        committed = max(0.0, -_number(getattr(controller, "_last_watts", 0)))
    controlled = controller is not None and controller.charge_generation is not None
    flexibility = native_battery_flexibility(
        hass, entry, runtime, cap, budget=hass.data.get(RUNTIME_KEY))
    # A scheduled LP action may never be submitted (including while disabled
    # or monitoring). Only accepted/possibly submitted dispatch is committed;
    # measured battery draw is already included in the site meter below.
    return {"grid_w": _number(getattr(snapshot, "grid_w", None)), "cap_w": cap,
            "actual_ev_w": actual_ev, "actual_battery_charge_w": actual_battery,
            "battery_pending_w": max(0.0, committed-actual_battery),
            "borrowable_battery_w": actual_battery if controlled else 0.0,
            "battery_generation": controller.charge_generation if controlled else None,
            "native_flexible_battery_w": flexibility.watts if flexibility else 0.0,
            "native_battery_proof": flexibility.proof if flexibility else None,
            "vehicle_at": _timestamp(charge.get("timestamp")),
            "meter_at": at if getattr(local, "last_update_success", False) else 0,
            "unit_w": unit}


def _managed_native_entity(hass, entry, runtime, vin, record, registration):
    """Bind read-only settlement to remembered or unique exact native evidence."""
    from .tesla_ev_recovery import get_headroom_recovery_route, _compatible
    from .native_rate_budget import managed_devices, provider_device
    from homeassistant.helpers import entity_registry as er

    if runtime.get("_tesla_ev_recovery_sidecar_hold") is not None:
        return None
    route = get_headroom_recovery_route(hass, entry, vin)
    if route is not None and route.get("kind") == "blocked":
        return None
    if getattr(registration, "platform", None) in {"tesla_fleet", "teslemetry"}:
        return record.get("entity_id")
    if getattr(registration, "platform", None) not in {
            "esphome", HA_TESLA_BLE_DOMAIN, "tesla_bluetooth", "teslemetry_bluetooth"}:
        return None
    cleanup_registration = None
    if route is not None and route.get("kind") == "ha" and route.get("cleanup_only") is True:
        cleanup_registration = er.async_get(hass).async_get(route.get("entity_id"))
        if (getattr(cleanup_registration, "platform", None) not in {"tesla_fleet", "teslemetry"}
                or getattr(cleanup_registration, "disabled_by", None) is not None
                or not _compatible(hass, entry, runtime, vin, route)):
            return None

    def matches_cleanup(candidate):
        return cleanup_registration is None or all(
            getattr(candidate, field, None) == getattr(cleanup_registration, field, None)
            for field in ("platform", "config_entry_id", "device_id"))

    if (route is None or route.get("kind") in ("ble", "ha_tesla_ble")
            or cleanup_registration is not None):
        # Cleanup may release its route or keep BLE selected with an old
        # setting sample. Durable demand still remembers its exact former
        # native producer; that identity supplies read-only proof, never new
        # command authority or a provider change for subsequent EV controls.
        remembered = record.get("identities", [record["identity"]])
        candidates = [candidate for candidate in er.async_get(hass).entities.values()
                      if getattr(candidate, "platform", None) in {"tesla_fleet", "teslemetry"}
                      and getattr(candidate, "disabled_by", None) is None
                      and str(getattr(candidate, "entity_id", "")).startswith("number.")
                      and _identity(candidate) in remembered and matches_cleanup(candidate)]
        if candidates:
            return candidates[0].entity_id if len(candidates) == 1 else None
        if any(str(identity).split(":", 1)[0] in {"tesla_fleet", "teslemetry"}
               for identity in remembered):
            return None
        # A BLE-only reservation may never have submitted a native command.
        # Its retired route then has no remembered native identity. Acquire
        # read-only evidence only when one exact current native producer can
        # identify this VIN; this grants no command or route authority.
        from .const import CONF_EV_PROVIDER, EV_PROVIDER_BOTH, EV_PROVIDER_FLEET_API
        from .native_rate_telemetry import _native_charge_source
        config = {**entry.data, **entry.options}
        if config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API) not in {
                EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH}:
            return None
        candidates = [candidate for candidate in er.async_get(hass).entities.values()
                      if re.search(r"^number\..*(charging_amps|charge_current)(?:_\d+)?$",
                                   str(getattr(candidate, "entity_id", "")))
                      and matches_cleanup(candidate)
                      and _native_charge_source(hass, vin, candidate.entity_id) is not None]
        return candidates[0].entity_id if len(candidates) == 1 else None
    if route.get("kind") != "ha":
        return None
    entity_id = route.get("entity_id")
    native = er.async_get(hass).async_get(entity_id)
    identity = _identity(native)
    if (getattr(native, "platform", None) in {"tesla_fleet", "teslemetry"}
            and getattr(native, "disabled_by", None) is None and identity is not None
            and provider_device(identity) in managed_devices(record)):
        return entity_id
    return None


async def refresh_managed_records(hass, budget, *, vins=None, site=None, native_reports=None,
                                  is_current=None):
    """Observe each managed VIN independently; never infer it from a total."""
    if not budget.managed:
        return
    from homeassistant.helpers import entity_registry as er
    from .native_rate_telemetry import vehicle_report_for_entry, charging_unit_w
    from .optimization.tesla_schedules import _section, _timestamp
    from .automations.ev_ownership import get_ev_ownership
    registry = er.async_get(hass)
    for vin, record in tuple(budget.managed.items()):
        if is_current is not None and not is_current():
            return
        if vins is not None and vin not in vins:
            continue
        if site is not None and record.get("site") != site:
            continue
        runtime = hass.data.get("power_sync", {}).get(record.get("entry_id"), {})
        if await _release_if_away(hass, budget, runtime, vin, is_current):
            continue
        local = (runtime.get("powerwall_local") or {}).get("coordinator")
        if not getattr(local, "last_update_success", False):
            _LOGGER.debug("EV headroom reservation kept for %s: no current local Powerwall reading",
                          vin_label(vin))
            continue
        registration = registry.async_get(record.get("entity_id"))
        if _identity(registration) != record["identity"]:
            _LOGGER.debug("EV headroom reservation kept for %s: reserving charger entity changed",
                          vin_label(vin))
            continue
        # Legacy starts may reserve demand without a usable current setting.
        # HA's state lookup requires an entity ID; absent readback must remain
        # unknown so reconciliation retains the uncertain reservation.
        entry = runtime.get("entry")
        native = None
        from .tesla_ev_recovery import get_headroom_recovery_route
        if (runtime.get("_tesla_ev_recovery_sidecar_hold") is not None
                or (get_headroom_recovery_route(hass, entry, vin) or {}).get("kind") == "blocked"):
            _LOGGER.debug("EV headroom reservation kept for %s: EV command recovery is holding it",
                          vin_label(vin))
            continue
        if await _settle_from_local_ble(hass, budget, entry, runtime, registry, vin, record,
                                        is_current):
            continue
        native_entity_id = _managed_native_entity(hass, entry, runtime, vin, record, registration)
        native_producer = getattr(registration, "platform", None) in {"tesla_fleet", "teslemetry"}
        setting_identity = None
        if native_entity_id is not None:
            from .native_rate_telemetry import native_charge_setting, native_charge_setting_current
            native = (native_reports or {}).get(vin)
            if native is not None and not native_charge_setting_current(hass, vin, native_entity_id, native):
                continue
            if native is None:
                native = native_charge_setting(hass, vin, native_entity_id)
            if native is None:
                continue
            charge = native["charge"]
            setting_amps, setting_at = native["amps"], native["at"]
        elif native_producer:
            continue
        else:
            setting_entity_id = record.get("setting_entity_id")
            state = hass.states.get(setting_entity_id) if setting_entity_id else None
            if not setting_entity_id:
                # An unavailable setting at Start must not remain permanently
                # unavailable after this exact producer recovers. Do not bind
                # another car/provider or persist a speculative setting ID.
                state = _current_setting(hass, registry, registration, record["entity_id"],
                                         record.get("operation", "start"))
                recovered = registry.async_get(state.entity_id) if state is not None else None
                if (recovered is None or _identity(recovered) is None
                        or getattr(recovered, "disabled_by", None) is not None
                        or any(getattr(recovered, key, None) != getattr(registration, key, None)
                               for key in ("platform", "config_entry_id", "device_id"))):
                    state = None
                else:
                    setting_entity_id, setting_identity = state.entity_id, _identity(recovered)
            setting_amps = _number(getattr(state, "state", None))
            setting_at = _setting_fresh_at(hass, registry, state) if state is not None else 0.0
            charge = _section(vehicle_report_for_entry(hass, entry, vin, measured_draw=True) or {}, "charge_state")
        current = _number(charge.get("charger_actual_current"))
        unit = charging_unit_w(charge, {})
        if not math.isfinite(current) or current < 0 or (current > 0 and unit <= 0):
            continue
        at = _timestamp(charge.get("timestamp"))
        meter_at = getattr(local, "last_success_ts", 0) or 0
        if 0 <= time.time()-at <= 15 and 0 <= time.time()-meter_at <= 15 and abs(at-meter_at) <= 5:
            budget.observe(vin, watts=current*unit, at=at, meter_at=meter_at)
        owner = get_ev_ownership(hass, entry, vin)[1] if entry is not None else None
        if owner is not None:
            _LOGGER.debug(
                "EV headroom reservation for %s cannot release while %s holds the loadpoint",
                vin_label(vin),
                "PowerSync's unconfirmed Stop" if owner.get("stop_settling")
                else str(owner.get("owner_mode") or owner.get("owner")))
        charging_state = str(charge.get("charging_state", "")).lower()
        settled = charging_state in {"stopped", "complete", "disconnected", "nopower", "no_power"}
        if native is not None and owner is None:
            power = native["observation"].charger_power
            if not settled or current != 0 or power != 0:
                continue

        def current_scope():
            return (
                (is_current is None or is_current())
                and hass.data.get("power_sync", {}).get(record.get("entry_id")) is runtime
                and budget.managed.get(vin) is record
                and _identity(registry.async_get(record["entity_id"])) == record["identity"]
                and (get_ev_ownership(hass, entry, vin)[1] if entry is not None else None) is owner
                and runtime.get("_tesla_ev_recovery_sidecar_hold") is None
                and (get_headroom_recovery_route(hass, entry, vin) or {}).get("kind") != "blocked"
                and (native is None or (
                    _managed_native_entity(hass, entry, runtime, vin, record, registration) == native_entity_id
                    and native_charge_setting_current(hass, vin, native_entity_id, native)))
                and (setting_identity is None or (
                    _identity(registry.async_get(setting_entity_id)) == setting_identity
                    and _current_setting(hass, registry, registration, record["entity_id"],
                                         record.get("operation", "start")) is state
                    and _number(getattr(state, "state", None)) == setting_amps
                    and _setting_fresh_at(hass, registry, state) >= setting_at))
            )

        await budget.reconcile_managed(vin, {"identity": record["identity"],
            "amps": setting_amps, "setting_at": setting_at,
            "vehicle_at": at, "meter_at": meter_at, "actual_w": current*unit,
            "charging": not settled, "owner_active": owner is not None,
            "source_identity": native["source"] if native is not None else setting_identity},
            is_current=current_scope)


_AWAY_CHECK_INTERVAL_SECONDS = 30
# A tracker report older than this is not current evidence that the car is away.
_AWAY_REPORT_MAX_AGE_SECONDS = 30 * 60
_NOT_AWAY = {"", "home", "unknown", "unavailable", "none"}


_BLE_VEHICLE_REPLY_MAX_AGE_SECONDS = 300


def _ble_reaches_vehicle(hass, prefix):
    """Whether this bridge currently has vehicle-specific contact with the car.

    Only the bridge's BLE connection to the vehicle, or a receipted vehicle
    charge-state reply from the last few minutes, counts. The ESPHome node's
    own online status says nothing about where the car is.
    """
    from datetime import datetime, timezone
    from .tesla_ble import (
        get_tesla_ble_charging_state,
        get_tesla_ble_companion_state,
        get_tesla_ble_observed_at,
        get_tesla_ble_connection_state,
    )
    connection = get_tesla_ble_connection_state(hass, prefix)
    if connection is not None and str(connection.state).lower() == "on":
        return True
    charging = get_tesla_ble_charging_state(hass, prefix)
    entity_id = getattr(charging, "entity_id", "")
    if not entity_id or not any(
            get_tesla_ble_companion_state(hass, entity_id, suffix) is not None
            for suffix in ("_sample", "_received")):
        return False
    observed = get_tesla_ble_observed_at(hass, charging)
    if observed is None:
        return False
    age = (datetime.now(timezone.utc) - observed).total_seconds()
    return 0 <= age <= _BLE_VEHICLE_REPLY_MAX_AGE_SECONDS


async def _release_if_away(hass, budget, runtime, vin, is_current):
    """Release the reservation of a car whose own location says it is away.

    Checked at most every ``_AWAY_CHECK_INTERVAL_SECONDS`` per VIN. A home,
    unknown or unavailable location never releases; the budget additionally
    requires the away reading to persist before it retires the demand.
    """
    entry = runtime.get("entry") if isinstance(runtime, dict) else None
    if entry is None:
        return False
    checked = getattr(budget, "managed_away_checked_at", None)
    if checked is None:
        checked = budget.managed_away_checked_at = {}
    now = time.monotonic()
    if now - checked.get(vin, -math.inf) < _AWAY_CHECK_INTERVAL_SECONDS:
        return False
    checked[vin] = now
    try:
        from .automations import ev_charging_planner as planner
        # Only current, VIN-specific evidence: never the remembered last
        # location, and never a tracker report older than the freshness limit.
        location = str(await planner.get_ev_location(
            hass, entry, vehicle_vin=vin, allow_cached=False,
            max_report_age_seconds=_AWAY_REPORT_MAX_AGE_SECONDS) or "").strip().lower()
        # A bridge that currently reaches the car contradicts an away tracker.
        if location not in _NOT_AWAY and any(
                _ble_reaches_vehicle(hass, prefix)
                for prefix in planner._configured_ble_prefixes(entry, vin, hass=hass)):
            location = "home"
    except Exception as err:  # noqa: BLE001 - a failed read keeps the reservation
        _LOGGER.debug("EV headroom reservation kept for %s: location read failed (%s)",
                      vin_label(vin), type(err).__name__)
        budget.clear_managed_away(vin)
        return False
    if location in _NOT_AWAY:
        budget.clear_managed_away(vin)
        return False
    return await budget.release_managed_away(vin, location=location, is_current=is_current)


async def _settle_from_local_ble(hass, budget, entry, runtime, registry, vin, record, is_current):
    """Retire demand from the paired bridge's fresh, receipted stop or unplug.

    A stopped or unplugged Tesla's cloud report can stay many minutes old, so
    the native proof cannot pair it with a Powerwall reading. The VIN-mapped
    BLE bridge reports the same car locally with per-field receipts. Two
    distinct receipts newer than PowerSync's last command showing it unplugged,
    or stopped with zero draw, prove the car draws nothing. Anything else keeps
    the native proof.
    """
    if entry is None:
        return False
    from .native_rate_telemetry import ble_asleep_report, ble_stop_report
    from .tesla_ev_recovery import get_headroom_recovery_route

    def local_report():
        # A fresh receipted stop first; otherwise a car the bridge reports
        # asleep. A sleeping car keeps its last stop receipts indefinitely,
        # and an old receipt can never form the fresh pair a release needs.
        stop = ble_stop_report(hass, entry, vin)
        if stop is not None and 0 <= time.time() - stop["timestamp"] <= 15:
            return stop
        return ble_asleep_report(hass, entry, vin) or stop

    report = (local_report()
              if _managed_reconcile_allowed(hass, budget, vin, record) else None)
    if report is None:
        # An owner, a draw or a missing receipt breaks the pair of receipts.
        budget.managed_local_settle.pop(vin, None)
        return False

    def current_scope():
        latest = local_report()
        return (
            (is_current is None or is_current())
            and hass.data.get("power_sync", {}).get(record.get("entry_id")) is runtime
            and budget.managed.get(vin) is record
            and _identity(registry.async_get(record["entity_id"])) == record["identity"]
            and _managed_reconcile_allowed(hass, budget, vin, record)
            and runtime.get("_tesla_ev_recovery_sidecar_hold") is None
            and (get_headroom_recovery_route(hass, entry, vin) or {}).get("kind") != "blocked"
            and latest is not None and latest["prefix"] == report["prefix"]
            and latest["timestamp"] >= report["timestamp"]
        )

    return await budget.release_managed_local_stop(vin, {
        "identity": record["identity"], "vehicle_at": report["timestamp"],
        "amps": 0, "charging": False, "owner_active": False,
        "state": report["charging_state"], "source": ("tesla_ble", report["prefix"]),
    }, is_current=current_scope)


def _managed_reconcile_allowed(hass, budget, vin, record):
    """Require an exact runtime and no live owner/task before read-only proof."""
    task = budget.managed_tasks.get(vin)
    if task is not None and not task.done():
        return False
    runtime = hass.data.get("power_sync", {}).get(record.get("entry_id"), {})
    entry = runtime.get("entry")
    if entry is None:
        return False
    from .automations.ev_ownership import get_ev_ownership
    if get_ev_ownership(hass, entry, vin)[1] is not None:
        return False
    recovered = runtime.get("ev_recovered_ownership") or {}
    if isinstance(recovered, dict) and any(
            isinstance(lease, dict) and lease.get("owner")
            for key, lease in recovered.items()
            if str(key).upper() in {str(vin).upper(), "_DEFAULT"}):
        return False
    return True


async def _refresh_managed_inputs(hass, budget, vin, record, *, timeout):
    """Refresh only the matching vehicle source and its local meter."""
    from .native_rate_telemetry import refresh_vehicle_sources, async_refresh_native_charge_setting
    from homeassistant.helpers import entity_registry as er
    runtime = hass.data.get("power_sync", {}).get(record.get("entry_id"), {})
    local = (runtime.get("powerwall_local") or {}).get("coordinator")
    refresh = getattr(local, "async_request_refresh", None)
    registration = er.async_get(hass).async_get(record.get("entity_id"))
    native_entity_id = _managed_native_entity(
        hass, runtime.get("entry"), runtime, vin, record, registration)
    if native_entity_id is not None:
        def current():
            return (hass.data.get("power_sync", {}).get(record.get("entry_id")) is runtime
                    and budget.managed.get(vin) is record
                    and _managed_reconcile_allowed(hass, budget, vin, record)
                    and _identity(er.async_get(hass).async_get(record.get("entity_id"))) == record.get("identity")
                    and _managed_native_entity(hass, runtime.get("entry"), runtime,
                                               vin, record, registration) == native_entity_id)
        tasks = [async_refresh_native_charge_setting(
            hass, runtime.get("entry"), vin, native_entity_id,
            authorize=current, timeout=timeout)]
    else:
        tasks = [refresh_vehicle_sources(hass, vin, timeout=timeout)]
    if callable(refresh):
        tasks.append(asyncio.wait_for(refresh(), timeout=timeout))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return results[0] if results and isinstance(results[0], dict) else None


async def reconcile_managed_for_native_max(hass, budget, site, *, settle_seconds=3,
                                           refresh_timeout=5):
    """Offer exact retained records two fresh, read-only settlement samples.

    This is called only at an explicit native Max admission. It never submits
    an EV command and never deletes a journal directly; SharedRateBudget keeps
    the existing identity, owner, task, freshness and two-sample fences.
    """
    await budget.load()
    matching = [
        (vin, record) for vin, record in tuple(budget.managed.items())
        if record.get("site") == site
    ]
    if not matching:
        return True
    for vin, record in matching:
        if vin not in budget.managed or not _managed_reconcile_allowed(hass, budget, vin, record):
            continue
        native = await _refresh_managed_inputs(hass, budget, vin, record, timeout=refresh_timeout)
        await refresh_managed_records(hass, budget, vins={vin}, site=site, native_reports={vin: native})
        if vin not in budget.managed:
            continue
        if not _managed_reconcile_allowed(hass, budget, vin, budget.managed[vin]):
            continue
        await asyncio.sleep(settle_seconds)
        if vin not in budget.managed:
            continue
        record = budget.managed[vin]
        if not _managed_reconcile_allowed(hass, budget, vin, record):
            continue
        native = await _refresh_managed_inputs(hass, budget, vin, record, timeout=refresh_timeout)
        await refresh_managed_records(hass, budget, vins={vin}, site=site, native_reports={vin: native})
    return not any(record.get("site") == site for record in budget.managed.values())


async def prepare_ev_submission(hass, entity_id, *, operation, amps=None):
    ticket = []
    _ADMISSION_REFUSAL.set(None)
    context = _EV_SUBMISSION_CONTEXT.get()
    params = context.get("params", {}) if context is not None else {}
    deadline = params.get("_boost_start_deadline")
    finite_start = (
        "_boost_start_deadline" in params
        and operation in ("start", "rate")
        and not (operation == "rate" and type(amps) in (int, float) and amps <= 0)
    )

    def check_deadline():
        if finite_start and (
            type(deadline) not in (int, float) or not math.isfinite(deadline)
            or time.time() >= deadline
        ):
            raise SiteImportAdmissionDenied("Boost start deadline has elapsed")

    try:
        check_deadline()
        budget = hass.data.get(RUNTIME_KEY)
        if context is not None and budget is not None:
            async with budget.admission_lock(site_identity(context["entry"])):
                result = await _prepare_ev_submission(hass, entity_id, operation=operation, amps=amps,
                                                      committed=ticket)
        else:
            result = await _prepare_ev_submission(hass, entity_id, operation=operation, amps=amps,
                                                  committed=ticket)
        # The gate, journal or physical battery-yield checks may have waited.
        # No expired start/rate request may reach the provider after that wait.
        check_deadline()
        return result
    except BaseException:
        if ticket:
            await hass.data[RUNTIME_KEY].abort_managed(ticket[0])
        raise


async def validate_ev_submission(hass, entity_id, *, operation, amps=None):
    """Validate an already-reserved submission without creating a ticket.

    A cached native observation can make a BLE write unnecessary.  Such a
    no-op still needs the current site/authority fence, but it must not call
    ``admit_managed``: doing so would create a new uncertain reservation for a
    command that is deliberately not being submitted.
    """
    context = _EV_SUBMISSION_CONTEXT.get()
    params = context.get("params", {}) if context is not None else {}
    deadline = params.get("_boost_start_deadline")
    finite_start = (
        "_boost_start_deadline" in params
        and operation in ("start", "rate")
        and not (operation == "rate" and type(amps) in (int, float) and amps <= 0)
    )
    if finite_start and (
        type(deadline) not in (int, float) or not math.isfinite(deadline)
        or time.time() >= deadline
    ):
        return False
    budget = hass.data.get(RUNTIME_KEY)
    if context is None or budget is None:
        # Preserve the legacy no-budget path.  A native-Max claim without the
        # request context cannot be safely attributed to this observation.
        if budget is not None:
            await budget.load()
            if any(entry.get("native_max") for entry in budget.entries.values()):
                return False
        return True
    await budget.load()
    if finite_start and (
        type(deadline) not in (int, float) or not math.isfinite(deadline)
        or time.time() >= deadline
    ):
        return False
    entry = context.get("entry")
    runtime = context.get("runtime")
    site = site_identity(entry) if entry is not None else None
    vin = str(context.get("vin") or "").upper()
    if (entry is None or not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin)
            or site is None or not isinstance(runtime, dict)
            or hass.data.get("power_sync", {}).get(entry.entry_id) is not runtime):
        return False if budget.armed_sites else True
    if runtime.get("powerwall_local_dispatch_stopping"):
        return False

    owners = context.get("owner_snapshot")
    if owners is None:
        owners = ev_owner_snapshot(hass, entry, vin)
    if tuple(ev_owner_snapshot(hass, entry, vin)) != tuple(owners or ()):
        return False
    automated = False
    for owner in owners or ():
        if isinstance(owner, (tuple, list)) and len(owner) >= 4:
            mode = str(owner[3] or "").lower()
            automated = bool(mode and not mode.startswith(("manual", "boost")))
            if automated:
                break
    if automated:
        config = {**entry.data, **entry.options}
        optimizer = runtime.get("optimization_coordinator")
        manager = hass.data.get("power_sync_license_manager")
        if (config.get("monitoring_mode", False)
                or getattr(optimizer, "_monitoring_mode_active", lambda: False)()
                or (manager is not None and not manager.permits(entry.entry_id))):
            return False

    maximum = budget.native_max_claim(site)
    if not budget.site_armed(site) and not maximum:
        return True
    record = budget.managed.get(vin)
    if not isinstance(record, dict):
        return False
    try:
        requested = float(amps)
    except (TypeError, ValueError, OverflowError):
        return False
    if (isinstance(amps, bool) or not math.isfinite(requested)
            or requested != float(record.get("target_amps"))):
        return False
    from homeassistant.helpers import entity_registry as er
    # The observation anchor may belong to a different producer entity than
    # the existing reservation (for example, BLE Start reserves its charger
    # switch while the follow-up native observation is Fleet/Teslemetry).
    # Validate the reservation's own durable entity binding instead of
    # requiring those unrelated operation entities to share a unique ID.
    record_entity_id = record.get("entity_id")
    if (record.get("entry_id") != entry.entry_id
            or not isinstance(record_entity_id, str) or not record_entity_id):
        return False
    registration = er.async_get(hass).async_get(record_entity_id)
    if _identity(registration) != record.get("identity"):
        return False
    if maximum and not record.get("native_max_ev_coexistence"):
        return False
    return True


async def _prepare_ev_submission(hass, entity_id, *, operation, amps, committed):
    """Return False only for unavailable provider metadata, before submission.

    Policy denial raises through all provider fallback paths. A granted
    ticket is durable before the caller immediately invokes the HA service.
    """
    from homeassistant.helpers import entity_registry as er
    context = _EV_SUBMISSION_CONTEXT.get()
    budget = hass.data.get(RUNTIME_KEY)
    if budget is None:
        return True
    if context is None:
        await budget.load()
        if any(entry.get("native_max") for entry in budget.entries.values()):
            raise SiteImportAdmissionDenied("A known EV owner is required while native Max owns the site")
        return True
    await refresh_managed_records(hass, budget)
    entry = context["entry"]
    runtime = context["runtime"]
    site = site_identity(entry)
    vin = str(context.get("vin") or "").upper()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin) or site is None or runtime is None:
        if budget.armed_sites or any(e.get("sessions") or e.get("native_max") for e in budget.entries.values()):
            raise SiteImportAdmissionDenied("A unique vehicle and site are required for shared charging")
        return True
    registry = er.async_get(hass)
    registration = registry.async_get(entity_id)
    identity = _identity(registration)
    native = None
    native_entity_id = None
    ble_target = None
    read_current = lambda: True
    projected = math.nan
    native_producer = getattr(registration, "platform", None) in {"tesla_fleet", "teslemetry"}
    state = _current_setting(hass, registry, registration, entity_id, operation)
    current = _number(getattr(state, "state", None))
    known_setting = math.isfinite(current) and current.is_integer() and 0 <= current <= 80 and 0 <= time.time()-_setting_fresh_at(hass, registry, state) <= 90
    known_draw = False
    if not native_producer and known_setting and (budget.site_armed(site) or budget.native_max_claim(site)):
        # The projected setting can be recent while the independent actual
        # draw report is absent or stale. It cannot substitute for that report
        # when deciding whether this BLE attempt needs its pinned native read.
        draw = _site_evidence(hass, entry, runtime, vin, context.get("params") or {})
        values = [draw.get(key) for key in ("actual_ev_w", "unit_w", "vehicle_at")]
        known_draw = (all(type(value) in (int, float) and math.isfinite(value) for value in values)
                      and draw["actual_ev_w"] >= 0 and draw["unit_w"] > 0
                      and 0 <= time.time()-draw["vehicle_at"] <= 15)
    if native_producer:
        native_entity_id = entity_id
    elif (not known_setting or not known_draw) and (budget.site_armed(site) or budget.native_max_claim(site)):
        from .native_rate_telemetry import ble_native_setting_target
        ble_target = ble_native_setting_target(
            hass, entry, vin, entity_id, context.get("params") or {})
        if ble_target is not None:
            native_entity_id = ble_target[0]
    if native_entity_id is not None:
        from .native_rate_telemetry import (
            native_charge_setting, native_charge_setting_current, async_refresh_native_charge_setting,
        )
        read_owners = ev_owner_snapshot(hass, entry, vin)
        read_config = repr({**entry.data, **entry.options})

        def read_current():
            return (hass.data.get("power_sync", {}).get(entry.entry_id) is runtime
                    and ev_owner_snapshot(hass, entry, vin) == read_owners
                    and repr({**entry.data, **entry.options}) == read_config
                    and _identity(registry.async_get(entity_id)) == identity
                    and (ble_target is None or ble_native_setting_target(
                        hass, entry, vin, entity_id, context.get("params") or {}) == ble_target))

        native = native_charge_setting(hass, vin, native_entity_id)
        if native is None and (budget.site_armed(site) or budget.native_max_claim(site)):
            native = await async_refresh_native_charge_setting(
                hass, entry, vin, native_entity_id, authorize=read_current,
                deadline=(context.get("params") or {}).get("_boost_start_deadline"))
        # A projected number is not acquisition proof, but a later change in
        # it can represent another pending request. Preserve that original
        # admission fence without requiring equal values to be republished.
        state = _current_setting(hass, registry, registration, entity_id, operation, max_age=None)
        projected = _number(getattr(state, "state", None))
        current = float(native["amps"]) if native is not None else math.nan
        known_setting = native is not None
    if (budget.site_armed(site) or budget.native_max_claim(site)) and identity is None:
        return _refuse(f"charge-current entity {entity_id} has no entity-registry identity")
    if (budget.site_armed(site) or budget.native_max_claim(site)) and not known_setting:
        return _refuse(f"no fresh charge-current reading from {entity_id}")
    if (budget.site_armed(site) or budget.native_max_claim(site)) and operation == "start" and current <= 0:
        return _refuse(f"{entity_id} reports {current:g}A, so a start has no known positive rate")
    newer_projected = (projected if native is not None and math.isfinite(projected)
                       and projected.is_integer() and 0 <= projected <= 80
                       and _fresh_at(state) > native["at"] else current) if native_entity_id is not None else current
    requested = max(current, newer_projected) if operation == "start" and known_setting else amps
    if requested is None and not budget.site_armed(site):
        requested = 80  # Unknown legacy start; retain its conservative envelope.
    if isinstance(requested, bool) or not isinstance(requested, (int, float)) or not float(requested).is_integer() or not 0 <= requested <= 80:
        return _refuse(f"requested rate {requested!r} is not a whole number of amps between 0 and 80")
    profile = context.get("params") or {}
    rate_reduction = operation == "rate" and known_setting and requested <= current
    site_limit_revision = runtime.get("native_site_limits_revision", 0)
    evidence = _site_evidence(hass, entry, runtime, vin, profile,
                              native_entity_id=native_entity_id, native_setting=native)
    evidence["rate_reduction"] = rate_reduction
    # A persisted native-Max capability is not current authority. Starts and
    # rate increases must prove the live native session before reserving EV
    # demand; an absent proof must not silently turn into ordinary headroom.
    maximum = budget.native_max_claim(site)
    native_required = operation == "start" or (operation == "rate" and not rate_reduction)
    if maximum and native_required:
        from .native_battery_flexibility import native_max_coexistence_proof
        native_proof = native_max_coexistence_proof(
            hass, entry, runtime, site, budget)
        if native_proof is None or native_proof[3] not in ("charge", "discharge"):
            raise SiteImportAdmissionDenied("Native Max coexistence authority is unavailable")
        evidence["native_battery_proof"] = native_proof
    budget.observe(vin, watts=evidence["actual_ev_w"], at=evidence["vehicle_at"],
                   meter_at=evidence["meter_at"])
    unit = evidence["unit_w"]
    if not unit:
        if budget.site_armed(site):
            return _refuse("no watts-per-amp figure for this vehicle")
        unit = 900  # No authority is gained from this conservative legacy bound.
    evidence["current_amps"] = int(current) if known_setting else None
    record = {"entry_id": entry.entry_id, "site": site, "identity": identity or entity_id,
              "entity_id": entity_id, "setting_entity_id": entity_id if native_producer and native is not None else getattr(state, "entity_id", None),
              "target_amps": int(requested), "target_w": requested*unit,
              "reserved_w": max(requested, current if known_setting else requested,
                                newer_projected if known_setting else requested)*unit,
              "watts_per_amp": unit, "submitted_at": time.time(), "operation": operation,
              "uncertain": True}

    pairing_keys = ("powerwall_local_energy_site_id", "tesla_energy_site_id",
                    "powerwall_local_din", "powerwall_local_public_key_der")
    def pairing():
        config = {**entry.data, **entry.options}
        return tuple(config.get(key) for key in pairing_keys)
    original_pairing = pairing()
    battery = runtime.get("powerwall_battery_dispatch")
    generation = evidence.get("battery_generation")
    native_proof = (evidence.get("native_battery_proof")
                    if operation == "start" or not evidence.get("rate_reduction") else None)
    owners = context.get("owner_snapshot")
    if owners is None:
        owners = ev_owner_snapshot(hass, entry, vin)
    mode = str(profile.get("owner_mode") or next((owner[3] for owner in owners
        if owner[0] == entry.entry_id), "") or "").lower()
    automated = bool(mode and not mode.startswith(("manual", "boost")))
    def policy_current():
        if not automated:
            return True
        config = {**entry.data, **entry.options}
        optimizer = runtime.get("optimization_coordinator")
        manager = hass.data.get("power_sync_license_manager")
        return (not config.get("monitoring_mode", False)
                and not getattr(optimizer, "_monitoring_mode_active", lambda: False)()
                and (manager is None or manager.permits(entry.entry_id)))

    def native_current():
        if native_proof is None:
            return True
        latest = _site_evidence(hass, entry, runtime, vin, profile,
                                native_entity_id=native_entity_id, native_setting=native)
        if (isinstance(native_proof, tuple) and native_proof
                and native_proof[0] == "native_max_coexistence"):
            from .native_battery_flexibility import native_max_coexistence_proof
            return native_max_coexistence_proof(
                hass, entry, runtime, site, budget) == native_proof
        return latest.get("native_battery_proof") == native_proof

    def valid():
        return ((rate_reduction or runtime.get("native_site_limits_revision", 0) == site_limit_revision)
                and hass.data.get("power_sync", {}).get(entry.entry_id) is runtime
                and ev_owner_snapshot(hass, entry, vin) == owners and policy_current()
                and not runtime.get("powerwall_local_dispatch_stopping")
                and pairing() == original_pairing and native_current()
                and (generation is None or (runtime.get("powerwall_battery_dispatch") is battery
                     and battery.charge_generation == generation))
                and _identity(registry.async_get(entity_id)) == identity
                and read_current()
                and (native is None or native_charge_setting_current(hass, vin, native_entity_id, native))
                and (native is None or state is None
                     or (projected_live := hass.states.get(state.entity_id)) is not None
                     and _number(projected_live.state) == projected)
                and (native is not None or not known_setting
                     or (live := hass.states.get(state.entity_id)) is not None
                     and _number(live.state) == current
                     and 0 <= time.time()-_setting_fresh_at(hass, registry, live) <= 90))

    ticket = await budget.admit_managed(vin, record, evidence, valid)
    if ticket is not None:
        committed.append(ticket)
    if ticket is None or not valid():
        raise SiteImportAdmissionDenied("Waiting for shared site charging headroom")

    # This provider task may be suspended while the battery yields capacity.
    # Fence reconciliation for its entire lifetime, including cancellation.
    # Both managed and native writes take SolarEV before the site lock.
    # Durable reservations plus revision checks also fence journal changes.
    budget.managed_tasks[vin] = asyncio.current_task()
    revision = ticket["revision"]
    def fits(latest):
        now = time.time()
        budget.observe(vin, watts=latest["actual_ev_w"], at=latest["vehicle_at"],
                       meter_at=latest["meter_at"])
        values = [latest.get(k) for k in ("grid_w", "actual_ev_w", "battery_pending_w", "vehicle_at", "meter_at")]
        cap = latest.get("cap_w")
        return (valid() and budget.revision == revision
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values)
                and isinstance(cap, (int, float)) and not isinstance(cap, bool)
                and (math.isfinite(cap) or cap == math.inf)
                and 0 <= now-latest["vehicle_at"] <= 15 and 0 <= now-latest["meter_at"] <= 15
                and abs(latest["vehicle_at"]-latest["meter_at"]) <= 5
                and latest["grid_w"]+budget.unobserved_w(site, exclude_vin=vin)
                    + max(0, ticket["record"]["reserved_w"]-latest["actual_ev_w"])
                    + latest["battery_pending_w"]
                    - (latest["native_flexible_battery_w"] if native_proof is not None else 0.0) <= latest["cap_w"])

    if ticket["battery_generation"] is not None:
        # The reservation is already durable and included in the dispatch
        # controller's config. Reapplying this exact generation lowers its
        # pre-start target without changing the optimiser's owner/deadline.
        try:
            result = await battery.refresh_current_generation(generation)
            if result is None or not valid() or budget.revision != revision:
                raise SiteImportAdmissionDenied("Battery charging generation changed")
            acknowledged_at = result["acknowledged_at"]
            previous_at, settled = None, 0
            for _ in range(20):
                latest = _site_evidence(hass, entry, runtime, vin, profile,
                                        native_entity_id=native_entity_id, native_setting=native)
                at = latest.get("meter_at", 0)
                if not valid() or budget.revision != revision:
                    raise SiteImportAdmissionDenied("Site charging reservation changed")
                if at != previous_at:
                    settled = settled+1 if at > acknowledged_at and fits(latest) else 0
                    previous_at = at
                if settled >= 2:
                    break
                await asyncio.sleep(0.5)
            else:
                raise SiteImportAdmissionDenied("Waiting for measured site charging headroom")
        except asyncio.CancelledError:
            raise
        except SiteImportAdmissionDenied:
            raise
        except Exception as err:
            raise SiteImportAdmissionDenied("Battery charging headroom could not be verified") from err
    if budget.site_armed(site) and not evidence.get("rate_reduction"):
        latest = _site_evidence(hass, entry, runtime, vin, profile,
                                native_entity_id=native_entity_id, native_setting=native)
        if not fits(latest):
            raise SiteImportAdmissionDenied("Site charging headroom changed before submission")
    maximum = budget.native_max_claim(site)
    max_token = ticket["record"].get("native_max_token")
    max_direction = ticket["record"].get("native_max_direction")
    max_coexistence = ticket["record"].get("native_max_ev_coexistence", False)
    if (not valid() or budget.revision != revision
            or (maximum.get("token") if maximum else None) != max_token
            or (maximum.get("direction", "charge") if maximum else None) != max_direction
            or native_max_ev_coexistence(maximum) != max_coexistence):
        raise SiteImportAdmissionDenied("Site charging ownership changed before submission")
    # The provider call follows synchronously in the caller. Keep its task
    # fenced through cancellation; an acknowledgement is not physical draw.
    return True
