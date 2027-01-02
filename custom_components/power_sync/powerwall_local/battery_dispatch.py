"""Renewable local Powerwall dispatch leases for force and optimizer controls.

Thanks to Scotty (cool.scotty) and Brett (Teslemetry). Scotty identified and
tested the timed local command. Unlike tariff-based
dispatch, it requests battery watts directly. Every check uses fresh local
telemetry and the caller's current safety/ownership gates, and sends a new
command only when the running one no longer fits or its lease is ending.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from copy import deepcopy
from uuid import uuid4
from contextlib import suppress
from typing import Any

from ..powerwall_control import ControlTelemetryExpired
from .cloud_dispatch import CLOUD_LEASE_SECONDS, CLOUD_RENEW_SECONDS
from .dispatch_timing import record_telemetry_age, trace_renewal


class DispatchCommandFailed(Exception):
    """Local access/command failed; fallback is safe only after release."""


class _DispatchWindowExpired(ValueError):
    """The dispatch window cannot fit another power request."""


class _ChargeCeilingReached(ValueError):
    """Fresh SOC is at or above the configured charge ceiling."""


class _StaleRenewalTelemetry(ValueError):
    """Telemetry expired before any watts request was submitted."""


class _TelemetryUnreachable(DispatchCommandFailed):
    """The gateway read failed before any new command was prepared."""


class _MissingTelemetryReading(ValueError):
    """A live gateway SOC or power reading was absent from this sample."""


def is_gateway_fault(err: BaseException) -> bool:
    """The gateway failed a read or a command, not a policy check.

    A missing or unreachable reading, a command the gateway did not take, or a
    timeout counts. A signed command that expired before it was sent never
    reached the gateway, so it says nothing about the gateway's health; nor
    does a command stopped because its telemetry aged out before submission.
    """
    from .exceptions import PowerwallCommandExpired, PowerwallUnreachableError
    # Both of these stop a command before it is submitted.
    unsent = (PowerwallCommandExpired, ControlTelemetryExpired)
    if isinstance(err, unsent) or isinstance(err.__cause__, unsent):
        return False
    faults = (_MissingTelemetryReading, DispatchCommandFailed, PowerwallUnreachableError, TimeoutError)
    # A failed cleanup can replace the original gateway fault; keep looking
    # through the exceptions it was raised while handling.
    seen = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        if isinstance(err, faults):
            return not isinstance(err.__cause__, unsent)
        err = err.__context__
    return False


class GridChargingPermissionError(ValueError):
    """A charging request was refused by an explicit permission gate."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


_LOGGER = logging.getLogger(__name__)
# The gateway ends an accepted command by itself after this long, so the battery
# stops even when Home Assistant or its network does not come back.
LEASE_SECONDS = 120
# A signed dispatch command expires this long after signing (transport
# _SIGNATURE_TTL_SECONDS); the gateway cannot start it any later.
DISPATCH_SIGNATURE_TTL_SECONDS = 12
# Network and gateway processing allowance beyond the signature expiry.
_LEASE_BOUND_MARGIN_SECONDS = 3
# google.rpc PERMISSION_DENIED: the gateway refused the request outright.
_GATEWAY_PERMISSION_DENIED = 7
# google.rpc UNIMPLEMENTED: a firmware without the command refuses it for good too.
_GATEWAY_UNIMPLEMENTED = 12
# How often a running dispatch is checked against fresh telemetry. A check sends
# a new command only when the running one no longer fits (see _command_still_fits).
RENEW_SECONDS = 10
# Re-send an unchanged command once this many checks or fewer fit in its lease.
LEASE_REFRESH_CHECKS = 4
CLOUD_LEASE_REFRESH_CHECKS = 2
# Release retries, one per check interval: enough to outlast a full lease plus
# its signature window.
RELEASE_ATTEMPTS = 14
# Keep the running command while it is no more than this above what the limits
# allow, or this far from the requested power.
HOLD_LIMIT_TOLERANCE_W = 100
HOLD_TARGET_TOLERANCE_W = 250
# Re-send a command this old when the measured battery power is not following
# it, in case the gateway ended it early. Also the shortest repeat interval for
# a battery that cannot reach the power, such as one tapering near full.
HOLD_VERIFY_SECONDS = 30
HOLD_FOLLOW_TOLERANCE = .25
TELEMETRY_MAX_AGE_SECONDS = 5
# Shortest pause before re-reading after a renewal skipped an incomplete sample.
TELEMETRY_WAIT_MIN_PAUSE_SECONDS = 1
# After a reading gap releases an optimiser export, re-plan this soon
# rather than waiting for the next five-minute cycle.
TELEMETRY_GAP_REPLAN_SECONDS = 15
TIMED_DISPATCH_MAX_W = 10_000
# LAN signatures accept for 12 s; include the rounded expiry and a guard second.
FIXED_SIGNATURE_BUDGET_SECONDS = 14


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Missing or invalid {label}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Non-finite {label}")
    return result


def _reading(value: Any, label: str) -> float:
    """Read live telemetry; an absent value is typed for renewal recovery."""
    try:
        return _number(value, label)
    except ValueError as err:
        if value is None or isinstance(value, (bool, float)):
            raise _MissingTelemetryReading(str(err)) from None
        raise


def _connection_state_absent(snapshot: Any) -> bool:
    """True only when this sample says nothing about the grid connection.

    grid_status is also None for an unhealthy grid or microgrid, which is
    evidence against discharging rather than a gap in the reading.
    """
    if snapshot.grid_status is not None:
        return False
    dcq = (getattr(snapshot, "raw", None) or {}).get("dcq")
    control = dcq.get("control") if isinstance(dcq, dict) else None
    islanding = control.get("islanding") if isinstance(control, dict) else None
    if not isinstance(islanding, dict):
        return True
    return all(islanding.get(key) in (None, True)
               for key in ("contactorClosed", "gridOK", "microGridOK"))


def _discharge_floor(snapshot: Any, config: dict) -> float:
    """SOC floor for any local discharge: hardware, gateway and optimiser reserve."""
    reserve = _percent(config.get("hardware_backup_reserve", 0), "backup reserve")
    if snapshot.backup_reserve_percent is not None:
        reserve = max(reserve, _number(snapshot.backup_reserve_percent, "gateway reserve"))
    return max(reserve, _percent(config.get("optimization_backup_reserve", .2), "reserve floor"))


def _percent(value: Any, label: str) -> float:
    value = _number(value, label)
    if value <= 1:
        value *= 100
    return max(0.0, min(100.0, value))


def validate_dispatch_config(mode: str, config: dict) -> None:
    """Known policy denials apply even when local telemetry is unavailable."""
    if mode not in ("charge", "discharge"):
        raise ValueError("Unknown dispatch mode")
    maximum = _number(config.get(f"optimization_max_{mode}_w", 5000), f"{mode} limit")
    if maximum <= 0:
        raise ValueError(f"{mode} limit blocks battery dispatch")
    if mode == "charge":
        if config.get("optimization_allow_grid_charge", True) is not True:
            raise GridChargingPermissionError("Grid charging is disabled", "configured_grid_charging_disabled")
        if _percent(config.get("optimization_grid_charge_soc_cap", 1), "charge ceiling") <= 0:
            raise ValueError("Charge ceiling blocks battery dispatch")
    else:
        limit = config.get("optimization_max_grid_export_w")
        if limit is not None and _number(limit, "grid export limit") <= 0:
            raise ValueError("Grid export limit blocks battery dispatch")


def site_grid_limits_w(snapshot: Any, limits_config: dict | None = None) -> tuple[float | None, float | None]:
    """Read signed Tesla site-meter limits in kW from this fresh snapshot.

    Missing fields and Tesla's 1e9 sentinel mean unset. A failed config read
    cannot establish that limits are unset; stop rather than erase a cap.
    """
    raw = getattr(snapshot, "raw", {}) or {}
    config = raw.get("config", {})
    if not isinstance(config, dict):
        raise ValueError("Gateway site limits unavailable")
    info = config.get("site_info", {})
    if not isinstance(info, dict):
        raise ValueError("Gateway site limits unavailable")

    def bound(key: str, sign: int) -> float | None:
        value = info.get(key)
        if value is None:
            return None
        watts = _number(value, "gateway site limit")
        if watts * sign < 0:
            raise ValueError("Invalid gateway site limit sign")
        return None if abs(watts) >= 1e9 else abs(watts) * 1000

    limits = [bound("max_site_meter_power_ac", 1), bound("min_site_meter_power_ac", -1)]
    for index, key in enumerate(("native_site_import_cap_w", "native_site_export_cap_w")):
        value = (limits_config or {}).get(key)
        if value is not None:
            value = _number(value, "recorded site limit")
            if value < 0:
                raise ValueError("Invalid recorded site limit")
            limits[index] = value if limits[index] is None else min(limits[index], value)
    return tuple(limits)



def battery_charge_takes_ev_headroom(snapshot: Any) -> bool:
    """Whether the gateway itself enforces a site import limit right now."""
    try:
        return site_grid_limits_w(snapshot)[0] is not None
    except ValueError:
        return False


def export_discharge_ceiling_w(config: dict, learned_w: Any = None) -> float:
    """Battery-watt ceiling for a local discharge toward a grid-export target.

    The configured maximum is the planning rate. Automatic runs sustained
    exports at Tesla's full rate, which never holds the battery to that rate,
    so its local leg may also cover home load up to the timed-command and
    learned gateway ceilings. Local V1R keeps the configured rate as its hard
    battery limit, and zero still blocks discharge in every mode.
    """
    ceiling = min(TIMED_DISPATCH_MAX_W, _number(config.get("optimization_max_discharge_w", 5000), "discharge limit"))
    if ceiling > 0 and config.get("tesla_control_method") == "auto":
        ceiling = TIMED_DISPATCH_MAX_W
    if learned_w is not None:
        ceiling = min(ceiling, _number(learned_w, "gateway discharge limit"))
    return ceiling


def manual_power_limits_kw(snapshot: Any, config: dict, learned_discharge_w: float | None = None, learned_charge_w: float | None = None) -> dict[str, float]:
    """UI bounds include both the site limit and available battery output."""
    site_import, site_export = site_grid_limits_w(snapshot, config)
    load, solar = _number(snapshot.load_w, "home power"), _number(snapshot.solar_w, "solar power")
    charge = min(TIMED_DISPATCH_MAX_W, _number(config.get("optimization_max_charge_w", 5000), "charge limit"))
    if learned_charge_w is not None:
        charge = min(charge, _number(learned_charge_w, "gateway charge limit"))
    discharge = export_discharge_ceiling_w(config, learned_discharge_w)
    user_import = config.get("optimization_max_grid_import_w")
    # A saved 0 W means no grid import; only blank is unset.
    if user_import is not None:
        site_import = min(site_import if site_import is not None else math.inf, _number(user_import, "import limit"))
    if site_import is not None:
        charge = min(charge, site_import - load + solar)
    user_export = config.get("optimization_max_grid_export_w")
    if user_export is not None:
        site_export = min(site_export if site_export is not None else math.inf, _number(user_export, "export limit"))
    export = min(TIMED_DISPATCH_MAX_W, site_export if site_export is not None else math.inf,
                 discharge + solar - load) if discharge > 0 else 0
    return {"charge_input_max_kw": math.floor(max(0, charge) + 1e-6) / 1000,
            "grid_export_max_kw": math.floor(max(0, export) + 1e-6) / 1000}


def fixed_battery_watts(mode: str, target_w: float, snapshot: Any, config: dict, *, output_mode: str = "fixed") -> float:
    """Admit exact battery watts; never reinterpret them as a grid target.

    An infeasible fixed target is refused, including on renewal. Native limits
    and preferences may not be enforced by a real-power dispatch, so admission
    checks the resulting whole-site flow independently of the gateway ACK.

    ``output_mode="up_to"`` (discharge only) treats target_w as a ceiling: each
    command covers home load less solar, never more than target_w, so the
    battery does not export when solar rises.
    """
    if output_mode not in ("fixed", "up_to") or (output_mode == "up_to" and mode != "discharge"):
        raise ValueError("Invalid battery output mode")
    if type(target_w) not in (int, float) or not math.isfinite(target_w) or target_w < 0:
        raise ValueError("Fixed battery output requires finite non-negative watts")
    policy = dict(config)
    # Zero export prohibits grid export, not supplying the home. Keep legacy
    # force-discharge admission unchanged in validate_dispatch_config().
    policy.pop("optimization_max_grid_export_w", None)
    if target_w != 0:
        validate_dispatch_config(mode, policy)
    maximum = min(TIMED_DISPATCH_MAX_W,
                  _number(config.get(f"optimization_max_{mode}_w", 5000), f"{mode} limit"))
    if target_w > maximum:
        raise ValueError(f"Fixed battery output exceeds the {mode} limit")
    if snapshot.grid_status != "SystemGridConnected":
        raise ValueError("Fixed battery output requires confirmed grid connection")
    soc = _number(snapshot.soc, "battery SOC")
    if not 0 <= soc <= 100:
        raise ValueError("Battery SOC is out of range")
    load, solar = _number(snapshot.load_w, "home power"), _number(snapshot.solar_w, "solar power")
    # Signed PV meters include standby consumption. Preserve that draw in
    # the site-flow calculation rather than rejecting it or clamping it away.
    export_load = load  # a charge keeps the raw reading for its export check
    if load < 0 and (target_w == 0 or output_mode == "up_to" or mode == "charge"):
        # A 0 W hold commands no battery power whatever the home draws, so a
        # negative gateway reading cannot change it. Count it as zero load,
        # which can only overstate site import in the checks below. An up-to
        # discharge follows home demand, so a negative reading means none.
        # For a charge, zero load overstates import and shrinks the
        # spare-solar share; its export check keeps the raw reading so
        # export is never understated (ticket-172: 4000 W refused at Home
        # Load -19 W). Fixed discharge still refuses the reading.
        if not (mode == "charge" and target_w != 0):
            export_load = 0.0
        load = 0.0
    elif load < 0:
        raise ValueError(
            f"Fixed battery output requires coherent load and solar (gateway Home Load: {load:g} W)"
        )
    imported, exported = site_grid_limits_w(snapshot, config)
    software_import = config.get("optimization_max_grid_import_w")
    if software_import is not None:
        value = _number(software_import, "site import limit")
        imported = value if imported is None else min(imported, value)
    site_info = (getattr(snapshot, "raw", {}) or {}).get("config", {}).get("site_info", {})
    if imported is None and target_w == 0 and site_info.get("max_site_meter_power_ac") is not None:
        # A 0 W hold adds no battery import. When the gateway explicitly
        # reports no import limit and PowerSync has none, there is no limit
        # for the home's own draw to breach; the site is left to its owner
        # (ticket 488). A missing field is not proof of "unset".
        imported = math.inf
    if imported is None or imported < 0:
        raise ValueError("Fixed battery output requires a known site import limit")
    # Up-to discharge never exceeds home demand after solar, charging takes
    # energy in and a 0 W hold moves none, so none of them adds battery export:
    # any export is solar's own (ticket 480: an idle hold refused at sunrise).
    no_battery_export = output_mode == "up_to" or mode == "charge" or target_w == 0
    software_export = config.get("optimization_max_grid_export_w")
    if software_export is not None:
        value = _number(software_export, "site export limit")
        if value < 0:
            raise ValueError("Invalid site export limit")
        if not no_battery_export:
            exported = value if exported is None else min(exported, value)
    if no_battery_export:
        # Battery-export permission and PowerSync's export setting do not
        # apply. Only an explicit gateway site limit is still enforced.
        exported = math.inf if exported is None else exported
    else:
        # An unrecognised/unset native bound never grants permission to export.
        exported = 0 if exported is None else exported
        info = (getattr(snapshot, "raw", {}) or {}).get("config", {}).get("site_info", {})
        if info.get("customer_preferred_export_rule") != "battery_ok" or config.get("optimization_allow_battery_export") is False:
            exported = 0
    reserve = _percent(config.get("hardware_backup_reserve", 0), "backup reserve")
    if snapshot.backup_reserve_percent is not None:
        reserve = max(reserve, _number(snapshot.backup_reserve_percent, "gateway reserve"))
    if target_w == 0:
        watts = 0.0  # Explicit battery-output hold; legacy zero still means Max.
    elif mode == "discharge":
        reserve = max(reserve, _percent(config.get("optimization_backup_reserve", .2), "reserve floor"))
        if soc <= reserve:
            raise ValueError("Battery is at its discharge reserve floor")
        watts = min(target_w, max(0.0, load - solar)) if output_mode == "up_to" else target_w
    else:
        if soc >= _percent(config.get("optimization_grid_charge_soc_cap", 1), "charge ceiling"):
            raise _ChargeCeilingReached("Battery is at its charge ceiling")
        permission = getattr(snapshot, "grid_charging_enabled", None)
        if permission is True:
            watts = -target_w
        elif permission is not False:
            # Only a confirmed "off" lets the gateway hold the prohibition
            # between renewals; an unknown state is refused as before.
            raise ValueError("Grid charging permission is unavailable")
        else:
            # Without grid-charging permission, charge only from spare solar,
            # up to the requested watts, so the battery never imports. The
            # user's grid-charging setting is left as they set it.
            watts = -min(target_w, max(0.0, solar - load)) or 0.0  # never a signed zero
    reservation = _number(config.get("native_ev_unobserved_w", 0), "native EV reservation")
    if reservation < 0:
        raise ValueError("Invalid native EV reservation")
    grid = load - solar - watts
    if grid + (reservation if mode == "charge" else 0) > imported + 1e-6:
        raise ValueError("Fixed battery output would exceed the site import limit")
    if min(grid, export_load - solar - watts) < -exported - 1e-6:
        raise ValueError("Fixed battery output would exceed the site export limit or permission")
    return watts


def check_battery_soc_target(power, target, snapshot, config):
    """Explicit target percentages stay percentages, including the value 1."""
    if target is None:
        return
    from .battery_output import BatteryOutputError, check_target_soc
    if power < 0:
        ceiling = _percent(config.get("optimization_grid_charge_soc_cap", 1), "charge ceiling")
        if target > ceiling:
            raise BatteryOutputError("battery_target_above_charge_ceiling")
    else:
        floor = max(_number(config.get("hardware_backup_reserve", 0), "backup reserve"),
                    _percent(config.get("optimization_backup_reserve", .2), "reserve floor"))
        if snapshot.backup_reserve_percent is not None:
            floor = max(floor, _number(snapshot.backup_reserve_percent, "gateway reserve"))
        if target < floor:
            raise BatteryOutputError("battery_target_below_reserve")
    check_target_soc(power, target, snapshot.soc)


def battery_watts(mode: str, target_w: float, snapshot: Any, config: dict, *, target_basis: str = "battery",
                  output_mode: str = "fixed") -> float:
    """Convert a grid-export target or charging rate into safe battery watts.

    Zero target is the existing manual 'device maximum' sentinel, resolved by
    the caller. Positive discharge includes home load less solar generation.
    The export envelope clamps target_w before this function is called.
    """
    if target_basis == "battery_output":
        return fixed_battery_watts(mode, target_w, snapshot, config, output_mode=output_mode)
    if output_mode != "fixed":
        raise ValueError("Battery output mode requires a battery output target")
    validate_dispatch_config(mode, config)
    if (target_basis not in ("battery", "grid_import", "grid_export")
            or (target_basis == "grid_import" and mode != "charge")
            or (target_basis == "grid_export" and mode != "discharge")):
        raise ValueError("Invalid dispatch target basis")
    target = _number(target_w, "power target")
    soc = _reading(snapshot.soc, "battery SOC")
    if not 0 <= soc <= 100:
        raise ValueError("Battery SOC is out of range")
    if snapshot.grid_status != "SystemGridConnected":
        raise ValueError("Local dispatch requires confirmed grid connection")
    if target <= 0:
        raise ValueError("Local dispatch requires a positive power target")
    load = _reading(snapshot.load_w, "home power")
    solar = _reading(snapshot.solar_w, "solar power")
    site_import, site_export = site_grid_limits_w(snapshot, config)
    reserve = _percent(config.get("hardware_backup_reserve", 0), "backup reserve")
    if snapshot.backup_reserve_percent is not None:
        reserve = max(reserve, _number(snapshot.backup_reserve_percent, "gateway reserve"))
    if mode == "discharge":
        reserve = _discharge_floor(snapshot, config)
        if soc <= reserve:
            raise ValueError("Battery is at its discharge reserve floor")
        limit = config.get("optimization_max_grid_export_w")
        if limit is not None:
            target = min(target, _number(limit, "grid export limit"))
        if site_export is not None:
            target = min(target, site_export)
        if target <= 0:
            raise ValueError("Grid export limit blocks force discharge")
        maximum = export_discharge_ceiling_w(config, config.get("gateway_discharge_limit_w"))
        if maximum <= 0:
            raise ValueError("Discharge limit must be positive")
        return max(0.0, min(maximum, target + load - solar))
    if mode != "charge":
        raise ValueError("Unknown dispatch mode")
    ceiling = _percent(config.get("optimization_grid_charge_soc_cap", 1), "charge ceiling")
    if soc >= ceiling:
        raise _ChargeCeilingReached("Battery is at its charge ceiling")
    if config.get("optimization_allow_grid_charge", True) is not True:
        raise GridChargingPermissionError("Grid charging is disabled", "configured_grid_charging_disabled")
    maximum = min(TIMED_DISPATCH_MAX_W, _number(config.get("optimization_max_charge_w", 5000), "charge limit"))
    import_limit = config.get("optimization_max_grid_import_w")
    # Blank is an automatic (unset) site import cap; a saved 0 W means no grid import.
    headroom = maximum if import_limit is None else _number(import_limit, "grid import limit") - load + solar
    if site_import is not None:
        headroom = min(headroom, site_import - load + solar)
    if target_basis == "battery" and battery_charge_takes_ev_headroom(snapshot):
        # The home battery takes precedence over the cars (owner's rule,
        # 2026-12-22). A car's reservation for demand not yet seen never
        # refuses or shrinks the battery's charge; the EV controllers fit
        # the cars around the battery instead. Measured load (which already
        # includes any charging car) still bounds the charge against the
        # configured and recorded import limits, and the gateway enforces
        # its own site limit physically. Even an unknown reservation (an
        # unloaded budget after a restart reads infinite) cannot refuse
        # the battery here. Without a gateway limit the reservation still
        # protects the connection.
        reservation = 0.0
    else:
        reservation = _number(config.get("native_ev_unobserved_w", 0), "native EV reservation")
        if reservation < 0:
            raise ValueError("Invalid native EV reservation")
    if target_basis == "grid_import":
        if headroom < 0:
            # Do not pin the battery at zero output while uncontrolled loads
            # exceed the hard connection bound. Release to native operation.
            raise ValueError("Home load exceeds the grid import limit")
        # Home and EV demand share this grid target. Never turn a charging
        # request into discharging when uncontrolled demand already exceeds it.
        power = max(0.0, min(target - load + solar - reservation, maximum, headroom - reservation))
        return -power
    power = min(target, maximum, headroom - reservation)
    if power <= 0:
        _LOGGER.warning(
            "Battery charge refused for import headroom: import limit %s W, site import cap %s W, "
            "home load %.0f W, solar %.0f W, headroom %.0f W, unobserved EV reservation %.0f W",
            import_limit, site_import, load, solar, headroom, reservation)
        raise ValueError("No grid import headroom for battery charging")
    return -power


class LocalBatteryDispatch:
    """Serialize requests and release on expiry, failed renewal or shutdown.

    persist() records intent BEFORE the first command. stop() clears it only
    after the specific resume acknowledgement. A lost process can leave at
    most one LEASE_SECONDS hardware lease; restart cleanup never replays power.
    """

    def __init__(self, client, config, allowed, persist, stopped, guarded_write=None, acknowledged=None, failed=None,
                 cleanup_allowed=None, settings_write_allowed=None, gateway_fault=None):
        self.client = client
        # Called as soon as a renewal fails because the gateway faulted, before
        # cleanup runs, so a cleanup that also fails cannot skip the hold.
        self.gateway_fault = gateway_fault
        self.config = config
        self.allowed = allowed
        self.persist = persist
        self.stopped = stopped
        self.guarded_write = guarded_write
        self.acknowledged = acknowledged
        self.failed = failed
        self._cleanup_allowed = cleanup_allowed or (lambda: True)
        self._settings_write_allowed = settings_write_allowed or (lambda: True)
        self._lock = asyncio.Lock()
        self._task = None
        self._cleanup_task = None
        self._deadline = 0.0
        self._mode = ""
        self._target = 0.0
        self._target_basis = "battery"
        self._output_mode = "fixed"
        self.grid_import_estimate_w = None
        self.pending = False
        self.releasing = False
        self.power_acceptance_until = 0.0
        self.resume_acceptance_until = 0.0
        self._command_may_have_reached = False
        self._site_limits = None
        self._generation = 0
        self._last_watts = 0.0
        self._pending_watts = None
        self._grid_charge_restore = None
        self._prepare_grid = False
        self._resume_confirmed = False
        # Wall-clock time after which no power request this controller (or a
        # previous process) could have sent can still be running on the gateway.
        self._lease_possible_until = 0.0
        self._snapshot_check = None
        self.completion_reason = None
        # The renewal released because a gateway reading was missing or did
        # not connect. A new start must pass every check on fresh telemetry.
        self.released_for_telemetry_gap = False
        # The renewal released because the gateway failed: a missing reading,
        # a read that did not connect, or a command it did not take.
        self.released_for_gateway_fault = False
        self._lease_until = 0.0
        # The start() whose accepted command is running, if any.
        self._lease_generation = None
        self._commanded_at = 0.0
        self._force_write = False
        self._telemetry_wait_used = False
        self._renewal_sample = None

    @property
    def grid_charge_restore(self):
        return deepcopy(self._grid_charge_restore)

    @property
    def charge_generation(self):
        """Only an active grid-following charge may lend EV headroom."""
        if self.pending and self._mode == "charge" and self._target_basis == "grid_import":
            return self._generation
        return None

    @property
    def prospective_charge_w(self):
        """Accepted and possibly submitted draw, including an ACK in flight."""
        return max((max(0.0, -value) for value in (self._last_watts, self._pending_watts)
                    if value is not None), default=0.0)

    def _note_gateway_fault(self, err):
        """Record a gateway fault before cleanup, which can itself fail."""
        self.released_for_gateway_fault = is_gateway_fault(err)
        if self.released_for_gateway_fault and self.gateway_fault is not None:
            from .control_method import is_permission_refusal
            try:
                if is_permission_refusal(err):
                    # Not permitted (firmware 27.2.0): the caller holds local for a day.
                    self.gateway_fault(refused=True)
                else:
                    self.gateway_fault()
            except Exception:
                _LOGGER.exception("Could not record the Powerwall gateway fault")

    async def refresh_current_generation(self, expected_generation):
        """Apply the current reservation without replacing owner or deadline."""
        async with self._lock:
            if (expected_generation is None or self.charge_generation != expected_generation
                    or time.monotonic() >= self._deadline):
                return None
            # The caller needs the gateway to acknowledge the exact reservation.
            self._force_write = True
            try:
                watts = await self._write_with_limit_retry()
            except BaseException as err:
                if isinstance(err, Exception):
                    self._note_gateway_fault(err)
                await self._cancel_task()
                await self._release()
                raise
            finally:
                self._force_write = False
            return {"generation": self._generation, "battery_power_w": watts,
                    "acknowledged_at": time.time()}

    def assume_pending(self, *, grid_charge_restore=None):
        """Recover durable intent without replaying its power request."""
        if grid_charge_restore is not None:
            r = grid_charge_restore
            if (not isinstance(r, dict) or r.get("original") is not True
                    or not isinstance(r.get("owner"), str) or not r["owner"]
                    or r.get("din") != getattr(self.client, "_din", None)
                    or r.get("phase") not in ("pending", "applied", "restoring")
                    or type(r.get("acceptance_until")) not in (int, float)
                    or not math.isfinite(r["acceptance_until"]) or r["acceptance_until"] < 0):
                raise ValueError("Local grid charging recovery record is invalid")
            self._grid_charge_restore = deepcopy(r)
        self.pending = True
        self._resume_confirmed = False
        self._command_may_have_reached = True
        # Anything a previous owner sent was signed before now.
        ttl = self._signature_ttl()
        lease = CLOUD_LEASE_SECONDS if ttl > DISPATCH_SIGNATURE_TTL_SECONDS else LEASE_SECONDS
        self._lease_possible_until = max(self._lease_possible_until,
            time.time() + ttl + _LEASE_BOUND_MARGIN_SECONDS + lease)

    def _cloud_route(self) -> bool:
        """True while dispatch is relayed by Tesla's cloud (optimiser subscribers)."""
        return getattr(self.client, "dispatch_route", "local") == "cloud"

    def _signature_ttl(self) -> int:
        ttl = getattr(self.client, "dispatch_signature_ttl_seconds", None)
        return ttl if type(ttl) is int and ttl > 0 else DISPATCH_SIGNATURE_TTL_SECONDS

    def _fixed_signature_budget(self) -> int:
        ttl = self._signature_ttl()
        return FIXED_SIGNATURE_BUDGET_SECONDS if ttl <= DISPATCH_SIGNATURE_TTL_SECONDS else ttl + 2

    def _lease_seconds(self) -> int:
        # Fewer, longer cloud leases keep the number of Tesla cloud calls down.
        return CLOUD_LEASE_SECONDS if self._cloud_route() else LEASE_SECONDS

    def _renew_seconds(self) -> int:
        # Check on the cloud cadence only when the accepted lease leaves room
        # for a missed check. A command near the deadline can be shorter.
        accepted = getattr(self, "_accepted_lease_seconds", 0)
        if self._cloud_route() and accepted >= CLOUD_RENEW_SECONDS * (CLOUD_LEASE_REFRESH_CHECKS + 1):
            return CLOUD_RENEW_SECONDS
        return RENEW_SECONDS

    def _command_still_fits(self, watts, target, snapshot, config, remaining) -> bool:
        """True when the running command can continue without a new write.

        Every write is a signed request the gateway must act on, so an
        unchanged command is not repeated. ``watts`` is what fresh telemetry
        and the current limits would request now.
        """
        if (self._force_write or self._lease_generation != self._generation
                or self._pending_watts is not None):
            return False
        now = time.monotonic()
        checks = CLOUD_LEASE_REFRESH_CHECKS if self._cloud_route() else LEASE_REFRESH_CHECKS
        # A lease that already reaches the deadline has nothing to extend.
        if (self._lease_until - now < checks * self._renew_seconds()
                and now + remaining > self._lease_until + 1):
            return False
        measured = snapshot.battery_w
        if (now - self._commanded_at >= HOLD_VERIFY_SECONDS and type(measured) in (int, float)
                and not abs(measured - self._last_watts) <= max(
                    HOLD_TARGET_TOLERANCE_W, HOLD_FOLLOW_TOLERANCE * abs(self._last_watts))):
            return False
        running, wanted = abs(self._last_watts), abs(watts)
        if self._target_basis == "battery_output":
            # An exact output: too little can breach a site limit as well as
            # too much (a solar-only charge that leaves solar to export).
            return abs(running - wanted) <= HOLD_LIMIT_TOLERANCE_W
        # The most the limits allow, whatever power was requested. A
        # target below the request was itself cut by the network envelope.
        ceiling = target if target < self._target else TIMED_DISPATCH_MAX_W * 10
        allowed = abs(battery_watts(self._mode, ceiling, snapshot, config,
                                    target_basis=self._target_basis))
        if running > allowed + HOLD_LIMIT_TOLERANCE_W:
            return False
        return abs(running - wanted) <= HOLD_TARGET_TOLERANCE_W

    def _permission_refused(self, operation: str) -> bool:
        """The gateway explicitly refused this exact request as not permitted."""
        refusal = getattr(self.client, "last_dispatch_refusal", None)
        return (isinstance(refusal, dict) and refusal.get("operation") == operation
                and refusal.get("code") in (_GATEWAY_PERMISSION_DENIED, _GATEWAY_UNIMPLEMENTED))

    def _device_discharge_limit(self) -> float:
        return self._device_limit("discharge")

    def _device_limit(self, mode: str) -> float:
        value = getattr(self.client, f"dispatch_{mode}_limit_w", None)
        return _number(value, "gateway dispatch limit") if value is not None else math.inf

    async def check_tariff_fallback(self, mode: str) -> None:
        """A full-rate tariff cannot enforce a native site-meter bound.

        Require fresh, explicit unset evidence even after reload: an unknown
        or failed read cannot erase a previously configured installer limit.
        """
        if (self.config().get("native_ev_rate_armed")
                or _number(self.config().get("native_ev_unobserved_w", 0), "native EV reservation") > 0):
            raise ValueError("Tariff fallback cannot enforce reserved EV headroom")
        # Tariff forcing has no wattage control. A learned native ceiling
        # cannot be guaranteed by the configured optimiser power setting.
        if math.isfinite(self._device_limit(mode)):
            raise ValueError("Tariff fallback cannot enforce the learned gateway dispatch limit")
        try:
            snapshot = await self.client.get_snapshot()
            limits = site_grid_limits_w(snapshot)
            info = (getattr(snapshot, "raw", {}) or {}).get("config", {}).get("site_info", {})
            key = "max_site_meter_power_ac" if mode == "charge" else "min_site_meter_power_ac"
            if info.get(key) is None:
                raise ValueError("Gateway site limits unavailable")
            if limits[0 if mode == "charge" else 1] is not None:
                raise ValueError("Tariff fallback cannot enforce the gateway site limit")
            if (self.config().get("native_ev_rate_armed")
                    or _number(self.config().get("native_ev_unobserved_w", 0), "native EV reservation") > 0):
                raise ValueError("Tariff fallback cannot enforce reserved EV headroom")
        except Exception as err:
            raise ValueError("Tariff fallback blocked by gateway site limits or unavailable limit evidence") from err

    async def native_max_discharge_available(self) -> bool:
        """Explicit Max may use Tesla's full-rate tariff actuator.

        The learned timed-command ceiling belongs to a different actuator.
        A software export cap still requires local watts unless a fresh native
        site-meter cap is at least as restrictive. Never infer an unset cap
        from a failed or missing configuration read.
        """
        config = self.config()
        validate_dispatch_config("discharge", config)
        try:
            snapshot = await self.client.get_snapshot()
        except Exception:
            return False
        config = self.config()
        # Reuse SOC, reserve, connection and configuration denials, without
        # passing the learned local-command ceiling to native tariff control.
        battery_watts("discharge", 1, snapshot, config)
        _, native_export = site_grid_limits_w(snapshot)
        info = (getattr(snapshot, "raw", {}) or {}).get("config", {}).get("site_info", {})
        if info.get("min_site_meter_power_ac") is None:
            return False
        configured = config.get("optimization_max_grid_export_w")
        if configured is not None:
            configured = _number(configured, "grid export limit")
            if native_export is None or native_export > configured:
                return False
        return True

    async def start(self, mode: str, target_w: float, duration_seconds: int, *, allowed=None, guarded_write=None, target_basis="battery", prepare_grid_charging=False, snapshot_check=None, deadline_monotonic=None,
                    output_mode="fixed") -> dict:
        if type(duration_seconds) is not int or not 1 <= duration_seconds <= 86400:
            raise ValueError("Invalid local dispatch duration")
        if (target_basis not in ("battery", "grid_import", "grid_export", "battery_output")
                or (target_basis == "grid_import" and mode != "charge")
                or (target_basis == "grid_export" and mode != "discharge")):
            raise ValueError("Invalid dispatch target basis")
        if output_mode not in ("fixed", "up_to") or (output_mode == "up_to" and (
                target_basis != "battery_output" or mode != "discharge")):
            raise ValueError("Invalid battery output mode")
        # Discharge has always targeted grid export. Keep the original default
        # as an input alias while reporting the physical quantity accurately.
        if mode == "discharge" and target_basis == "battery":
            target_basis = "grid_export"
        async with self._lock:
            await self._cancel_task()
            if self._grid_charge_restore and (self._grid_charge_restore["phase"] != "applied"
                    or mode != "charge" or not prepare_grid_charging):
                self._schedule_grid_cleanup()
                raise ValueError("Local grid charging restoration must finish before a new owner")
            self._generation += 1
            self._prepare_grid = prepare_grid_charging is True
            self._snapshot_check = snapshot_check
            if allowed is not None:
                self.allowed = allowed
            self.guarded_write = guarded_write
            self._mode, self._target = mode, target_w
            self._target_basis = target_basis
            self._output_mode = output_mode
            self.completion_reason = None
            self.released_for_telemetry_gap = False
            self.released_for_gateway_fault = False
            self._deadline = time.monotonic() + duration_seconds
            if deadline_monotonic is not None:
                if (target_basis != "battery_output" or type(deadline_monotonic) not in (int, float)
                        or not math.isfinite(deadline_monotonic) or deadline_monotonic <= time.monotonic()
                        or deadline_monotonic > self._deadline):
                    raise ValueError("Invalid fixed output deadline")
                self._deadline = deadline_monotonic
            self.pending = True
            try:
                await self.persist()
                try:
                    watts = await self._write_with_limit_retry()
                except _MissingTelemetryReading:
                    if mode != "discharge" or target_basis == "battery_output":
                        raise
                    # An incomplete sample requested nothing. Read once more
                    # before failing; every admission check runs again.
                    await asyncio.sleep(TELEMETRY_WAIT_MIN_PAUSE_SECONDS)
                    watts = await self._write_with_limit_retry()
            except BaseException:
                await self._release()
                raise
            self._task = asyncio.create_task(self._renew())
            return {"success": True, "command_status": "accepted", "battery_power_w": watts,
                    "requested_power_w": target_w, "power_target_basis": target_basis,
                    "output_mode": output_mode,
                    "gateway_charge_limit_w": self._device_limit("charge") if mode == "charge" and math.isfinite(self._device_limit("charge")) else None,
                    "gateway_discharge_limit_w": self._device_discharge_limit() if mode == "discharge" and math.isfinite(self._device_discharge_limit()) else None,
                    "control_path": "powerwall_local_dispatch"}

    async def _write_with_limit_retry(self, *, retry_stale_snapshot=False) -> float:
        previous_limit = self._device_limit(self._mode)
        try:
            return await self._write(retry_stale_snapshot=retry_stale_snapshot)
        except DispatchCommandFailed:
            if self._target_basis == "battery_output":
                raise  # A fixed request must not become a lower-power retry.
            current_limit = self._device_limit(self._mode)
            if not 0 < current_limit < previous_limit:
                raise
            # Keep ownership and the original deadline. Only a typed resume
            # permits one retry with fresh telemetry and current safety gates.
            await self._release(retain_intent=True)
            await self.persist()
            return await self._write()

    def _grid_value(self, config):
        reader = getattr(self.client, "native_grid_charging_reading", None)
        if callable(reader):
            value = reader(config).disallowed
            return value if type(value) is bool else None
        info = config.get("site_info") if isinstance(config, dict) else None
        value = info.get("disallow_charge_from_grid_with_solar_installed", False) if isinstance(info, dict) else None
        return value if type(value) is bool else None

    async def _grid_mutation(self, command):
        # Cancellation cannot prove the signed request did not reach Tesla.
        task = asyncio.create_task(command)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    break
            with suppress(BaseException):
                task.result()
            raise

    def _check_settings_write_allowed(self):
        if getattr(self, "_settings_write_allowed", lambda: True)() is not True:
            raise ValueError("Local Powerwall settings writes are suspended during settings recovery")

    async def _write_grid_setting(self, target):
        self._check_settings_write_allowed()
        record = self._grid_charge_restore
        generation = self._generation
        checked = None
        sample = None
        sample_at = None
        def validate(config):
            nonlocal checked
            checked = deepcopy(config)  # Transport edits its working copy next.
            return self._grid_value(checked) is (not target)
        def fence():
            self._check_settings_write_allowed()
            if (not self._cleanup_allowed() or getattr(self.client, "local_access_enabled", True) is not True
                    or self._grid_charge_restore is not record or not self.pending
                    or generation != self._generation
                    or record["din"] != getattr(self.client, "_din", None)):
                raise ValueError("Local grid charging owner changed")
            if not target:
                if (not self._prepare_grid or self._mode != "charge"
                        or self.config().get("optimization_allow_grid_charge") is not True
                        or not self.allowed("charge") or time.monotonic() >= self._deadline
                        or sample is None
                        or not 0 <= time.monotonic() - sample_at <= TELEMETRY_MAX_AGE_SECONDS):
                    raise ValueError("Local grid charging enable policy changed")
                self._check_site_limits(sample)
                battery_watts("charge", self._target, sample, self.config(), target_basis=self._target_basis)
        async def submitted(until):
            nonlocal sample, sample_at
            if not target:
                sample_at = time.monotonic()
                refresh = getattr(self.client, "get_control_snapshot", None)
                sample = await (refresh(checked) if callable(refresh) else self.client.get_snapshot())
                actual = getattr(sample, "observed_monotonic", None)
                if type(actual) in (int, float) and sample_at <= actual <= time.monotonic():
                    sample_at = actual
                fence()
            fence()
            if type(until) not in (int, float) or not math.isfinite(until) or until < 0:
                raise ValueError("Local grid charging acceptance deadline is invalid")
            record["acceptance_until"] = until
            await self.persist()  # Exact signed lifetime precedes any submission.
        written = await self._grid_mutation(self.client._transport.write_config(
            self.client._din, {"site_info.disallow_charge_from_grid_with_solar_installed": target},
            before_write=fence, validate_config=validate, before_submit=submitted))
        current = await self.client._transport.read_config(self.client._din)
        if written is not True or self._grid_value(current) is not target:
            raise ValueError("Local grid charging setting readback is unconfirmed")
        record["acceptance_until"] = 0
        record["phase"] = "restoring" if target else "applied"
        await self.persist()

    async def _prepare_grid_charging(self, snapshot):
        enabled = getattr(snapshot, "grid_charging_enabled", None)
        if (self._grid_charge_restore and self._grid_charge_restore["din"]
                != getattr(self.client, "_din", None)):
            raise ValueError("Local grid charging gateway changed")
        if enabled is True:
            if self._grid_charge_restore and self._grid_charge_restore["phase"] != "applied":
                raise ValueError("Local grid charging recovery remains pending")
            return False
        if self._grid_charge_restore:
            # A user disabled it again. Do not fight that edit on renewal.
            raise GridChargingPermissionError("Owned local grid charging permission changed",
                "grid_charging_not_permitted" if enabled is False else "grid_charging_permission_unknown")
        if (enabled is not False or not self._prepare_grid
                or self.config().get("optimization_allow_grid_charge") is not True
                or not self.allowed("charge")):
            raise GridChargingPermissionError("Local grid charging is disabled or unknown",
                "grid_charging_not_permitted" if enabled is False else "grid_charging_permission_unknown")
        battery_watts("charge", self._target, snapshot, self.config(), target_basis=self._target_basis)
        self._check_settings_write_allowed()
        din = getattr(self.client, "_din", None)
        if not isinstance(din, str) or not din:
            raise ValueError("Local grid charging gateway identity is unavailable")
        self._grid_charge_restore = {"owner": uuid4().hex, "din": din, "original": True,
                                     "phase": "pending", "acceptance_until": 0}
        self._resume_confirmed = False
        await self.persist()  # Immutable baseline before even beginning the write.
        await self._write_grid_setting(False)
        return True

    async def _restore_grid_charging(self, restore_via_cloud=None):
        record = self._grid_charge_restore
        if record is None:
            return
        if (not self._cleanup_allowed() or record["din"] != getattr(self.client, "_din", None)):
            raise ValueError("Local grid charging recovery gateway changed")
        if record["acceptance_until"] > time.time():
            raise ValueError("Local grid charging signed write may still arrive; recovery retained")
        try:
            config = await self.client._transport.read_config(self.client._din)
        except Exception:
            if restore_via_cloud is None:
                raise
            config = None
        if not self._cleanup_allowed():
            raise ValueError("Local grid charging recovery owner changed")
        value = self._grid_value(config)
        if value is False:
            record["phase"] = "restoring"
            await self.persist()
            try:
                await self._write_grid_setting(True)
                value = True
            except Exception:
                if restore_via_cloud is None or record["acceptance_until"] > time.time():
                    raise
                value = None
        # A failed local config path must not also be the only way out of it.
        # Only an explicit Tariff transition supplies this recovery callback.
        if value is not True and restore_via_cloud is not None:
            generation = self._generation
            def current_owner():
                return (self._cleanup_allowed() and self.pending and self._resume_confirmed
                        and not self._command_may_have_reached
                        and self._grid_charge_restore is record and self._generation == generation
                        and record['din'] == getattr(self.client, '_din', None)
                        and record['acceptance_until'] <= time.time())
            if not current_owner():
                raise ValueError('Local grid charging recovery owner changed')
            confirmed = await self._grid_mutation(restore_via_cloud(deepcopy(record), current_owner))
            if confirmed is not True or not current_owner():
                raise ValueError('Cloud grid charging restoration is unconfirmed; cleanup remains pending')
        elif value is not True:
            raise ValueError("Local grid charging restoration readback is unknown")
        self._grid_charge_restore = None
        try:
            await self.persist()
        except BaseException:
            self._grid_charge_restore = record
            raise

    def _check_site_limits(self, snapshot):
        limits = site_grid_limits_w(snapshot)
        if self._site_limits is not None and any(
            old is not None and new is None for old, new in zip(self._site_limits, limits)
        ):
            # Explicit sentinel values can clear a configured bound; partial
            # config responses cannot silently turn a known bound into unset.
            info = (getattr(snapshot, "raw", {}) or {}).get("config", {}).get("site_info", {})
            for old, new, key in zip(self._site_limits, limits, ("max_site_meter_power_ac", "min_site_meter_power_ac")):
                if old is not None and new is None and info.get(key) is None:
                    raise ValueError("Gateway site limits unavailable")
        self._site_limits = limits
    async def _dispatch_snapshot(self, timeout):
        observed_at = time.monotonic()
        try:
            async with asyncio.timeout(timeout):
                snapshot = await self.client.get_snapshot()
        except Exception as err:
            if timeout is not None:
                raise ValueError("Fresh Powerwall telemetry unavailable for renewal") from err
            raise _TelemetryUnreachable("Local Powerwall telemetry is unavailable") from err
        actual = getattr(snapshot, "observed_monotonic", None)
        if type(actual) in (int, float) and observed_at <= actual <= time.monotonic():
            observed_at = actual
        age = time.monotonic() - observed_at
        if age > TELEMETRY_MAX_AGE_SECONDS:
            record_telemetry_age("snapshot_age", age)
            raise _StaleRenewalTelemetry("Local dispatch telemetry aged out before command")
        return snapshot, observed_at

    async def _write(self, *, retry_stale_snapshot=False) -> float:
        was_cloud = self._cloud_route()
        try:
            return await self._write_once(retry_stale_snapshot=retry_stale_snapshot)
        except (_StaleRenewalTelemetry, ControlTelemetryExpired):
            switched = not was_cloud and self._cloud_route()
            if not (retry_stale_snapshot or switched) or not self.allowed(self._mode):
                raise
            remaining = self._deadline - time.monotonic()
            if self._target_basis == "battery_output":
                remaining -= self._fixed_signature_budget()
            if remaining < 1:
                raise
        # Share one stale-telemetry retry across acquisition and submission.
        # Recompute the request and admission checks against the fresh sample.
        return await self._write_once(snapshot_timeout=min(TELEMETRY_MAX_AGE_SECONDS, remaining))

    async def _write_once(self, *, retry_stale_snapshot=False, snapshot_timeout=None) -> float:
        if self._target_basis != "battery_output":
            validate_dispatch_config(self._mode, self.config())
        if not self.allowed(self._mode):
            raise ValueError("Local dispatch blocked by control ownership or safety policy")
        # The cloud route may need Remote Service Access opened first: do it
        # before sampling, so its round trips don't age the telemetry.
        prepare = getattr(self.client, "prepare_dispatch_route", None)
        if prepare is not None:
            try:
                await prepare()
            except Exception as err:  # noqa: BLE001 - the dispatch reports any refusal itself
                _LOGGER.debug("Could not prepare the battery dispatch route: %s", err)
        # Preparation can age telemetry. At most one successful enable is
        # possible for this owner, so reacquire the whole sample before watts.
        for _ in range(2):
            self._renewal_sample = None
            try:
                snapshot, observed_at = await self._dispatch_snapshot(snapshot_timeout)
            except _StaleRenewalTelemetry as err:
                if not retry_stale_snapshot:
                    raise ValueError(str(err)) from err
                raise
            self._renewal_sample = (snapshot, observed_at)
            self._check_site_limits(snapshot)
            # Fixed output never changes grid-charging permission: without it,
            # a charge target uses spare solar only (see fixed_battery_watts).
            if (self._mode != "charge" or self._target_basis == "battery_output"
                    or not await self._prepare_grid_charging(snapshot)):
                break
            # A settings mutation needs its own readback. Preserve that path
            # and disable any further stale-telemetry retry in this attempt.
            retry_stale_snapshot = False
            snapshot_timeout = None
        else:
            raise ValueError("Local grid charging preparation did not settle")
        config = self.config()
        if not self.allowed(self._mode):
            raise ValueError("Local dispatch blocked by control ownership or safety policy")
        remaining = min(self._lease_seconds(), (math.floor if self._target_basis == "battery_output" else math.ceil)(self._deadline - time.monotonic()) - (self._fixed_signature_budget() if self._target_basis == "battery_output" else 0))
        if remaining < 1:
            raise _DispatchWindowExpired("Local dispatch window expired")

        async def write(target):
            # Recheck after the network-envelope await and before the command.
            if not self.allowed(self._mode):
                raise ValueError("Local dispatch safety policy changed")
            age = time.monotonic() - observed_at
            record_telemetry_age("pre_command_age", age)
            if age > TELEMETRY_MAX_AGE_SECONDS:
                raise ValueError("Local dispatch telemetry aged out before command")
            remaining = min(self._lease_seconds(), (math.floor if self._target_basis == "battery_output" else math.ceil)(self._deadline - time.monotonic()) - (self._fixed_signature_budget() if self._target_basis == "battery_output" else 0))
            if remaining < 1:
                raise _DispatchWindowExpired("Local dispatch window expired before command")
            current_config = dict(self.config())
            if self._snapshot_check is not None:
                self._snapshot_check(snapshot, observed_at)
            limit_key = f"optimization_max_{self._mode}_w"
            current_config[limit_key] = min(
                _number(current_config.get(limit_key, 5000), f"{self._mode} limit"),
                self._device_limit(self._mode),
            )
            # An Automatic export ceiling replaces the planning rate, so it
            # needs the learned gateway limit separately.
            if math.isfinite(self._device_limit(self._mode)):
                current_config[f"gateway_{self._mode}_limit_w"] = self._device_limit(self._mode)
            watts = battery_watts(self._mode, target, snapshot, current_config, target_basis=self._target_basis,
                                  output_mode=self._output_mode)
            if self._command_still_fits(watts, target, snapshot, current_config, remaining):
                self._telemetry_wait_used = False
                self._note_grid_import_estimate(snapshot)
                if self.acknowledged is not None:
                    await self.acknowledged(
                        self._last_watts, max(0, math.floor(self._lease_until - time.monotonic())))
                return True
            self._command_may_have_reached = True
            self._resume_confirmed = False
            self._pending_watts = watts
            submitted_at = time.monotonic()
            previous_lease_bound = self._lease_possible_until
            self._lease_possible_until = max(previous_lease_bound,
                time.time() + self._signature_ttl() + _LEASE_BOUND_MARGIN_SECONDS + remaining)
            was_cloud = self._cloud_route()
            try:
                if self._target_basis == "battery_output":
                    async def stage(expires_at):
                        if expires_at + 1 + remaining > time.time() + self._deadline - time.monotonic():
                            raise ValueError("Fixed output signature would exceed its deadline")
                        self.power_acceptance_until = max(self.power_acceptance_until, expires_at + 1)
                        await self.persist()

                    def final_guard():
                        if not self.allowed(self._mode):
                            raise ValueError("Fixed output authority changed before submission")
                        now = time.monotonic()
                        age = now - observed_at
                        record_telemetry_age("pre_submission_age", age)
                        if now >= self._deadline:
                            raise ValueError("Fixed output deadline reached before submission")
                        if age > TELEMETRY_MAX_AGE_SECONDS:
                            raise ControlTelemetryExpired("Fixed output telemetry aged out before submission")

                    accepted = await self.client.dispatch_battery_power(watts, remaining, before_submit=stage, before_write=final_guard)
                else:
                    accepted = await self.client.dispatch_battery_power(watts, remaining)
            except ControlTelemetryExpired as err:
                # The first dispatch after a restart can be refused locally,
                # then outlive its sample while Remote Service Access opens for
                # the cloud route. Nothing ran: _write samples again and sends
                # it through the cloud at once (ticket-276).
                if retry_stale_snapshot or (not was_cloud and self._cloud_route()):
                    raise
                raise DispatchCommandFailed("Local battery dispatch stopped before submission") from err
            except Exception as err:
                raise DispatchCommandFailed("Local battery dispatch transport failed") from err
            if not accepted:
                failure = DispatchCommandFailed("Gateway did not acknowledge local battery dispatch")
                if self._permission_refused("power"):
                    # Refused outright, so this request can never run.
                    self._lease_possible_until = previous_lease_bound
                    failure.permission_refused = True
                raise failure
            self._last_watts = watts
            self._pending_watts = None
            # The gateway runs this command until at least this time.
            self._lease_until = submitted_at + remaining
            self._lease_generation = self._generation
            self._commanded_at = submitted_at
            _LOGGER.debug("Powerwall battery command accepted: %.0f W for %d s", watts, remaining)
            self._accepted_lease_seconds = remaining
            self._telemetry_wait_used = False
            self._note_grid_import_estimate(snapshot)
            if self.acknowledged is not None:
                await self.acknowledged(watts, remaining)
            return True

        if self._mode == "discharge" and self.guarded_write is not None:
            battery = _reading(snapshot.battery_w, "battery power")
            grid = _reading(snapshot.grid_w, "grid power")
            controlled_export = max(0.0, min(battery, -grid))
            if self._target_basis == "battery_output":
                desired = battery_watts(self._mode, self._target, snapshot, config,
                                       target_basis=self._target_basis, output_mode=self._output_mode)
                # Up-to output never exceeds home demand after solar, so any
                # site export is solar's own, not battery export to approve.
                requested_export = (0.0 if self._output_mode == "up_to"
                                    else max(0.0, desired + snapshot.solar_w - snapshot.load_w))

                async def fixed_write(approved_export):
                    if approved_export + 1e-6 < requested_export:
                        raise ValueError("Fixed battery output blocked by network export limit")
                    return await write(self._target)

                accepted = await self.guarded_write(fixed_write, controlled_export,
                                                   requested_export_w=requested_export)
            else:
                accepted = await self.guarded_write(write, controlled_export)
            if not accepted:
                raise ValueError("Local dispatch blocked by network export envelope")
        else:
            await write(self._target)
        return self._last_watts

    def _note_grid_import_estimate(self, snapshot):
        self.grid_import_estimate_w = (_number(snapshot.load_w, "home power")
            - _number(snapshot.solar_w, "solar power") - self._last_watts) if self._target_basis == "grid_import" else None

    async def _renew(self):
        try:
            while True:
                await asyncio.sleep(self._renewal_delay())
                async with self._lock:
                    if time.monotonic() >= self._deadline:
                        self.completion_reason = "timeout"
                        await self._release()
                        return
                    with trace_renewal():
                        try:
                            await self._write_with_limit_retry(retry_stale_snapshot=True)
                        except _MissingTelemetryReading as err:
                            if not await self._wait_for_complete_telemetry():
                                raise
                            _LOGGER.warning(
                                "Powerwall local renewal telemetry incomplete (%s); the accepted "
                                "discharge command continues and the next renewal reads again", err)
                        except _TelemetryUnreachable as err:
                            if not self._wait_for_reachable_gateway():
                                raise
                            _LOGGER.warning(
                                "Powerwall gateway did not answer the renewal read (%s); the accepted "
                                "command continues until its lease ends and the next renewal reads again",
                                err.__cause__ or err)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if isinstance(err, _DispatchWindowExpired):
                self.completion_reason = "timeout"
                _LOGGER.info("Powerwall local dispatch window exhausted; releasing lease")
            elif (isinstance(err, _ChargeCeilingReached)
                  or getattr(err, "code", None) == "battery_target_reached"):
                self.completion_reason = "target_reached"
                _LOGGER.info("Powerwall battery target reached; releasing lease")
            else:
                self.completion_reason = "safety_refused"
                _LOGGER.exception("Powerwall local dispatch renewal stopped; releasing lease: %s", err)
                self.released_for_telemetry_gap = isinstance(
                    err, (_MissingTelemetryReading, _TelemetryUnreachable))
                self._note_gateway_fault(err)
            # Retry release only; never renew power after a failed cycle. Keep
            # trying while the last command could still be running, so a gateway
            # that comes back is released without waiting for the lease to end.
            for attempt in range(RELEASE_ATTEMPTS):
                try:
                    async with self._lock:
                        await self._release()
                    return
                except Exception:
                    if attempt < RELEASE_ATTEMPTS - 1:
                        await asyncio.sleep(RENEW_SECONDS)
                    else:
                        _LOGGER.error("Powerwall local cleanup remains pending for restart or manual retry")

    def _renewal_delay(self) -> float:
        delay = min(self._renew_seconds(), max(0, self._deadline - time.monotonic()))
        if self._telemetry_wait_used:
            # Leave the fresh read and command time inside the accepted lease.
            delay = min(delay, max(0, self._lease_until - TELEMETRY_MAX_AGE_SECONDS - time.monotonic()))
        return delay

    async def _wait_for_complete_telemetry(self) -> bool:
        """Allow one discharge renewal to wait for a complete gateway sample.

        Nothing was requested from the incomplete sample, and the previously
        accepted command still covers the site. Every refusal the sample can
        still prove releases as before. A sample with no SOC or connection
        state proves nothing, like a read that never connected. The next renewal
        applies every normal check to fresh telemetry; a second gap releases.
        """
        sample = self._renewal_sample
        if (self._telemetry_wait_used or self._mode != "discharge"
                or self._target_basis == "battery_output" or sample is None
                or self._pending_watts is not None or self._grid_charge_restore is not None
                or not self.allowed(self._mode)):
            return False
        snapshot, observed_at = sample
        try:
            if snapshot.grid_status != "SystemGridConnected" and not _connection_state_absent(snapshot):
                return False
            soc = snapshot.soc
            if soc is not None:
                if (type(soc) not in (int, float) or not math.isfinite(soc) or not 0 <= soc <= 100
                        or soc <= _discharge_floor(snapshot, self.config())):
                    return False
                if self._snapshot_check is not None:
                    self._snapshot_check(snapshot, observed_at)
            if self.guarded_write is not None:
                async def no_command(_approved_export):
                    return True
                # Unknown controlled export counts all site export as unmanaged.
                if await self.guarded_write(no_command, 0.0) is not True:
                    return False
        except Exception:
            return False
        if (not self.allowed(self._mode) or self._lease_until - TELEMETRY_MAX_AGE_SECONDS
                - time.monotonic() < TELEMETRY_WAIT_MIN_PAUSE_SECONDS):
            return False
        self._telemetry_wait_used = True
        return True

    def _wait_for_reachable_gateway(self) -> bool:
        """Allow one renewal to wait out a gateway read that did not connect.

        No new command was prepared from the failed read, and the previously
        accepted command still covers the site until its lease ends. The next
        renewal reads fresh telemetry and applies every normal check before it
        can command anything; a second consecutive gap releases. This holds for
        fixed output and charging too, because the wait commands nothing.
        """
        if (self._telemetry_wait_used or self._pending_watts is not None
                or self._grid_charge_restore is not None or not self.allowed(self._mode)
                or time.monotonic() >= self._deadline
                or self._lease_until - TELEMETRY_MAX_AGE_SECONDS - time.monotonic()
                < TELEMETRY_WAIT_MIN_PAUSE_SECONDS):
            return False
        self._telemetry_wait_used = True
        return True

    def _schedule_grid_cleanup(self):
        if (self._grid_charge_restore is not None and
                (self._cleanup_task is None or self._cleanup_task.done())):
            self._cleanup_task = asyncio.create_task(self._retry_grid_cleanup())

    async def _retry_grid_cleanup(self):
        # Cleanup only: a failed/uncertain setup must never restart watts.
        for _ in range(3):
            until = (self._grid_charge_restore or {}).get("acceptance_until", 0)
            await asyncio.sleep(max(RENEW_SECONDS, until - time.time() + .1))
            async with self._lock:
                if not self.pending or self._grid_charge_restore is None:
                    return
                try:
                    await self._release()
                    return
                except Exception:
                    _LOGGER.warning("Local grid charging recovery remains pending", exc_info=True)

    async def _cancel_task(self):
        for name in ("_task", "_cleanup_task"):
            task = getattr(self, name)
            setattr(self, name, None)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

    async def _release(self, *, retain_intent=False, restore_grid_charging=None):
        if not self.pending:
            return
        if self._target_basis == "battery_output":
            self.releasing = True
        try:
            if self._grid_charge_restore and not self._cleanup_allowed():
                raise ValueError("Local grid charging cleanup owner changed")
            if not retain_intent and self._grid_charge_restore:
                self._grid_charge_restore["phase"] = "restoring"
                await self.persist()
            if ((self._command_may_have_reached or self._grid_charge_restore)
                    and not self._resume_confirmed):
                if self._target_basis == "battery_output":
                    while time.time() < self.power_acceptance_until:
                        await asyncio.sleep(min(1, self.power_acceptance_until - time.time()))
                    async def resume_stage(expires_at):
                        self.resume_acceptance_until = expires_at + 1
                        await self.persist()
                    def resume_guard():
                        if not self._cleanup_allowed():
                            raise ValueError("Fixed output cleanup owner changed")
                    accepted = await self.client.resume_battery_operation(before_submit=resume_stage, before_write=resume_guard)
                else:
                    accepted = await self.client.resume_battery_operation()
                if not accepted:
                    if not self._permission_refused("resume"):
                        raise ValueError("Gateway did not acknowledge resume; local cleanup remains pending")
                    # A gateway that no longer permits local dispatch (for
                    # example Powerwall firmware 27.2.0 "operation 1770 not
                    # granted") can never acknowledge a resume. Every power
                    # request is a bounded hardware lease, so once the last
                    # one that could have been accepted has ended, the
                    # gateway is back in its own mode. Waiting for that bound
                    # releases ownership instead of blocking all later control.
                    _LOGGER.warning(
                        "Gateway refused local resume as not permitted (%s); treating local dispatch "
                        "as ended once any accepted %ds lease has expired",
                        (getattr(self.client, "last_dispatch_refusal", None) or {}).get("message"),
                        self._lease_seconds())
                    while time.time() < self._lease_possible_until:
                        await asyncio.sleep(min(1, self._lease_possible_until - time.time()))
                self._resume_confirmed = True
            elif not retain_intent:
                # No battery command went out, so no resume will close a
                # Remote Service Access window opened while preparing.
                close = getattr(self.client, "close_remote_service", None)
                if close is not None:
                    try:
                        await close()
                    except Exception as err:  # noqa: BLE001 - the window expires on its own
                        _LOGGER.debug("Could not close Remote Service Access: %s", err)
            if self._target_basis == "battery_output":
                while time.time() < self.resume_acceptance_until:
                    await asyncio.sleep(min(1, self.resume_acceptance_until - time.time()))
            self._command_may_have_reached = False
            self._pending_watts = None
            self._last_watts = 0.0
            self._lease_until = 0.0
            self._lease_generation = None
            if retain_intent:
                return
            await self._restore_grid_charging(restore_grid_charging)
        except BaseException:
            try:
                if self.failed is not None:
                    await self.failed()
            finally:
                self._schedule_grid_cleanup()
            raise
        self.pending = False
        self.releasing = False
        try:
            await self.stopped()
        except BaseException:
            self.pending = True
            self.releasing = True
            raise

    async def stop(self, *, restore_grid_charging=None):
        async with self._lock:
            self._generation += 1
            await self._cancel_task()
            await self._release(restore_grid_charging=restore_grid_charging)
