"""
Action execution logic for HA automations.

Supported actions:
- set_backup_reserve: Set battery backup reserve percentage (Tesla/Sigenergy)
- preserve_charge: Prevent battery discharge (Tesla: hold current SOC via backup reserve, Sigenergy: set discharge to 0)
- set_operation_mode: Set Powerwall operation mode (Tesla only)
- force_discharge: Force battery discharge for a duration (Tesla/Sigenergy)
- force_charge: Force battery charge for a duration (Tesla/Sigenergy)
- curtail_inverter: Curtail AC-coupled solar inverter
- restore_inverter: Restore inverter to normal operation
- send_notification: Send push notification to user
- set_grid_export: Set grid export rule (Tesla only)
- set_grid_charging: Enable/disable grid charging (Tesla only)
- restore_normal: Restore normal battery operation
- set_charge_rate: Set charge rate limit (Sigenergy only)
- set_discharge_rate: Set discharge rate limit (Sigenergy only)
- set_export_limit: Set export power limit (Sigenergy only)

EV Actions (Tesla Fleet/Teslemetry, Tesla BLE, OCPP, generic HA, Zaptec, or HA-native chargers):
- start_ev_charging: Start charging an EV
- stop_ev_charging: Stop charging an EV
- set_ev_charge_limit: Set EV charge limit percentage
- set_ev_charging_amps: Set EV charging amperage
- start_ev_charging_dynamic: Start dynamic EV charging that adjusts amps based on battery/grid
- stop_ev_charging_dynamic: Stop dynamic EV charging and cancel the adjustment timer
"""

import logging
import asyncio
import inspect
import math
import re
import time
from collections.abc import Awaitable, Iterable, Mapping
from contextvars import ContextVar
from uuid import uuid4
from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Callable

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_registry as er, device_registry as dr
from homeassistant.helpers.event import async_track_time_interval, async_track_point_in_time
from datetime import timedelta, datetime, timezone as dt_timezone, time as dt_time
from homeassistant.util import dt as dt_util

from ..teslemetry_solar import guard_ev_control
from .live_status import known_home_battery_soc
from .stale_data import missing_data_grace_expired, missing_data_grace_minutes_left
from ..native_rate_admission import (
    SiteImportAdmissionDenied,
    last_ev_submission_refusal,
    prepare_ev_submission,
    validate_ev_submission,
    bind_vehicle,
    managed_borrowable_w,
)

from ..const import (
    DOMAIN,
    CONF_EV_PROVIDER,
    CONF_MONITORING_MODE,
    CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
    CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
    DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
    EV_PROVIDER_FLEET_API,
    EV_PROVIDER_TESLA_BLE,
    EV_PROVIDER_TESLEMETRY_BT,
    EV_PROVIDER_BOTH,
    CONF_TESLA_BLE_ENTITY_PREFIX,
    CONF_TESLA_BLE_VEHICLE_MAPPING,
    DEFAULT_TESLA_BLE_ENTITY_PREFIX,
    TESLA_BLE_SWITCH_CHARGER,
    TESLA_BLE_NUMBER_CHARGING_AMPS,
    TESLA_BLE_NUMBER_CHARGING_LIMIT,
    TESLA_BLE_BUTTON_WAKE_UP,
    TESLA_BLE_BINARY_ASLEEP,
    TESLA_BLE_SENSOR_CHARGING_STATE,
    TESLA_BLE_SENSOR_COMMAND_RESULT,
    TESLA_BLE_SENSOR_CHARGING,
    TESLA_BLE_SENSOR_CHARGE_CURRENT,
    TESLA_BLE_SENSOR_CHARGER_CURRENT,
    TESLA_BLE_SENSOR_CHARGE_POWER,
    TESLA_BLE_SENSOR_CHARGER_POWER,
    TESLEMETRY_BT_SWITCH_CHARGE,
    TESLEMETRY_BT_NUMBER_CHARGE_AMPS,
    TESLEMETRY_BT_SENSOR_CHARGING_STATE,
)
from ..solar_surplus_config import (
    DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    get_solar_surplus_max_export_price_cents,
    get_solar_surplus_min_battery_soc,
    normalize_solar_surplus_config,
    solar_surplus_price_allows_charging,
)
from ..tesla_ble_mapping import (
    canonical_tesla_vehicle_id,
    coalesce_paired_vehicle_configs,
    resolve_ble_prefixes,
    vehicle_ble_prefix,
)
from .ev_phase_allocator import (
    PHASE_CURRENT_FRESHNESS_SECONDS,
    LoadpointRequest,
    PhaseSample,
    allocate_phase_currents,
    normalize_home_power_settings,
    required_phases,
)
from ..ev_load import (
    is_current_ev_power_observation,
    is_ev_power_contradicted_by_state,
)
from ..registry_compat import iter_device_entries
from ..sensitive_logging import install_vin_log_filter

_LOGGER = logging.getLogger(__name__)
install_vin_log_filter(_LOGGER)

# Tesla integrations supported for EV control via Fleet API
from ..const import TESLA_INTEGRATIONS
TESLA_EV_INTEGRATIONS = TESLA_INTEGRATIONS

# Global lock to prevent concurrent wake/charging attempts
_ev_wake_lock: Dict[str, bool] = {}  # vehicle_id -> is_waking

PRE_CHARGE_WAKE_ENTITY_KEYS = (
    "pre_charge_wake_entity",
    "ev_wake_entity",
    "wake_entity",
)
OCPP_MIN_CHARGE_AMPS = 6
TESLA_UNKNOWN_CHARGER_SAFE_AMPS = 5
TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS = 60
TESLA_MIN_CONFIRMED_CHARGING_POWER_KW = 1.4
FULL_EV_SOC = 100
SIGENERGY_EVDC_DEFAULT_POWER_LIMIT_KW = 25.0
PRE_CHARGE_WAKE_DURATION_KEYS = (
    "pre_charge_wake_duration_seconds",
    "pre_charge_wake_wait_seconds",
    "ev_wake_duration_seconds",
    "wake_duration_seconds",
)
PRE_CHARGE_WAKE_DONE_KEY = "_pre_charge_wake_done_entity"
DEFAULT_PRE_CHARGE_WAKE_DURATION_SECONDS = 5
MAX_PRE_CHARGE_WAKE_DURATION_SECONDS = 120

# API credit exhaustion tracking - prevents retry loops when Teslemetry credits are depleted
_api_credit_exhausted: Dict[str, datetime] = {}  # "teslemetry" -> exhaustion_timestamp
API_CREDIT_COOLDOWN_MINUTES = 15  # Wait before retrying after credit exhaustion

# Error messages that indicate API credit/payment issues
API_CREDIT_ERROR_PATTERNS = [
    "payment is required",
    "insufficient command credits",
    "insufficient credits",
    "payment required",
    "credits exhausted",
]

# Battery energy coordinators expose the same normalized kW telemetry contract.
# Keep this list explicit so EV control does not accidentally fall back to a
# provider-specific raw API when a supported inverter coordinator is present.
from .live_status import SITE_LIVE_STATUS_COORDINATOR_KEYS as EV_LIVE_STATUS_COORDINATOR_KEYS  # noqa: E402


def _is_api_credit_error(error_message: str) -> bool:
    """Check if an error message indicates API credit exhaustion."""
    error_lower = str(error_message).lower()
    return any(pattern in error_lower for pattern in API_CREDIT_ERROR_PATTERNS)


def _is_number_range_error(error_message: str) -> bool:
    """Return true when HA rejected a number.set_value write as out of range."""
    error_lower = str(error_message).lower()
    return any(
        pattern in error_lower
        for pattern in (
            "out_of_range",
            "out of range",
            "outside valid range",
        )
    )


def _generic_charger_entity_bounds(
    hass: HomeAssistant,
    entity_id: str,
) -> tuple[Optional[int], Optional[int], bool]:
    """Return the current HA number bounds for a generic charger entity."""
    entity_id = str(entity_id or "").strip()
    states = getattr(hass, "states", None)
    state = states.get(entity_id) if states is not None else None
    attributes = getattr(state, "attributes", {}) if state is not None else {}
    if not isinstance(attributes, Mapping):
        # A missing state has no authoritative bounds and may use configured
        # fallback values. An existing state with malformed attributes is
        # different: fail closed rather than risking an invalid write.
        return (None, None, state is None)

    def _bound(value: Any, key: str) -> tuple[Optional[int], bool]:
        if key not in attributes:
            return None, True
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None, False
        if not math.isfinite(numeric) or numeric < 0:
            return None, False
        # HA accepts decimal number bounds, but charger commands are integer
        # amps. Never round a command below min or above max.
        return (
            math.ceil(numeric) if key == "min" else math.floor(numeric),
            True,
        )

    entity_min, min_valid = _bound(attributes.get("min"), "min")
    entity_max, max_valid = _bound(attributes.get("max"), "max")
    return entity_min, entity_max, min_valid and max_valid


def _normalize_generic_charger_amps(
    hass: HomeAssistant,
    entity_id: str,
    amps: int,
) -> Optional[int]:
    """Clamp a nonzero generic current command to the HA entity bounds."""
    amps = int(amps)
    if amps == 0:
        return 0
    entity_min, entity_max, bounds_valid = _generic_charger_entity_bounds(hass, entity_id)
    if not bounds_valid:
        _LOGGER.error(
            "Generic charger amps entity %s reports invalid number bounds",
            entity_id,
        )
        return None
    if entity_min is not None and entity_max is not None and entity_min > entity_max:
        _LOGGER.error(
            "Generic charger amps entity %s reports contradictory bounds min=%s max=%s",
            entity_id,
            entity_min,
            entity_max,
        )
        return None
    if entity_min is not None:
        amps = max(amps, entity_min)
    if entity_max is not None:
        amps = min(amps, entity_max)
    if amps <= 0:
        _LOGGER.error(
            "Generic charger amps entity %s has no valid positive integer current range",
            entity_id,
        )
        return None
    return amps


def _tesla_charge_current_positive_floor(
    hass: HomeAssistant,
    entity_id: Optional[str],
) -> Optional[int]:
    """Return a Tesla current entity's lowest positive integer current."""
    entity_id = str(entity_id or "").strip()
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    state_value = str(getattr(state, "state", "") or "").strip().lower()
    if state is None or state_value in {"", "unknown", "unavailable"}:
        return None

    entity_min, entity_max, bounds_valid = _generic_charger_entity_bounds(
        hass,
        entity_id,
    )
    if not bounds_valid or entity_min is None:
        return None
    positive_floor = max(1, entity_min)
    if entity_max is not None and positive_floor > entity_max:
        return None
    return positive_floor


def _tesla_hardware_min_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the proven positive floor for the selected Tesla command path."""
    if hass is not None:
        entity_floor = _tesla_charge_current_positive_floor(
            hass,
            params.get("tesla_charge_current_entity"),
        )
        if entity_floor is not None:
            return entity_floor
    return TESLA_UNKNOWN_CHARGER_SAFE_AMPS


async def _resolve_tesla_charge_current_entity(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: Optional[str],
) -> Optional[str]:
    """Return the current entity used by the selected Tesla command path."""
    ev_provider = _get_ev_config(config_entry)["ev_provider"]
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    if (
        ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH)
        and _is_ble_available(hass, ble_prefix)
    ):
        return TESLA_BLE_NUMBER_CHARGING_AMPS.format(prefix=ble_prefix)

    if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        tbt_prefix = _resolve_teslemetry_bt_prefix_for_vehicle(hass, config_entry, vehicle_vin)
        if _is_teslemetry_bt_available(hass, tbt_prefix):
            return TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=tbt_prefix)

    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        try:
            return await _get_tesla_ev_number_entity(
                hass, vehicle_vin, warn_on_missing=False,
                config_entry=config_entry,
            )
        except Exception as err:
            _LOGGER.debug(
                "Could not resolve optional Tesla charge-current entity: %s",
                err,
            )
    return None


def _generic_charger_effective_integer_bounds(
    hass: HomeAssistant,
    params: dict,
    configured_max: Optional[int] = None,
) -> tuple[int, int, bool]:
    """Resolve a generic charger's usable integer current range."""
    configured_min = _coerce_positive_int(params.get("min_charge_amps"), 5) or 5
    configured_max = (
        _coerce_positive_int(configured_max, 32)
        if configured_max is not None
        else _coerce_positive_int(params.get("max_charge_amps"), 32)
    ) or 32
    entity_min, entity_max, bounds_valid = _generic_charger_entity_bounds(
        hass,
        params.get("charger_amps_entity"),
    )
    if not bounds_valid:
        return configured_min, configured_max, False

    effective_min = max(configured_min, entity_min) if entity_min is not None else configured_min
    effective_max = min(configured_max, entity_max) if entity_max is not None else configured_max
    valid_positive_range = effective_max >= max(1, effective_min)
    return effective_min, effective_max, valid_positive_range


from .shared_generic_charger import generic_entity_command


@generic_entity_command
async def _set_generic_charger_amps_entity(
    hass: HomeAssistant,
    entity_id: str,
    amps: int,
    manual_failure: dict | None = None,
) -> bool:
    """Set a generic charger's current through its configured HA entity domain."""
    entity_id = str(entity_id or "").strip()
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
    if domain not in ("number", "input_number"):
        _LOGGER.error(
            "Generic charger amps entity %s must be number.* or input_number.*",
            entity_id or "<empty>",
        )
        _record_manual_generic_failure(
            manual_failure, "amps_validation", entity_id
        )
        return False

    # A generic number entity is the authoritative last-mile contract. Keep
    # zero as the explicit pause/stop value, but clamp every nonzero command
    # before Home Assistant validates it.
    applied_amps = _normalize_generic_charger_amps(hass, entity_id, amps)
    if applied_amps is None:
        _record_manual_generic_failure(
            manual_failure, "amps_validation", entity_id
        )
        return False

    try:
        await hass.services.async_call(
            domain,
            "set_value",
            {"entity_id": entity_id, "value": applied_amps},
            blocking=True,
        )
        return True
    except Exception as err:
        _LOGGER.error("Generic charger set amps failed via %s: %s", entity_id, err)
        _record_manual_generic_failure(manual_failure, "amps_service", entity_id)
        return False


def _record_manual_generic_failure(
    manual_failure: dict | None,
    stage: str,
    entity_id: str | None = None,
) -> None:
    """Preserve a safe Generic Charger failure boundary for manual commands.

    Automation callers retain their boolean contract.  A dashboard-initiated
    command supplies the transient dictionary, allowing its HTTP response to
    identify the failed service boundary without exposing a provider exception.
    """
    if not isinstance(manual_failure, dict):
        return
    manual_failure.setdefault("stage", stage)
    if entity_id:
        manual_failure.setdefault("entity_id", str(entity_id).strip())


def _targets_tesla_ble_connection(hass: HomeAssistant, target: Any) -> bool:
    """Keep the operator's BLE connection switch out of charger service targets."""
    entities = target if isinstance(target, (list, tuple)) else (target,)
    for value in entities:
        if not isinstance(value, str):
            continue
        for entity_id in value.split(","):
            entity_id = entity_id.strip().lower()
            if not entity_id.startswith("switch."):
                continue
            if entity_id.endswith("_ble_connection"):
                return True
            try:
                registered = er.async_get(hass).async_get(entity_id)
            except (AttributeError, KeyError):
                continue
            if (getattr(registered, "platform", None) == "esphome"
                    and str(getattr(registered, "original_name", "") or "").lower().endswith("ble connection")):
                return True
    return False


# The Generic Charger form accepts a switch or an input_boolean helper that the
# operator's own automation maps to the charger; both expose turn_on/turn_off.
_GENERIC_CHARGER_SWITCH_DOMAINS = ("switch", "input_boolean")


def _generic_charger_switch_domain(entity_id: Any) -> str | None:
    """Return the service domain for a supported Generic Charger on/off entity."""
    domain, sep, object_id = str(entity_id or "").strip().partition(".")
    if sep and object_id and domain in _GENERIC_CHARGER_SWITCH_DOMAINS:
        return domain
    return None


@generic_entity_command
async def _stop_generic_charger_switch(hass: HomeAssistant, entity_id: str) -> bool:
    """Keep the physical profile fixed until a switch-off call completes."""
    domain = _generic_charger_switch_domain(entity_id)
    if domain is None or _targets_tesla_ble_connection(hass, entity_id):
        return False
    await hass.services.async_call(
        domain, "turn_off", {"entity_id": str(entity_id).strip()}, blocking=True
    )
    return True


@generic_entity_command
async def _start_generic_charger_switch(
    hass: HomeAssistant,
    entity_id: str,
    manual_failure: dict | None = None,
    *,
    before_turn_on: Callable[[], Awaitable[bool]] | None = None,
) -> bool:
    """Start a generic charger switch without duplicating active transactions."""
    entity_id = str(entity_id or "").strip()
    domain = _generic_charger_switch_domain(entity_id)
    if domain is None or _targets_tesla_ble_connection(hass, entity_id):
        _LOGGER.error("Generic charger start: invalid switch entity %s", entity_id)
        _record_manual_generic_failure(
            manual_failure, "switch_validation", entity_id
        )
        return False

    switch_state = hass.states.get(entity_id)
    if switch_state is None or str(switch_state.state).lower() in {
        "unknown",
        "unavailable",
    }:
        _LOGGER.error(
            "Generic charger start: switch entity %s is missing or unavailable",
            entity_id,
        )
        _record_manual_generic_failure(
            manual_failure, "switch_unavailable", entity_id
        )
        return False
    connector_state = None
    if entity_id.endswith("_charge_control"):
        charger_id = entity_id.removeprefix("switch.").removesuffix("_charge_control")
        connector_state = hass.states.get(f"sensor.{charger_id}_status_connector")
    needs_reset = (
        connector_state is not None
        and str(connector_state.state).lower() == "finishing"
    )

    if (
        switch_state is not None
        and str(switch_state.state).lower() == "on"
        and not needs_reset
    ):
        _LOGGER.debug(
            "Generic charger %s already on; skipping duplicate start",
            entity_id,
        )
        return True

    try:
        if needs_reset and switch_state and str(switch_state.state).lower() == "on":
            await hass.services.async_call(
                domain,
                "turn_off",
                {"entity_id": entity_id},
                blocking=True,
            )
            await asyncio.sleep(1)
        if before_turn_on is not None and not await before_turn_on():
            return False
        await hass.services.async_call(
            domain,
            "turn_on",
            {"entity_id": entity_id},
            blocking=True,
        )
        return True
    except Exception as err:
        _LOGGER.error("Generic charger start failed via %s: %s", entity_id, err)
        _record_manual_generic_failure(manual_failure, "switch_service", entity_id)
        return False


# Cloud-backed HA entities can lag an accepted start by tens of seconds.
# Keep the request pending without replaying it or publishing a managed session.
_GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS = DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT
_GENERIC_START_CONFIRMATION_POLL_SECONDS = 1
_GENERIC_ACTIVE_POWER_EPSILON_KW = 0.05


def _generic_start_cleanup_is_current(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    params: Mapping[str, Any],
) -> bool:
    """Return whether a failed Generic start may still compensate physically.

    A pending start can be superseded while its cloud-readback wait is active.
    Cleanup must not stop the newer request or owner that replaced it.
    """
    pending = params.get("_generic_pending_start")
    if not isinstance(pending, dict):
        return True

    if pending.get("superseded"):
        return False

    entry_id = getattr(config_entry, "entry_id", None)
    pending_starts = (
        hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
            "_pending_generic_ev_starts", {}
        )
        if entry_id is not None
        else {}
    )
    if pending_starts.get(vehicle_id) is not pending:
        return False

    from .ev_ownership import get_ev_ownership

    _lease_id, lease = get_ev_ownership(hass, config_entry, vehicle_id)
    if lease is None:
        return True

    requested_owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    if (
        lease.get("owner") != "powersync"
        or not requested_owner_mode
        or str(lease.get("owner_mode")) != str(requested_owner_mode)
    ):
        return False
    return True


def _generic_start_confirmation_evidence(
    hass: HomeAssistant,
    params: Dict[str, Any],
    command_started_at: datetime,
) -> list[str]:
    """Return fresh Generic charger state/power evidence after a start."""
    evidence: list[str] = []
    status_entity = str(params.get("charger_status_entity") or "").strip()
    if status_entity:
        status = hass.states.get(status_entity)
        status_value = str(getattr(status, "state", "") or "").strip().lower()
        status_updated_at = (
            getattr(status, "last_reported", None)
            or getattr(status, "last_updated", None)
            or getattr(status, "last_changed", None)
        )
        if (
            status_value == "charging"
            and _datetime_is_after(status_updated_at, command_started_at)
        ):
            evidence.append(f"{status_entity}=charging")

    power_entity = str(params.get("charger_power_entity") or "").strip()
    if power_entity:
        power_state = hass.states.get(power_entity)
        power_kw, available = _power_state_kw_reading(power_state)
        power_updated_at = (
            getattr(power_state, "last_reported", None)
            or getattr(power_state, "last_updated", None)
            or getattr(power_state, "last_changed", None)
        )
        if (
            available
            and power_kw > _GENERIC_ACTIVE_POWER_EPSILON_KW
            and _datetime_is_after(power_updated_at, command_started_at)
        ):
            evidence.append(f"{power_entity}={power_kw:.2f}kW")

    return evidence


async def _wait_for_generic_physical_start(
    hass: HomeAssistant,
    params: Dict[str, Any],
    command_started_at: datetime,
) -> tuple[bool, str]:
    """Require fresh Generic charger status or measured power after start."""
    if not (
        str(params.get("charger_status_entity") or "").strip()
        or str(params.get("charger_power_entity") or "").strip()
    ):
        return False, "no Generic charger status or power readback entity is configured"

    private_override = "_generic_start_confirmation_timeout_seconds" in params
    timeout_seconds = params.get(
        "_generic_start_confirmation_timeout_seconds"
        if private_override else CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
        _GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS,
    )
    try:
        if isinstance(timeout_seconds, bool):
            raise ValueError("confirmation timeout must be numeric")
        timeout_seconds = float(timeout_seconds)
        if not math.isfinite(timeout_seconds):
            raise ValueError("confirmation timeout must be finite")
        if private_override:
            # Preserve the private zero-duration hook used by focused tests.
            timeout_seconds = max(0.0, timeout_seconds)
        elif not 30 <= timeout_seconds <= 300:
            raise ValueError("confirmation timeout must be between 30 and 300 seconds")
    except (TypeError, ValueError, OverflowError):
        timeout_seconds = _GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        if (params.get("_generic_pending_start") or {}).get("cancelled"):
            return False, "Generic charger start was cancelled by a stop request"
        evidence = _generic_start_confirmation_evidence(
            hass,
            params,
            command_started_at,
        )
        if evidence:
            return True, ", ".join(sorted(evidence))

        remaining = deadline - loop.time()
        if remaining <= 0:
            return False, "no fresh charging state or positive power readback"
        await asyncio.sleep(
            min(_GENERIC_START_CONFIRMATION_POLL_SECONDS, remaining)
        )


def _tesla_entity_max_fallback_amps(
    requested_amps: int,
    entity_min: int,
    entity_max: int,
    *,
    allow_stale_entity_max_override: bool,
    configured_max_amps: Optional[int],
) -> Optional[int]:
    """Return a lower entity-max fallback after a stale-max override is rejected."""
    if (
        not allow_stale_entity_max_override
        or configured_max_amps is None
        or entity_max <= 0
        or configured_max_amps <= entity_max
    ):
        return None

    fallback_amps = max(entity_min, entity_max)
    if requested_amps <= fallback_amps:
        return None

    return fallback_amps


def _tesla_ble_rate_effect_bound(
    hass: HomeAssistant,
    entity_id: str,
    requested_amps: int,
    *,
    allow_stale_entity_max_override: bool = False,
    configured_max_amps: Optional[int] = None,
) -> dict[str, int] | None:
    """Describe every bounded Rate value the BLE helper may submit.

    The initial entity-range cap and the structured stale-max retry happen
    inside ``_set_ev_charging_amps_ble`` after the recovery ticket is opened.
    Persist a range when that retry is possible rather than claiming the raw
    request is the exact value that reached Home Assistant.
    """
    state = hass.states.get(entity_id)
    if state is None:
        return None
    entity_min = (
        _tesla_charge_current_positive_floor(hass, entity_id)
        or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    )
    entity_max = _coerce_positive_int(
        state.attributes.get("max"), int(requested_amps)
    ) or int(requested_amps)
    effective_max = entity_max
    if (
        allow_stale_entity_max_override
        and configured_max_amps is not None
        and configured_max_amps > entity_max
    ):
        effective_max = configured_max_amps
    capped = max(entity_min, min(effective_max, int(requested_amps)))
    fallback = _tesla_entity_max_fallback_amps(
        capped,
        entity_min,
        entity_max,
        allow_stale_entity_max_override=allow_stale_entity_max_override,
        configured_max_amps=configured_max_amps,
    )
    return {
        "kind": "rate",
        "min_amps": int(fallback if fallback is not None else capped),
        "max_amps": int(capped),
    }


def _mark_api_credits_exhausted(api_name: str = "teslemetry") -> None:
    """Mark that API credits are exhausted, triggering cooldown."""
    _api_credit_exhausted[api_name] = datetime.now()
    _LOGGER.warning(
        f"🚫 {api_name.title()} API credits exhausted. "
        f"Commands will be blocked for {API_CREDIT_COOLDOWN_MINUTES} minutes. "
        f"Please top up your API credits."
    )


# Teslemetry spends account credits on every command and wake. Other Tesla
# providers (the official Fleet integration, Tessie, the owner API) do not, so a
# usable one of those must win when the same vehicle is exposed by both.
TESLA_METERED_COMMAND_PLATFORMS = frozenset({"teslemetry"})


def _tesla_device_platforms(device: Any) -> set[str]:
    """Return the Tesla integration domains that registered a device."""
    platforms: set[str] = set()
    for identifier in getattr(device, "identifiers", ()) or ():
        if isinstance(identifier, (tuple, list)) and len(identifier) >= 2:
            platforms.add(str(identifier[0]))
    return platforms


def _tesla_credit_scope(hass: HomeAssistant, entity_id: Optional[str]) -> str:
    """Return the credit-cooldown key for the provider owning a command entity.

    Credit exhaustion is a property of one provider account. A Teslemetry
    "insufficient credits" failure must not block the free Tesla Fleet route
    for the same vehicle, and vice versa.
    """
    try:
        registration = er.async_get(hass).async_get(str(entity_id or ""))
    except Exception:
        registration = None
    platform = str(getattr(registration, "platform", "") or "").strip()
    return platform or "teslemetry"


def _is_api_credit_available(api_name: str = "teslemetry") -> bool:
    """Check if API credits are available (not in cooldown period)."""
    if api_name not in _api_credit_exhausted:
        return True

    exhausted_at = _api_credit_exhausted[api_name]
    cooldown_end = exhausted_at + timedelta(minutes=API_CREDIT_COOLDOWN_MINUTES)

    if datetime.now() >= cooldown_end:
        # Cooldown expired, clear the exhaustion flag
        del _api_credit_exhausted[api_name]
        _LOGGER.info(f"✅ {api_name.title()} API credit cooldown expired, retrying commands")
        return True

    remaining = (cooldown_end - datetime.now()).total_seconds() / 60
    _LOGGER.debug(
        f"🚫 {api_name.title()} API credits exhausted, {remaining:.1f} minutes remaining in cooldown"
    )
    return False


def _coerce_positive_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Return a positive integer from user/config input, or default when invalid."""
    try:
        result = int(float(value))
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


def _coerce_positive_float(value: Any) -> Optional[float]:
    """Return a positive float from user/config input, or None when invalid."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _kw_from_power_state(state: Any) -> float:
    """Return a power state as kW, accepting W or kW entities."""
    power_kw, _available = _power_state_kw_reading(state)
    return power_kw


def _power_state_kw_reading(state: Any) -> tuple[float, bool]:
    """Return ``(kW, available)`` without conflating numeric zero and missing."""
    raw_state = getattr(state, "state", None) if state else None
    if raw_state is None or raw_state in ("unknown", "unavailable", ""):
        return 0.0, False
    try:
        power = float(raw_state)
    except (TypeError, ValueError):
        return 0.0, False
    if not math.isfinite(power):
        return 0.0, False

    unit = str((getattr(state, "attributes", {}) or {}).get("unit_of_measurement", "")).strip().lower()
    if unit in ("w", "watt", "watts"):
        return max(0.0, power / 1000.0), True
    if unit in ("kw", "kilowatt", "kilowatts"):
        return max(0.0, power), True
    return max(0.0, power / 1000.0 if abs(power) > 100 else power), True


def _is_sigenergy(config_entry: ConfigEntry) -> bool:
    """Check if this is a Sigenergy system."""
    from ..const import CONF_SIGENERGY_STATION_ID
    return bool(config_entry.data.get(CONF_SIGENERGY_STATION_ID))


def _is_tesla_battery(config_entry: ConfigEntry) -> bool:
    """Return whether the home battery is Tesla, including legacy entries."""
    from ..const import CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA

    data = getattr(config_entry, "data", {}) or {}
    options = getattr(config_entry, "options", {}) or {}
    return (
        options.get(
            CONF_BATTERY_SYSTEM,
            data.get(CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA),
        )
        == BATTERY_SYSTEM_TESLA
    )


def _sigenergy_native_control_active(config_entry: ConfigEntry) -> bool:
    """Return True when Sigenergy native/VPP control should own dispatch."""
    from ..const import (
        CONF_MONITORING_MODE,
        CONF_OPTIMIZATION_ENABLED,
        CONF_OPTIMIZATION_PROVIDER,
        OPT_PROVIDER_NATIVE,
        OPT_PROVIDER_POWERSYNC,
    )

    if not _is_sigenergy(config_entry):
        return False
    if config_entry.options.get(
        CONF_MONITORING_MODE,
        config_entry.data.get(CONF_MONITORING_MODE, False),
    ):
        return True
    optimization_provider = config_entry.options.get(
        CONF_OPTIMIZATION_PROVIDER,
        config_entry.data.get(CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE),
    )
    optimization_enabled = config_entry.options.get(
        CONF_OPTIMIZATION_ENABLED,
        config_entry.data.get(
            CONF_OPTIMIZATION_ENABLED,
            optimization_provider == OPT_PROVIDER_POWERSYNC,
        ),
    )
    return (
        optimization_provider != OPT_PROVIDER_POWERSYNC
        or not bool(optimization_enabled)
    )


def _coerce_percent(value: Any) -> Optional[int]:
    """Return a 0-100 percent integer from coordinator/entity values."""
    if value in (None, "", "unknown", "unavailable"):
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    if 0 < percent <= 1:
        percent *= 100
    return max(0, min(100, int(round(percent))))


def _tesla_preserve_reserve_percent(current_soc: int) -> int:
    """Map current SOC to a Tesla-valid reserve value for preserve-charge."""
    if current_soc >= 99:
        return 100
    if current_soc > 80:
        return 80
    return max(0, current_soc)


def _get_current_home_battery_soc(hass: HomeAssistant, config_entry: ConfigEntry) -> Optional[int]:
    """Resolve the current home battery SOC from runtime coordinators or HA states."""
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})

    for key in (
        "tesla_coordinator",
        "powerwall_local_coordinator",
        "sigenergy_coordinator",
        "sungrow_coordinator",
        "foxess_coordinator",
        "goodwe_coordinator",
    ):
        coord = entry_data.get(key)
        data = getattr(coord, "data", None)
        if isinstance(data, dict):
            for data_key in ("battery_level", "percentage_charged", "battery_soc"):
                percent = _coerce_percent(data.get(data_key))
                if percent is not None:
                    return percent

    local_runtime = entry_data.get("powerwall_local")
    local_coord = local_runtime.get("coordinator") if isinstance(local_runtime, dict) else None
    local_data = getattr(local_coord, "data", None)
    if isinstance(local_data, dict):
        for data_key in ("battery_level", "percentage_charged", "battery_soc"):
            percent = _coerce_percent(local_data.get(data_key))
            if percent is not None:
                return percent

    states = getattr(hass, "states", None)
    if states is not None:
        for entity_id in (
            "sensor.power_sync_battery_level",
            "sensor.power_sync_tesla_battery_level",
        ):
            state = states.get(entity_id)
            percent = _coerce_percent(getattr(state, "state", None))
            if percent is not None:
                return percent

    return None


async def _get_tesla_ev_entity(
    hass: HomeAssistant,
    entity_pattern: str,
    vehicle_vin: Optional[str] = None,
    *,
    warn_on_missing: bool = True,
    config_entry: ConfigEntry | None = None,
) -> Optional[str]:
    """
    Find a Tesla EV entity by pattern.

    Args:
        hass: Home Assistant instance
        entity_pattern: Pattern to match (e.g., "button.*charge_start", "number.*charge_limit")
        vehicle_vin: Optional VIN to filter by specific vehicle
        warn_on_missing: Log missing entities as warnings for required command
            paths; use debug for optional telemetry probes.

    Returns:
        Entity ID if found, None otherwise
    """
    import re

    # A paired BLE profile is a display alias, not a Fleet identity.  Resolve
    # it through the active PowerSync entry before looking at the device
    # registry; an unresolved explicit alias must never become an anonymous
    # lookup that can select the first Tesla device.
    requested_vehicle = str(vehicle_vin or "").strip()
    if requested_vehicle.startswith("ble_"):
        resolved_vins: set[str] = set()
        unresolved_pairings = 0
        runtime_data = getattr(hass, "data", {}).get(DOMAIN, {})
        runtimes = runtime_data.values() if isinstance(runtime_data, dict) else ()
        entries = [config_entry] if config_entry is not None else []
        for runtime in runtimes:
            entry = runtime.get("entry") if isinstance(runtime, dict) else None
            if entry is not None:
                entries.append(entry)
        manager = getattr(hass, "config_entries", None)
        async_entries = getattr(manager, "async_entries", None)
        if callable(async_entries):
            try:
                entries.extend(async_entries(DOMAIN) or ())
            except Exception:
                pass
        seen_entries: set[str] = set()
        for entry in entries:
            entry_key = str(getattr(entry, "entry_id", id(entry)))
            if entry_key in seen_entries:
                continue
            seen_entries.add(entry_key)
            config = {
                **getattr(entry, "data", {}),
                **getattr(entry, "options", {}),
            }
            try:
                canonical = canonical_tesla_vehicle_id(config, requested_vehicle)
            except (TypeError, ValueError):
                continue
            if config.get(CONF_EV_PROVIDER) != EV_PROVIDER_BOTH:
                continue
            if canonical == requested_vehicle:
                unresolved_pairings += 1
                continue
            if canonical != requested_vehicle and re.fullmatch(
                r"[A-HJ-NPR-Z0-9]{17}", str(canonical).upper()
            ):
                resolved_vins.add(str(canonical).upper())
        if unresolved_pairings or len(resolved_vins) != 1:
            return None
        vehicle_vin = next(iter(resolved_vins))
    elif re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", requested_vehicle.upper()):
        vehicle_vin = requested_vehicle.upper()

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    def _device_name(device: Any) -> str:
        """Return a registry device label without requiring optional metadata."""
        return str(getattr(device, "name", None) or getattr(device, "id", "unknown"))

    def _device_id(device: Any) -> Optional[str]:
        """Return a registry device ID when the registry object exposes one."""
        value = getattr(device, "id", None)
        return str(value) if value else None

    # EV-specific entity patterns that only vehicles have (not energy products)
    ev_entity_markers = [
        r"button\..*_charge",  # charge_start, force_data_update
        r"switch\..*(?<!dis)charge(?:_\d+)?$",  # charger switch
        r"number\..*_charge_limit",  # charge limit
        r"number\..*_charging_amps",  # charging amps
        r"sensor\..*_battery_level$",  # vehicle battery (not Powerwall)
        r"device_tracker\.",  # vehicle location
    ]
    ev_marker_patterns = [re.compile(p, re.IGNORECASE) for p in ev_entity_markers]

    def _device_has_ev_entities(device_id: str) -> bool:
        """Check if device has EV-specific entities."""
        for entity in entity_registry.entities.values():
            if getattr(entity, "disabled_by", None):
                continue
            if entity.device_id == device_id:
                for marker in ev_marker_patterns:
                    if marker.search(entity.entity_id):
                        return True
        return False

    # Find devices from Tesla integrations
    tesla_devices = []
    all_domains_found = set()
    all_tesla_domain_devices = []  # Track all devices from Tesla domains

    for device in iter_device_entries(device_registry):
        for identifier in device.identifiers:
            # Use index access instead of tuple unpacking (identifiers can have >2 values)
            if len(identifier) < 2:
                continue
            domain = identifier[0]
            identifier_value = identifier[1]
            all_domains_found.add(domain)
            if domain in TESLA_EV_INTEGRATIONS:
                id_str = str(identifier_value)
                id_len = len(id_str)
                is_all_digit = id_str.isdigit()
                _LOGGER.debug(f"Tesla domain device: {_device_name(device)}, domain={domain}, id={id_str}, len={id_len}, all_digit={is_all_digit}")

                all_tesla_domain_devices.append((device, domain, id_str))

                # Check if it's a vehicle (VIN is 17 chars, not all numeric)
                if id_len == 17 and not is_all_digit:
                    if vehicle_vin is None or id_str == vehicle_vin:
                        tesla_devices.append(device)
                        _LOGGER.info(f"Found Tesla EV vehicle by VIN: {_device_name(device)}, VIN: {id_str}")
                        break
                    else:
                        _LOGGER.debug(f"Tesla device VIN format OK but doesn't match filter: {_device_name(device)}, VIN={id_str}, filter={vehicle_vin}")
                else:
                    _LOGGER.debug(f"Tesla device skipped VIN check (not VIN format): {_device_name(device)}, id={id_str} (len={id_len}, all_digit={is_all_digit})")

    # Fallback only when no explicit vehicle was requested. An explicit VIN or
    # BLE pseudo-id must never degrade to an arbitrary Tesla-domain device.
    if not tesla_devices and all_tesla_domain_devices and vehicle_vin is None:
        _LOGGER.debug(f"No VIN-based devices found, checking {len(all_tesla_domain_devices)} Tesla domain devices for EV entities")
        for device, domain, id_str in all_tesla_domain_devices:
            device_id = _device_id(device)
            if device_id and _device_has_ev_entities(device_id):
                tesla_devices.append(device)
                _LOGGER.info(f"Found Tesla EV device by entity detection: {_device_name(device)}, domain={domain}, id={id_str}")
                break

    if not tesla_devices:
        log_missing = _LOGGER.warning if warn_on_missing else _LOGGER.debug
        log_missing(f"No Tesla EV devices found. Looking for domains {TESLA_EV_INTEGRATIONS}, found domains: {sorted(all_domains_found)}")
        if all_tesla_domain_devices:
            log_missing(f"Found {len(all_tesla_domain_devices)} Tesla domain devices but none matched VIN format or had EV entities:")
            for device, domain, id_str in all_tesla_domain_devices[:5]:
                log_missing(f"  - {_device_name(device)}: domain={domain}, id={id_str}")
        return None

    # A vehicle can be exposed by more than one Tesla integration at once. Do
    # not blindly use the first registry device: an old/re-authentication-needed
    # integration can retain the same VIN while all of its command entities are
    # unavailable, masking a healthy provider registered later.
    pattern = re.compile(entity_pattern, re.IGNORECASE)
    health_patterns = [
        (
            re.compile(r"switch\..*(?<!dis)charge(?:_\d+)?$", re.IGNORECASE),
            100,
        ),
        (
            re.compile(
                r"number\..*_(charge_limit|charging_amps|charge_current)(?:_\d+)?$",
                re.IGNORECASE,
            ),
            10,
        ),
        (
            re.compile(
                r"binary_sensor\..*_(status|asleep|online|charge_cable|charger)(?:_\d+)?$",
                re.IGNORECASE,
            ),
            5,
        ),
        (
            re.compile(
                r"sensor\..*_(battery_level|charging_state|charging)(?:_\d+)?$",
                re.IGNORECASE,
            ),
            1,
        ),
    ]

    def _has_usable_state(entity_id: str) -> bool:
        state = hass.states.get(entity_id)
        if state is None:
            return False
        return str(state.state or "").strip().lower() not in {
            "",
            "none",
            "unknown",
            "unavailable",
        }

    entities_by_device: dict[str, list[str]] = {}
    for device in tesla_devices:
        device_id = _device_id(device)
        if device_id:
            entities_by_device[device_id] = []
    for entity in entity_registry.entities.values():
        if getattr(entity, "disabled_by", None):
            continue
        # The modern teslemetry_bluetooth integration exposes command-only
        # number entities on the native vehicle device.  They are valid write
        # targets but cannot serve as a current/readback entity here.
        if getattr(entity, "platform", None) == "teslemetry_bluetooth":
            continue
        if entity.device_id in entities_by_device:
            entities_by_device[entity.device_id].append(entity.entity_id)

    charge_control_pattern = health_patterns[0][0]

    candidates: list[tuple[int, int, int, int, int, Any, str]] = []
    for registry_index, device in enumerate(tesla_devices):
        device_id = _device_id(device)
        device_entities = entities_by_device.get(device_id or "", [])
        matching_entities = [
            entity_id for entity_id in device_entities if pattern.match(entity_id)
        ]
        if not matching_entities:
            continue

        # Score only EV readiness/control signals, not every cached telemetry
        # entity. This makes an asleep-but-connected provider usable while an
        # integration whose entities are all unknown/unavailable loses.
        health_score = sum(
            weight
            for entity_id in device_entities
            if _has_usable_state(entity_id)
            for marker, weight in health_patterns
            if marker.match(entity_id)
        )
        matching_entity = max(
            matching_entities,
            key=lambda entity_id: (
                int(
                    str(getattr(hass.states.get(entity_id), "state", "") or "")
                    .strip()
                    .lower()
                    == "charging"
                ),
                int(_has_usable_state(entity_id)),
            ),
        )
        # Button states are timestamps/unknown rather than availability signals,
        # so choose their provider from sibling control health. For stateful
        # command/telemetry entities, a usable direct match is decisive.
        matching_usable = int(
            not matching_entity.startswith("button.")
            and _has_usable_state(matching_entity)
        )
        if matching_entity.startswith("button."):
            # A button is only as usable as its provider's charge control.
            matching_usable = int(
                any(
                    charge_control_pattern.match(entity_id)
                    and _has_usable_state(entity_id)
                    for entity_id in device_entities
                )
            )
        # Prefer a provider that does not spend account credits for control
        # entities (commands and their readback). A credit-exhausted provider
        # cannot execute a command, so its controls are not usable either.
        cost_rank = 1
        if matching_entity.split(".", 1)[0] in {"switch", "number", "button"}:
            platforms = _tesla_device_platforms(device)
            if platforms & TESLA_METERED_COMMAND_PLATFORMS:
                cost_rank = 0
            if any(not _is_api_credit_available(name) for name in platforms):
                matching_usable = 0
        matching_active = int(
            str(getattr(hass.states.get(matching_entity), "state", "") or "")
            .strip()
            .lower()
            == "charging"
        )
        candidates.append(
            (
                matching_active,
                matching_usable,
                cost_rank,
                health_score,
                -registry_index,
                device,
                matching_entity,
            )
        )

    if candidates:
        (
            _matching_active,
            _matching_usable,
            _cost_rank,
            health_score,
            _index,
            target_device,
            matching_entity,
        ) = max(
            candidates, key=lambda candidate: candidate[:5]
        )
        if len(candidates) > 1:
            _LOGGER.info(
                "Selected Tesla EV provider device %s for %s from %d VIN-matching "
                "devices (health score %d)",
                _device_name(target_device),
                matching_entity,
                len(candidates),
                health_score,
            )
        else:
            _LOGGER.debug(
                "Found Tesla EV device: %s (id: %s)",
                _device_name(target_device),
                _device_id(target_device),
            )
        _LOGGER.debug("Found matching entity: %s", matching_entity)
        return matching_entity

    log_missing = _LOGGER.warning if warn_on_missing else _LOGGER.debug
    log_missing(f"No entity matching pattern '{entity_pattern}' found for Tesla EV")
    available_entities = [
        entity_id
        for device_entities in entities_by_device.values()
        for entity_id in device_entities
    ]
    if available_entities:
        _LOGGER.debug(
            "Available entities for VIN-matching devices: %s",
            available_entities[:20],
        )
    return None


async def _get_tesla_ev_number_entity(
    hass: HomeAssistant,
    vehicle_vin: Optional[str] = None,
    *,
    warn_on_missing: bool = True,
    config_entry: ConfigEntry | None = None,
) -> Optional[str]:
    """Resolve an exact Tesla number entity suitable for telemetry/readback."""
    return await _get_tesla_ev_entity(
        hass,
        r"number\..*(charging_amps|charge_current)(?:_\d+)?$",
        vehicle_vin,
        warn_on_missing=warn_on_missing,
        config_entry=config_entry,
    )


def _get_vehicle_name_from_vin(hass: HomeAssistant, vehicle_vin: str) -> str:
    """
    Look up the friendly name of a Tesla vehicle from its VIN.

    Args:
        hass: Home Assistant instance
        vehicle_vin: The vehicle's VIN

    Returns:
        The vehicle's friendly name (e.g., "PRIMARY EV") or a truncated VIN if not found
    """
    device_registry = dr.async_get(hass)

    for device in iter_device_entries(device_registry):
        for identifier in device.identifiers:
            if len(identifier) < 2:
                continue
            domain = identifier[0]
            identifier_value = identifier[1]
            if domain in TESLA_EV_INTEGRATIONS:
                id_str = str(identifier_value)
                # VIN is 17 chars, not all numeric
                if len(id_str) == 17 and not id_str.isdigit():
                    if id_str == vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
                        return device.name or id_str[:8]

    return ""


_TESLA_NON_CHARGING_STATES = frozenset(
    {
        "complete",
        "disconnected",
        "not_plugged_in",
        "stopped",
        "unplugged",
    }
)
# These are the charging-state values emitted by the ESPHome Tesla BLE
# component, plus the normalized aliases used by older HA entity templates.
# Admission must reject arbitrary non-empty values such as ``Error``; a
# state string alone is not evidence that the vehicle session was read.
_TESLA_BLE_SUPPORTED_CHARGING_STATES = frozenset(
    {
        "charging",
        "starting",
        "complete",
        "stopped",
        "disconnected",
        "no_power",
        "no power",
        "nopower",
        "calibrating",
        "not_plugged_in",
        "not charging",
        "notcharging",
        "unplugged",
    }
)
_TESLA_RESTART_TELEMETRY_GRACE_SECONDS = 90
_TESLA_DYNAMIC_RESTART_RETRY_SECONDS = 300
# Cloud-backed Tesla providers can acknowledge the start command before their
# charging-state and measured-draw entities catch up. Production telemetry has
# shown the physical transition arriving just after the old 90-second cutoff,
# at which point the compensating stop cancelled a valid deadline charge. Keep
# the VIN-scoped state-plus-draw requirement, but allow that telemetry to settle.
_TESLA_START_CONFIRMATION_TIMEOUT_SECONDS = 150
_TESLA_START_CONFIRMATION_POLL_SECONDS = 5


def _get_tesla_charging_state(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    entity_id: Optional[str] = None,
) -> Optional[str]:
    """Return a usable Tesla charging state for one VIN, when exposed by HA."""
    import re

    entity_id = str(entity_id or "").strip()
    if entity_id:
        state = hass.states.get(entity_id)
        value = str(getattr(state, "state", "") or "").strip().lower()
        if state is not None and value not in {"", "unknown", "unavailable", "none"}:
            return value

    if not vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
        return None

    if vehicle_vin.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charging_state

        state = get_tesla_ble_charging_state(hass, vehicle_vin[4:])
        value = str(getattr(state, "state", "") or "").strip().lower()
        return value if value not in {"", "unknown", "unavailable", "none"} else None

    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if not match or match.group(1).upper() != str(vehicle_vin).upper():
            continue
        value = str(state.state or "").strip().lower()
        if value and value not in {"unknown", "unavailable", "none"}:
            return value
    return None


def _get_tesla_charging_state_changed_at(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    entity_id: Optional[str] = None,
) -> Optional[datetime]:
    """Return when the usable VIN-scoped Tesla charging state last changed."""
    import re

    entity_id = str(entity_id or "").strip()
    if entity_id:
        state = hass.states.get(entity_id)
        value = str(getattr(state, "state", "") or "").strip().lower()
        changed_at = getattr(state, "last_changed", None)
        if (
            state is not None
            and value not in {"", "unknown", "unavailable", "none"}
            and isinstance(changed_at, datetime)
        ):
            return changed_at

    if not vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
        return None

    if vehicle_vin.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charging_state

        state = get_tesla_ble_charging_state(hass, vehicle_vin[4:])
        changed_at = getattr(state, "last_changed", None)
        return changed_at if isinstance(changed_at, datetime) else None

    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if not match or match.group(1).upper() != str(vehicle_vin).upper():
            continue
        value = str(state.state or "").strip().lower()
        changed_at = getattr(state, "last_changed", None)
        if (
            value
            and value not in {"unknown", "unavailable", "none"}
            and isinstance(changed_at, datetime)
        ):
            return changed_at
    return None


def _datetime_is_after(candidate: Optional[datetime], reference: Any) -> bool:
    """Compare HA timestamps without allowing mixed-awareness errors."""
    if not isinstance(candidate, datetime) or not isinstance(reference, datetime):
        return False
    if (candidate.tzinfo is None) != (reference.tzinfo is None):
        return False
    return candidate > reference


def _tesla_restart_telemetry_pending(state: Dict[str, Any]) -> bool:
    """Keep commanded load during the short lag after a physical restart."""
    started_at = state.get("last_start_command_at")
    if not isinstance(started_at, datetime):
        return False
    now = datetime.now(started_at.tzinfo) if started_at.tzinfo else datetime.now()
    return (
        now - started_at
    ).total_seconds() < _TESLA_RESTART_TELEMETRY_GRACE_SECONDS


def _tesla_dynamic_restart_due(state: Dict[str, Any]) -> bool:
    """Bound retries after an owned Tesla session stops unexpectedly."""
    attempted_at = state.get("last_physical_restart_attempt_at")
    if not isinstance(attempted_at, datetime):
        return True
    now = (
        datetime.now(attempted_at.tzinfo)
        if attempted_at.tzinfo
        else datetime.now()
    )
    return (
        now - attempted_at
    ).total_seconds() >= _TESLA_DYNAMIC_RESTART_RETRY_SECONDS


def _mark_tesla_plan_pending(state: Dict[str, Any], amps: int) -> None:
    """Retain possible draw while an owned charging plan waits for recovery."""
    state["transport_recovery_pending"] = True
    state["physical_restart_required"] = True
    state["charging_started"] = False
    state["current_amps"] = max(int(state.get("current_amps", 0) or 0), amps)
    state["reason"] = "Charging plan waiting for transport recovery and fresh vehicle confirmation"


def _tesla_plan_expired(params: Dict[str, Any]) -> bool:
    deadline = params.get("_boost_start_deadline")
    return deadline is not None and (type(deadline) not in (int, float)
        or not math.isfinite(deadline) or datetime.now(dt_timezone.utc).timestamp() >= deadline)


async def _track_recovered_scheduled_start(hass, entry, vehicle_id, state, current):
    """Open the reserved session after charging confirmation under the same lease."""
    from .ev_charging_session import get_session_manager

    def can_open():
        return current() and not state.get("session_id")

    manager = get_session_manager()
    if manager is None or not can_open():
        return
    initial_soc = await _ev_session_soc(hass, entry, vehicle_id, state["params"])
    if can_open():
        session = await manager.start_session(
            vehicle_id=vehicle_id, mode="scheduled", start_soc=initial_soc,
            session_id=state["ownership"].get("session_id"), still_current=can_open,
        )
        if session and can_open():
            state["session_id"] = session.id


async def _restart_owned_tesla(hass, entry, vehicle_id, state, amps):
    """Retry a current plan without renewing its deadline or replaying saved intent."""
    params = dict(state.get("params") or {})
    params.update(vehicle_vin=vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None, amps=amps)
    params["_tesla_plan_recovery_attempt"] = bool(state.get("transport_recovery_pending"))
    baseline = _tesla_physical_charging_snapshot(hass, entry, vehicle_id, params)
    started_at = datetime.now().astimezone()
    state["last_physical_restart_attempt_at"] = started_at
    ownership = state.get("ownership")
    scheduled_recovery = (
        params.get("owner_mode") == "scheduled" and params["_tesla_plan_recovery_attempt"]
    )

    def current():
        if scheduled_recovery:
            from .ev_ownership import get_ev_ownership
            if ownership is None or get_ev_ownership(hass, entry, vehicle_id)[1] is not ownership:
                return False
        return (_dynamic_ev_state.get(entry.entry_id, {}).get(vehicle_id) is state
                and state.get("active") and state.get("ownership") is ownership)

    if not current():
        return False
    success = await _action_start_ev_charging(hass, entry, params, context=None)
    if not current():
        return False
    if success and (scheduled_recovery or params.get("_tesla_start_live_read_required")):
        success, _evidence = await _wait_for_tesla_physical_start(
            hass, entry, vehicle_id, params, baseline, started_at)
        if not current():
            return False
    if not success and (scheduled_recovery or success is None or params.get("_tesla_transport_recovery_pending")
                        or params.get("_tesla_allow_plan_recovery")):
        _mark_tesla_plan_pending(state, amps)
    if success:
        if scheduled_recovery:
            from .ev_ownership import record_ev_command
            try:
                await _track_recovered_scheduled_start(hass, entry, vehicle_id, state, current)
            except Exception as err:
                _LOGGER.debug("Could not track recovered Scheduled charging: %s", err)
            if not current():
                return False
            record_ev_command(hass, entry, vehicle_id, command="start_scheduled",
                              success=True, reason="Tesla charging confirmed after recovery")
        state.pop("transport_recovery_pending", None)
        state["reason"] = ""
    return bool(success)


def _has_fresh_tesla_stop_evidence(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
    started_at: Optional[datetime],
) -> bool:
    """Resolve a conflicting charging flag using the same VIN's fresh telemetry."""
    at = dt_util.utcnow()
    charging_observations: list[tuple[bool, Optional[float]]] = []
    zero_draw_timestamps: list[float] = []
    for entity_id in _tesla_start_confirmation_entity_ids(
        hass, config_entry, vehicle_id, params,
    ):
        if not entity_id.startswith("sensor."):
            continue
        sample = hass.states.get(entity_id)
        # A provider can repeatedly publish its cached value. Compare the
        # state update time across sources, ignoring repeated HA reports.
        observed_at = getattr(sample, "last_updated", None) or getattr(
            sample, "last_changed", None,
        )
        if not is_current_ev_power_observation(observed_at, at=at) or (
            started_at is not None and not _datetime_is_after(observed_at, started_at)
        ):
            continue
        timestamp = _tesla_connection_observation_timestamp(sample)
        if timestamp is None:
            continue

        if re.search(r"_(?:charging|charging_state|charge_state)(?:_\d+)?$", entity_id):
            value = str(sample.state or "").strip().lower()
            if value not in {"", "unknown", "unavailable", "none"}:
                charging_observations.append((value == "stopped", timestamp))
        elif re.search(
            r"_(?:charger_current|charge_current|charging_current|charger_actual_current)(?:_\d+)?$",
            entity_id,
        ):
            amps, error, _age = _phase_current_state_amps(sample)
            if error is None:
                if amps > 0.5:
                    return False
                zero_draw_timestamps.append(timestamp)
        elif re.search(r"_(?:charger_power|charge_power|charging_power)(?:_\d+)?$", entity_id):
            power_kw, available = _power_state_kw_reading(sample)
            if available and float(sample.state) >= 0:
                if power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
                    return False
                zero_draw_timestamps.append(timestamp)

    stopped, stopped_at = _reconcile_tesla_connection_observations(charging_observations)
    if stopped is not True or stopped_at is None:
        return False
    return any(
        timestamp >= stopped_at - TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
        for timestamp in zero_draw_timestamps
    )


async def _reconcile_stopped_smart_schedule_tesla(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: Dict[str, Any],
) -> bool:
    """Replace stale commanded current with fresh stopped/zero-A telemetry."""
    params = state.get("params") or {}
    current_amps = int(state.get("current_amps", 0) or 0)
    if (
        params.get("charger_type", "tesla") != "tesla"
        or state.get("transport_recovery_pending")
        or params.get("owner_mode") != "smart_schedule"
        or current_amps <= 0
        or _tesla_restart_telemetry_pending(state)
    ):
        return False

    if vehicle_id.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charging_state

        charging = get_tesla_ble_charging_state(hass, vehicle_id[4:])
        if not is_current_ev_power_observation(
            getattr(charging, "last_reported", None)
            or getattr(charging, "last_updated", None)
        ):
            return False

    observed_amps = await _observed_owned_charge_amps(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    charging_state = _get_tesla_charging_state(
        hass,
        vehicle_id,
        (
            params.get("tesla_charging_state_entity")
            or params.get("charger_status_entity")
        ),
    )
    if observed_amps is not None and observed_amps > 0.5:
        return False
    if observed_amps is None or charging_state != "stopped":
        if (
            charging_state != "charging"
            or not _is_explicit_tesla_vin(vehicle_id)
            or not _has_fresh_tesla_stop_evidence(
                hass, config_entry, vehicle_id, params, state.get("last_start_command_at"),
            )
        ):
            return False
    state["physical_restart_required"] = True
    state["current_amps"] = 0
    state["target_amps"] = 0
    state["charging_started"] = False
    _LOGGER.warning(
        "Dynamic EV: Tesla %s reports stopped with near-zero draw while "
        "Smart Schedule still holds a %sA command. Rechecking eligibility "
        "for a restart.",
        vehicle_id,
        current_amps,
    )
    return True


# A car that finished at its own charge limit reports Complete. It draws
# nothing until the limit is raised, so Scheduled treats it like Stopped.
_SCHEDULED_STOPPED_STATES = frozenset({"stopped", "complete"})


def _scheduled_ble_prefix(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_id: str,
) -> str | None:
    """Return the configured BLE loadpoint for this exact Scheduled vehicle."""
    config = {**config_entry.data, **config_entry.options}
    prefix = vehicle_id[4:]
    if vehicle_id.startswith("ble_"):
        if config.get(CONF_EV_PROVIDER) != EV_PROVIDER_TESLA_BLE or prefix not in resolve_ble_prefixes(hass, config):
            return None
        return prefix
    if config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH and _is_explicit_tesla_vin(vehicle_id):
        return _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_id) or None
    return None


async def _scheduled_tesla_charge_complete(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_id: str,
) -> bool:
    """Whether the car reports it finished charging at its own limit.

    A current paired BLE report is authoritative. Otherwise use the exact-VIN
    native charging state, as Price-level charging does before a start.
    """
    from ..tesla_ble import get_tesla_ble_charging_state, get_tesla_ble_observed_at

    prefix = _scheduled_ble_prefix(hass, config_entry, vehicle_id)
    if prefix:
        charging = get_tesla_ble_charging_state(hass, prefix)
        if charging is not None and is_current_ev_power_observation(
            get_tesla_ble_observed_at(hass, charging)
        ):
            return str(getattr(charging, "state", "")).strip().lower() == "complete"
    if vehicle_id.startswith("ble_"):
        return False
    # Resolve the same exact-vehicle sensor that the Scheduled release reads.
    entity_id = await _get_tesla_ev_entity(
        hass, r"sensor\..*_(charging_state|charging|charge_state)(?:_\d+)?$",
        vehicle_id, warn_on_missing=False, config_entry=config_entry,
    )
    return await _is_vehicle_charge_complete(hass, vehicle_id, entity_id)


def _has_fresh_scheduled_ble_stop(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_id: str, started_at: datetime | None,
) -> bool:
    """Check the configured BLE loadpoint without falling through to Fleet telemetry."""
    from ..tesla_ble import (
        get_tesla_ble_charge_current_state,
        get_tesla_ble_charge_power_state,
        get_tesla_ble_charging_state,
        get_tesla_ble_observed_at,
    )

    prefix = _scheduled_ble_prefix(hass, config_entry, vehicle_id)
    if not prefix:
        return False

    def fresh(sample):
        observed_at = get_tesla_ble_observed_at(hass, sample)
        return is_current_ev_power_observation(observed_at) and (
            started_at is None or _datetime_is_after(observed_at, started_at)
        )

    charging = get_tesla_ble_charging_state(hass, prefix)
    if (
        str(getattr(charging, "state", "")).strip().lower() not in _SCHEDULED_STOPPED_STATES
        or not fresh(charging)
    ):
        return False

    current = get_tesla_ble_charge_current_state(hass, prefix)
    amps, _, _ = _phase_current_state_amps(current) if fresh(current) else (None, None, None)
    if amps is not None and amps > 0.5:
        return False

    power = get_tesla_ble_charge_power_state(hass, prefix)
    if fresh(power) and float(power.state) >= 0:
        power_kw, available = _power_state_kw_reading(power)
        if available:
            return power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
    return amps is not None


# How long a Scheduled Tesla may sit silently stopped before its stale control
# is released so Scheduled can start it again.
SCHEDULED_QUIET_STOP_RELEASE_SECONDS = 15 * 60


def _reading_shows_draw(reading: Any) -> bool:
    try:
        return reading is not None and float(reading.state) > 0
    except (TypeError, ValueError):
        return False


def _scheduled_tesla_last_known_stopped(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_id: str, native_status: str | None,
    native_readings: tuple = (),
) -> bool:
    """Whether the car last reported Stopped/Complete and no reading of any age shows draw."""
    if native_status is not None:
        return (
            native_status in _SCHEDULED_STOPPED_STATES
            and not any(map(_reading_shows_draw, native_readings))
        )
    from ..tesla_ble import (
        get_tesla_ble_charge_current_state, get_tesla_ble_charge_power_state,
        get_tesla_ble_charging_state,
    )

    config = {**config_entry.data, **config_entry.options}
    prefix = vehicle_id[4:]
    if config.get(CONF_EV_PROVIDER) != EV_PROVIDER_TESLA_BLE or prefix not in resolve_ble_prefixes(hass, config):
        return False
    charging = get_tesla_ble_charging_state(hass, prefix)
    if str(getattr(charging, "state", "")).strip().lower() not in _SCHEDULED_STOPPED_STATES:
        return False
    return not any(map(_reading_shows_draw, (
        get_tesla_ble_charge_power_state(hass, prefix),
        get_tesla_ble_charge_current_state(hass, prefix),
    )))


_CHARGE_COMPLETE_HOLD_REASON = "Vehicle reports charge complete; no charging commands sent"


def _dynamic_tesla_charge_complete_hold(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: Dict[str, Any],
    live_status: Optional[Dict[str, Any]],
) -> bool:
    """Whether this car's own BLE bridge reports Complete with no draw anywhere.

    A car that finished at its own charge limit draws nothing until the limit
    is raised, so rate and restart commands cannot change site load. While it
    sleeps the BLE write fails, and in Both mode each failure fell through to
    a billed Fleet wake, retried every few minutes until the session ended.

    Complete must have been received during the bridge's current BLE link (a
    dropped link leaves stale readings) and after this session's last
    confirmed Start. No measured BLE current or power reading of any age, and
    no measured site EV power, may show draw.
    """
    from ..tesla_ble import (
        get_tesla_ble_charge_current_state, get_tesla_ble_charge_power_state,
        get_tesla_ble_charging_state, get_tesla_ble_connected_at,
        get_tesla_ble_observed_at,
    )

    params = state.get("params") or {}
    if params.get("charger_type", "tesla") != "tesla" or not isinstance(live_status, dict):
        return False
    if _live_status_power_kw(live_status, "ev_power") > _ACTIVE_EV_POWER_EPSILON_KW:
        return False
    target_vehicle_id = (
        params.get("vehicle_vin")
        if vehicle_id == DEFAULT_VEHICLE_ID and params.get("vehicle_vin")
        else vehicle_id
    )
    prefix = _scheduled_ble_prefix(hass, config_entry, target_vehicle_id)
    if not prefix:
        return False
    charging = get_tesla_ble_charging_state(hass, prefix)
    if str(getattr(charging, "state", "")).strip().lower() != "complete":
        return False
    observed_at = get_tesla_ble_observed_at(hass, charging)
    connected_at = get_tesla_ble_connected_at(hass, prefix)
    if connected_at is None or not _datetime_is_after(observed_at, connected_at):
        return False
    started_at = state.get("last_start_command_at")
    if started_at is not None and not _datetime_is_after(observed_at, started_at):
        return False
    return not any(map(_reading_shows_draw, (
        get_tesla_ble_charge_power_state(hass, prefix),
        get_tesla_ble_charge_current_state(hass, prefix),
    )))


def _hold_dynamic_tesla_at_charge_complete(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: Dict[str, Any],
    live_status: Optional[Dict[str, Any]],
) -> bool:
    """Withhold rate/restart commands while the car reports Complete."""
    if _dynamic_tesla_charge_complete_hold(hass, config_entry, vehicle_id, state, live_status):
        if "charge_complete_hold" not in state:
            state["charge_complete_hold"] = {"prior_reason": state.get("reason")}
            _LOGGER.info(
                "Dynamic EV: %s reports charge complete with no draw; "
                "holding without charging commands",
                vehicle_id,
            )
        state["reason"] = _CHARGE_COMPLETE_HOLD_REASON
        return True
    hold = state.pop("charge_complete_hold", None)
    if hold is not None and state.get("reason") == _CHARGE_COMPLETE_HOLD_REASON:
        state["reason"] = (hold or {}).get("prior_reason") or ""
    return False


async def _release_stopped_scheduled_tesla(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
) -> bool:
    """Retire stale Scheduled control so its policy can admit a fresh Start."""
    from .ev_ownership import get_ev_ownerships

    state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
    lease = get_ev_ownerships(hass, config_entry).get(vehicle_id)
    params = (state or {}).get("params") or {}
    if (
        not state or not state.get("active")
        or params.get("owner_mode") != "scheduled"
        or params.get("charger_type", "tesla") != "tesla"
        or not lease or lease.get("owner") != "powersync" or lease.get("owner_mode") != "scheduled"
        or int(state.get("current_amps", 0) or 0) <= 0
        or state.get("transport_recovery_pending")
        or _tesla_restart_telemetry_pending(state)
    ):
        return False

    started_at = state.get("last_start_command_at")
    native_confirmed = False
    native_status = None
    native_readings: tuple = ()
    if not vehicle_id.startswith("ble_"):
        entity_id = await _get_tesla_ev_entity(
            hass, r"sensor\..*_(charging_state|charging|charge_state)(?:_\d+)?$",
            vehicle_id, warn_on_missing=False, config_entry=config_entry,
        )
        charging = hass.states.get(entity_id) if entity_id else None
        observed_at = getattr(charging, "last_reported", None) or getattr(charging, "last_updated", None)
        native_status = str(getattr(charging, "state", "")).strip().lower()
        native_status_fresh = is_current_ev_power_observation(observed_at) and (
            started_at is None or _datetime_is_after(observed_at, started_at)
        )
        if native_status_fresh and native_status not in {
            *_SCHEDULED_STOPPED_STATES, "", "unknown", "unavailable", "none",
        }:
            return False

        current_entity = await _get_tesla_ev_entity(
            hass,
            r"sensor\..*_(charge_current|charging_current|charger_current|charger_actual_current)(?:_\d+)?$",
            vehicle_id,
            warn_on_missing=False,
            config_entry=config_entry,
        )
        power_kw, power_available = await _get_observed_ev_power_reading_kw(hass, vehicle_id, {})
        current = hass.states.get(current_entity) if current_entity else None
        native_readings = (current,)
        amps, _error, _age = _phase_current_state_amps(current)
        if (
            (entity_id is not None and hass.states.get(entity_id) is not charging)
            or (amps is not None and amps > 0.5)
            or (power_available and power_kw > _ACTIVE_EV_POWER_EPSILON_KW)
        ):
            return False

        native_confirmed = (
            native_status_fresh and native_status in _SCHEDULED_STOPPED_STATES
            and (amps is not None or power_available)
        )

    # A car that stops mid-window and then sleeps never sends the fresh report
    # above, which held Scheduled ("control active") until the window ended.
    # After a quiet period its last known Stopped, with no current reading of
    # any age (and, for BLE, no power reading of any age) showing draw, lets
    # Scheduled re-check and start again. Releasing never sends a Stop. Each new Start
    # resets the clock, so retries stay at most one per quiet period.
    quiet_stop = (
        isinstance(started_at, datetime)
        and (
            datetime.now(started_at.tzinfo) if started_at.tzinfo else datetime.now()
        ) - started_at >= timedelta(seconds=SCHEDULED_QUIET_STOP_RELEASE_SECONDS)
        and _scheduled_tesla_last_known_stopped(
            hass, config_entry, vehicle_id,
            native_status if not vehicle_id.startswith("ble_") else None,
            native_readings,
        )
    )

    # A concurrent Start can transfer the dynamic controller in place.
    if _start_dynamic_lock.locked():
        return False
    async with _start_dynamic_lock:
        if (
            not native_confirmed
            and not _has_fresh_scheduled_ble_stop(hass, config_entry, vehicle_id, started_at)
            and not quiet_stop
        ):
            return False
        await _action_stop_ev_charging_dynamic(hass, config_entry, {
            "vehicle_id": vehicle_id,
            "stop_charging": False,
            "stop_reason": (
                "Scheduled Tesla reports stopped and zero draw" if not quiet_stop
                or native_confirmed else "Scheduled Tesla stayed stopped and quiet"
            ),
            "_expected_state": state,
            "_expected_lease": lease,
        })
    return (
        _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) is not state
        and get_ev_ownerships(hass, config_entry).get(vehicle_id) is None
    )


def _tesla_start_confirmation_entity_ids(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: str,
    params: Dict[str, Any],
) -> set[str]:
    """Return only telemetry entities associated with one Tesla loadpoint."""
    # Do not trust a caller-supplied state/power entity here. Confirmation is
    # safety-sensitive and must come from a registry-proven VIN device or the
    # BLE bridge explicitly paired to this VIN.
    entity_ids: set[str] = set()

    normalized_vin = str(vehicle_vin or "").upper()
    if len(normalized_vin) == 17 and normalized_vin.isalnum():
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        for device in iter_device_entries(device_registry):
            if not any(
                len(identifier) >= 2
                and identifier[0] in TESLA_EV_INTEGRATIONS
                and str(identifier[1]).upper() == normalized_vin
                for identifier in getattr(device, "identifiers", set())
            ):
                continue
            entity_ids.update(
                entity.entity_id
                for entity in entity_registry.entities.values()
                if entity.device_id == device.id
            )

    paired_prefix = _resolve_ble_prefix_for_vehicle(
        hass,
        config_entry,
        vehicle_vin,
    )
    if paired_prefix:
        entity_ids.update(
            {
                f"sensor.{paired_prefix}_charging_state",
                f"sensor.{paired_prefix}_charging",
                f"sensor.{paired_prefix}_charge_current",
                f"sensor.{paired_prefix}_charger_current",
                f"sensor.{paired_prefix}_charger_actual_current",
                f"sensor.{paired_prefix}_charge_power",
                f"sensor.{paired_prefix}_charger_power",
            }
        )
    return entity_ids


def _tesla_physical_charging_snapshot(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: str,
    params: Dict[str, Any],
    *,
    updated_after: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read VIN-scoped physical charging evidence, excluding control limits."""
    charging_observations: list[tuple[Optional[datetime], str, bool]] = []
    measurements: set[str] = set()
    fresh_measurements: set[str] = set()
    direct_measurements: set[str] = set()
    fresh_direct_measurements: set[str] = set()

    for entity_id in _tesla_start_confirmation_entity_ids(
        hass,
        config_entry,
        vehicle_vin,
        params,
    ):
        state = hass.states.get(entity_id)
        if state is None:
            continue
        value = str(getattr(state, "state", "") or "").strip().lower()
        if value in {"", "unknown", "unavailable", "none"}:
            continue
        entity_id_lower = entity_id.lower()
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charging|charging_state|charge_state)(?:_\d+)?$",
            entity_id_lower,
        ):
            updated_at = getattr(state, "last_updated", None) or getattr(
                state,
                "last_changed",
                None,
            )
            charging_observations.append(
                (updated_at, entity_id, value == "charging")
            )
            continue

        measurement = None
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_current|charge_current|charging_current|"
            r"charger_actual_current)(?:_\d+)?$",
            entity_id_lower,
        ):
            current = _coerce_positive_float(value)
            if current is not None and current > 0.5:
                measurement = f"{entity_id}={current:.1f}A"
        elif entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_power|charge_power|charging_power)(?:_\d+)?$",
            entity_id_lower,
        ):
            power_kw, available = _power_state_kw_reading(state)
            if available and power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
                measurement = f"{entity_id}={power_kw:.2f}kW"

        if measurement is None:
            continue
        measurements.add(measurement)
        updated_at = getattr(state, "last_updated", None) or getattr(
            state,
            "last_changed",
            None,
        )
        if updated_after is not None and _datetime_is_after(
            updated_at,
            updated_after,
        ):
            fresh_measurements.add(measurement)

    # Tesla's energy coordinator exposes Wall Connector readings by exact
    # physical vehicle key. This is stronger start evidence than a lagging
    # cloud charging-state sensor, but only when the sample is typed as power,
    # is attributable to this exact VIN, exceeds viable charging draw, and was
    # observed after the command. VIN-less connector totals are deliberately
    # excluded from this safety-sensitive gate.
    normalized_vin_key = re.sub(
        r"[^a-z0-9]+",
        "",
        str(vehicle_vin or "").lower(),
    )
    if len(normalized_vin_key) == 17:
        entry_data = (
            getattr(hass, "data", {})
            .get(DOMAIN, {})
            .get(config_entry.entry_id, {})
        )
        coordinator = entry_data.get("tesla_coordinator")
        coordinator_data = getattr(coordinator, "data", None)
        if isinstance(coordinator_data, Mapping):
            physical_key = f"vehicle:{normalized_vin_key}"
            power_by_key = coordinator_data.get(
                "ev_power_fallback_by_physical_key"
            )
            if isinstance(power_by_key, Mapping) and physical_key in power_by_key:
                try:
                    direct_power_kw = float(power_by_key[physical_key])
                except (TypeError, ValueError, OverflowError):
                    direct_power_kw = -1.0
                if (
                    math.isfinite(direct_power_kw)
                    and direct_power_kw
                    >= TESLA_MIN_CONFIRMED_CHARGING_POWER_KW
                ):
                    measurement = (
                        f"tesla_coordinator:{physical_key}="
                        f"{direct_power_kw:.2f}kW"
                    )
                    measurements.add(measurement)
                    direct_measurements.add(measurement)
                    if updated_after is not None and _datetime_is_after(
                        coordinator_data.get("last_update"),
                        updated_after,
                    ):
                        fresh_measurements.add(measurement)
                        fresh_direct_measurements.add(measurement)

    # Fleet, Teslemetry, and a paired BLE bridge can all publish the same
    # vehicle's charging state at different cadences.  Treating those values
    # as a boolean OR lets an older cloud "charging" sample overrule a newer
    # local/BLE "stopped" sample.  A Smart Schedule restart then incorrectly
    # recovers an already-stopped car without sending a physical start command.
    # Prefer the newest usable observation; if providers updated inside the
    # existing connection-conflict window disagree, fail closed and require
    # the normal confirmed-start path.
    timestamped_observations = [
        observation
        for observation in charging_observations
        if isinstance(observation[0], datetime)
    ]
    if timestamped_observations:
        def _observation_timestamp(
            observation: tuple[Optional[datetime], str, bool],
        ) -> float:
            observed_at = observation[0]
            assert isinstance(observed_at, datetime)
            try:
                return observed_at.timestamp()
            except (OSError, OverflowError, ValueError):
                return float("-inf")

        newest_timestamp = max(
            _observation_timestamp(observation)
            for observation in timestamped_observations
        )
        newest_observations = [
            observation
            for observation in timestamped_observations
            if (
                newest_timestamp - _observation_timestamp(observation)
                < TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
            )
        ]
        charging = bool(newest_observations) and all(
            observation[2] for observation in newest_observations
        )
    else:
        # Lightweight test doubles and legacy HA states may omit timestamps.
        # Preserve the single-source behavior, while still refusing an exact
        # same-snapshot disagreement.
        charging = bool(charging_observations) and all(
            observation[2] for observation in charging_observations
        )

    return {
        "charging": charging,
        # Whether any usable charge-state reading existed, so "not charging"
        # can be told apart from "no telemetry at all".
        "charging_observed": bool(charging_observations),
        "measurements": frozenset(measurements),
        "fresh_measurements": frozenset(fresh_measurements),
        "direct_measurements": frozenset(direct_measurements),
        "fresh_direct_measurements": frozenset(fresh_direct_measurements),
    }


async def _wait_for_tesla_physical_start(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: str,
    params: Dict[str, Any],
    baseline: Dict[str, Any],
    command_started_at: datetime,
    *,
    timeout_seconds: int = _TESLA_START_CONFIRMATION_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Wait for fresh VIN-scoped charging state plus measured draw."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, timeout_seconds)
    live_reads = 0
    next_live_read = loop.time()
    request_live_read = bool(params.pop("_tesla_start_live_read_required", False))
    from ..tesla_ev_observation import TeslaVehicleObservation, get_tesla_vehicle_observation
    config = {**config_entry.data, **config_entry.options}
    canonical = canonical_tesla_vehicle_id(config, str(vehicle_vin or ""))
    while True:
        direct = params.get("_tesla_start_observation")
        cached = get_tesla_vehicle_observation(hass, canonical,
            preferred_entity_id=params.get("_tesla_command_entity_id"),
            updated_after=command_started_at.timestamp())
        if not isinstance(direct, TeslaVehicleObservation):
            direct = cached
        elif (isinstance(cached, TeslaVehicleObservation)
                and cached.source_charge_timestamp > direct.source_charge_timestamp
                and all(getattr(cached, field) == getattr(direct, field) for field in (
                    "vin", "domain", "config_entry_id", "device_id", "producer_identity"))):
            # An early live read can still show stopped while charging ramps.
            # Recheck the same producer's newer cache without more provider I/O.
            direct = cached
        if (isinstance(direct, TeslaVehicleObservation)
                and direct.vin == canonical
                and command_started_at.timestamp() < direct.source_charge_timestamp
                and 0 <= datetime.now(dt_timezone.utc).timestamp() - direct.source_charge_timestamp <= 90
                and _tesla_observed_command_state(direct) == "charging"):
            return True, f"fresh {direct.domain} charging state and measured draw"
        snapshot = _tesla_physical_charging_snapshot(
            hass,
            config_entry,
            vehicle_vin,
            params,
            updated_after=command_started_at,
        )
        measurement_appeared = bool(
            snapshot["measurements"] - baseline.get("measurements", frozenset())
        )
        measurement_refreshed = bool(snapshot["fresh_measurements"])
        direct_physical_confirmation = bool(
            snapshot.get("fresh_direct_measurements", frozenset())
        )
        if (
            direct_physical_confirmation
            or (
                snapshot["charging"]
                and snapshot["measurements"]
                and (
                    measurement_appeared
                    or measurement_refreshed
                )
            )
        ):
            evidence_set = (
                snapshot.get("fresh_direct_measurements", frozenset())
                if direct_physical_confirmation
                else snapshot["measurements"]
            )
            evidence = ", ".join(sorted(evidence_set))
            return True, evidence

        remaining = deadline - loop.time()
        if remaining <= 0:
            return False, (
                "no fresh VIN-scoped charging state and measured draw or "
                "fresh exact-VIN Wall Connector charging power"
            )
        if request_live_read and live_reads < 2 and loop.time() >= next_live_read:
            live_reads += 1
            direct = await _fresh_tesla_command_observation(
                hass, config_entry, vehicle_vin, params, timeout=min(10, remaining))
            next_live_read = loop.time() + 5
            if direct is not None:
                params["_tesla_start_observation"] = direct
            continue
        await asyncio.sleep(
            min(_TESLA_START_CONFIRMATION_POLL_SECONDS, remaining)
        )


def _effective_ev_power_kw(
    commanded_power_kw: float,
    observed_power_kw: float,
    observed_power_available: bool,
    *,
    charging_state: Optional[str] = None,
    restart_telemetry_pending: bool = False,
) -> float:
    """Resolve the EV load used for surplus accounting (see ``surplus_ev_power_kw``)."""
    from ..ev_load import surplus_ev_power_kw

    return surplus_ev_power_kw(
        commanded_power_kw,
        observed_power_kw,
        observed_power_available,
        reported_stopped=charging_state in _TESLA_NON_CHARGING_STATES,
        restart_telemetry_pending=restart_telemetry_pending,
    )


async def _is_vehicle_charge_complete(
    hass: HomeAssistant,
    vehicle_vin: str,
    charging_state_entity: Optional[str] = None,
) -> bool:
    """Return whether exact-VIN Tesla telemetry says it reached its target.

    Tesla Fleet entity IDs are based on the device name, not necessarily the
    VIN.  Prefer a previously resolved state entity, then bind through the
    VIN's device registry entry before retaining the legacy VIN-prefix probe.
    """
    state = _get_tesla_charging_state(hass, vehicle_vin, charging_state_entity)
    if state is None:
        charging_state_entity = await _get_tesla_ev_entity(
            hass,
            r"sensor\..*(charging_state|charging)(?:_\d+)?$",
            vehicle_vin,
            warn_on_missing=False,
        )
        state = _get_tesla_charging_state(hass, vehicle_vin, charging_state_entity)
    return state == "complete"


def _dynamic_ev_soc_vehicle_vin(vehicle_id: str, params: Dict[str, Any]) -> Optional[str]:
    """Return the VIN/vehicle identifier to use for dynamic EV SOC lookups."""
    return (
        params.get("vehicle_vin")
        or params.get("vehicle_id")
        or (vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None)
    )


async def _get_dynamic_ev_battery_level(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
) -> Optional[float]:
    """Return current EV SOC for dynamic charging when available."""
    try:
        from .ev_charging_planner import get_ev_battery_level
    except (ImportError, AttributeError) as err:
        _LOGGER.debug("Dynamic EV: could not import EV battery lookup: %s", err)
        return None

    try:
        soc = await get_ev_battery_level(
            hass,
            config_entry,
            _dynamic_ev_soc_vehicle_vin(vehicle_id, params),
        )
    except Exception as err:
        _LOGGER.debug("Dynamic EV: could not read EV battery level: %s", err)
        return None

    if soc is None:
        return None

    try:
        return float(soc)
    except (TypeError, ValueError):
        return None


async def _ev_session_soc(hass, config_entry, vehicle_id: str, params: dict) -> int | None:
    """Record the identified vehicle's percentage in EV charging history."""
    if _dynamic_ev_soc_vehicle_vin(vehicle_id, params) in (None, DEFAULT_VEHICLE_ID):
        return None
    level = await _get_dynamic_ev_battery_level(hass, config_entry, vehicle_id, params)
    return int(level) if level is not None and 0 <= level <= 100 else None


async def _solar_surplus_tesla_charge_limit(hass, config_entry, vehicle_id: str) -> float | None:
    """Read the latest numeric limit reported for this Tesla without waking it."""
    from ..const import TESLA_BLE_SENSOR_CHARGE_LIMIT
    from ..tesla_ble import get_tesla_ble_observed_at
    from .generic_charger_soc import ev_soc_from_state

    config = {**config_entry.data, **config_entry.options}
    limits = []
    if _is_explicit_tesla_vin(vehicle_id):
        entity = await _get_tesla_ev_entity(
            hass, r"(?:number|sensor)\..*_charge_limit(?:_soc)?(?:_\d+)?$",
            vehicle_id, config_entry=config_entry, warn_on_missing=False,
        )
        sample = hass.states.get(entity) if entity else None
        value = ev_soc_from_state(sample)
        if value is not None and value > 0:
            observed = getattr(sample, "last_reported", None) or getattr(sample, "last_updated", None)
            limits.append((observed, value))

    if vehicle_id.startswith("ble_") or (
        _is_explicit_tesla_vin(vehicle_id) and config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
    ):
        prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_id)
        if prefix:
            sample = hass.states.get(TESLA_BLE_SENSOR_CHARGE_LIMIT.format(prefix=prefix))
            value = ev_soc_from_state(sample)
            if value is not None and value > 0:
                limits.append((get_tesla_ble_observed_at(hass, sample), value))

    if not limits:
        return None
    # If equally recent providers disagree, respect the lower limit.
    return max(limits, key=lambda item: (
        item[0].timestamp() if isinstance(item[0], datetime) else 0, -item[1]
    ))[1]


_SOLAR_CEILING_SOC_UNAVAILABLE = "EV battery level unavailable for Solar Surplus ceiling"


def _solar_session_held_stopped_without_charge(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: Dict[str, Any],
    params: Dict[str, Any],
    *,
    require_confirmed_stop: bool = False,
) -> bool:
    """Return whether a Tesla Solar Surplus session is already held stopped.

    True only when this controller's own last command left the car at 0 A
    (no pending, unconfirmed or recovering command, and no Start since) and
    the car's VIN-bound telemetry shows a charge state that is not charging,
    with no positive current or power anywhere. Any doubt returns False.
    ``require_confirmed_stop`` additionally requires a recorded successful
    Stop by this controller, excluding sessions that never started.
    """
    if params.get("charger_type", "tesla") != "tesla":
        return False
    if not (
        state.get("active") is True
        and state.get("charging_started") is False
        and state.get("current_amps") == 0
        and state.get("target_amps") == 0
    ):
        return False
    if any(state.get(key) for key in (
        "stop_outcome", "transport_recovery_pending", "external_manual_override",
        "last_physical_restart_attempt_at",
    )):
        return False
    started_at = state.get("last_start_command_at")
    stopped_at = state.get("last_stop_command_at")
    if require_confirmed_stop and stopped_at is None:
        return False
    if started_at is not None:
        try:
            if stopped_at is None or started_at.timestamp() >= stopped_at.timestamp():
                return False
        except (AttributeError, OSError, OverflowError, ValueError):
            return False
    snapshot = _tesla_physical_charging_snapshot(hass, config_entry, vehicle_id, params)
    return bool(
        snapshot.get("charging_observed")
        and not snapshot.get("charging")
        and not snapshot.get("measurements")
    )


async def _dynamic_ev_full_soc_reason(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
) -> Optional[str]:
    """Return a stop/block reason if the target EV is already full."""
    ev_soc = await _get_dynamic_ev_battery_level(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    if ev_soc is not None and ev_soc >= FULL_EV_SOC:
        return f"EV {ev_soc}% >= {FULL_EV_SOC}%, already full"

    mode = params.get("owner_mode") or params.get("dynamic_mode", "solar_surplus")
    if mode != "solar_surplus":
        return None

    executor = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("auto_schedule_executor")
    target = executor.enabled_target_soc(vehicle_id) if executor is not None else None
    if params.get("charger_type", "tesla") == "tesla":
        vehicle = _dynamic_ev_soc_vehicle_vin(vehicle_id, params)
        if vehicle:
            if ev_soc is None and _is_explicit_tesla_vin(vehicle):
                config = {**config_entry.data, **config_entry.options}
                if config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH:
                    from ..tesla_ble import get_tesla_ble_battery_state, get_tesla_ble_observed_at
                    from .generic_charger_soc import ev_soc_from_state

                    prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle)
                    if prefix:
                        sample = get_tesla_ble_battery_state(hass, prefix)
                        if is_current_ev_power_observation(get_tesla_ble_observed_at(hass, sample)):
                            ev_soc = ev_soc_from_state(sample)
            limit = await _solar_surplus_tesla_charge_limit(hass, config_entry, vehicle)
            if limit is not None:
                target = min(target, limit) if target is not None else limit
    if target is None:
        return None
    if ev_soc is None:
        return f"{_SOLAR_CEILING_SOC_UNAVAILABLE} {target:g}%"
    if ev_soc >= target:
        return f"EV {ev_soc:g}% reached Solar Surplus ceiling {target:g}%"
    return None


async def _get_observed_ev_power_reading_kw(
    hass: HomeAssistant,
    vehicle_id: str,
    params: dict,
    *,
    allow_wall_connector_fallback: bool = False,
    charger_meter_power_kw: Optional[float] = None,
) -> tuple[float, bool]:
    """Return measured EV power and whether a numeric source was available."""
    power_entity_keys = (
        "charger_power_entity",
        "charger_power_sensor",
        "charger_power_sensor_entity",
        "ev_power_entity",
        "ev_power_sensor",
        "power_entity",
    )
    for key in power_entity_keys:
        entity_id = params.get(key)
        if entity_id:
            state = hass.states.get(str(entity_id))
            power_kw, available = _power_state_kw_reading(state)
            available = available and is_current_ev_power_observation(
                getattr(state, "last_reported", None)
                or getattr(state, "last_updated", None)
                or getattr(state, "last_changed", None)
            )
            if available:
                return power_kw, True

    charger_type = params.get("charger_type", "tesla")

    # The BLE-only Solar Surplus fallback deliberately uses a synthetic
    # ``ble_<prefix>`` loadpoint ID.  It has no Fleet VIN to resolve, but it
    # still has a prefix-scoped, fresh BLE meter.  Do not silently turn that
    # observed draw into zero: an already-charging session needs it to retain
    # its existing draw when calculating the next rate.
    if charger_type == "tesla" and vehicle_id.startswith("ble_"):
        from ..tesla_ble import (
            get_tesla_ble_charge_power_state,
            get_tesla_ble_observed_at,
            get_tesla_ble_charging_state,
        )

        state = get_tesla_ble_charge_power_state(hass, vehicle_id[4:])
        power_kw, available = _power_state_kw_reading(state)
        available = available and is_current_ev_power_observation(
            get_tesla_ble_observed_at(hass, state)
        )
        if available:
            # The bridge keeps re-reporting an unchanged watt value, so the
            # freshness gate above cannot retire it.  An explicit non-charging
            # state disproves it; surplus accounting must not spend phantom
            # kilowatts (Discord #409).  This is the same invariant the
            # display path applies, via the same provider-neutral helper.
            charging = get_tesla_ble_charging_state(hass, vehicle_id[4:])
            if is_ev_power_contradicted_by_state(
                power_kw,
                getattr(charging, "state", ""),
                state_changed_at=(
                    getattr(charging, "last_changed", None)
                    or getattr(charging, "last_updated", None)
                ),
                state_reported_at=get_tesla_ble_observed_at(hass, charging),
                power_value_updated_at=(
                    getattr(state, "last_changed", None)
                    or getattr(state, "last_updated", None)
                ),
            ):
                return 0.0, True
            return power_kw, True

    # Sigenergy exposes no power *meter* entity — only charge/discharge power
    # *limit* entities — so the loop above can never resolve a reading for it.
    # Without one, surplus accounting falls back to commanded amps, which are
    # zero after a reload while the charger keeps delivering. The caller reads
    # the charger's own meter over Modbus and supplies it here.
    if charger_type == "sigenergy" and charger_meter_power_kw is not None:
        try:
            return max(0.0, float(charger_meter_power_kw)), True
        except (TypeError, ValueError):
            pass

    if charger_type == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID:
        wall_power_kw = 0.0
        wall_power_available = False
        if allow_wall_connector_fallback:
            for state in hass.states.async_all("sensor"):
                entity_id = state.entity_id.lower()
                if "wall_connector" not in entity_id or "power" not in entity_id:
                    continue
                if any(token in entity_id for token in ("voltage", "current", "energy", "frequency")):
                    continue
                power_kw, available = _power_state_kw_reading(state)
                available = available and is_current_ev_power_observation(
                    getattr(state, "last_reported", None)
                    or getattr(state, "last_updated", None)
                    or getattr(state, "last_changed", None)
                )
                if available:
                    wall_power_available = True
                    wall_power_kw = max(wall_power_kw, power_kw)
            if wall_power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
                return wall_power_kw, True

        try:
            entity = await _get_tesla_ev_entity(
                hass,
                r"sensor\..*(charger_power|charging_power|charge_power)(?:_\d+)?$",
                vehicle_id,
                warn_on_missing=False,
            )
            if entity:
                state = hass.states.get(entity)
                power_kw, available = _power_state_kw_reading(state)
                available = available and is_current_ev_power_observation(
                    getattr(state, "last_reported", None)
                    or getattr(state, "last_updated", None)
                    or getattr(state, "last_changed", None)
                )
                if available:
                    return power_kw, True
        except Exception as err:
            _LOGGER.debug("Solar surplus EV: could not read Tesla EV power entity: %s", err)

    if charger_type == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID and wall_power_available:
        return wall_power_kw, True

    # Some BLE bridges expose measured current but no power sensor. Fresh
    # Stopped + exactly 0 A is still proof of zero draw: retaining a previous
    # commanded rate here prevents the surplus controller from issuing a new
    # start. Never use a writable current limit, another car, or stale samples.
    # Positive current is deliberately not converted to estimated power.
    if charger_type == "tesla" and vehicle_id.startswith("ble_"):
        from ..tesla_ble import (
            get_tesla_ble_charge_current_state,
            get_tesla_ble_charging_state,
        )

        current = get_tesla_ble_charge_current_state(hass, vehicle_id[4:])
        charging = get_tesla_ble_charging_state(hass, vehicle_id[4:])
        if (
            current is not None
            and charging is not None
            and str(charging.state).strip().lower() == "stopped"
            and str(current.attributes.get("unit_of_measurement", "")).lower() == "a"
            and all(
                is_current_ev_power_observation(
                    getattr(sample, "last_reported", None)
                    or getattr(sample, "last_updated", None)
                )
                for sample in (current, charging)
            )
            and float(current.state) == 0.0
        ):
            return 0.0, True
    return 0.0, False


async def _get_observed_ev_power_kw(
    hass: HomeAssistant,
    vehicle_id: str,
    params: dict,
    *,
    allow_wall_connector_fallback: bool = False,
    charger_meter_power_kw: Optional[float] = None,
) -> float:
    """Return measured EV charging power for dynamic surplus control."""
    power_kw, _available = await _get_observed_ev_power_reading_kw(
        hass,
        vehicle_id,
        params,
        allow_wall_connector_fallback=allow_wall_connector_fallback,
        charger_meter_power_kw=charger_meter_power_kw,
    )
    return power_kw


async def _read_sigenergy_charger_power_kw(
    hass: Optional[HomeAssistant],
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> Optional[float]:
    """Return the Sigenergy charger's own measured power, in kW.

    This is the charger's meter, not the site EV total, so it stays correct
    when several EV sources contribute to the site aggregate.  Returns None
    when the charger is not Sigenergy or the reading is unavailable, so a
    missing meter is never mistaken for a measured zero.
    """
    if hass is None or str(params.get("charger_type") or "").lower() != "sigenergy":
        return None

    state = await _read_dynamic_sigenergy_charger_state(config_entry, params)
    if state is None or state.power_kw is None:
        return None
    try:
        return max(0.0, float(state.power_kw))
    except (TypeError, ValueError):
        return None


async def _read_dynamic_sigenergy_charger_state(
    config_entry: ConfigEntry, params: Dict[str, Any],
) -> Any:
    """Read the same Sigenergy endpoint used by the dynamic session."""
    config = _sigenergy_charger_config(config_entry, params)
    if not config.get("host"):
        return None

    controller = _new_sigenergy_charger(config)
    try:
        return await controller.read_state()
    except Exception as err:
        _LOGGER.debug("Dynamic EV: Sigenergy charger state read failed: %s", err)
        return None
    finally:
        await controller.disconnect()

async def _wake_tesla_ev(
    hass: HomeAssistant,
    vehicle_vin: Optional[str] = None,
    wait_timeout: int = 45,
    max_retries: int = 3,
) -> bool:
    """
    Wake up a Tesla vehicle before sending commands.

    Tesla vehicles can take 15-60 seconds to wake from deep sleep.
    This function sends the wake command, waits, and verifies the car is awake.

    Args:
        hass: Home Assistant instance
        vehicle_vin: Optional VIN to filter by specific vehicle
        wait_timeout: Maximum seconds to wait for car to wake (default 45)
        max_retries: Number of wake command retries (default 3)

    Returns:
        True if vehicle is awake (or timeout reached), False if wake failed completely
    """
    import asyncio

    # Generate a lock key (use VIN if available, otherwise generic)
    lock_key = vehicle_vin or "default"

    # Check if wake is already in progress for this vehicle
    if _ev_wake_lock.get(lock_key, False):
        _LOGGER.info(f"Wake already in progress for Tesla EV (key={lock_key}), waiting for it to complete")
        # Wait up to wait_timeout for the other wake to complete
        wait_start = asyncio.get_event_loop().time()
        while _ev_wake_lock.get(lock_key, False):
            if (asyncio.get_event_loop().time() - wait_start) > wait_timeout:
                _LOGGER.warning(f"Timed out waiting for existing wake to complete")
                return True  # Proceed anyway
            await asyncio.sleep(2)
        _LOGGER.info(f"Previous wake completed, proceeding")
        return True

    # Acquire lock
    _ev_wake_lock[lock_key] = True
    _LOGGER.debug(f"Acquired wake lock for Tesla EV (key={lock_key})")

    try:
        # Find the wake up button entity
        wake_entity = await _get_tesla_ev_entity(
            hass,
            r"button\..*wake(_up)?(?:_\d+)?$",
            vehicle_vin
        )

        if not wake_entity:
            _LOGGER.warning("Could not find Tesla wake button entity")
            return False

        # Credits belong to the provider that owns this wake button.
        credit_scope = _tesla_credit_scope(hass, wake_entity)
        if not _is_api_credit_available(credit_scope):
            _LOGGER.warning("Skipping Tesla wake - API credits exhausted, in cooldown period")
            return False

        # Try multiple entity patterns to verify wake status
        # Different Tesla integrations use different entity naming conventions
        # Order matters - more specific patterns first to avoid matching wrong entities
        status_patterns = [
            # Teslemetry uses binary_sensor.*_status (on=online, off=offline)
            (r"binary_sensor\..*_status(?:_\d+)?$", "binary", "on"),
            # Other integrations use binary_sensor.*_asleep (off=awake)
            (r"binary_sensor\..*_asleep(?:_\d+)?$", "binary", "off"),
            (r"binary_sensor\..*asleep(?:_\d+)?$", "binary", "off"),
            # Fallback: sensor.*_vehicle_state (avoid shift_state which is drive gear)
            (r"sensor\..*_vehicle_state(?:_\d+)?$", "state", "online"),
            (r"sensor\..*vehicle_state(?:_\d+)?$", "state", "online"),
        ]

        status_entity = None
        status_type = None
        awake_value = None

        for pattern, stype, awake_val in status_patterns:
            entity = await _get_tesla_ev_entity(hass, pattern, vehicle_vin)
            if entity:
                status_entity = entity
                status_type = stype
                awake_value = awake_val
                _LOGGER.info(f"Found Tesla status entity: {entity} (type={stype}, awake_value={awake_val})")
                break

        if not status_entity:
            _LOGGER.warning(
                "Could not find Tesla status/asleep sensor. "
                "Will send wake command but cannot verify wake completion. "
                "Tried patterns: binary_sensor.*_status, binary_sensor.*_asleep, "
                "sensor.*_vehicle_state"
            )

        def _is_awake() -> bool:
            """Check if the vehicle is currently awake."""
            if not status_entity:
                return False
            state = hass.states.get(status_entity)
            if not state:
                return False
            if status_type == "binary":
                return state.state == awake_value
            else:
                return state.state.lower() == awake_value.lower()

        # Check if already awake
        if _is_awake():
            _LOGGER.debug(f"Tesla EV is already awake ({status_entity})")
            return True

        # Send wake command with retries
        for attempt in range(1, max_retries + 1):
            try:
                _LOGGER.info(f"Sending wake command to Tesla EV (attempt {attempt}/{max_retries}): {wake_entity}")
                await hass.services.async_call(
                    "button",
                    "press",
                    {"entity_id": wake_entity},
                    blocking=True,
                )
            except Exception as e:
                _LOGGER.warning(f"Wake command attempt {attempt} failed: {e}")

                # Check if this is a credit/payment error - if so, stop retrying
                if _is_api_credit_error(str(e)):
                    _mark_api_credits_exhausted(credit_scope)
                    _LOGGER.error(f"Failed to wake Tesla EV - API credits exhausted")
                    return False

                if attempt == max_retries:
                    _LOGGER.error(f"Failed to wake Tesla EV after {max_retries} attempts")
                    # Still return True to attempt the charging command anyway
                    return True
                await asyncio.sleep(5)
                continue

            # If we don't have a status sensor, just wait a fixed time
            if not status_entity:
                _LOGGER.info(f"No status sensor available, waiting {wait_timeout // max_retries}s before proceeding")
                await asyncio.sleep(wait_timeout // max_retries)
                if attempt == max_retries:
                    return True
                continue

            # Wait for car to wake up (poll every 3 seconds)
            start_time = asyncio.get_event_loop().time()
            poll_interval = 3
            wake_timeout_per_attempt = wait_timeout // max_retries

            while (asyncio.get_event_loop().time() - start_time) < wake_timeout_per_attempt:
                await asyncio.sleep(poll_interval)
                elapsed = int(asyncio.get_event_loop().time() - start_time)

                if _is_awake():
                    _LOGGER.info(f"Tesla EV is now awake after {elapsed}s ({status_entity})")
                    await asyncio.sleep(2)  # Extra buffer for readiness
                    return True

                _LOGGER.debug(f"Waiting for Tesla EV to wake... {elapsed}s elapsed")

            _LOGGER.info(f"Wake attempt {attempt} timed out after {wake_timeout_per_attempt}s, will retry...")

        _LOGGER.warning(f"Tesla EV wake timed out after {wait_timeout}s total, attempting command anyway")
        return True

    finally:
        # Always release the lock
        _ev_wake_lock[lock_key] = False
        _LOGGER.debug(f"Released wake lock for Tesla EV (key={lock_key})")


async def _wake_tesla_ev_for_command(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    command_entity: str,
    support_entry_id: str | None = None,
) -> bool:
    """Prepare an EV for a command, preserving provider-specific wake ownership.

    Home Assistant's official Tesla Fleet command entities call
    ``wake_up_if_asleep()`` themselves. Their Charge switch is available with
    the Vehicle Charging Commands scope, whereas the separate Wake button
    exists only with Vehicle Commands. The Fleet preparation refreshes the
    exact command source once so a stale cached ``ONLINE`` state cannot send a
    command directly to a sleeping vehicle, while a charging-only setup still
    lets the Fleet Charge switch own wake-up.
    """
    entity = er.async_get(hass).entities.get(command_entity)
    if getattr(entity, "platform", None) == "tesla_fleet":
        from ..tesla_ev_observation import async_prepare_tesla_fleet_command

        support = hass.data.get("power_sync_support", {}).get(support_entry_id)
        observer = getattr(support, "observe_preparation", None)
        return await async_prepare_tesla_fleet_command(
            hass,
            str(vehicle_vin or ""),
            command_entity,
            diagnostic_observer=observer,
        )
    return await _wake_tesla_ev(hass, vehicle_vin)


async def _wake_tesla_ha_recovery_route(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    route: Mapping[str, Any],
    params: Mapping[str, Any],
    authorize: Callable[[], Any],
) -> Optional[bool]:
    """Wake an isolated native Tesla route before its exact source is read.

    Native Tesla coordinators can return an unchanged
    asleep cache after a refresh, so a post-BLE-isolation recovery read may
    never produce a fresh stopped sample.  A registered provider-owned Wake
    button is the only separate producer that can safely wake before that
    read.  The charge switch is the eventual Start producer and is deliberately
    not used as a wake probe when no Wake button is available.

    ``None`` means that this exact route has no separate wake entity; callers
    may still accept an already-fresh observation.  ``False`` means a wake was
    required but failed or the route/authority changed, so recovery must stay
    pending.
    """
    identity = route.get("entity_identity")
    if route.get("kind") != "ha" or not isinstance(identity, Mapping):
        return None
    route_platform = str(identity.get("platform") or "")
    if route_platform not in {"tesla_fleet", "teslemetry", "tessie"}:
        return None

    try:
        registry = er.async_get(hass)
        command = registry.async_get(str(route.get("entity_id") or ""))
    except Exception:
        return False
    identity_fields = ("platform", "config_entry_id", "device_id", "unique_id")

    def _identity_snapshot(entity: Any) -> tuple[Any, ...] | None:
        if entity is None:
            return None
        return tuple(getattr(entity, field, None) for field in identity_fields)

    expected_command_identity = tuple(identity.get(field) for field in identity_fields)
    command_identity = _identity_snapshot(command)
    if (
        command_identity != expected_command_identity
        or getattr(command, "disabled_by", None) is not None
    ):
        return False

    wake_entity = None
    wake_identity = None
    expected_wake_unique_id = (
        f"{str(vehicle_vin).strip()}-wake" if vehicle_vin else ""
    ).casefold()
    entities = getattr(registry, "entities", {})
    for candidate in entities.values() if isinstance(entities, Mapping) else ():
        entity_id = str(getattr(candidate, "entity_id", "") or "")
        if (
            getattr(candidate, "platform", None) == route_platform
            and getattr(candidate, "config_entry_id", None) == identity.get("config_entry_id")
            and getattr(candidate, "device_id", None) == identity.get("device_id")
            and getattr(candidate, "disabled_by", None) is None
            and entity_id.startswith("button.")
            and str(getattr(candidate, "unique_id", "") or "").casefold()
            == expected_wake_unique_id
        ):
            if wake_entity is not None:
                _LOGGER.warning(
                    "Tesla %s recovery has duplicate wake entities for %s",
                    route_platform,
                    vehicle_vin,
                )
                return False
            wake_entity = entity_id
            wake_identity = _identity_snapshot(candidate)
    if wake_entity is None:
        return None
    wake_registration = registry.async_get(wake_entity)
    if wake_registration is None:
        return False
    wake_state = hass.states.get(wake_entity)
    if wake_state is not None and str(getattr(wake_state, "state", "")).lower() == "unavailable":
        return False

    def _identity_matches(entity_id: str, expected: tuple[Any, ...] | None) -> bool:
        current = registry.async_get(entity_id)
        return current is not None and expected is not None and all(
            getattr(current, field, None) == value
            for field, value in zip(identity_fields, expected or ())
        ) and getattr(current, "disabled_by", None) is None

    if not _identity_matches(
        str(route.get("entity_id") or ""), command_identity
    ):
        return False
    if not _identity_matches(wake_entity, wake_identity):
        return False
    if not authorize():
        return False

    timeout = 45.0
    deadline = params.get("_boost_start_deadline")
    if type(deadline) in (int, float) and math.isfinite(deadline):
        timeout = min(timeout, max(0.001, deadline - datetime.now(dt_timezone.utc).timestamp()))
    try:
        await asyncio.wait_for(
            hass.services.async_call(
                "button", "press", {"entity_id": wake_entity}, blocking=True
            ),
            timeout=timeout,
        )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        _LOGGER.warning("Tesla %s recovery wake timed out for %s", route_platform, vehicle_vin)
        return False
    except Exception as err:
        _LOGGER.warning("Tesla %s recovery wake failed for %s: %s", route_platform, vehicle_vin, err)
        return False
    return bool(
        authorize()
        and _identity_matches(str(route.get("entity_id") or ""), command_identity)
        and _identity_matches(wake_entity, wake_identity)
    )


async def _tesla_recovery_wake_read_if_missing(
    hass: HomeAssistant,
    entry: ConfigEntry,
    vehicle_vin: Optional[str],
    params: Mapping[str, Any],
    route: Mapping[str, Any] | None,
    authorize: Callable[[], Any],
    observation: Any,
    observed: Optional[str],
) -> tuple[Any, Optional[str], bool, str | None]:
    """Wake an exact native Tesla fallback only after its first read is missing."""
    if observed is not None or not route or route.get("kind") != "ha":
        return observation, observed, True, None
    wake_started_at = datetime.now(dt_timezone.utc).timestamp()
    wake_result = await _wake_tesla_ha_recovery_route(
        hass, vehicle_vin, route, params, authorize
    )
    if wake_result is not True:
        return observation, observed, wake_result is not False, None
    observation = await _fresh_tesla_command_observation(
        hass, entry, vehicle_vin, params, start_recovery_after=wake_started_at
    )
    observed = _tesla_observed_command_state(observation)
    if not authorize():
        return observation, observed, False, None
    tessie_wake_anchor = (
        route.get("entity_id")
        if route["entity_identity"].get("platform") == "tessie"
        else None
    )
    return observation, observed, True, tessie_wake_anchor


def _get_ev_config(config_entry: ConfigEntry) -> dict:
    """Get EV configuration from config entry."""
    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    return {
        "ev_provider": config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API),
        "ble_prefix": config.get(
            CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX
        ),
    }


def _resolve_ble_prefix_for_vehicle(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_vin: str | None
) -> str:
    """Get the correct BLE prefix for a specific vehicle.

    If vehicle_vin is a BLE identifier (ble_*), extract the prefix from it.
    In Fleet + BLE mode, use an explicit VIN-to-prefix association. A safe
    single-vehicle configuration may be inferred, but multi-vehicle setups
    must never depend on registry discovery order.
    """
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        return vehicle_vin[4:]  # "ble_vehicle_bridge" → "vehicle_bridge"

    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    resolved_prefixes = resolve_ble_prefixes(hass, config)
    is_vehicle_vin = bool(
        vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
        and not vehicle_vin.isdigit()
    )
    if (
        is_vehicle_vin
        and config.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE
        and len(resolved_prefixes) != 1
    ):
        _LOGGER.warning(
            "Refusing ambiguous Tesla BLE command for stale Fleet VIN %s "
            "across prefixes %s",
            vehicle_vin,
            resolved_prefixes,
        )
        return ""
    explicitly_mapped_prefix = vehicle_ble_prefix(
        config,
        vehicle_vin,
        resolved_prefixes=resolved_prefixes,
    )
    if explicitly_mapped_prefix:
        return explicitly_mapped_prefix

    if (
        is_vehicle_vin
        and config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API) == EV_PROVIDER_BOTH
    ):
        try:
            device_registry = dr.async_get(hass)
            fleet_vins: list[str] = []
            seen_vins: set[str] = set()
            for device in iter_device_entries(device_registry):
                for identifier in device.identifiers:
                    if len(identifier) < 2 or identifier[0] not in TESLA_EV_INTEGRATIONS:
                        continue
                    candidate = str(identifier[1])
                    candidate_key = candidate.strip().lower()
                    if (
                        len(candidate) == 17
                        and not candidate.isdigit()
                        and candidate_key not in seen_vins
                    ):
                        seen_vins.add(candidate_key)
                        fleet_vins.append(candidate)
                    break
            return vehicle_ble_prefix(
                config,
                vehicle_vin,
                fleet_vins,
                resolved_prefixes,
            ) or ""
        except Exception as err:
            _LOGGER.debug(
                "Could not associate Fleet VIN %s with a BLE prefix: %s",
                vehicle_vin,
                err,
            )
            return ""

    # BLE-only and anonymous paths retain the first-prefix fallback.
    return vehicle_ble_prefix(
        config,
        vehicle_vin,
        resolved_prefixes=resolved_prefixes,
    ) or DEFAULT_TESLA_BLE_ENTITY_PREFIX


def _canonical_dynamic_tesla_vehicle_id(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str | None,
) -> str:
    """Collapse a paired BLE alias onto its physical VIN for runtime state."""
    normalized_id = str(vehicle_id or "")
    if not normalized_id.startswith("ble_"):
        return normalized_id

    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    explicitly_canonical_id = canonical_tesla_vehicle_id(config, normalized_id)
    if explicitly_canonical_id != normalized_id:
        return explicitly_canonical_id
    try:
        device_registry = dr.async_get(hass)
        fleet_vins: list[str] = []
        seen_vins: set[str] = set()
        for device in iter_device_entries(device_registry):
            for identifier in device.identifiers:
                if len(identifier) < 2 or identifier[0] not in TESLA_EV_INTEGRATIONS:
                    continue
                candidate = str(identifier[1])
                candidate_key = candidate.strip().lower()
                if (
                    len(candidate) == 17
                    and not candidate.isdigit()
                    and candidate_key not in seen_vins
                ):
                    seen_vins.add(candidate_key)
                    fleet_vins.append(candidate)
                break
        return canonical_tesla_vehicle_id(
            config,
            normalized_id,
            fleet_vins,
            resolve_ble_prefixes(hass, config),
        )
    except Exception as err:
        _LOGGER.debug(
            "Could not canonicalize dynamic Tesla vehicle %s: %s",
            normalized_id,
            err,
        )
        return normalized_id


_TESLA_BLE_RADIO_SWITCH = "switch.{prefix}_ble_connection"
_TESLA_BLE_RADIO_BLOCKED_STATES = frozenset({"off", "unknown", "unavailable"})


def _tesla_ble_radio_binding(
    hass: HomeAssistant,
    ble_prefix: str,
) -> tuple[tuple[tuple[Any, ...], ...] | None, str | None] | None:
    """Snapshot the optional exact BLE connection-control entity.

    Older ESPHome bridges do not expose a connection switch at all.  Preserve
    that legacy shape as ``None`` while still pinning both the registry row and
    state whenever the entity exists, so a row appearing or rebinding during
    admission cannot silently become the producer for a command.
    """
    radio_entity = _TESLA_BLE_RADIO_SWITCH.format(prefix=ble_prefix)
    state = hass.states.get(radio_entity)
    try:
        registration = er.async_get(hass).async_get(radio_entity)
    except Exception:
        registration = None
    if state is None and registration is None:
        return None
    return (
        _tesla_legacy_entity_identity(hass, (radio_entity,)),
        None if state is None else str(getattr(state, "state", "")).strip().lower(),
    )


def _tesla_ble_radio_reason(
    hass: HomeAssistant,
    ble_prefix: str,
) -> str | None:
    """Return a fail-closed reason for an explicitly known radio problem."""
    radio_entity = _TESLA_BLE_RADIO_SWITCH.format(prefix=ble_prefix)
    state = hass.states.get(radio_entity)
    try:
        registration = er.async_get(hass).async_get(radio_entity)
    except Exception:
        registration = None

    # No state and no registry row is the legacy bridge shape.  There is no
    # radio control to inspect, so do not turn absence into a false failure.
    if state is None and registration is None:
        return None
    if registration is not None and getattr(registration, "disabled_by", None):
        return "registry_disabled"
    if state is None:
        return "unavailable"
    normalized = str(getattr(state, "state", "") or "").strip().lower()
    if normalized != "on":
        if normalized in _TESLA_BLE_RADIO_BLOCKED_STATES or not normalized:
            return normalized or "unavailable"
        return "invalid_state"
    return None


def _tesla_ble_radio_available(
    hass: HomeAssistant,
    ble_prefix: str,
    *,
    report: bool = True,
) -> bool:
    """Check an optional exact BLE radio control without using GATT presence."""
    reason = _tesla_ble_radio_reason(hass, ble_prefix)
    if reason is None:
        return True
    if report and _ble_block_report_due(hass, ble_prefix, f"radio_{reason}"):
        _LOGGER.warning(
            "Tesla BLE %s: BLE connection control is %s; BLE wake or positive "
            "mutation was not sent",
            ble_prefix,
            reason.replace("_", " "),
        )
    return False


def _tesla_ble_radio_matches_target(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str | None,
) -> bool:
    """Keep a present radio switch on the same ESPHome producer as the target."""
    if not target_entity:
        return True
    radio_entity = _TESLA_BLE_RADIO_SWITCH.format(prefix=ble_prefix)
    try:
        registry = er.async_get(hass)
        radio = registry.async_get(radio_entity)
        target = registry.async_get(target_entity)
    except Exception:
        return True
    # An old bridge can expose state without registry rows.  The ordinary
    # target/charge binding remains the authority in that compatibility case.
    if radio is None or target is None:
        return True
    radio_platform = str(getattr(radio, "platform", "") or "").lower()
    target_platform = str(getattr(target, "platform", "") or "").lower()
    if radio_platform != "esphome" or target_platform != "esphome":
        return False
    return all(
        getattr(radio, field, None) == getattr(target, field, None)
        and getattr(radio, field, None)
        for field in ("config_entry_id", "device_id")
    )


def _tesla_ble_radio_scope_current(
    hass: HomeAssistant,
    ble_prefix: str,
    expected_binding: tuple[tuple[tuple[Any, ...], ...] | None, str | None] | None,
    *,
    target_entity: str | None = None,
) -> bool:
    """Require the optional radio control to remain available and unchanged."""
    if not _tesla_ble_radio_available(hass, ble_prefix):
        return False
    if not _tesla_ble_radio_matches_target(hass, ble_prefix, target_entity):
        if _ble_block_report_due(hass, ble_prefix, "radio_binding"):
            _LOGGER.warning(
                "Tesla BLE %s: BLE connection control is bound to a different "
                "producer; BLE mutation was not sent",
                ble_prefix,
            )
        return False
    return _tesla_ble_radio_binding(hass, ble_prefix) == expected_binding


def _is_ble_available(hass: HomeAssistant, ble_prefix: str) -> bool:
    """Check if Tesla BLE entities and an optional radio control are available."""
    from ..tesla_ev_recovery import ble_quarantined
    if ble_quarantined(hass, ble_prefix):
        return False
    charger_entity = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)
    state = hass.states.get(charger_entity)
    # ESPHome commonly reports ``unknown`` while the vehicle is asleep; the
    # bridge can still wake it and then issue the command.  ``unavailable`` is
    # different: Home Assistant cannot currently reach the control entity, so
    # Both mode must proceed directly to its Teslemetry/Fleet fallback.
    return (
        state is not None
        and state.state != "unavailable"
        and _tesla_ble_radio_available(hass, ble_prefix)
    )


# One finite post-write budget: the Pedro command queue itself can spend 30s
# completing a command. Keep the pre-write health probe separate and short.
_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS = 35
_TESLA_BLE_SESSION_PROBE_SECONDS = 10
_TESLA_BLE_READBACK_REFRESH_AT = (2.0, 12.0, 24.0)
_TESLA_BLE_WAKE_FRESHNESS_SECONDS = 120
# The generic ESPHome Tesla BLE package exposes this as a button.  Keep this
# exact entity separate from the broad Tesla button resolver: a force-update
# request is a read-only session probe and must never land on another vehicle.
_TESLA_BLE_BUTTON_FORCE_DATA_UPDATE = "button.{prefix}_force_data_update"
_TESLA_BLE_SENSOR_LAST_UPDATE = "sensor.{prefix}_last_update"
_TESLA_BLE_SENSOR_CHARGE_ENERGY_ADDED = "sensor.{prefix}_charge_energy_added"
_TESLA_BLE_SENSOR_RANGE = "sensor.{prefix}_range"
_TESLA_BLE_BINDING_UNSET = object()
_TESLA_BLE_STOCK_TOKEN_UNSET = object()
_TESLA_BLE_STOCK_SOURCE_UNSET = object()
_tesla_ble_cleanup_without_session: ContextVar[bool] = ContextVar(
    "tesla_ble_cleanup_without_session", default=False
)


async def _await_fresh_ble_charge_setting(
    hass: HomeAssistant, ble_prefix: str, timeout: float = 20.0
) -> bool:
    """Ask the bridge for fresh data and wait for the car's next settings reading.

    Uses the bridge's read-only force-update button, then waits for a
    receipted current-limit sample newer than the request. Sends no command
    to the car.
    """
    from ..tesla_ble import get_tesla_ble_native_sample_time

    requested = datetime.now(dt_timezone.utc)
    button = _TESLA_BLE_BUTTON_FORCE_DATA_UPDATE.format(prefix=ble_prefix)
    if hass.states.get(button) is not None:
        try:
            await hass.services.async_call(
                "button", "press", {"entity_id": button}, blocking=True
            )
        except Exception:  # noqa: BLE001 - an optional read-only nudge
            pass
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        sampled = get_tesla_ble_native_sample_time(
            hass, hass.states.get(f"sensor.{ble_prefix}_current_limit")
        )
        if sampled is not None and sampled >= requested - timedelta(seconds=1):
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(1)


def _ble_state_observed_after(
    state: Any, since: datetime, *, hass: HomeAssistant | None = None
) -> bool:
    """Require a post-command sample, using raw BLE receipts when available."""
    from ..tesla_ble import get_tesla_ble_observed_at

    observed = (
        get_tesla_ble_observed_at(hass, state)
        if hass is not None
        else getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    )
    if not isinstance(observed, datetime):
        return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=dt_timezone.utc)
    return since <= observed <= datetime.now(dt_timezone.utc)


def _tesla_ble_charge_data_entity_ids(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str,
) -> tuple[str, ...]:
    """Return present exact-prefix data and receipt aliases used for health."""
    base_ids = (
        *(
            TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
            TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
            TESLA_BLE_SENSOR_CHARGE_CURRENT.format(prefix=ble_prefix),
            TESLA_BLE_SENSOR_CHARGER_CURRENT.format(prefix=ble_prefix),
            TESLA_BLE_SENSOR_CHARGE_POWER.format(prefix=ble_prefix),
            TESLA_BLE_SENSOR_CHARGER_POWER.format(prefix=ble_prefix),
            _TESLA_BLE_SENSOR_LAST_UPDATE.format(prefix=ble_prefix),
            _TESLA_BLE_SENSOR_CHARGE_ENERGY_ADDED.format(prefix=ble_prefix),
            _TESLA_BLE_SENSOR_RANGE.format(prefix=ble_prefix),
        ),
        target_entity,
        # Pedro's writable number is a template of this vehicle-reported
        # setting. Equal template values may never reach HA again.
        *(
            (f"sensor.{ble_prefix}_current_limit",)
            if target_entity == TESLA_BLE_NUMBER_CHARGING_AMPS.format(prefix=ble_prefix)
            else ()
        ),
    )
    entity_ids: list[str] = []
    for entity_id in base_ids:
        state = hass.states.get(entity_id)
        if state is None or not _tesla_ble_charge_state_is_present(state):
            continue
        entity_ids.append(entity_id)
        from ..tesla_ble import get_tesla_ble_companion_state

        for suffix in ("received", "sample"):
            companion = get_tesla_ble_companion_state(hass, entity_id, f"_{suffix}")
            if companion is not None:
                # Pin the same registry-resolved companion used by readback,
                # including invalid values and renamed same-device entities.
                entity_ids.append(companion.entity_id)
    return tuple(entity_ids)


def _tesla_ble_charge_state_is_present(state: Any) -> bool:
    """Whether an HA state can be used as a charge-data evidence source."""
    value = str(getattr(state, "state", "") or "").strip().lower()
    return value not in {"", "unknown", "unavailable", "none"}


def _tesla_ble_charge_data_binding(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str,
    previous: tuple[tuple[str, tuple[Any, ...]], ...] | None = None,
) -> tuple[tuple[str, tuple[Any, ...]], ...] | None:
    """Bind present charge evidence entities to the target ESPHome device.

    Entity ids are intentionally exact-prefix scoped, but an HA registry
    rebind can leave another provider publishing under the same ids.  Only
    present, usable evidence entities participate; an unavailable compatibility
    alias is ignored so a valid alternate alias can still prove the session.
    ``previous`` pins the identities observed before an await and catches an
    in-place rebind even when the replacement retains the same device metadata.
    """
    try:
        registry = er.async_get(hass)
        target = registry.async_get(target_entity)
    except Exception:
        return None
    if target is None or getattr(target, "disabled_by", None) is not None:
        return None
    target_platform = str(getattr(target, "platform", "")).lower()
    target_entry = getattr(target, "config_entry_id", None)
    target_device = getattr(target, "device_id", None)
    if target_platform != "esphome" or not target_entry or not target_device:
        return None
    prior = dict(previous or ())
    current: list[tuple[str, tuple[Any, ...]]] = []
    for entity_id in _tesla_ble_charge_data_entity_ids(
        hass, ble_prefix, target_entity
    ):
        state = hass.states.get(entity_id)
        if state is None:
            continue
        if not entity_id.endswith(("_received", "_sample")) and not _tesla_ble_charge_state_is_present(state):
            continue
        registration = registry.async_get(entity_id)
        if registration is None or getattr(registration, "disabled_by", None) is not None:
            return None
        if (
            str(getattr(registration, "platform", "")).lower() != target_platform
            or getattr(registration, "config_entry_id", None) != target_entry
            or getattr(registration, "device_id", None) != target_device
        ):
            return None
        identity = tuple(
            getattr(registration, field, None)
            for field in (
                "entity_id",
                "platform",
                "config_entry_id",
                "device_id",
                "unique_id",
                "disabled_by",
            )
        )
        if entity_id in prior and prior[entity_id] != identity:
            return None
        current.append((entity_id, identity))
    return tuple(current)


def _tesla_ble_stock_profile_token(
    hass: HomeAssistant, target_entity: str | None,
) -> tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool] | None:
    """Capture the cached stock producer identity before an await."""
    if not target_entity:
        return None
    try:
        registry = er.async_get(hass)
        target = registry.async_get(target_entity)
        if target is None or getattr(target, "disabled_by", None) is not None:
            return None
        if str(getattr(target, "platform", "")).lower() != "esphome":
            return None
        entry_id = getattr(target, "config_entry_id", None)
        if not entry_id:
            return None
        config_entries = getattr(hass, "config_entries", None)
        getter = getattr(config_entries, "async_get_entry", None)
        config_entry = getter(entry_id) if callable(getter) else None
        runtime_data = getattr(config_entry, "runtime_data", None)
        info = getattr(runtime_data, "device_info", None)
        metadata = tuple(
            str(getattr(info, field, ""))
            for field in ("project_name", "project_version", "esphome_version")
        )
        from ..tesla_ev_stock_recovery import STOCK_PROFILES

        client = getattr(runtime_data, "client", None)
        connection = getattr(client, "_connection", None)
        return (
            entry_id,
            config_entry,
            runtime_data,
            client,
            info,
            metadata,
            connection,
            bool(metadata in STOCK_PROFILES and client is not None),
        )
    except Exception:
        return None


def _tesla_ble_stock_profile_token_current(
    hass: HomeAssistant,
    target_entity: str | None,
    token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool] | None,
) -> bool:
    """Check that the same qualified stock producer still owns the target."""
    if token is None or len(token) < 8 or not token[-1]:
        return False
    current = _tesla_ble_stock_profile_token(hass, target_entity)
    if current is None or not current[-1]:
        return False
    return (
        current[0] == token[0]
        and current[1] is token[1]
        and current[2] is token[2]
        and current[3] is token[3]
        and current[4] is token[4]
        and current[5] == token[5]
        and current[6] is token[6]
        and current[7] == token[7]
    )


def _tesla_ble_stock_profile_qualified(
    hass: HomeAssistant, target_entity: str | None,
) -> bool:
    """Require the cached config-entry metadata for a supported stock bridge."""
    token = _tesla_ble_stock_profile_token(hass, target_entity)
    return bool(token is not None and token[-1])


def _tesla_ble_parse_last_update(value: Any) -> datetime | None:
    """Parse the bridge's native ``ctime`` value without timezone inference."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
    except (TypeError, ValueError):
        return None


def _tesla_ble_stock_last_update_source_token(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str | None,
    *,
    charge_binding: tuple[tuple[str, tuple[Any, ...]], ...] | None = None,
    stock_token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool]
    | None
    | object = _TESLA_BLE_STOCK_TOKEN_UNSET,
) -> dict[str, Any] | None:
    """Capture the exact native LastUpdate source before an awaited probe.

    HA's state timestamp can advance for a restored/replayed value.  The
    stock bridge's authenticated response is represented by one
    ``TextSensorState`` in the ESPHome runtime; pin its connection, state
    subscription key, info object, and non-stale baseline so only a later
    native value can qualify sparse transport health.
    """
    if stock_token is _TESLA_BLE_STOCK_TOKEN_UNSET:
        stock_token = _tesla_ble_stock_profile_token(hass, target_entity)
    if not isinstance(stock_token, tuple) or not stock_token[-1]:
        return None
    binding = charge_binding
    if binding is None:
        binding = _tesla_ble_charge_data_binding(
            hass, ble_prefix, target_entity or ""
        )
    last_update_entity = _TESLA_BLE_SENSOR_LAST_UPDATE.format(prefix=ble_prefix)
    if binding is None or last_update_entity not in {
        entity_id for entity_id, _identity in binding
    }:
        return None
    registry = er.async_get(hass)
    target_registration = registry.async_get(target_entity) if target_entity else None
    target_unique_id = str(getattr(target_registration, "unique_id", ""))
    target_unique_parts = target_unique_id.split("/")
    target_native_prefix = ""
    target_native_index = ""
    if len(target_unique_parts) >= 3 and target_unique_parts[1].isdigit():
        target_native_prefix = target_unique_parts[0]
        target_native_index = target_unique_parts[1]
    runtime_data = stock_token[2]
    client = stock_token[3]
    connection = getattr(client, "_connection", None)
    if connection is None or getattr(connection, "is_connected", None) is not True:
        return None
    states = getattr(runtime_data, "state", None)
    infos = getattr(runtime_data, "info", None)
    if not isinstance(states, Mapping) or not isinstance(infos, Mapping):
        return None
    stale_state = getattr(runtime_data, "stale_state", set())
    if not isinstance(stale_state, (set, frozenset)):
        stale_state = set(stale_state or ())
    candidates: list[tuple[Any, Any, tuple[Any, ...], Any, Any]] = []
    for state_type, state_by_key in states.items():
        if getattr(state_type, "__name__", "") != "TextSensorState":
            continue
        if not isinstance(state_by_key, Mapping):
            continue
        for candidate_key, candidate_state in state_by_key.items():
            if not isinstance(candidate_key, tuple) or len(candidate_key) != 2:
                continue
            info_matches: list[tuple[Any, Any]] = []
            for info_type, info_by_key in infos.items():
                if getattr(info_type, "__name__", "") != "TextSensorInfo":
                    continue
                if isinstance(info_by_key, Mapping):
                    candidate_info = info_by_key.get(candidate_key)
                    if (
                        str(getattr(candidate_info, "object_id", ""))
                        == "last_update"
                        and getattr(candidate_info, "device_id", None)
                        == candidate_key[0]
                        and getattr(candidate_info, "key", None)
                        == candidate_key[1]
                    ):
                        info_matches.append((info_type, candidate_info))
            if len(info_matches) != 1:
                continue
            info_type_match, info_match = info_matches[0]
            registration = registry.async_get(last_update_entity)
            unique_id = str(getattr(registration, "unique_id", ""))
            native_name = str(
                getattr(info_match, "name", "")
                or getattr(info_match, "object_id", "")
            )
            native_object_id = str(getattr(info_match, "object_id", ""))
            # HA 2026.10 supports ESPHome unique-id v1/v2/v3.  The suffix
            # must identify this exact native text sensor; a matching entity
            # id alone must never select another virtual device's state key.
            expected_suffixes = (
                f"/{candidate_key[0]}/text_sensor/{native_name}",
                f"/{candidate_key[0]}/text_sensor/{native_object_id}",
                f"-text_sensor-{native_name}",
                f"-text_sensor-{native_object_id}",
            )
            if registration is None or not any(
                unique_id.endswith(suffix) for suffix in expected_suffixes
            ):
                return None
            if target_native_prefix:
                if target_native_index != str(candidate_key[0]) or not (
                    unique_id.startswith(
                        f"{target_native_prefix}/{candidate_key[0]}/"
                    )
                    or unique_id.startswith(
                        f"{target_native_prefix}-{candidate_key[0]}-"
                    )
                ):
                    return None
            source_key = (state_type, *candidate_key)
            if source_key in stale_state:
                continue
            baseline = _tesla_ble_parse_last_update(
                getattr(candidate_state, "state", None)
            )
            if baseline is None or getattr(candidate_state, "missing_state", False):
                continue
            candidates.append(
                (state_type, info_type_match, candidate_key, candidate_state, info_match)
            )
    if len(candidates) != 1:
        return None
    source_state_type, source_info_type, source_key, source_state, source_info = (
        candidates[0]
    )
    return {
        "stock_token": stock_token,
        "runtime": runtime_data,
        "client": client,
        "connection": connection,
        "state_type": source_state_type,
        "info_type": source_info_type,
        "state_key": source_key,
        "state": source_state,
        "info": source_info,
        "baseline": _tesla_ble_parse_last_update(
            getattr(source_state, "state", None)
        ),
    }


def _tesla_ble_stock_last_update_source_current(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str | None,
    source_token: Mapping[str, Any] | None,
    *,
    since: datetime,
    charge_binding: tuple[tuple[str, tuple[Any, ...]], ...] | None = None,
) -> bool:
    """Require a post-probe HA delivery backed by an advancing native value."""
    if not isinstance(source_token, Mapping):
        return False
    stock_token = source_token.get("stock_token")
    if stock_token is not None and not _tesla_ble_stock_profile_token_current(
        hass, target_entity, stock_token
    ):
        return False
    runtime_data = source_token.get("runtime")
    client = source_token.get("client")
    if runtime_data is None or client is None:
        return False
    if getattr(client, "_connection", None) is not source_token.get("connection"):
        return False
    connection = source_token.get("connection")
    if connection is None or getattr(connection, "is_connected", None) is not True:
        return False
    states = getattr(runtime_data, "state", None)
    infos = getattr(runtime_data, "info", None)
    state_type = source_token.get("state_type")
    info_type = source_token.get("info_type")
    state_key = source_token.get("state_key")
    if not isinstance(states, Mapping) or not isinstance(infos, Mapping):
        return False
    current_states = states.get(state_type)
    current_infos = infos.get(info_type)
    if not isinstance(current_states, Mapping) or not isinstance(current_infos, Mapping):
        return False
    if not isinstance(state_key, tuple) or state_key not in current_states:
        return False
    if current_infos.get(state_key) is not source_token.get("info"):
        return False
    stale_state = getattr(runtime_data, "stale_state", set())
    if (state_type, *state_key) in stale_state:
        return False
    current_state = current_states[state_key]
    current_value = _tesla_ble_parse_last_update(
        getattr(current_state, "state", None)
    )
    baseline = source_token.get("baseline")
    if (
        current_value is None
        or not isinstance(baseline, datetime)
        or current_value <= baseline
        or getattr(current_state, "missing_state", False)
    ):
        return False
    last_update_entity = _TESLA_BLE_SENSOR_LAST_UPDATE.format(prefix=ble_prefix)
    binding = charge_binding
    if binding is None:
        binding = _tesla_ble_charge_data_binding(
            hass, ble_prefix, target_entity or ""
        )
    if binding is None or last_update_entity not in {
        entity_id for entity_id, _identity in binding
    }:
        return False
    last_update = hass.states.get(last_update_entity)
    return bool(
        last_update is not None
        and _tesla_ble_charge_state_is_present(last_update)
        and _ble_state_observed_after(last_update, since, hass=hass)
    )


def _tesla_ble_has_fresh_stock_charge_response(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str | None,
    *,
    since: datetime,
    charge_binding: tuple[tuple[str, tuple[Any, ...]], ...] | None = None,
    stock_token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool]
    | None
    | object = _TESLA_BLE_STOCK_TOKEN_UNSET,
    stock_source_token: Mapping[str, Any] | None = None,
) -> bool:
    """Recognize a fresh sparse charge response for a qualified stock bridge.

    Stock Tesla responses may omit unchanged current, power, and state fields.
    LastUpdate is emitted for several vehicle-data sections, so the native
    TextSensorState source key and value must advance within one API epoch,
    with a post-probe HA delivery and exact producer identity. This is
    transport/session health, never physical confirmation.
    """
    if stock_token is _TESLA_BLE_STOCK_TOKEN_UNSET:
        stock_token = _tesla_ble_stock_profile_token(hass, target_entity)
    if not _tesla_ble_stock_profile_token_current(hass, target_entity, stock_token):
        return False
    if stock_source_token is None:
        stock_source_token = _tesla_ble_stock_last_update_source_token(
            hass,
            ble_prefix,
            target_entity,
            charge_binding=charge_binding,
            stock_token=stock_token,
        )
    return _tesla_ble_stock_last_update_source_current(
        hass,
        ble_prefix,
        target_entity,
        stock_source_token,
        since=since,
        charge_binding=charge_binding,
    )


async def _wait_for_ble_command_readback(
    hass: HomeAssistant,
    entity_id: str | tuple[str, ...],
    expected: str | float | tuple[str, ...],
    command_started_at: datetime,
    *,
    charging_prefix: str | None = None,
    charge_binding: tuple[tuple[str, tuple[Any, ...]], ...] | None | object = _TESLA_BLE_BINDING_UNSET,
    charge_binding_target: str | None = None,
    charge_binding_prefix: str | None = None,
    authorize: Optional[Callable[[], Any]] = None,
    expected_identity: tuple[tuple[Any, ...], ...] | None = None,
    stock_token: Any = None,
    confirmation_deadline: float | None = None,
    idle_power_proof: bool = False,
    rate_before: float | None = None,
    on_clamped: Optional[Callable[[float], None]] = None,
    refusal_probe: Optional[Callable[[], Any]] = None,
) -> bool:
    """Acquire readback without repeating a write or extending its authority.

    ``idle_power_proof`` (Stop only) lets an unchanged expected state confirm
    when a pinned paired native power packet after the command shows no draw.
    ``refusal_probe`` ends the wait unconfirmed once the bridge reports that
    the car refused this command; the caller decides what that means.
    """
    from ..tesla_ble import get_tesla_ble_charge_current_state, get_tesla_ble_charge_power_state

    entity_ids = (entity_id,) if isinstance(entity_id, str) else entity_id
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = min(started + _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS,
                   confirmation_deadline if confirmation_deadline is not None else float("inf"))
    refresh_binding = (
        _tesla_ble_force_data_update_binding(hass, charge_binding_prefix, charge_binding_target)
        if charge_binding_prefix and charge_binding_target else None
    )
    refresh_index = 0
    # The car may clamp a rate write (live 2026-12-01: a 1 A write first read
    # back 5 A and reached 1 A only after the deadline). A fresh pinned native
    # limit that moved from its pre-command value toward the target shows the
    # write landed; accept it at the deadline rather than recording the
    # command as unconfirmed. ``rate_before`` is read before the write.
    native_before = (rate_before if type(rate_before) in (int, float)
                     and math.isfinite(rate_before) else None)
    clamped_value = None

    async def scope_current():
        return await _tesla_ble_scope_current(
            hass, charge_binding_target or entity_ids[0], expected_identity,
            authorize, stock_token,
        )

    while True:
        if not await scope_current():
            return False
        if _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS > 0 and loop.time() >= deadline:
            break
        if charge_binding is not _TESLA_BLE_BINDING_UNSET:
            if (
                charge_binding is None
                or not charge_binding_target
                or not charge_binding_prefix
                or _tesla_ble_charge_data_binding(
                    hass,
                    charge_binding_prefix,
                    charge_binding_target,
                    previous=charge_binding,
                )
                is None
            ):
                return False
        for candidate in entity_ids:
            state = hass.states.get(candidate)
            if state is None:
                continue
            fresh = _ble_state_observed_after(state, command_started_at, hass=hass)
            if not fresh and not idle_power_proof:
                continue
            value = str(state.state).strip().lower()
            if isinstance(expected, str):
                matches = value == expected.lower()
            elif isinstance(expected, tuple):
                matches = value in {candidate.lower() for candidate in expected}
            else:
                try:
                    matches = math.isfinite(float(value)) and abs(float(value) - expected) < 0.1
                except (TypeError, ValueError):
                    matches = False
            if not matches:
                continue
            if not fresh:
                # An unchanged stopped state is suppressed by HA's ESPHome
                # integration. Accept it only with a pinned, paired native
                # power packet from after the command showing no draw.
                if _tesla_ble_idle_power_proof(
                    hass, charge_binding_prefix, charge_binding, command_started_at
                ):
                    return True
                continue
            if charging_prefix is None:
                return True
            # Writable amperage limits and bridge switches are not measured
            # charging. Both supported sensor aliases remain prefix-scoped.
            current = get_tesla_ble_charge_current_state(hass, charging_prefix)
            power = get_tesla_ble_charge_power_state(hass, charging_prefix)
            for measured, minimum in ((current, 0.1), (power, 50.0)):
                if measured is None or not _ble_state_observed_after(measured, command_started_at, hass=hass):
                    continue
                try:
                    observed_value = float(measured.state)
                    if measured is power and measured.attributes.get("unit_of_measurement") == "kW":
                        observed_value *= 1000
                    if math.isfinite(observed_value) and observed_value >= minimum:
                        return True
                except (TypeError, ValueError):
                    continue
        # The companion emits this paired packet only from a native
        # optional_charging_amps response. A general last_update, requested
        # number, current draw or power sample cannot replace that proof.
        if (charge_binding_prefix and charge_binding is not _TESLA_BLE_BINDING_UNSET
                and charge_binding is not None
                and charge_binding_target == TESLA_BLE_NUMBER_CHARGING_AMPS.format(
                    prefix=charge_binding_prefix)
                and isinstance(expected, (int, float))):
            from ..tesla_ble import get_tesla_ble_companion_state

            native_id = f"sensor.{charge_binding_prefix}_current_limit"
            native = hass.states.get(native_id)
            packet = get_tesla_ble_companion_state(hass, native_id, "_sample")
            # Pin the exact packet in the same producer binding captured
            # before submission. Never adopt a newly appearing/rebound source.
            pinned_ids = {item[0] for item in charge_binding}
            if (native is not None and packet is not None
                    and native_id in pinned_ids and packet.entity_id in pinned_ids
                    and _ble_state_observed_after(native, command_started_at, hass=hass)):
                try:
                    if (math.isfinite(float(native.state))
                            and abs(float(native.state) - expected) < 0.1):
                        return True
                    value = float(native.state)
                    # The latest pinned sample decides; a later contradicting
                    # reading clears an earlier clamp candidate.
                    clamped_value = value if (
                        native_before is not None and math.isfinite(value)
                        and abs(value - native_before) >= 0.1
                        and min(native_before, expected) - 0.1 <= value
                        <= max(native_before, expected) + 0.1) else None
                except (TypeError, ValueError):
                    pass
        if (charge_binding_prefix and isinstance(expected, (int, float))
                and charge_binding_target == TESLA_BLE_NUMBER_CHARGING_LIMIT.format(
                    prefix=charge_binding_prefix)
                and _ble_limit_receipted(hass, charge_binding_prefix, expected, command_started_at)):
            return True
        # Checked after the readback above, so a confirmed Start still wins.
        if refusal_probe is not None and refusal_probe() is not None:
            return False
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        if (refresh_binding is not None and refresh_index < len(_TESLA_BLE_READBACK_REFRESH_AT)
                and loop.time() - started >= _TESLA_BLE_READBACK_REFRESH_AT[refresh_index]):
            refresh_index += 1
            # Capture before awaiting and revalidate the exact producer. A read
            # must not follow a renamed/rebound button onto another vehicle.
            if (_tesla_ble_force_data_update_binding(
                    hass, charge_binding_prefix, charge_binding_target) != refresh_binding
                    or not await scope_current()):
                return False
            try:
                async with asyncio.timeout(remaining):
                    await hass.services.async_call("button", "press", {
                        "entity_id": refresh_binding[0],
                    }, blocking=True)
            except TimeoutError:
                break
            except Exception as error:
                _LOGGER.debug("Tesla BLE readback refresh unavailable: %s", error)
            if not await scope_current():
                return False
            if loop.time() >= deadline:
                break
            continue
        await asyncio.sleep(min(1, remaining))

    if clamped_value is not None:
        _LOGGER.info(
            "Tesla BLE rate write received: the car reports %s A (requested %s A, was %s A)",
            clamped_value, expected, native_before,
        )
        if on_clamped is not None:
            on_clamped(clamped_value)
        return True
    _LOGGER.warning("Tesla BLE command not confirmed by fresh vehicle readback from %s", entity_ids)
    return False


_TESLA_BLE_IDLE_POWER_MAX_W = 50.0


def _tesla_ble_idle_power_proof(
    hass: HomeAssistant,
    ble_prefix: str | None,
    charge_binding: Any,
    since: datetime,
) -> bool:
    """Prove no draw from a paired native packet pinned before the command."""
    from ..tesla_ble import get_tesla_ble_charge_power_state, get_tesla_ble_companion_state

    if not ble_prefix or not isinstance(charge_binding, tuple) or not charge_binding:
        return False
    power = get_tesla_ble_charge_power_state(hass, ble_prefix)
    packet = (
        get_tesla_ble_companion_state(hass, power.entity_id, "_sample")
        if power is not None else None
    )
    pinned_ids = {item[0] for item in charge_binding}
    if packet is None or power.entity_id not in pinned_ids or packet.entity_id not in pinned_ids:
        return False
    value = _tesla_ble_native_power_sample_after(hass, ble_prefix, since)
    return value is not None and value < _TESLA_BLE_IDLE_POWER_MAX_W


def _ble_block_report_due(
    hass: HomeAssistant, ble_prefix: str, reason: str, interval: float = 60.0
) -> bool:
    """Rate-limit a repeated "command not sent" report to once per interval.

    The automatic surplus loop can request the same blocked command every
    tick. Reporting each one at WARNING buried the real evidence in the very
    logs support asks for, so keep the report but not the flood.
    """
    reported = hass.data.setdefault(DOMAIN, {}).setdefault(
        "_ev_ble_block_reported_at", {}
    )
    key = f"{ble_prefix}:{reason}"
    now = time.monotonic()
    last = reported.get(key)
    if last is not None and (now - last) < interval:
        return False
    reported[key] = now
    return True


async def _wake_tesla_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    wait_timeout: int = 120,
    *,
    target_entity: str | None = None,
    stock_token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool]
    | None
    | object = _TESLA_BLE_STOCK_TOKEN_UNSET,
    allow_backoff: bool = True,
    authorize: Optional[Callable[[], Any]] = None,
) -> bool:
    """Wake up Tesla via BLE and wait for it to be awake.

    Args:
        hass: Home Assistant instance
        ble_prefix: The BLE entity prefix (e.g., "tesla_ble")
        wait_timeout: Maximum seconds to wait for car to wake up (default 120)
        allow_backoff: Whether the shared failed-bridge backoff may skip the
            wake attempt. The backoff exists to stop a repeating automatic loop
            from spending a full wake timeout every tick, so an explicit user
            command must never be dropped by it.
        authorize: Recheck the original command's ownership, deadline and
            registry binding while waiting. Waking never renews that authority.
    """
    import asyncio

    wake_entity = TESLA_BLE_BUTTON_WAKE_UP.format(prefix=ble_prefix)
    asleep_entity = TESLA_BLE_BINARY_ASLEEP.format(prefix=ble_prefix)
    charge_target = target_entity or TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)

    state = hass.states.get(wake_entity)
    if state is None or str(state.state).lower() == "unavailable":
        _LOGGER.warning("Tesla BLE wake entity missing or unavailable: %s", wake_entity)
        return False
    wake_identity = _tesla_legacy_entity_identity(hass, (wake_entity,))
    asleep_identity = _tesla_legacy_entity_identity(hass, (asleep_entity,))
    radio_binding = _tesla_ble_radio_binding(hass, ble_prefix)
    charge_binding = None
    if hass.states.get(charge_target) is not None:
        charge_binding = _tesla_ble_charge_data_binding(
            hass, ble_prefix, charge_target
        )
    # Capture the producer before the first await.  Passing an explicit None
    # to sparse health keeps an initially unsupported bridge from becoming a
    # qualified stock producer during Wake.
    if stock_token is _TESLA_BLE_STOCK_TOKEN_UNSET:
        stock_token = _tesla_ble_stock_profile_token(hass, charge_target)
    stock_source_token = _tesla_ble_stock_last_update_source_token(
        hass,
        ble_prefix,
        charge_target,
        charge_binding=charge_binding,
        stock_token=stock_token,
    )

    async def current() -> bool:
        return bool(
            await _tesla_legacy_transport_authorized(authorize)
            and _tesla_legacy_entity_identity(hass, (wake_entity,)) == wake_identity
            and _tesla_ble_radio_scope_current(
                hass,
                ble_prefix,
                radio_binding,
                target_entity=wake_entity,
            )
            and (
                charge_binding is None
                or _tesla_ble_charge_data_binding(
                    hass, ble_prefix, charge_target, previous=charge_binding
                )
                is not None
            )
            and (
                stock_token is None
                or not stock_token[-1]
                or _tesla_ble_stock_profile_token_current(
                    hass, charge_target, stock_token
                )
            )
        )

    if not await current():
        return False

    # Bridge availability/discovery is not vehicle wake acknowledgement.
    # A recent vehicle observation can avoid an unnecessary wake request.
    asleep_state = hass.states.get(asleep_entity)
    if (
        asleep_state and asleep_state.state == "off"
        and _ble_state_observed_after(
            asleep_state,
            datetime.now(dt_timezone.utc) - timedelta(seconds=_TESLA_BLE_WAKE_FRESHNESS_SECONDS),
            hass=hass,
        )
    ):
        hass.data.get(DOMAIN, {}).get("_ev_ble_wake_retry_after", {}).pop(ble_prefix, None)
        return True
    retry_after = hass.data.setdefault(DOMAIN, {}).setdefault("_ev_ble_wake_retry_after", {})
    backoff_until = retry_after.get(ble_prefix, 0)
    now = asyncio.get_running_loop().time()
    if now < backoff_until:
        if not allow_backoff:
            _LOGGER.info(
                "Tesla BLE %s: wake backoff bypassed for an explicit user "
                "command (%.0fs remaining)",
                ble_prefix,
                backoff_until - now,
            )
        else:
            # Suppressing silently made every blocked command invisible in the
            # very logs support asks for (Discord #56).
            if _ble_block_report_due(hass, ble_prefix, "wake_backoff"):
                _LOGGER.warning(
                    "Tesla BLE %s: skipping wake for %.0fs after a failed "
                    "bridge wake; the requested command was not sent",
                    ble_prefix,
                    backoff_until - now,
                )
            return False
    wake_started_at = datetime.now(dt_timezone.utc)
    start_time = asyncio.get_running_loop().time()
    wake_deadline = start_time + wait_timeout

    def fresh_same_bridge_asleep() -> bool:
        state = hass.states.get(asleep_entity)
        return bool(
            state is not None and state.state == "on"
            and _ble_state_observed_after(state, wake_started_at, hass=hass)
            and wake_identity is not None and asleep_identity is not None
            and len(wake_identity) == len(asleep_identity) == 1
            and len(wake_identity[0]) == len(asleep_identity[0]) == 6
            and wake_identity[0][1] == asleep_identity[0][1] == "esphome"
            and all(wake_identity[0][index] for index in (2, 3, 4))
            and all(asleep_identity[0][index] for index in (2, 3, 4))
            and wake_identity[0][2:4] == asleep_identity[0][2:4]
            and asleep_identity[0][5] is None
            and _tesla_legacy_entity_identity(hass, (asleep_entity,)) == asleep_identity
        )

    try:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": wake_entity},
            blocking=True,
        )
        _LOGGER.info(f"Sent wake command via Tesla BLE: {wake_entity}")

        # A request can need up to two minutes. Stock bridges discard queued
        # work while their GATT connection is down. If this exact bridge later
        # reports the vehicle still asleep, allow one Wake retry after that
        # response; presence advertisements alone never trigger a retry.
        # Both requests share the original timeout, ownership and deadline.
        retried_after_asleep = False
        while (
            remaining := wake_deadline - asyncio.get_running_loop().time()
        ) > 0:
            if not await current():
                return False
            await asyncio.sleep(min(2, remaining))
            if not await current():
                return False

            asleep_state = hass.states.get(asleep_entity)
            if (
                (
                    asleep_state and asleep_state.state == "off"
                    and _ble_state_observed_after(asleep_state, wake_started_at, hass=hass)
                )
                or _tesla_ble_has_fresh_charge_snapshot(
                    hass,
                    ble_prefix,
                    since=_tesla_ble_probe_cutoff(wake_started_at),
                    target_entity=charge_target,
                    charge_binding=charge_binding,
                    stock_token=stock_token,
                    stock_source_token=stock_source_token,
                )
            ):
                _LOGGER.info(f"Tesla BLE: Car is now awake after {int(asyncio.get_running_loop().time() - start_time)}s")
                # Give it a bit more time to be fully ready
                await asyncio.sleep(2)
                if await current():
                    retry_after.pop(ble_prefix, None)
                    return True
                return False

            if not retried_after_asleep and fresh_same_bridge_asleep():
                if not await current():
                    return False
                # The authority callback can yield. Re-read the response and
                # its binding after that await, at the actual request boundary.
                if asyncio.get_running_loop().time() >= wake_deadline:
                    break
                if not fresh_same_bridge_asleep():
                    continue
                retried_after_asleep = True
                wake_started_at = datetime.now(dt_timezone.utc)
                await hass.services.async_call(
                    "button", "press", {"entity_id": wake_entity}, blocking=True
                )
                _LOGGER.info(
                    "Tesla BLE %s: retrying Wake once after a fresh asleep response",
                    ble_prefix,
                )

        # Do not spend another full wake timeout on the same failed bridge
        # during the following amps/start operation. Other cars are unaffected.
        retry_after[ble_prefix] = asyncio.get_running_loop().time() + 60
        _LOGGER.warning(f"Tesla BLE: Timed out waiting for confirmed vehicle wake after {wait_timeout}s")
        return False
    except Exception as e:
        _LOGGER.error(f"Failed to wake Tesla via BLE: {e}")
        return False


def _ble_command_has_fresh_charging_evidence(
    hass: HomeAssistant, ble_prefix: str
) -> bool:
    """Whether vehicle-originated telemetry proves the vehicle is awake.

    This applies only to a command on an already-charging vehicle — a rate
    adjustment or a stop.  A start or charge-limit request still needs the
    normal explicit wake acknowledgement, because neither implies a measured
    draw to corroborate.  The current/power corroboration prevents a writable
    entity, bridge status, or stale ``Charging`` state from standing in for the
    vehicle itself.
    """
    freshness_cutoff = datetime.now(dt_timezone.utc) - timedelta(
        seconds=_TESLA_BLE_WAKE_FRESHNESS_SECONDS
    )
    charging_states = (
        TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
        TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
    )
    charging_statuses = [
        state
        for entity_id in charging_states
        if (state := hass.states.get(entity_id)) is not None
    ]

    from ..tesla_ble import (
        get_tesla_ble_charge_current_state,
        get_tesla_ble_charge_power_state,
        get_tesla_ble_observed_at,
    )

    current = get_tesla_ble_charge_current_state(hass, ble_prefix)
    power = get_tesla_ble_charge_power_state(hass, ble_prefix)
    for measured, minimum in ((current, 0.1), (power, 50.0)):
        if measured is None or not _ble_state_observed_after(
            measured, freshness_cutoff, hass=hass
        ):
            continue
        try:
            value = float(measured.state)
            if (
                measured is power
                and measured.attributes.get("unit_of_measurement") == "kW"
            ):
                value *= 1000
            if not math.isfinite(value) or value < minimum:
                continue

            # Value ordering stays in HA's clock domain. A bridge receipt
            # measures freshness, not when HA observed a state transition.
            measured_at = (
                getattr(measured, "last_changed", None)
                or measured.last_updated
            )
            # A positive, fresh vehicle measurement is enough for a rate-only
            # adjustment when BLE leaves its unchanged Charging state stale.
            # Do not override a newer explicit state that says charging has
            # stopped, completed, or disconnected.
            if any(
                str(status.state).strip().lower() in _TESLA_NON_CHARGING_STATES
                and (getattr(status, "last_changed", None) or status.last_updated) > measured_at
                for status in charging_statuses
            ):
                return False
            if math.isfinite(value) and value >= minimum:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _tesla_ble_has_fresh_charge_snapshot(
    hass: HomeAssistant,
    ble_prefix: str,
    *,
    since: datetime | None = None,
    target_entity: str | None = None,
    charge_binding: tuple[tuple[str, tuple[Any, ...]], ...] | None = None,
    stock_token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool]
    | None
    | object = _TESLA_BLE_STOCK_TOKEN_UNSET,
    stock_source_token: Mapping[str, Any] | None = None,
) -> bool:
    """Require a recent, vehicle-originated charge snapshot for this bridge.

    A fresh ``asleep=off`` or bridge-presence sample only proves that one
    entity reported.  Before a mutating BLE write we need a known charging
    state and at least one finite measured current/power value from the same
    exact prefix.  Zero is a valid receipt: it proves the bridge reached the
    vehicle even when the vehicle is not presently drawing power.
    """
    cutoff = since or (
        datetime.now(dt_timezone.utc)
        - timedelta(seconds=_TESLA_BLE_WAKE_FRESHNESS_SECONDS)
    )
    from ..tesla_ble import (
        get_tesla_ble_charge_current_state,
        get_tesla_ble_charge_power_state,
    )

    from ..tesla_ble import get_tesla_ble_observed_at

    known_states = []
    known_state_any = False
    for entity_id in (
        TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
        TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
    ):
        state = hass.states.get(entity_id)
        value = str(getattr(state, "state", "") or "").strip().lower()
        if (
            state is not None
            and value in _TESLA_BLE_SUPPORTED_CHARGING_STATES
        ):
            known_state_any = True
            if _ble_state_observed_after(state, cutoff, hass=hass):
                known_states.append(state)
    # A qualified stock bridge can prove session health from an authenticated
    # advancing LastUpdate even when unchanged charging fields/state were
    # suppressed.  This is health-only; command readback remains below.
    if target_entity and _tesla_ble_has_fresh_stock_charge_response(
        hass,
        ble_prefix,
        target_entity,
        since=cutoff,
        charge_binding=charge_binding,
        stock_token=stock_token,
        stock_source_token=stock_source_token,
    ):
        return True
    if not known_state_any:
        return False

    if known_states:
        current = get_tesla_ble_charge_current_state(hass, ble_prefix)
        power = get_tesla_ble_charge_power_state(hass, ble_prefix)
        for measured in (current, power):
            if measured is None or not _ble_state_observed_after(
                measured, cutoff, hass=hass
            ):
                continue
            try:
                value = float(measured.state)
                if (
                    measured is power
                    and measured.attributes.get("unit_of_measurement") == "kW"
                ):
                    value *= 1000
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                measured_at = get_tesla_ble_observed_at(hass, measured)
                if measured_at is None:
                    continue
                # A newer explicit stopped/completed state must not be hidden by
                # a replayed positive measurement from the same bridge.
                if value > 0 and any(
                    str(status.state).strip().lower() in _TESLA_NON_CHARGING_STATES
                    and (status_at := get_tesla_ble_observed_at(hass, status)) is not None
                    and status_at > measured_at
                    for status in known_states
                ):
                    continue
                if value >= 0:
                    return True
    # HA's ESPHome integration drops equal values, so an awake car that stays
    # Stopped never refreshes its charging state (Discord #463). A paired
    # native power packet stamped after the cutoff is itself a vehicle
    # charge-state response from this bridge, and the known state is the
    # latest one the bridge published.
    if _tesla_ble_native_power_sample_after(hass, ble_prefix, cutoff) is not None:
        return True
    return False


def _tesla_ble_probe_cutoff(started_at: datetime) -> datetime:
    """Return the freshness cutoff for a vehicle reply to a BLE probe.

    Bridge receipts (``_sample``/``_received`` packets) carry whole-second
    timestamps.  A reply to a Wake or force-data-update request issued at
    ``12:00:08.7`` is stamped ``12:00:08`` and must still count as a reply,
    otherwise admission waits for the next periodic poll and can time out
    with the vehicle answering normally.  Session-health probes only, never
    command readback.
    """
    return started_at.replace(microsecond=0)


def _tesla_ble_native_power_sample_after(
    hass: HomeAssistant, ble_prefix: str, cutoff: datetime
) -> float | None:
    """Return a paired native power sample (W) stamped at or after ``cutoff``."""
    from ..tesla_ble import (
        get_tesla_ble_charge_power_state,
        get_tesla_ble_native_sample_time,
    )

    power = get_tesla_ble_charge_power_state(hass, ble_prefix)
    sampled_at = get_tesla_ble_native_sample_time(hass, power)
    if sampled_at is None or not cutoff <= sampled_at <= datetime.now(dt_timezone.utc):
        return None
    try:
        value = float(power.state)
    except (TypeError, ValueError):
        return None
    if power.attributes.get("unit_of_measurement") == "kW":
        value *= 1000
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _tesla_ble_force_data_update_binding(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str,
) -> tuple[str, tuple[tuple[Any, ...], ...]] | None:
    """Return the active, same-device force-update button binding.

    The button is deliberately registry-bound to the target charger/number.
    A state with the right name is insufficient because a re-authenticated
    Fleet/native entity can otherwise occupy the same HA entity id.
    """
    force_entity = _TESLA_BLE_BUTTON_FORCE_DATA_UPDATE.format(prefix=ble_prefix)
    state = hass.states.get(force_entity)
    if state is None or str(getattr(state, "state", "")).lower() == "unavailable":
        return None
    try:
        registry = er.async_get(hass)
        target = registry.async_get(target_entity)
        force = registry.async_get(force_entity)
    except Exception:
        return None
    if target is None or force is None:
        return None
    if getattr(target, "disabled_by", None) is not None or getattr(
        force, "disabled_by", None
    ) is not None:
        return None
    if (
        str(getattr(target, "platform", "")).lower() != "esphome"
        or str(getattr(force, "platform", "")).lower() != "esphome"
    ):
        return None
    target_device = getattr(target, "device_id", None)
    force_device = getattr(force, "device_id", None)
    if not target_device or not force_device or target_device != force_device:
        return None
    target_entry = getattr(target, "config_entry_id", None)
    force_entry = getattr(force, "config_entry_id", None)
    if (
        not target_entry
        or not force_entry
        or target_entry != force_entry
    ):
        return None
    identity = _tesla_legacy_entity_identity(hass, (force_entity,))
    if identity is None:
        return None
    return force_entity, identity


async def _tesla_ble_scope_current(
    hass: HomeAssistant,
    target_entity: str,
    expected_identity: tuple[tuple[Any, ...], ...] | None,
    authorize: Optional[Callable[[], Any]],
    stock_token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool]
    | None = None,
) -> bool:
    """Check route authority and the target registry binding after an await."""
    if not await _tesla_legacy_transport_authorized(authorize):
        return False
    if expected_identity is not None and _tesla_legacy_entity_identity(
        hass, (target_entity,)
    ) != expected_identity:
        return False
    if stock_token is not None and stock_token[-1] and not _tesla_ble_stock_profile_token_current(
        hass, target_entity, stock_token
    ):
        return False
    return True


async def _tesla_ble_prepare_mutation(
    hass: HomeAssistant,
    ble_prefix: str,
    target_entity: str,
    *,
    allow_backoff: bool,
    authorize: Optional[Callable[[], Any]],
    wake_first: bool,
    passive_only: bool = False,
    expected_identity: tuple[tuple[Any, ...], ...] | None,
    charge_binding_holder: list | None = None,
    stock_token: tuple[Any, Any, Any, Any, Any, tuple[str, str, str], Any, bool]
    | None
    | object = _TESLA_BLE_STOCK_TOKEN_UNSET,
) -> bool:
    """Establish a fresh vehicle session before any BLE mutation.

    The exact target binding is captured by the caller before this coroutine's
    first await.  If existing telemetry is healthy we keep the fast path.  A
    wake acknowledgement without charge telemetry is insufficient, so the
    exact registry-bound force-data button is used as a bounded read probe;
    failure returns before a mutating HA service call.
    """
    charge_binding = _tesla_ble_charge_data_binding(
        hass, ble_prefix, target_entity
    )
    if charge_binding_holder is not None:
        charge_binding_holder[:] = [charge_binding]
    if charge_binding is None:
        return False
    radio_binding = _tesla_ble_radio_binding(hass, ble_prefix)
    # Capture the stock producer before the first await.  An explicit None is
    # passed to sparse health checks so an unsupported/missing producer cannot
    # become qualified halfway through this mutation's probe.
    if stock_token is _TESLA_BLE_STOCK_TOKEN_UNSET:
        stock_token = _tesla_ble_stock_profile_token(hass, target_entity)
    stock_source_token = _tesla_ble_stock_last_update_source_token(
        hass,
        ble_prefix,
        target_entity,
        charge_binding=charge_binding,
        stock_token=stock_token,
    )

    async def scope_current() -> bool:
        if not await _tesla_ble_scope_current(
            hass, target_entity, expected_identity, authorize
        ):
            return False
        if not _tesla_ble_radio_scope_current(
            hass,
            ble_prefix,
            radio_binding,
            target_entity=target_entity,
        ):
            return False
        # Strict full snapshots keep the legacy path available when no stock
        # producer is present.  Once a qualified stock token was captured,
        # however, every awaited handover must remain on that exact producer.
        if stock_token is not None and stock_token[-1]:
            return _tesla_ble_stock_profile_token_current(
                hass, target_entity, stock_token
            )
        return True

    if not await scope_current():
        return False
    if not wake_first and _tesla_ble_has_fresh_charge_snapshot(
        hass,
        ble_prefix,
        target_entity=target_entity,
        charge_binding=charge_binding,
        stock_token=stock_token,
        stock_source_token=stock_source_token,
    ):
        return True
    if passive_only:
        return False
    if wake_first:
        if not await _wake_tesla_ble(
            hass, ble_prefix, allow_backoff=allow_backoff,
            target_entity=target_entity,
            stock_token=stock_token,
            authorize=scope_current,
        ):
            return False
    elif not _tesla_ble_has_fresh_charge_snapshot(
        hass,
        ble_prefix,
        target_entity=target_entity,
        charge_binding=charge_binding,
        stock_token=stock_token,
        stock_source_token=stock_source_token,
    ):
        if not await _wake_tesla_ble(
            hass, ble_prefix, allow_backoff=allow_backoff,
            target_entity=target_entity,
            stock_token=stock_token,
            authorize=scope_current,
        ):
            return False
    if not await scope_current():
        return False
    charge_binding = _tesla_ble_charge_data_binding(
        hass, ble_prefix, target_entity, previous=charge_binding
    )
    if charge_binding is None:
        if charge_binding_holder is not None:
            charge_binding_holder[:] = [None]
        return False
    if charge_binding_holder is not None:
        charge_binding_holder[:] = [charge_binding]
    if _tesla_ble_has_fresh_charge_snapshot(
        hass,
        ble_prefix,
        target_entity=target_entity,
        charge_binding=charge_binding,
        stock_token=stock_token,
        stock_source_token=stock_source_token,
    ):
        return True

    binding = _tesla_ble_force_data_update_binding(
        hass, ble_prefix, target_entity
    )
    if binding is None:
        _LOGGER.warning(
            "Tesla BLE %s: no exact active force-data-update entity with "
            "fresh vehicle telemetry; mutation not sent",
            ble_prefix,
        )
        return False
    force_entity, force_identity = binding
    refresh_started_at = datetime.now(dt_timezone.utc)
    if not await scope_current() or _tesla_legacy_entity_identity(
        hass, (force_entity,)
    ) != force_identity:
        return False
    charge_binding = _tesla_ble_charge_data_binding(
        hass, ble_prefix, target_entity, previous=charge_binding
    )
    if charge_binding is None:
        if charge_binding_holder is not None:
            charge_binding_holder[:] = [None]
        return False
    if charge_binding_holder is not None:
        charge_binding_holder[:] = [charge_binding]
    try:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": force_entity},
            blocking=True,
        )
    except Exception as err:
        _LOGGER.warning(
            "Tesla BLE %s: force-data-update probe failed; mutation not sent: %s",
            ble_prefix,
            err,
        )
        return False

    deadline = asyncio.get_running_loop().time() + _TESLA_BLE_SESSION_PROBE_SECONDS
    while True:
        if not await scope_current() or _tesla_legacy_entity_identity(
            hass, (force_entity,)
        ) != force_identity:
            return False
        charge_binding = _tesla_ble_charge_data_binding(
            hass, ble_prefix, target_entity, previous=charge_binding
        )
        if charge_binding is None:
            if charge_binding_holder is not None:
                charge_binding_holder[:] = [None]
            return False
        if charge_binding_holder is not None:
            charge_binding_holder[:] = [charge_binding]
        if _tesla_ble_has_fresh_charge_snapshot(
            hass,
            ble_prefix,
            since=_tesla_ble_probe_cutoff(refresh_started_at),
            target_entity=target_entity,
            charge_binding=charge_binding,
            stock_token=stock_token,
            stock_source_token=stock_source_token,
        ):
            return True
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            _LOGGER.warning(
                "Tesla BLE %s: force-data-update produced no fresh charge "
                "telemetry; mutation not sent",
                ble_prefix,
            )
            return False
        await asyncio.sleep(min(1, remaining))


_tesla_legacy_authority: ContextVar[Optional[Callable[[], Any]]] = ContextVar(
    "tesla_legacy_authority", default=None
)
_TESLA_BLE_EFFECT_BOUND_UNSET = object()
_tesla_ble_effect_bound: ContextVar[object] = ContextVar(
    "tesla_ble_effect_bound", default=_TESLA_BLE_EFFECT_BOUND_UNSET
)
_tesla_ble_mutation_phase: ContextVar[dict[str, str] | None] = ContextVar(
    "tesla_ble_mutation_phase", default=None
)
_tesla_submission_tracker: ContextVar[Optional[Callable[[Callable[[], Any]], Any]] | None] = ContextVar(
    "tesla_submission_tracker", default=None
)
_tesla_submission_handoff: ContextVar[dict[str, bool] | None] = ContextVar(
    "tesla_submission_handoff", default=None
)
_tesla_submission_guard: ContextVar[Optional[Callable[[], Any]] | None] = ContextVar(
    "tesla_submission_guard", default=None
)
_tesla_ble_stock_submission_scope: ContextVar[Any] = ContextVar(
    "tesla_ble_stock_submission_scope", default=None
)


def _tesla_ble_stock_submission_scope_current(hass: HomeAssistant) -> bool:
    """Recheck a captured stock producer at the final provider handoff."""
    scope = _tesla_ble_stock_submission_scope.get()
    if scope is None:
        return True
    if not isinstance(scope, tuple) or len(scope) != 2:
        return False
    target_entity, stock_token = scope
    if stock_token is None or not isinstance(stock_token, tuple):
        return True
    if len(stock_token) < 7 or not stock_token[-1]:
        return True
    return _tesla_ble_stock_profile_token_current(
        hass, target_entity, stock_token
    )


def _tesla_cleanup_route_metadata(params: Mapping[str, Any]) -> dict[str, Any]:
    """Describe an already-durable cleanup scope to the recovery journal.

    The recovery owner validates the token/producer scope before returning its
    typed persistence-refusal admission.  Positive operations deliberately do
    not carry this marker, so a storage failure can never become an unjournaled
    Start, Rate, or Limit write.
    """
    if params.get("_ev_cleanup_only") is not True:
        return {}
    metadata: dict[str, Any] = {"cleanup_only": True}
    token = params.get("_quick_control_obligation_id")
    if isinstance(token, str) and token:
        metadata["cleanup_obligation_id"] = token
    return metadata


def _tesla_cleanup_persistence_refused(
    ticket: Any,
    params: Mapping[str, Any],
) -> bool:
    """Recognize the typed recovery-core admission for one cleanup write.

    The recovery module owns the concrete type.  The route marker is retained
    as a compatibility seam for the transition from the old ticket class and
    is only trusted when the caller supplied ``_ev_cleanup_only``.
    """
    route = getattr(ticket, "route", None)
    if not isinstance(route, Mapping) or params.get("_ev_cleanup_only") is not True:
        return False
    token = params.get("_quick_control_obligation_id")
    expected_token = route.get("cleanup_obligation_id")
    scope_valid = route.get("cleanup_scope_valid") is True
    token_valid = (
        isinstance(token, str)
        and bool(token)
        and isinstance(expected_token, str)
        and token == expected_token
    )
    if not (scope_valid or token_valid):
        return False
    return bool(
        getattr(ticket, "cleanup_persistence_refused", False)
        or getattr(ticket, "ev_recovery_persistence_refused", False)
        or getattr(ticket, "ev_recovery_best_effort_cleanup", False)
        or route.get("cleanup_persistence_refused") is True
    )


def _mark_boost_start_submitted(params: Dict[str, Any], operation: str, ticket: Any) -> None:
    """Record on a Boost start result that a Tesla writer opened a Start.

    Every Tesla writer opens a recovery-journal attempt before writing. Boost
    uses the absence of this mark to tell a Start refused before dispatch (for
    example by a recovery hold) from one whose outcome is genuinely unknown.
    """
    result = params.get("_boost_start_result")
    if isinstance(result, dict) and operation == "start" and ticket is not None:
        result["submitted"] = True
        # A later writer (Both mode falls back to the cloud) supersedes an
        # earlier BLE refusal.
        result.pop("not_submitted", None)


def _unmark_boost_start_submitted(params: Dict[str, Any], operation: str, reason: str) -> None:
    """A Start whose journal attempt finished not_sent never reached the car.

    Leaving the submitted mark made Boost treat an admission refusal as an
    unknown Start and refuse every retry ("Previous Boost start recovery
    remains pending", live 2026-12-01).
    """
    result = params.get("_boost_start_result")
    if isinstance(result, dict) and operation == "start":
        result.pop("submitted", None)
        result["not_submitted"] = reason


def _tesla_cleanup_persistence_marker(ticket: Any) -> bool:
    """Return whether recovery classified this ticket as cleanup-only."""
    route = getattr(ticket, "route", None)
    return bool(
        getattr(ticket, "cleanup_persistence_refused", False)
        or (isinstance(route, Mapping) and route.get("cleanup_persistence_refused") is True)
    )


def _tesla_cleanup_submission_tracker(
    hass: HomeAssistant,
    entry: ConfigEntry,
    handoff: dict[str, bool],
    *,
    refusal: Any = None,
    vehicle_id: str | None = None,
    generation: int | None = None,
):
    """Track one unjournaled cleanup child in memory and shield its I/O.

    This path is reachable only after recovery has returned its typed
    persistence-refusal admission for an existing cleanup scope.  Keeping the
    child alive after outer cancellation preserves the same conservative
    submitted/unknown boundary as the ordinary journaled tracker.
    """
    async def track(submit):
        handoff["attempted"] = True
        # Production recovery owns the shared submission registry and the
        # in-flight cleanup claim.  Keep the local task set only as a
        # compatibility path for un-enrolled test runtimes; it must not be a
        # second production drain/claim mechanism.
        try:
            from .. import tesla_ev_recovery as recovery
            shared_tracker = getattr(
                recovery, "async_track_cleanup_submission", None
            )
        except (ImportError, AttributeError):
            shared_tracker = None
        if callable(shared_tracker) and refusal is not None:
            return await shared_tracker(
                hass,
                entry,
                refusal,
                submit,
                vehicle_id=vehicle_id,
                generation=generation,
            )
        runtime = hass.data.get(DOMAIN, {}).get(getattr(entry, "entry_id", None))
        if isinstance(runtime, dict) and (
            runtime.get("_ev_recovery_lifecycle_prepared") is True
            or runtime.get("_tesla_ev_recovery_sidecar_loaded") is True
        ):
            raise RuntimeError("Tesla cleanup submission tracker is unavailable")
        task = asyncio.ensure_future(submit())
        if isinstance(runtime, dict):
            tasks = runtime.setdefault("_tesla_cleanup_submission_tasks", set())
            if isinstance(tasks, set):
                tasks.add(task)

                def _forget(_done):
                    tasks.discard(task)

                task.add_done_callback(_forget)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Do not cancel a child that may already be at the provider.
            raise

    return track


async def _tesla_call_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    service_data: Mapping[str, Any],
    *,
    blocking: bool = True,
) -> Any:
    """Submit one Tesla mutation through the active durable task tracker.

    The tracker is installed only around an already journaled mutation.  Wake,
    force-refresh, and readback services therefore remain ordinary provider
    I/O, while the actual charger/rate/limit write becomes a tracked child
    before Home Assistant is awaited.
    """
    handoff = _tesla_submission_handoff.get()
    guard = _tesla_submission_guard.get()

    async def _submit() -> Any:
        if not _tesla_ble_stock_submission_scope_current(hass):
            from ..tesla_ev_recovery import RecoverySubmissionDenied

            refusal = RecoverySubmissionDenied(
                "Tesla stock BLE producer changed before provider handover"
            )
            refusal.tesla_stock_producer_changed_before_handoff = True
            raise refusal
        if guard is not None:
            result = guard()
            if inspect.isawaitable(result):
                result = await result
            if result is not True:
                from ..tesla_ev_recovery import RecoverySubmissionDenied

                raise RecoverySubmissionDenied(
                    "Tesla transport authority changed before provider handover"
                )
        if handoff is not None:
            handoff["handed_off"] = True
        return await hass.services.async_call(
            domain, service, dict(service_data), blocking=blocking
        )

    tracker = _tesla_submission_tracker.get()
    if tracker is None:
        return await _submit()
    return await tracker(_submit)


def _tesla_ble_mark_mutation_submitted() -> None:
    """Mark the current journaled BLE send at its synchronous write boundary."""
    phase = _tesla_ble_mutation_phase.get()
    if phase is not None:
        phase["phase"] = "submitted"


def _tesla_ble_mark_mutation_prewrite() -> None:
    """Establish that a known ESPHome helper owns the prewrite phase."""
    phase = _tesla_ble_mutation_phase.get()
    if phase is not None and phase.get("phase") == "unknown":
        phase["phase"] = "prewrite"


def _tesla_submission_mark_prewrite_rejection() -> None:
    """Retire a handoff only after HA proves a mutation was rejected prewrite."""
    handoff = _tesla_submission_handoff.get()
    if not isinstance(handoff, dict):
        return
    # ``_tesla_call_service`` marks the child handed off immediately before
    # entering Home Assistant.  Structured number validation is the one
    # documented exception that proves HA rejected the value before any
    # provider mutation.  Keep this marker explicit so a later refused retry
    # can finish the original ticket as not_sent without hiding a real write.
    if handoff.get("handed_off") is True:
        handoff["handed_off"] = False
        handoff["handoff_retired"] = True


def _tesla_ble_effect_bound_is_valid(
    operation: str, effect_bound: Mapping[str, Any] | object
) -> bool:
    """Validate the bounded values persisted for one BLE mutation."""
    if not isinstance(effect_bound, Mapping) or effect_bound.get("kind") != operation:
        return False
    if operation == "rate":
        minimum, maximum = effect_bound.get("min_amps"), effect_bound.get("max_amps")
        return (
            type(minimum) is int
            and type(maximum) is int
            and 1 <= minimum <= maximum <= 80
        )
    if operation == "limit":
        minimum, maximum = effect_bound.get("min_percent"), effect_bound.get("max_percent")
        return (
            type(minimum) is int
            and type(maximum) is int
            and 1 <= minimum <= maximum <= 100
        )
    return False


def _tesla_ble_effect_bound_allows_submission(operation: str, value: int) -> bool:
    """Keep a helper's final service value inside its persisted prewrite bound."""
    effect_bound = _tesla_ble_effect_bound.get()
    if effect_bound is _TESLA_BLE_EFFECT_BOUND_UNSET:
        return True
    if not _tesla_ble_effect_bound_is_valid(operation, effect_bound):
        return False
    if operation == "rate":
        return effect_bound["min_amps"] <= value <= effect_bound["max_amps"]
    return effect_bound["min_percent"] <= value <= effect_bound["max_percent"]


def _tesla_legacy_entity_identity(
    hass: HomeAssistant, entity_ids: tuple[str, ...]
) -> tuple[tuple[Any, ...], ...] | None:
    """Snapshot registry bindings for entities a legacy helper will write."""
    try:
        registry = er.async_get(hass)
        identities = []
        for entity_id in entity_ids:
            registration = registry.async_get(entity_id)
            if registration is None:
                # Some older HA fixtures omit registry rows for number
                # entities. Pin that absence as part of the scope so a row
                # appearing or rebinding during admission still invalidates
                # the command, while preserving the existing safe fallback.
                identities.append((entity_id, None))
                continue
            identities.append(tuple(
                getattr(registration, field, None)
                for field in (
                    "entity_id",
                    "platform",
                    "config_entry_id",
                    "device_id",
                    "unique_id",
                    "disabled_by",
                )
            ))
        return tuple(identities)
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class _TeslaBleMutationTarget:
    """Identity-only target descriptor retained with a BLE recovery attempt."""

    vin: str
    operation: str
    entity_id: str
    entity_domain: str
    platform: str
    unique_id: str
    config_entry_id: str
    device_id: str
    native_config_entry_ids: tuple[str, ...]


def _tesla_ble_mutation_target(
    hass: HomeAssistant,
    entity_id: str,
    vehicle: str,
    operation: str,
) -> _TeslaBleMutationTarget | None:
    """Build the exact registry target for a journaled ESPHome mutation."""
    try:
        registration = er.async_get(hass).async_get(entity_id)
    except Exception:
        return None
    values = {
        field: getattr(registration, field, None) if registration is not None else None
        for field in (
            "entity_id", "platform", "unique_id", "config_entry_id", "device_id",
        )
    }
    if (
        any(not isinstance(value, str) or not value.strip() for value in values.values())
        or getattr(registration, "disabled_by", None) is not None
        or entity_id.count(".") != 1
    ):
        return None
    entity_domain, _ = entity_id.split(".", 1)
    return _TeslaBleMutationTarget(
        vin=str(vehicle),
        operation=str(operation),
        entity_domain=entity_domain,
        native_config_entry_ids=(values["config_entry_id"],),
        **values,
    )


async def _run_tesla_legacy_with_authority(
    authorize: Optional[Callable[[], Any]],
    command: Callable[[], Any],
    *,
    hass: HomeAssistant | None = None,
    entity_ids: tuple[str, ...] = (),
) -> Any:
    """Carry the route authority through a legacy helper without changing its call shape."""
    scoped_authorize = authorize
    expected_identity = (
        _tesla_legacy_entity_identity(hass, entity_ids)
        if hass is not None and entity_ids
        else None
    )
    if hass is not None and entity_ids:
        def scoped_authorize() -> bool:
            return bool(authorize and authorize()) and (
                expected_identity is not None
                and _tesla_legacy_entity_identity(hass, entity_ids) == expected_identity
            )

    token = _tesla_legacy_authority.set(scoped_authorize)
    try:
        return await command()
    finally:
        _tesla_legacy_authority.reset(token)


async def _tesla_legacy_transport_authorized(
    authorize: Optional[Callable[[], Any]] = None,
) -> bool:
    """Re-check transport ownership before a legacy HA service write."""
    if authorize is None:
        authorize = _tesla_legacy_authority.get()
    if authorize is None:
        return True
    result = authorize()
    if inspect.isawaitable(result):
        result = await result
    return bool(result)


def _tesla_ble_recovery_start_state(
    hass: HomeAssistant,
    ble_prefix: str,
    *,
    require_paired_charge_state: bool = False,
) -> str | None:
    """Use paired vehicle readings from the exact connected bridge for plan retry."""
    from ..tesla_ble import (
        get_tesla_ble_charge_current_state,
        get_tesla_ble_charge_power_state,
        get_tesla_ble_charging_state,
        get_tesla_ble_connected_charge_sample_time,
        get_tesla_ble_observed_at,
    )

    if not _is_ble_available(hass, ble_prefix):
        return None
    charger = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)
    if not _tesla_ble_radio_matches_target(hass, ble_prefix, charger):
        return None
    state = get_tesla_ble_charging_state(hass, ble_prefix)
    power = get_tesla_ble_charge_power_state(hass, ble_prefix)
    current = get_tesla_ble_charge_current_state(hass, ble_prefix)
    power_at = get_tesla_ble_connected_charge_sample_time(
        hass, ble_prefix, state, power,
        require_paired_charge_state=require_paired_charge_state,
    )
    if not is_current_ev_power_observation(power_at):
        return None
    kw, available = _power_state_kw_reading(power)
    if not available or float(power.state) < 0:
        return None
    charging = kw > 0
    # Current can corroborate the native power packet if a bridge supplies
    # it. The shipped ESPHome packages need only the paired power packet.
    current_at = get_tesla_ble_connected_charge_sample_time(
        hass, ble_prefix, state, current, require_paired_charge_state=False,
    )
    if (is_current_ev_power_observation(current_at)
            and abs(power_at - current_at) <= timedelta(seconds=1)):
        amps = float(current.state)
        if amps < 0 or (amps > 0) != charging:
            return None
    if require_paired_charge_state and current is not None:
        latest_current_at = get_tesla_ble_observed_at(hass, current)
        if (
            is_current_ev_power_observation(latest_current_at)
            and latest_current_at >= power_at
            and _coerce_positive_float(current.state)
        ):
            return None
    status = state.state.strip().lower()
    if status == "stopped" and not charging:
        return "stopped"
    if status == "charging" and charging:
        return "charging"
    return None


def _tesla_ble_start_withheld(hass: HomeAssistant, ble_prefix: str, reason: str) -> None:
    """Report why a BLE Start was not sent; a silent False hid real blocks."""
    if _ble_block_report_due(hass, ble_prefix, f"start_withheld:{reason}"):
        _LOGGER.warning("Tesla BLE %s: start not sent - %s", ble_prefix, reason)


# A car that refused Start (for example "requested": it already asks for charge
# but the charger supplies no power) refuses every retry the same way. Automatic
# control waits this long before asking again; an explicit user command does not.
_TESLA_BLE_START_REFUSAL_BACKOFF_SECONDS = 900.0
_TESLA_BLE_START_REFUSALS_KEY = "_ev_ble_start_refused"
_TESLA_BLE_CHARGING_SWITCH_COMMAND = "setChargingSwitch"


def _tesla_ble_command_result_binding(
    hass: HomeAssistant, ble_prefix: str, charger_entity: str
) -> tuple[tuple[Any, ...], ...] | None:
    """Pin the companion refusal sensor on the same ESPHome device as Charger.

    Bridges without the sensor (older firmware, yoziru) return None and keep
    the existing unconfirmed-command behaviour.
    """
    entity_id = TESLA_BLE_SENSOR_COMMAND_RESULT.format(prefix=ble_prefix)
    if hass.states.get(entity_id) is None:
        return None
    identity = _tesla_legacy_entity_identity(hass, (entity_id,))
    charger = _tesla_legacy_entity_identity(hass, (charger_entity,))
    if (
        not identity or not charger
        or len(identity) != 1 or len(charger) != 1
        or len(identity[0]) != 6 or len(charger[0]) != 6
    ):
        return None
    result_row, charger_row = identity[0], charger[0]
    if (
        result_row[1] != "esphome"
        or charger_row[1] != "esphome"
        or not result_row[2]
        or not result_row[3]
        or result_row[2:4] != charger_row[2:4]
        or result_row[5] is not None
    ):
        return None
    return identity


def _tesla_ble_car_refusal(
    hass: HomeAssistant,
    ble_prefix: str,
    binding: tuple[tuple[Any, ...], ...] | None,
    value_before: str | None,
    since: datetime,
    *,
    param: str,
) -> dict[str, str] | None:
    """Return the car's refusal of this exact attempt, if the bridge reported one.

    The report must come from the sensor pinned before the write, change after
    the write, and name the same command and parameter.
    """
    from ..tesla_ble import parse_tesla_ble_command_result

    if binding is None:
        return None
    entity_id = TESLA_BLE_SENSOR_COMMAND_RESULT.format(prefix=ble_prefix)
    if _tesla_legacy_entity_identity(hass, (entity_id,)) != binding:
        return None
    state = hass.states.get(entity_id)
    if state is None or str(state.state) == value_before:
        return None
    if not _ble_state_observed_after(state, since):
        return None
    parsed = parse_tesla_ble_command_result(str(state.state))
    if (
        parsed is None
        or parsed["command"] != _TESLA_BLE_CHARGING_SWITCH_COMMAND
        or parsed["param"] != param
    ):
        return None
    return parsed


def _tesla_ble_mark_car_refusal(refusal: Mapping[str, str]) -> None:
    """Carry a correlated car refusal to the journaled BLE transport wrapper."""
    phase = _tesla_ble_mutation_phase.get()
    if phase is not None:
        phase["car_refusal"] = dict(refusal)


def _tesla_ble_note_start_refusal(hass: HomeAssistant, ble_prefix: str, reason: str) -> None:
    hass.data.setdefault(DOMAIN, {}).setdefault(_TESLA_BLE_START_REFUSALS_KEY, {})[ble_prefix] = {
        "until": time.monotonic() + _TESLA_BLE_START_REFUSAL_BACKOFF_SECONDS,
        "reason": reason,
    }


def _tesla_ble_clear_start_refusal(hass: HomeAssistant, ble_prefix: str | None) -> None:
    if ble_prefix:
        hass.data.get(DOMAIN, {}).get(_TESLA_BLE_START_REFUSALS_KEY, {}).pop(ble_prefix, None)


def _tesla_ble_start_refusal_backoff(hass: HomeAssistant, ble_prefix: str | None) -> str | None:
    """Return the car's last Start refusal reason while its backoff lasts."""
    if not ble_prefix:
        return None
    refusals = hass.data.get(DOMAIN, {}).get(_TESLA_BLE_START_REFUSALS_KEY, {})
    record = refusals.get(ble_prefix)
    if not isinstance(record, dict):
        return None
    if time.monotonic() >= float(record.get("until") or 0):
        refusals.pop(ble_prefix, None)
        return None
    return str(record.get("reason") or "unspecified")


async def _start_ev_charging_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    *,
    allow_backoff: bool = True,
    authorize: Optional[Callable[[], Any]] = None,
) -> Optional[bool]:
    """Return True if confirmed, False before dispatch, None if unconfirmed."""
    charger_entity = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)

    if hass.states.get(charger_entity) is None:
        _LOGGER.error(f"Tesla BLE charger entity not found: {charger_entity}")
        return False

    expected_identity = _tesla_legacy_entity_identity(hass, (charger_entity,))
    stock_token = _tesla_ble_stock_profile_token(hass, charger_entity)
    charge_binding_holder: list = []
    command_dispatched = False
    _tesla_ble_mark_mutation_prewrite()
    try:
        if not await _tesla_ble_prepare_mutation(
            hass,
            ble_prefix,
            charger_entity,
            allow_backoff=allow_backoff,
            authorize=authorize,
            wake_first=True,
            expected_identity=expected_identity,
            charge_binding_holder=charge_binding_holder,
            stock_token=stock_token,
        ):
            _tesla_ble_start_withheld(hass, ble_prefix, "no confirmed vehicle session")
            return False
        if not await _tesla_ble_scope_current(
            hass, charger_entity, expected_identity, authorize, stock_token
        ):
            _tesla_ble_start_withheld(hass, ble_prefix, "command authority or bridge binding changed after the session check")
            return False
        charge_binding = (
            None
            if not charge_binding_holder or charge_binding_holder[0] is None
            else _tesla_ble_charge_data_binding(
                hass,
                ble_prefix,
                charger_entity,
                previous=charge_binding_holder[0],
            )
        )
        if charge_binding is None:
            _tesla_ble_start_withheld(hass, ble_prefix, "charge telemetry is not bound to this bridge")
            return False
        # Pedro's optimistic Charger switch accepts turn_on but deliberately
        # sends no vehicle command while charging is Complete. Refuse before
        # handoff so that this known terminal state cannot create an unknown
        # Start liability. Only use fresh telemetry from the pinned bridge;
        # stale Complete reports must first pass the normal session refresh.
        cutoff = datetime.now(dt_timezone.utc) - timedelta(
            seconds=_TESLA_BLE_WAKE_FRESHNESS_SECONDS
        )
        for entity_id, _identity in charge_binding:
            if entity_id not in (
                TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
                TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
            ):
                continue
            state = hass.states.get(entity_id)
            if (
                str(getattr(state, "state", "")).strip().lower() == "complete"
                and _ble_state_observed_after(state, cutoff, hass=hass)
            ):
                _LOGGER.info("Tesla BLE %s: vehicle charge complete; start not sent", ble_prefix)
                return False
        admitted = await prepare_ev_submission(hass, charger_entity, operation="start")
        if (
            not admitted
            and (last_ev_submission_refusal() or "").startswith("no fresh charge-current reading")
            and await _await_fresh_ble_charge_setting(hass, ble_prefix)
            and await _tesla_ble_scope_current(
                hass, charger_entity, expected_identity, authorize, stock_token
            )
        ):
            # A car that has just woken has not reported its settings yet.
            # Wait for its first reading instead of refusing the start (live
            # 2026-12-01: the first Boost after the car slept always failed).
            admitted = await prepare_ev_submission(hass, charger_entity, operation="start")
        if not admitted:
            _tesla_ble_start_withheld(
                hass,
                ble_prefix,
                "site charging admission refused: "
                f"{last_ev_submission_refusal() or 'no reason given'}",
            )
            return False
        if not await _tesla_ble_scope_current(
            hass, charger_entity, expected_identity, authorize, stock_token
        ):
            _tesla_ble_start_withheld(hass, ble_prefix, "command authority or bridge binding changed during admission")
            return False
        charge_binding = _tesla_ble_charge_data_binding(
            hass, ble_prefix, charger_entity, previous=charge_binding
        )
        if charge_binding is None:
            _tesla_ble_start_withheld(hass, ble_prefix, "charge telemetry binding changed during admission")
            return False
        # Pin the optional refusal report before the write so only a report
        # produced after it, by this bridge, can classify this attempt.
        refusal_binding = _tesla_ble_command_result_binding(hass, ble_prefix, charger_entity)
        refusal_state = hass.states.get(TESLA_BLE_SENSOR_COMMAND_RESULT.format(prefix=ble_prefix))
        refusal_before = None if refusal_state is None else str(refusal_state.state)
        command_started_at = datetime.now(dt_timezone.utc)

        def car_refusal():
            return _tesla_ble_car_refusal(
                hass, ble_prefix, refusal_binding, refusal_before,
                command_started_at, param="1",
            )

        confirmation_deadline = (asyncio.get_running_loop().time()
                                 + _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS)
        hass.data.setdefault(DOMAIN, {}).setdefault("_ev_ble_start_dispatched_at", {})[ble_prefix] = command_started_at
        command_dispatched = True
        _tesla_ble_mark_mutation_submitted()
        stock_submission_token = _tesla_ble_stock_submission_scope.set(
            (charger_entity, stock_token)
        )
        try:
            await _tesla_call_service(
                hass,
                "switch",
                "turn_on",
                {"entity_id": charger_entity},
                blocking=True,
            )
        finally:
            _tesla_ble_stock_submission_scope.reset(stock_submission_token)
        confirmed = await _wait_for_ble_command_readback(
            hass, (
                TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
                TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
            ),
            "charging", command_started_at, charging_prefix=ble_prefix,
            charge_binding=charge_binding,
            charge_binding_target=charger_entity,
            charge_binding_prefix=ble_prefix,
            authorize=authorize,
            expected_identity=expected_identity,
            stock_token=stock_token,
            confirmation_deadline=confirmation_deadline,
            refusal_probe=car_refusal if refusal_binding is not None else None,
        )
        if confirmed:
            return True
        refusal = car_refusal()
        if refusal is not None:
            # The car answered this Start and refused it: a known outcome, not
            # an unconfirmed one. The transport wrapper records it as rejected.
            _LOGGER.warning(
                "Tesla BLE %s: car refused Start: %s", ble_prefix, refusal["reason"]
            )
            _tesla_ble_mark_car_refusal(refusal)
            return False
        return None
    except Exception as e:
        if getattr(e, "site_import_admission_denied", False):
            raise
        if getattr(e, "tesla_stock_producer_changed_before_handoff", False):
            command_dispatched = False
            return False
        err_str = str(e).lower()
        if "complete" in err_str:
            _LOGGER.info(f"EV charging is complete (at target SOC) via BLE — skipping start")
        else:
            _LOGGER.error("Failed to start EV charging via BLE (%s): %s", type(e).__name__, e)
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


async def _stop_ev_charging_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    *,
    allow_backoff: bool = True,
    authorize: Optional[Callable[[], Any]] = None,
    allow_cleanup_without_session: bool = False,
) -> Optional[bool]:
    """Stop Tesla BLE charging; do not treat service acceptance as readback."""
    allow_cleanup_without_session = (
        allow_cleanup_without_session
        or _tesla_ble_cleanup_without_session.get()
    )
    charger_entity = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)

    if hass.states.get(charger_entity) is None:
        _LOGGER.error(f"Tesla BLE charger entity not found: {charger_entity}")
        return False

    expected_identity = _tesla_legacy_entity_identity(hass, (charger_entity,))
    charge_binding_holder: list = []
    command_dispatched = False
    _tesla_ble_mark_mutation_prewrite()
    try:
        if not await _tesla_ble_prepare_mutation(
            hass,
            ble_prefix,
            charger_entity,
            allow_backoff=allow_backoff,
            authorize=authorize,
            wake_first=False,
            expected_identity=expected_identity,
            charge_binding_holder=charge_binding_holder,
        ):
            # A stop is the producer cleanup for an earlier unknown start.
            # The journal/route authority still fences the target identity,
            # but requiring a new vehicle telemetry receipt here could leave
            # the failed producer active and suppress the only safe cleanup.
            if allow_cleanup_without_session and await _tesla_ble_scope_current(
                hass, charger_entity, expected_identity, authorize
            ):
                _LOGGER.warning(
                    "Tesla BLE %s: stop cleanup proceeding without a fresh "
                    "session receipt",
                    ble_prefix,
                )
            else:
                if _ble_block_report_due(hass, ble_prefix, "stop_not_dispatched"):
                    _LOGGER.warning(
                        "Tesla BLE %s: stop not dispatched - no confirmed vehicle "
                        "session",
                        ble_prefix,
                    )
                return False
        if not await _tesla_ble_scope_current(
            hass, charger_entity, expected_identity, authorize
        ):
            return False
        charge_binding = (
            None
            if not charge_binding_holder or charge_binding_holder[0] is None
            else _tesla_ble_charge_data_binding(
                hass,
                ble_prefix,
                charger_entity,
                previous=charge_binding_holder[0],
            )
        )
        if charge_binding is None and not allow_cleanup_without_session:
            return False
        command_started_at = datetime.now(dt_timezone.utc)
        confirmation_deadline = (asyncio.get_running_loop().time()
                                 + _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS)
        command_dispatched = True
        _tesla_ble_mark_mutation_submitted()
        await _tesla_call_service(
            hass,
            "switch",
            "turn_off",
            {"entity_id": charger_entity},
            blocking=True,
        )
        confirmed = await _wait_for_ble_command_readback(
            hass,
            (
                TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
                TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
            ),
            ("stopped", "complete", "disconnected", "not charging"),
            command_started_at,
            charge_binding=charge_binding,
            charge_binding_target=charger_entity,
            charge_binding_prefix=ble_prefix,
            authorize=authorize,
            expected_identity=expected_identity,
            confirmation_deadline=confirmation_deadline,
            idle_power_proof=True,
        )
        if confirmed:
            _LOGGER.info(f"Stopped EV charging via Tesla BLE: {charger_entity}")
            return True
        _LOGGER.warning(
            "Tesla BLE stop accepted but not confirmed by fresh vehicle readback"
        )
        return None
    except Exception as e:
        _LOGGER.error(f"Failed to stop EV charging via BLE: {e}")
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


def _ble_limit_receipted(hass: HomeAssistant, ble_prefix: str, percent: float,
                         after: datetime) -> bool:
    """Whether the bridge reads ``percent`` with a receipted reply after ``after``.

    The car's limit sensor is only republished when it changes, so an
    unchanged limit has no newer state of its own. A bridge-stamped
    charging-state reply from the same bridge after ``after`` while the limit
    sensor reads ``percent`` shows the car's limit is that value.
    """
    from ..const import TESLA_BLE_SENSOR_CHARGE_LIMIT
    from ..tesla_ble import (
        get_tesla_ble_charging_state, get_tesla_ble_native_sample_time,
        tesla_ble_states_share_bridge,
    )

    limit = hass.states.get(TESLA_BLE_SENSOR_CHARGE_LIMIT.format(prefix=ble_prefix))
    charging = get_tesla_ble_charging_state(hass, ble_prefix)
    if limit is None or charging is None:
        return False
    try:
        value = float(limit.state)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(value) or abs(value - float(percent)) >= 0.5:
        return False
    if not tesla_ble_states_share_bridge(hass, ble_prefix, limit, charging):
        return False
    sampled = get_tesla_ble_native_sample_time(hass, charging)
    return sampled is not None and sampled > after


async def _set_ev_charge_limit_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    percent: int,
    *,
    allow_backoff: bool = True,
    passive_only: bool = False,
    authorize: Optional[Callable[[], Any]] = None,
) -> Optional[bool]:
    """Set EV charge limit via Tesla BLE."""
    limit_entity = TESLA_BLE_NUMBER_CHARGING_LIMIT.format(prefix=ble_prefix)

    if hass.states.get(limit_entity) is None:
        _LOGGER.error(f"Tesla BLE charge limit entity not found: {limit_entity}")
        return False

    expected_identity = _tesla_legacy_entity_identity(hass, (limit_entity,))
    stock_token = _tesla_ble_stock_profile_token(hass, limit_entity)
    charge_binding_holder: list = []
    command_dispatched = False
    _tesla_ble_mark_mutation_prewrite()
    try:
        if not await _tesla_ble_prepare_mutation(
            hass,
            ble_prefix,
            limit_entity,
            allow_backoff=allow_backoff,
            authorize=authorize,
            wake_first=not passive_only,
            passive_only=passive_only,
            expected_identity=expected_identity,
            charge_binding_holder=charge_binding_holder,
            stock_token=stock_token,
        ):
            return False
        if not await _tesla_ble_scope_current(
            hass, limit_entity, expected_identity, authorize, stock_token
        ):
            return False
        charge_binding = (
            None
            if not charge_binding_holder or charge_binding_holder[0] is None
            else _tesla_ble_charge_data_binding(
                hass,
                ble_prefix,
                limit_entity,
                previous=charge_binding_holder[0],
            )
        )
        if charge_binding is None:
            return False
        if not _tesla_ble_effect_bound_allows_submission("limit", int(percent)):
            return False
        command_started_at = datetime.now(dt_timezone.utc)
        confirmation_deadline = (asyncio.get_running_loop().time()
                                 + _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS)
        command_dispatched = True
        _tesla_ble_mark_mutation_submitted()
        stock_submission_token = _tesla_ble_stock_submission_scope.set(
            (limit_entity, stock_token)
        )
        try:
            await _tesla_call_service(
                hass,
                "number",
                "set_value",
                {"entity_id": limit_entity, "value": percent},
                blocking=True,
            )
        finally:
            _tesla_ble_stock_submission_scope.reset(stock_submission_token)
        confirmed = await _wait_for_ble_command_readback(
            hass,
            limit_entity,
            float(percent),
            command_started_at,
            charge_binding=charge_binding,
            charge_binding_target=limit_entity,
            charge_binding_prefix=ble_prefix,
            authorize=authorize,
            expected_identity=expected_identity,
            stock_token=stock_token,
            confirmation_deadline=confirmation_deadline,
        )
        return True if confirmed else None
    except Exception as e:
        if getattr(e, "tesla_stock_producer_changed_before_handoff", False):
            command_dispatched = False
            return False
        _LOGGER.error(f"Failed to set EV charge limit via BLE: {e}")
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


async def _set_ev_charging_amps_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    amps: int,
    *,
    allow_stale_entity_max_override: bool = False,
    configured_max_amps: Optional[int] = None,
    params: Optional[dict] = None,
    allow_backoff: bool = True,
    authorize: Optional[Callable[[], Any]] = None,
) -> Optional[bool]:
    """Set EV charging amps via Tesla BLE."""
    amps_entity = TESLA_BLE_NUMBER_CHARGING_AMPS.format(prefix=ble_prefix)

    state = hass.states.get(amps_entity)
    if state is None:
        _LOGGER.error(f"Tesla BLE charging amps entity not found: {amps_entity}")
        return False
    expected_identity = _tesla_legacy_entity_identity(hass, (amps_entity,))
    stock_token = _tesla_ble_stock_profile_token(hass, amps_entity)

    # Cap amps to entity's min/max range. Tesla integrations can report a stale
    # 16A max while idle, so solar-surplus callers may opt into the configured
    # app/home-power max instead.
    entity_min = (
        _tesla_charge_current_positive_floor(hass, amps_entity)
        or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    )
    entity_max = _coerce_positive_int(state.attributes.get("max"), int(amps)) or int(amps)
    effective_max = entity_max
    if (
        configured_max_amps is not None
        and configured_max_amps > entity_max
        and int(amps) > entity_max
    ):
        warned = hass.data.setdefault(DOMAIN, {}).setdefault(
            "_tesla_ble_amps_max_warned", set()
        )
        if amps_entity not in warned:
            warned.add(amps_entity)
            # ESPHome number limits come from the bridge firmware, not the car.
            _LOGGER.warning(
                "Tesla BLE %s allows at most %sA but PowerSync is configured for "
                "%sA; charging over BLE is limited to %sA. Raise the bridge's "
                "charging amps maximum (charging_amps_max) to use the full current",
                amps_entity, entity_max, configured_max_amps, entity_max,
            )
    if (
        allow_stale_entity_max_override
        and configured_max_amps is not None
        and configured_max_amps > entity_max
    ):
        effective_max = configured_max_amps
        _LOGGER.debug(
            "BLE amps using configured max %dA over entity max %dA",
            configured_max_amps,
            entity_max,
        )
    capped_amps = max(entity_min, min(effective_max, int(amps)))
    if capped_amps != amps:
        _LOGGER.debug(f"BLE amps capped from {amps}A to {capped_amps}A (entity range: {entity_min}-{entity_max})")
    if not _tesla_ble_effect_bound_allows_submission("rate", capped_amps):
        _LOGGER.warning(
            "BLE amps target changed outside its persisted journal bound; "
            "refusing the write for %s",
            amps_entity,
        )
        return False

    charge_binding_holder: list = []
    command_dispatched = False
    _tesla_ble_mark_mutation_prewrite()
    try:
        if _tesla_ble_bridge_current_satisfied(hass, ble_prefix, amps_entity, capped_amps):
            return True
        if await _tesla_ble_native_current_satisfied(
            hass,
            params,
            amps_entity,
            capped_amps,
            expected_identity,
            authorize,
        ):
            return True
        if not await _tesla_ble_prepare_mutation(
            hass,
            ble_prefix,
            amps_entity,
            allow_backoff=allow_backoff,
            authorize=authorize,
            wake_first=False,
            expected_identity=expected_identity,
            charge_binding_holder=charge_binding_holder,
            stock_token=stock_token,
        ):
            return False
        if not await _tesla_ble_scope_current(
            hass, amps_entity, expected_identity, authorize, stock_token
        ):
            return False
        if not await prepare_ev_submission(hass, amps_entity, operation="rate", amps=capped_amps):
            return False
        if not await _tesla_ble_scope_current(
            hass, amps_entity, expected_identity, authorize, stock_token
        ):
            return False
        charge_binding = (
            None
            if not charge_binding_holder or charge_binding_holder[0] is None
            else _tesla_ble_charge_data_binding(
                hass,
                ble_prefix,
                amps_entity,
                previous=charge_binding_holder[0],
            )
        )
        if charge_binding is None:
            return False
        if not _tesla_ble_effect_bound_allows_submission("rate", capped_amps):
            return False
        before_limit = hass.states.get(f"sensor.{ble_prefix}_current_limit")
        try:
            rate_before = float(before_limit.state) if before_limit is not None else None
        except (TypeError, ValueError):
            rate_before = None
        command_started_at = datetime.now(dt_timezone.utc)
        confirmation_deadline = (asyncio.get_running_loop().time()
                                 + _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS)
        command_dispatched = True
        _tesla_ble_mark_mutation_submitted()
        stock_submission_token = _tesla_ble_stock_submission_scope.set(
            (amps_entity, stock_token)
        )
        try:
            await _tesla_call_service(
                hass,
                "number",
                "set_value",
                {"entity_id": amps_entity, "value": capped_amps},
                blocking=True,
            )
        finally:
            _tesla_ble_stock_submission_scope.reset(stock_submission_token)
        confirmed = await _wait_for_ble_command_readback(
            hass,
            amps_entity,
            float(capped_amps),
            command_started_at,
            charge_binding=charge_binding,
            charge_binding_target=amps_entity,
            charge_binding_prefix=ble_prefix,
            authorize=authorize,
            expected_identity=expected_identity,
            stock_token=stock_token,
            confirmation_deadline=confirmation_deadline,
            rate_before=rate_before,
            # The controller keeps the rate the car actually applied, so an
            # unmet target is resent rather than assumed.
            on_clamped=(None if params is None else lambda value: params.__setitem__(
                "_tesla_ble_applied_amps", int(round(value)))),
        )
        return True if confirmed else None
    except Exception as e:
        if getattr(e, "site_import_admission_denied", False):
            raise
        if getattr(e, "tesla_stock_producer_changed_before_handoff", False):
            command_dispatched = False
            return False
        fallback_amps = None
        # Only Home Assistant's structured number validation proves that the
        # first service call was rejected before the provider saw it.  A
        # range-looking RuntimeError may be raised after handoff and must stay
        # unknown; retrying it could duplicate a mutation.
        if _tesla_native_verified_range_rejection(
            e,
            "rate",
            amps_entity,
            {"entity_id": amps_entity, "value": capped_amps},
        ):
            _tesla_submission_mark_prewrite_rejection()
            command_dispatched = False
            fallback_amps = _tesla_entity_max_fallback_amps(
                capped_amps,
                entity_min,
                entity_max,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
            )
        if fallback_amps is not None and _tesla_ble_bridge_current_satisfied(
            hass, ble_prefix, amps_entity, fallback_amps
        ):
            # The first request was rejected before the provider saw it, and
            # the car already reports the range limit. Writing that unchanged
            # value could never be read back and would leave an unknown rate
            # command blocking every later start.
            _LOGGER.info(
                "Tesla BLE %s is already at its %dA range limit; requested %dA "
                "was not sent",
                ble_prefix, fallback_amps, capped_amps,
            )
            return True
        if fallback_amps is not None:
            try:
                _tesla_ble_mark_mutation_prewrite()
                if not await prepare_ev_submission(hass, amps_entity, operation="rate", amps=fallback_amps):
                    return False
                if not await _tesla_ble_scope_current(
                    hass, amps_entity, expected_identity, authorize, stock_token
                ):
                    return False
                charge_binding = (
                    None
                    if not charge_binding_holder or charge_binding_holder[0] is None
                    else _tesla_ble_charge_data_binding(
                        hass,
                        ble_prefix,
                        amps_entity,
                        previous=charge_binding_holder[0],
                    )
                )
                if charge_binding is None:
                    return None
                if not _tesla_ble_effect_bound_allows_submission("rate", fallback_amps):
                    return False
                _tesla_ble_mark_mutation_submitted()
                stock_submission_token = _tesla_ble_stock_submission_scope.set(
                    (amps_entity, stock_token)
                )
                try:
                    await _tesla_call_service(
                        hass,
                        "number",
                        "set_value",
                        {"entity_id": amps_entity, "value": fallback_amps},
                        blocking=True,
                    )
                finally:
                    _tesla_ble_stock_submission_scope.reset(stock_submission_token)
                _LOGGER.info(
                    "Set EV charging amps to %dA via Tesla BLE after entity range fallback: %s",
                    fallback_amps,
                    amps_entity,
                )
                if not await _wait_for_ble_command_readback(
                    hass,
                    amps_entity,
                    float(fallback_amps),
                    command_started_at,
                    charge_binding=charge_binding,
                    charge_binding_target=amps_entity,
                    charge_binding_prefix=ble_prefix,
                    authorize=authorize,
                    expected_identity=expected_identity,
                    stock_token=stock_token,
                    confirmation_deadline=confirmation_deadline,
                ):
                    return None
                if params is not None:
                    params["max_charge_amps"] = fallback_amps
                    params["_tesla_entity_range_fallback_amps"] = fallback_amps
                return True
            except Exception as fallback_error:
                if getattr(fallback_error, "site_import_admission_denied", False):
                    raise
                if _tesla_native_verified_range_rejection(
                    fallback_error,
                    "rate",
                    amps_entity,
                    {"entity_id": amps_entity, "value": fallback_amps},
                ):
                    # The fallback was also rejected by HA before provider
                    # handoff.  The first structured rejection already
                    # retired its handoff; retire this distinct retry too.
                    _tesla_submission_mark_prewrite_rejection()
                    command_dispatched = False
                _LOGGER.error(
                    "Failed Tesla BLE entity range fallback to %dA: %s",
                    fallback_amps,
                    fallback_error,
                )
        _LOGGER.error(f"Failed to set EV charging amps via BLE: {e}")
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


_TESLA_BLE_LIVE_POLL_SECONDS = 120


def _tesla_ble_bridge_current_satisfied(
    hass: HomeAssistant,
    ble_prefix: str,
    amps_entity: str,
    target_amps: int,
) -> bool:
    """Skip a BLE current write the car already reports.

    ESPHome suppresses an unchanged value, so re-writing the car's current
    limit can never be read back and would leave an unknown command that
    blocks charging. When the bridge is polling the car (its last-update
    sample is recent) and the car-reported limit already equals the target,
    the write would change nothing: report success without sending it.
    """
    if not _tesla_ble_radio_available(hass, ble_prefix, report=False):
        return False
    limit = hass.states.get(f"sensor.{ble_prefix}_current_limit")
    number = hass.states.get(amps_entity)
    poll = hass.states.get(_TESLA_BLE_SENSOR_LAST_UPDATE.format(prefix=ble_prefix))
    if limit is None or number is None or poll is None:
        return False
    try:
        if any(not math.isfinite(float(item.state)) or abs(float(item.state) - target_amps) >= 0.1
               for item in (limit, number)):
            return False
    except (TypeError, ValueError):
        return False
    if str(poll.state).strip().lower() in ("", "unknown", "unavailable"):
        return False
    polled_at = getattr(poll, "last_updated", None)
    if not isinstance(polled_at, datetime):
        return False
    if polled_at.tzinfo is None:
        polled_at = polled_at.replace(tzinfo=dt_timezone.utc)
    age = (datetime.now(dt_timezone.utc) - polled_at).total_seconds()
    if not 0 <= age <= _TESLA_BLE_LIVE_POLL_SECONDS:
        return False
    _LOGGER.debug(
        "Tesla BLE %s already reports %sA; the current write was not sent",
        ble_prefix, target_amps,
    )
    return True


async def _tesla_ble_native_current_satisfied(
    hass: HomeAssistant,
    params: Optional[dict[str, Any]],
    ble_entity: str,
    target_amps: int,
    expected_ble_identity: tuple[tuple[Any, ...], ...] | None,
    authorize: Optional[Callable[[], Any]],
) -> bool:
    """Skip a BLE current write when a fresh native report already matches.

    This is deliberately a cached observation fence.  It is evaluated before
    BLE preparation so a satisfied native current never wakes the vehicle or
    dispatches an ESPHome service.  The native anchor and BLE target are both
    rechecked after site admission, because the admission await can replace a
    provider binding or revoke the request.
    """
    if not isinstance(params, Mapping):
        return False
    # A successful BLE Start has no native command anchor.  The journal may
    # nevertheless have pinned an exact native producer while resolving the
    # BOTH-provider fallback; that marker is observation-only and must never
    # be promoted into the native command route.
    observation_target = params.get("_tesla_ble_native_observation_target")
    anchor = params.get("_tesla_command_entity_id")
    vehicle = str(
        params.get("vehicle_vin") or params.get("vehicle_id") or ""
    ).strip().upper()
    if ((not anchor and not isinstance(observation_target, Mapping))
            or not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vehicle)):
        return False
    binding = None
    if isinstance(observation_target, Mapping):
        target_entity = observation_target.get("entity_id")
        target_identity = observation_target.get("identity")
        if (not isinstance(target_entity, str)
                or not isinstance(target_identity, Mapping)):
            return False
        anchor = target_entity
        binding = _tesla_native_binding(hass, target_entity, vehicle)
        if (binding is None
                or _tesla_native_binding_identity(binding) != dict(target_identity)):
            return False
    elif anchor:
        binding = _tesla_native_anchor_binding(hass, params)
    if binding is None:
        return False
    if not await _tesla_ble_scope_current(
        hass, ble_entity, expected_ble_identity, authorize
    ):
        return False

    try:
        from ..tesla_ev_observation import get_tesla_vehicle_observation

        observation = get_tesla_vehicle_observation(
            hass,
            vehicle,
            preferred_entity_id=str(anchor),
        )
    except Exception as err:
        _LOGGER.debug(
            "Tesla native current satisfaction check unavailable for %s: %s",
            vehicle,
            err,
        )
        return False
    if not _tesla_native_current_observation_matches(
        observation, binding, vehicle, target_amps
    ):
        return False

    if not await validate_ev_submission(
        hass, str(anchor), operation="rate", amps=target_amps
    ):
        return False
    if (
        not await _tesla_ble_scope_current(
            hass, ble_entity, expected_ble_identity, authorize
        )
        or _tesla_native_binding(hass, str(anchor), vehicle) != binding
    ):
        return False
    try:
        observation = get_tesla_vehicle_observation(
            hass,
            vehicle,
            preferred_entity_id=str(anchor),
        )
    except Exception:
        return False
    if not _tesla_native_current_observation_matches(
        observation, binding, vehicle, target_amps
    ):
        return False

    # The BLE journal wrapper maps this explicit marker to ``not_sent`` while
    # preserving the successful action result and exact observed values.
    params["_tesla_ble_native_satisfied"] = {
        "vin": vehicle,
        "requested_current": observation.requested_current,
        "target_current": target_amps,
        "source_charge_timestamp": observation.source_charge_timestamp,
        "producer_identity": observation.producer_identity,
    }
    _LOGGER.info(
        "Tesla BLE current already satisfied by fresh native report for %s: "
        "requested=%.1fA target=%dA; BLE write skipped",
        vehicle,
        observation.requested_current,
        target_amps,
    )
    return True


def _tesla_native_current_observation_matches(
    observation: Any,
    binding: Any,
    vehicle: str,
    target_amps: int,
) -> bool:
    """Verify one cached native report still belongs to the pinned binding."""
    if observation is None:
        return False
    identity = _tesla_native_binding_identity(binding)
    requested = getattr(observation, "requested_current", None)
    try:
        requested_value = float(requested)
        source_timestamp = float(
            getattr(observation, "source_charge_timestamp", float("nan"))
        )
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        isinstance(requested, bool)
        or not math.isfinite(requested_value)
        or not math.isfinite(source_timestamp)
        or source_timestamp > time.time() + 5
        or time.time() - source_timestamp > 90
        or requested_value != float(target_amps)
    ):
        return False
    expected_producer = ":".join(
        (
            str(identity.get("platform")),
            str(identity.get("config_entry_id")),
            str(identity.get("device_id")),
            vehicle,
        )
    ) if identity is not None else None
    return (
        str(getattr(observation, "vin", "")).strip().upper() == vehicle
        and identity is not None
        and getattr(observation, "domain", None) == identity.get("platform")
        and str(getattr(observation, "config_entry_id", ""))
        == identity.get("config_entry_id")
        and str(getattr(observation, "device_id", "")) == identity.get("device_id")
        and getattr(observation, "producer_identity", None) == expected_producer
    )


# =============================================================================
# Teslemetry Bluetooth helpers (native HA integration: tesla_bluetooth)
# =============================================================================


def _resolve_teslemetry_bt_prefix(hass: HomeAssistant) -> str | None:
    """Auto-detect Teslemetry Bluetooth entity prefix (VIN).

    Scans for sensor.*_charging_state entities where the prefix is a 17-char
    alphanumeric VIN (distinguishes from ESPHome BLE which contains 'ble').
    """
    import re
    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if match:
            candidate = match.group(1)
            if len(candidate) == 17 and candidate.isalnum():
                charge_switch = f"switch.{candidate}_charge"
                if hass.states.get(charge_switch) is not None and _legacy_teslemetry_bt_identity(
                    hass, candidate
                ):
                    return candidate
    return None


def _legacy_teslemetry_bt_identity(hass: HomeAssistant, prefix: str) -> bool:
    """Require registry identity for the legacy tesla_bluetooth entities."""
    registry = er.async_get(hass)
    try:
        switch_registration = registry.async_get(
            TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=prefix)
        )
        sensor_registration = registry.async_get(
            TESLEMETRY_BT_SENSOR_CHARGING_STATE.format(prefix=prefix)
        )
    except Exception:
        switch_registration = sensor_registration = None
    if switch_registration is None:
        return False
    registrations = [switch_registration]
    if sensor_registration is not None:
        registrations.append(sensor_registration)

    # A VIN-shaped Fleet entity can expose the same state/switch names.  The
    # registry platform and entry/device binding are the source of truth for
    # distinguishing that stale provider from the legacy Bluetooth producer.
    if any(getattr(item, "platform", None) != "tesla_bluetooth" for item in registrations):
        return False
    entry_ids = {
        str(getattr(item, "config_entry_id", ""))
        for item in registrations
        if getattr(item, "config_entry_id", None)
    }
    if len(entry_ids) != 1:
        return False
    device_ids = {
        str(getattr(item, "device_id", ""))
        for item in registrations
        if getattr(item, "device_id", None)
    }
    return len(device_ids) <= 1


def _resolve_teslemetry_bt_prefix_for_vehicle(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_id: str | None,
) -> str | None:
    """Resolve the requested car before choosing a local command producer.

    Discovery order is a display default, not vehicle identity. In particular,
    an unresolved ESPHome alias must never fall through to another car's BT
    integration. An anonymous legacy request is safe only with one BT car.
    """
    config = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    if vehicle_id:
        try:
            canonical = canonical_tesla_vehicle_id(config, str(vehicle_id))
        except (TypeError, ValueError):
            return None
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", canonical.upper()):
            return None
        prefix = canonical.lower()
        return prefix if hass.states.get(
            TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=prefix)
        ) is not None and _legacy_teslemetry_bt_identity(hass, prefix) else None
    candidates = {
        match.group(1) for state in hass.states.async_all()
        if (match := re.fullmatch(r"sensor\.([a-hj-npr-z0-9]{17})_charging_state", state.entity_id))
        and hass.states.get(TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=match.group(1))) is not None
        and _legacy_teslemetry_bt_identity(hass, match.group(1))
    }
    return next(iter(candidates)) if len(candidates) == 1 else None


def _is_teslemetry_bt_available(hass: HomeAssistant, tbt_prefix: str | None) -> bool:
    """Check if Teslemetry Bluetooth entities are available."""
    if not tbt_prefix:
        return False
    charge_entity = TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix)
    state = hass.states.get(charge_entity)
    return state is not None and str(getattr(state, "state", "")).lower() != "unavailable"


async def _start_ev_charging_teslemetry_bt(
    hass: HomeAssistant,
    tbt_prefix: str,
    *,
    authorize: Optional[Callable[[], Any]] = None,
) -> bool:
    """Start EV charging via Teslemetry Bluetooth."""
    entity_id = TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix)
    if not _is_teslemetry_bt_available(hass, tbt_prefix):
        _LOGGER.error(f"Teslemetry BT charge entity not found: {entity_id}")
        return False
    try:
        if not await _tesla_legacy_transport_authorized(authorize):
            return False
        if not await prepare_ev_submission(hass, entity_id, operation="start"):
            return False
        if not await _tesla_legacy_transport_authorized(authorize):
            return False
        await _tesla_call_service(
            hass,
            "switch", "turn_on",
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info(f"Started EV charging via Teslemetry BT: {entity_id}")
        return True
    except Exception as e:
        if getattr(e, "site_import_admission_denied", False):
            raise
        err_str = str(e).lower()
        if "complete" in err_str:
            _LOGGER.info(f"EV charging is complete (at target SOC) via Teslemetry BT — skipping start")
        else:
            _LOGGER.error(f"Failed to start EV charging via Teslemetry BT: {e}")
        return False


async def _stop_ev_charging_teslemetry_bt(
    hass: HomeAssistant,
    tbt_prefix: str,
    *,
    authorize: Optional[Callable[[], Any]] = None,
) -> bool:
    """Stop EV charging via Teslemetry Bluetooth."""
    entity_id = TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix)
    if not _is_teslemetry_bt_available(hass, tbt_prefix):
        _LOGGER.error(f"Teslemetry BT charge entity not found: {entity_id}")
        return False
    try:
        if not await _tesla_legacy_transport_authorized(authorize):
            return False
        await _tesla_call_service(
            hass,
            "switch", "turn_off",
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info(f"Stopped EV charging via Teslemetry BT: {entity_id}")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to stop EV charging via Teslemetry BT: {e}")
        return False


async def _set_ev_charging_amps_teslemetry_bt(
    hass: HomeAssistant,
    tbt_prefix: str,
    amps: int,
    *,
    allow_stale_entity_max_override: bool = False,
    configured_max_amps: Optional[int] = None,
    params: Optional[dict] = None,
    authorize: Optional[Callable[[], Any]] = None,
) -> bool:
    """Set EV charging amps via Teslemetry Bluetooth."""
    entity_id = TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=tbt_prefix)
    state = hass.states.get(entity_id)
    if state is None:
        _LOGGER.error(f"Teslemetry BT charge amps entity not found: {entity_id}")
        return False
    min_val = (
        _tesla_charge_current_positive_floor(hass, entity_id)
        or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    )
    max_val = _coerce_positive_int(state.attributes.get("max"), 32) or 32
    effective_max = max_val
    if (
        allow_stale_entity_max_override
        and configured_max_amps is not None
        and configured_max_amps > max_val
    ):
        effective_max = configured_max_amps
        _LOGGER.debug(
            "Teslemetry BT amps using configured max %dA over entity max %dA",
            configured_max_amps,
            max_val,
        )
    capped = max(min_val, min(effective_max, int(amps)))
    if capped != amps:
        _LOGGER.debug(f"Teslemetry BT amps capped from {amps}A to {capped}A (range: {min_val}-{max_val})")
    try:
        if not await _tesla_legacy_transport_authorized(authorize):
            return False
        if not await prepare_ev_submission(hass, entity_id, operation="rate", amps=capped):
            return False
        if not await _tesla_legacy_transport_authorized(authorize):
            return False
        await _tesla_call_service(
            hass,
            "number", "set_value",
            {"entity_id": entity_id, "value": capped},
            blocking=True,
        )
        if params is not None:
            params.pop("_tesla_entity_range_fallback_amps", None)
            if configured_max_amps is not None:
                params["max_charge_amps"] = configured_max_amps
        _LOGGER.info(f"Set EV charging amps to {capped}A via Teslemetry BT: {entity_id}")
        return True
    except Exception as e:
        if getattr(e, "site_import_admission_denied", False):
            raise
        fallback_amps = None
        # Text such as "outside valid range" is not a safe prewrite proof.
        # Only HA's structured number validation may authorize the bounded
        # lower-value retry.
        if _tesla_native_verified_range_rejection(
            e,
            "rate",
            entity_id,
            {"entity_id": entity_id, "value": capped},
        ):
            _tesla_submission_mark_prewrite_rejection()
            fallback_amps = _tesla_entity_max_fallback_amps(
                capped,
                min_val,
                max_val,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
            )
        if fallback_amps is not None:
            try:
                if not await prepare_ev_submission(hass, entity_id, operation="rate", amps=fallback_amps):
                    return False
                if not await _tesla_legacy_transport_authorized(authorize):
                    return False
                await _tesla_call_service(
                    hass,
                    "number",
                    "set_value",
                    {"entity_id": entity_id, "value": fallback_amps},
                    blocking=True,
                )
                _LOGGER.info(
                    "Set EV charging amps to %dA via Teslemetry BT after entity range fallback: %s",
                    fallback_amps,
                    entity_id,
                )
                if params is not None:
                    params["max_charge_amps"] = fallback_amps
                    params["_tesla_entity_range_fallback_amps"] = fallback_amps
                return True
            except Exception as fallback_error:
                if getattr(fallback_error, "site_import_admission_denied", False):
                    raise
                if _tesla_native_verified_range_rejection(
                    fallback_error,
                    "rate",
                    entity_id,
                    {"entity_id": entity_id, "value": fallback_amps},
                ):
                    _tesla_submission_mark_prewrite_rejection()
                _LOGGER.error(
                    "Failed Teslemetry BT entity range fallback to %dA: %s",
                    fallback_amps,
                    fallback_error,
                )
        _LOGGER.error(f"Failed to set EV charging amps via Teslemetry BT: {e}")
        return False


async def _get_sigenergy_controller(config_entry: ConfigEntry) -> Optional["SigenergyController"]:
    """Get a Sigenergy controller for Modbus operations.

    Returns:
        SigenergyController instance or None if not configured
    """
    from ..const import (
        CONF_SIGENERGY_MODBUS_HOST,
        CONF_SIGENERGY_MODBUS_PORT,
        CONF_SIGENERGY_MODBUS_SLAVE_ID,
        CONF_SIGENERGY_EXPORT_LIMIT_KW,
    )
    from ..inverters.sigenergy import SigenergyController

    # Check both data and options for Modbus settings
    modbus_host = config_entry.options.get(
        CONF_SIGENERGY_MODBUS_HOST,
        config_entry.data.get(CONF_SIGENERGY_MODBUS_HOST)
    )
    if not modbus_host:
        _LOGGER.warning("Sigenergy Modbus host not configured")
        return None

    modbus_port = config_entry.options.get(
        CONF_SIGENERGY_MODBUS_PORT,
        config_entry.data.get(CONF_SIGENERGY_MODBUS_PORT, 502)
    )
    modbus_slave_id = config_entry.options.get(
        CONF_SIGENERGY_MODBUS_SLAVE_ID,
        config_entry.data.get(CONF_SIGENERGY_MODBUS_SLAVE_ID, 1)
    )
    export_limit_kw = config_entry.data.get(CONF_SIGENERGY_EXPORT_LIMIT_KW)

    return SigenergyController(
        host=modbus_host,
        port=modbus_port,
        slave_id=modbus_slave_id,
        max_export_limit_kw=export_limit_kw,
    )


def _tesla_transport_authority(
    hass,
    entry,
    params,
    *,
    cleanup=False,
    operation=None,
    generation=None,
    ignore_recovery_gate=False,
):
    """Bind provider recovery to this request without extending its deadline."""
    import re
    from ..teslemetry_solar import ev_owner_snapshot
    from ..tesla_ev_recovery import current_vehicle_generation, recovery_control_allowed
    from ..tesla_ble_stop_recovery import ACTIVE_KEY
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    vehicle = params.get("vehicle_vin") or params.get("vehicle_id")
    captured_generation = (
        generation
        if type(generation) is int and generation >= 0
        else current_vehicle_generation(hass, entry, vehicle)
    )
    authority_operation = "stop" if cleanup else str(operation or "start")
    solar_start = authority_operation == "start" and (
        params.get("dynamic_mode") == "solar_surplus"
        or params.get("owner_mode") in ("solar_surplus", "smart_schedule_solar_surplus")
    )
    owners = ev_owner_snapshot(hass, entry, vehicle)
    def stop_holds():
        holds = (runtime or {}).get("ev_manual_stop_holds", {})
        return tuple(repr(holds.get(key)) for key in (vehicle, DEFAULT_VEHICLE_ID))
    original_holds = stop_holds()
    def pairing():
        config = {**entry.data, **entry.options}
        return tuple(config.get(key) for key in (
            CONF_EV_PROVIDER, CONF_TESLA_BLE_ENTITY_PREFIX, CONF_TESLA_BLE_VEHICLE_MAPPING))
    original_pairing = pairing()
    deadline = params.get("_boost_start_deadline")
    def current():
        sync_current = params.get("_target_sync_current")
        if sync_current is not None and (not callable(sync_current) or not sync_current()):
            return False
        active_recovery = runtime.get(ACTIVE_KEY) if isinstance(runtime, dict) else None
        if (isinstance(active_recovery, dict)
                and isinstance(active_recovery.get("vehicles"), (tuple, list, set, frozenset))
                and bool(active_recovery["vehicles"])
                and all(re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(item)) for item in active_recovery["vehicles"])
                and re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle or "")) is not None
                and str(vehicle) not in {str(item) for item in active_recovery["vehicles"]}):
            # Another car's bridge recovery is independent of this car.
            active_recovery = None
        if isinstance(active_recovery, dict):
            # Whole-entry recovery covers legacy aliases as well as physical
            # VINs. An already-created closure must respect it too, including
            # stock recovery's intentional bypass of the ordinary phase gate.
            if authority_operation != "stop":
                return False
            active_recovery["interrupted"] = True
        binding_ok = (
            not params.get("_quick_control_binding")
            or _tesla_quick_control_binding_current(hass, entry, params)
        )
        return (runtime is not None and hass.data.get(DOMAIN, {}).get(entry.entry_id) is runtime
                and not runtime.get("powerwall_local_dispatch_stopping")
                and binding_ok
                and pairing() == original_pairing
                and (not solar_start or _fresh_wall_connector_unplugged_at(hass, entry, vehicle) is None)
                and (
                    ignore_recovery_gate
                    or recovery_control_allowed(
                        hass, entry, vehicle, captured_generation, authority_operation
                    )
                )
                and (cleanup or (ev_owner_snapshot(hass, entry, vehicle) == owners
                    and stop_holds() == original_holds
                    and (deadline is None or (type(deadline) in (int, float)
                         and math.isfinite(deadline) and datetime.now(dt_timezone.utc).timestamp() < deadline)))))
    return current


async def _tesla_transport_route(hass, entry, params, operation):
    """Resolve inherited uncertainty before selecting another command writer."""
    import re
    from ..tesla_ev_recovery import (
        get_vehicle_route,
        pending_ble_attempt,
        recovery_sidecar_snapshot,
    )
    params.pop("_tesla_transport_recovery_pending", None)
    params.pop("_tesla_native_router_selected", None)
    params.pop("_tesla_native_command_entity_id", None)
    params.pop("_tesla_native_router_target", None)
    # A native Start can complete before dynamic ownership is claimed. Carry
    # its exact mutation-time anchor into the first Rate/Limit/Stop command so
    # route selection cannot fall back to BLE during that handoff window.
    vehicle = params.get("vehicle_vin") or params.get("vehicle_id")
    # A producer-proof recovery owns a read-only bridge session. Do not let
    # normal route discovery interrupt that session.
    from ..tesla_ble_stop_recovery import ACTIVE_KEY
    recovery_runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    active_recovery = recovery_runtime.get(ACTIVE_KEY) if isinstance(recovery_runtime, dict) else None
    # Recovery covers legacy aliases as well as VINs: only a real VIN outside
    # a VIN-only recovery scope is independent of it.
    if (isinstance(active_recovery, dict)
            and isinstance(active_recovery.get("vehicles"), (tuple, list, set, frozenset))
            and bool(active_recovery["vehicles"])
            and all(re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(item)) for item in active_recovery["vehicles"])
            and re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle or "")) is not None
            and str(vehicle) not in {str(item) for item in active_recovery["vehicles"]}):
        # Another car's bridge recovery: this car's commands neither wait for
        # it nor interrupt it (live 2026-12-01: the second car's commands
        # aborted every TESSY recovery).
        active_recovery = None
    if isinstance(active_recovery, dict):
        params["_tesla_transport_recovery_pending"] = True
        if operation == "stop":
            # Preserve the existing native Stop path. A Stop preempts the
            # recovery transaction; it must never unlock using older samples.
            active_recovery["interrupted"] = True
            return {"kind": "ha"}
        return {"kind": "blocked", "reason": "ble_stop_recovery_active"}
    route = get_vehicle_route(hass, entry, vehicle)
    rate_retry_current = params.get("_tesla_scheduled_rate_recovery_current")
    scheduled_retry = operation == "rate" and callable(rate_retry_current)
    # A live PowerSync session can change its lease snapshot without ending
    # (an in-place owner-mode update or a new session id for the same owner).
    # Rate/Limit then carry the unchanged producer onto the current lease
    # through the same exact-binding resume as Start; a Scheduled retry must
    # additionally still own its retry.
    resume_owned = operation in {"rate", "limit"} and (
        not scheduled_retry or rate_retry_current())
    if (operation == "start" or resume_owned) and route and route.get("reason") == "route_identity_changed":
        from ..tesla_ev_recovery import async_resume_completed_native_route

        authority = _tesla_transport_authority(
            hass, entry, params, operation=operation, ignore_recovery_gate=True)

        def can_resume():
            return authority() and (not scheduled_retry or rate_retry_current())

        if await async_resume_completed_native_route(hass, entry, vehicle, authorize=can_resume):
            route = get_vehicle_route(hass, entry, vehicle)
    if route and route.get("reason") == "route_identity_changed":
        # The pinned session ended with nobody owning the car (for example a
        # restart cleared ownership). Release the settled pin instead of
        # refusing every later command for this vehicle.
        from ..tesla_ev_recovery import (
            async_release_ended_native_route,
            async_release_stale_ble_route,
            async_release_stale_native_route,
        )

        release_authority = _tesla_transport_authority(
            hass, entry, params, operation=operation, ignore_recovery_gate=True)
        # A settled BLE or native pin from before a provider/prefix/mapping
        # change has the same dead-end: release it under the same
        # unresolved-history checks so the next command follows the current
        # pairing. A stale lease-scoped native pin also refuses the Stop's
        # journal admission, so a Stop may release that pin too.
        if operation == "stop":
            # Ticket 206: a stale BLE pin made the Stop fall back to a native
            # lookup that never finds the bridge switch, so no Stop was sent.
            released = (await async_release_stale_native_route(
                    hass, entry, vehicle, authorize=release_authority, operation="stop")
                or await async_release_stale_ble_route(
                    hass, entry, vehicle, authorize=release_authority))
        else:
            released = (await async_release_ended_native_route(
                    hass, entry, vehicle, authorize=release_authority)
                or await async_release_stale_ble_route(
                    hass, entry, vehicle, authorize=release_authority)
                or await async_release_stale_native_route(
                    hass, entry, vehicle, authorize=release_authority))
        if released:
            route = get_vehicle_route(hass, entry, vehicle)
    if (operation != "stop" and route and route.get("reason") == "native_recovery"):
        await _tesla_reconcile_native_history(hass, entry, params)
        route = get_vehicle_route(hass, entry, vehicle)
    if route is None and operation in {"rate", "limit", "stop"}:
        anchor = params.get("_tesla_command_entity_id")
        if anchor:
            if (
                _tesla_native_anchor_entity(hass, params, operation) is not None
                or _tesla_native_anchor_binding(hass, params) is not None
            ):
                return {"kind": "ha", "entity_id": anchor}
            # A mutation-time native anchor that no longer has its exact
            # provider/config/device/VIN binding must fail closed. Returning a
            # HA route without an entity prevents BLE/native discovery from
            # selecting a replacement vehicle entity.
            return {"kind": "ha"}
    pending = None
    if route and route.get("kind") == "blocked":
        pending = pending_ble_attempt(hass, entry, vehicle)
        # Stops remain available while older starts are being contained.
        if operation == "stop":
            return {"kind": "ha"}
    if operation != "stop":
        # A sidecar incident can outlive the projected legacy ledger (for
        # example after an older serializer removed that projection).  Select
        # only an exact single-VIN, still-held incident; the stock adapter
        # independently validates the enrolled ESPHome producer before doing
        # any reset.  Unenrolled test/legacy runtimes must never reach it.
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        sidecar_loaded = isinstance(runtime, dict) and runtime.get(
            "_tesla_ev_recovery_sidecar_loaded") is True
        snapshot = recovery_sidecar_snapshot(hass, entry) if sidecar_loaded else None
        incident_id = None
        if isinstance(snapshot, Mapping):
            incidents = snapshot.get("incidents", {})
            if isinstance(incidents, Mapping):
                for candidate_id, incident in incidents.items():
                    if not isinstance(incident, Mapping) or incident.get("phase") == "released":
                        continue
                    vehicles = incident.get("current_candidate_vehicles")
                    if isinstance(vehicles, (list, tuple, set, frozenset)) and {
                        str(item) for item in vehicles
                    } == {str(vehicle)}:
                        incident_id = str(candidate_id)
                        break

        recovery_candidate = pending is not None or incident_id is not None
        blocked_route = route if route and route.get("kind") == "blocked" else None
        if blocked_route is not None:
            # Preserve the existing controller retry marker even when this
            # runtime is not enrolled for the stock-reset adapter.
            params["_tesla_transport_recovery_pending"] = True
        if recovery_candidate:
            params["_tesla_transport_recovery_pending"] = True
            # One reset attempt belongs to one concrete command request.  A
            # successful reset still cannot reuse this request's captured
            # authority: its next retry must capture the new generation.
            if sidecar_loaded and not params.get("_tesla_stock_recovery_attempted"):
                intent_authority = _tesla_transport_authority(
                    hass, entry, params, operation=operation,
                    ignore_recovery_gate=True,
                )
                if intent_authority():
                    params["_tesla_stock_recovery_attempted"] = True
                    try:
                        from ..tesla_ev_stock_recovery import async_recover_vehicle_transport

                        recovered = await async_recover_vehicle_transport(
                            hass, entry, str(vehicle), incident_id=incident_id, automatic=True,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _LOGGER.exception("Tesla stock transport recovery remains pending")
                        recovered = False
                    # Re-read the durable route for diagnostics and to ensure
                    # the adapter did not leave a writable old route behind;
                    # this request remains deferred regardless of that result.
                    if recovered:
                        get_vehicle_route(hass, entry, vehicle)
            if blocked_route is not None:
                return blocked_route
            return {"kind": "blocked", "vehicle_id": str(vehicle),
                    "reason": "stock_recovery_pending"}
    return route


async def _run_ble_transport_command(
    hass,
    entry,
    params,
    prefix,
    operation,
    send,
    *,
    effect_bound: Mapping[str, Any] | None | object = _TESLA_BLE_EFFECT_BOUND_UNSET,
):
    """Journal a BLE attempt and contain its producer before another route."""
    from ..tesla_ev_recovery import (
        async_begin_attempt,
        async_finish_attempt,
        async_track_submission,
        current_vehicle_generation,
    )
    vehicle = params.get("vehicle_vin") or params.get("vehicle_id")
    if not vehicle:
        config = {**entry.data, **entry.options}
        configured = [item.strip() for item in str(config.get(
            CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)).split(",") if item.strip()]
        if len(configured) != 1:
            return False, False
        vehicle = canonical_tesla_vehicle_id(config, f"ble_{prefix}")
    effective_params = {**params, "vehicle_vin": vehicle}
    bind_vehicle(vehicle)
    generation = current_vehicle_generation(hass, entry, vehicle)
    entity = {
        "start": TESLA_BLE_SWITCH_CHARGER, "stop": TESLA_BLE_SWITCH_CHARGER,
        "rate": TESLA_BLE_NUMBER_CHARGING_AMPS,
        "limit": TESLA_BLE_NUMBER_CHARGING_LIMIT,
    }[operation].format(prefix=prefix)
    params.pop("_tesla_ble_native_satisfied", None)
    params.pop("_tesla_ble_native_observation_target", None)
    pinned_entity_identity = _tesla_legacy_entity_identity(hass, (entity,))
    pinned_radio_binding = _tesla_ble_radio_binding(hass, prefix)
    authority = _tesla_transport_authority(
        hass,
        entry,
        effective_params,
        cleanup=operation == "stop",
        operation=operation,
        generation=generation,
    )
    command_route = {"kind": "ble", "prefix": prefix}
    command_route.update(_tesla_cleanup_route_metadata(params))
    target = _tesla_ble_mutation_target(hass, entity, vehicle, operation)
    if isinstance(effect_bound, Mapping):
        # ``_pin`` preserves this diagnostic bound with the immutable BLE
        # route.  It is intentionally a range for Rate when the helper may
        # perform its proven entity-range retry.
        command_route["effect_bound"] = dict(effect_bound)
    elif effect_bound is not _TESLA_BLE_EFFECT_BOUND_UNSET:
        # An action that cannot establish a bounded target must not let a
        # later entity appearance turn this ticket into an unbounded write.
        return False, False
    if (
        effect_bound is not _TESLA_BLE_EFFECT_BOUND_UNSET
        and not _tesla_ble_effect_bound_is_valid(operation, effect_bound)
    ):
        return False, False
    if operation != "stop" and not _tesla_ble_radio_scope_current(
        hass,
        prefix,
        pinned_radio_binding,
        target_entity=entity,
    ):
        return False, False
    config = {**entry.data, **entry.options}
    if config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH:
        fallback_entity = await _get_tesla_ev_entity(
            hass, r"switch\..*(?<!dis)charge(?:_\d+)?$", vehicle,
            warn_on_missing=False)
        fallback_registration = er.async_get(hass).async_get(fallback_entity) if fallback_entity else None
        if (fallback_registration is not None
                and getattr(fallback_registration, "platform", None) in {"tesla_fleet", "teslemetry"}
                and not getattr(fallback_registration, "disabled_by", None)
                and all(isinstance(getattr(fallback_registration, field, None), str)
                        and getattr(fallback_registration, field) for field in (
                        "platform", "config_entry_id", "device_id", "unique_id"))):
            command_route["fallback"] = {"kind": "ha", "entity_id": fallback_entity}
            fallback_binding = _tesla_native_binding(hass, fallback_entity, vehicle)
            fallback_identity = _tesla_native_binding_identity(fallback_binding)
            if fallback_identity is not None:
                # This is observation-only metadata for the current BLE
                # attempt. It must never become the native command anchor or
                # change route ownership after a successful BLE Start.
                params["_tesla_ble_native_observation_target"] = {
                    "entity_id": fallback_entity,
                    "identity": fallback_identity,
                }
    try:
        ticket = await async_begin_attempt(
            hass, entry, vehicle, command_route, operation, entity,
            target=target, deadline=params.get("_boost_start_deadline"),
            allow_persist_refused_cleanup=(
                operation == "stop" and params.get("_ev_cleanup_only") is True
            ),
            cleanup_obligation_token=params.get("_quick_control_obligation_id"),
        )
    except Exception as err:
        if (
            operation == "stop"
            and params.get("_ev_cleanup_only") is True
            and _tesla_cleanup_persistence_refused(err, params)
        ):
            # Recovery deliberately returns this typed exception when the
            # existing cleanup scope is valid but the replacement journal
            # row could not be persisted.  Treat the exception as the
            # one-request cleanup ticket; no positive operation reaches this
            # branch.
            ticket = err
        else:
            raise
    # The native observation target is only an alternate read source for this
    # exact BLE attempt.  Carry the durable attempt ID before any provider
    # helper can inspect or use it, so a stale native report cannot satisfy a
    # different pending BLE attempt after reload/replacement.
    observation_target = params.get("_tesla_ble_native_observation_target")
    attempt_id = getattr(ticket, "attempt_id", None)
    if (
        isinstance(observation_target, Mapping)
        and isinstance(attempt_id, str)
        and attempt_id
    ):
        params["_tesla_ble_native_observation_target"] = {
            **observation_target,
            "attempt_id": attempt_id,
        }
    entity_identity_unchanged = (
        _tesla_legacy_entity_identity(hass, (entity,)) == pinned_entity_identity
    )
    _mark_boost_start_submitted(params, operation, ticket)
    if (
        _tesla_cleanup_persistence_marker(ticket)
        and (
            operation != "stop"
            or not _tesla_cleanup_persistence_refused(ticket, params)
        )
    ):
        return False, False
    if (
        operation == "stop"
        and params.get("_ev_cleanup_only") is True
        and _tesla_cleanup_persistence_refused(ticket, params)
    ):
        # Recovery has proved that this is an existing exact cleanup scope but
        # could not persist a second attempt.  One direct Stop is permitted;
        # its outcome remains unknown and no alternate provider may follow it.
        if not authority() or not entity_identity_unchanged:
            return False, False
        handoff = {"attempted": False, "handed_off": False}

        async def cleanup_guard():
            if not await _tesla_legacy_transport_authorized(authority):
                return False
            return _tesla_legacy_entity_identity(hass, (entity,)) == pinned_entity_identity

        tracker_token = _tesla_submission_tracker.set(
            _tesla_cleanup_submission_tracker(
                hass,
                entry,
                handoff,
                refusal=ticket,
                vehicle_id=str(vehicle),
                generation=generation,
            )
        )
        handoff_token = _tesla_submission_handoff.set(handoff)
        guard_token = _tesla_submission_guard.set(cleanup_guard)
        try:
            try:
                await send()
            except asyncio.CancelledError:
                if handoff["handed_off"]:
                    params["_tesla_cleanup_fallback_consumed"] = True
                raise
            except Exception:
                if handoff["handed_off"]:
                    params["_tesla_cleanup_fallback_consumed"] = True
                    return None, False
                return False, False
            if handoff["handed_off"]:
                params["_tesla_cleanup_fallback_consumed"] = True
                return None, False
            return False, False
        finally:
            _tesla_submission_handoff.reset(handoff_token)
            _tesla_submission_tracker.reset(tracker_token)
            _tesla_submission_guard.reset(guard_token)
    if ticket is None or not authority() or not entity_identity_unchanged:
        if ticket is not None:
            await async_finish_attempt(ticket, "not_sent")
        return False, False
    phase = {"phase": "unknown"}
    handoff = {"attempted": False, "handed_off": False}

    async def final_submission_guard():
        """Recheck authority and the exact legacy target after ticket save."""
        if not await _tesla_legacy_transport_authorized(authority):
            return False
        if _tesla_legacy_entity_identity(hass, (entity,)) != pinned_entity_identity:
            return False
        if operation != "stop" and not _tesla_ble_radio_scope_current(
            hass,
            prefix,
            pinned_radio_binding,
            target_entity=entity,
        ):
            return False
        if operation != "stop" and not _tesla_ble_stock_submission_scope_current(
            hass
        ):
            return False
        return True

    async def track_submission(submit):
        handoff["attempted"] = True
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not isinstance(runtime, dict):
            return await submit()
        return await async_track_submission(
            hass,
            entry,
            submit,
            generation,
            vehicle_id=vehicle,
            operation=operation,
            metadata={"route": command_route, "entity_id": entity},
        )

    effect_bound_token = _tesla_ble_effect_bound.set(
        _TESLA_BLE_EFFECT_BOUND_UNSET
        if effect_bound is _TESLA_BLE_EFFECT_BOUND_UNSET
        else dict(effect_bound)
    )
    phase_token = _tesla_ble_mutation_phase.set(phase)
    tracker_token = _tesla_submission_tracker.set(track_submission)
    handoff_token = _tesla_submission_handoff.set(handoff)
    guard_token = _tesla_submission_guard.set(final_submission_guard)
    try:
        try:
            result = await send()
        except asyncio.CancelledError:
            outcome = (
                "not_sent"
                if handoff["attempted"] and not handoff["handed_off"]
                else "not_sent"
                if phase["phase"] == "prewrite" and not handoff["handed_off"]
                else "sent_unknown"
            )
            await asyncio.shield(async_finish_attempt(ticket, outcome))
            raise
        except Exception as err:
            # Admission can reject before the helper reaches any HA service write.
            # Keep that known refusal out of the sent-unknown/quarantine path while
            # preserving propagation to the caller's fail-closed handling.
            outcome = (
                "sent_unknown"
                if handoff["handed_off"]
                else "not_sent"
                if (
                    getattr(err, "site_import_admission_denied", False)
                    or (handoff["attempted"] and not handoff["handed_off"])
                )
                else "sent_unknown"
            )
            await async_finish_attempt(ticket, outcome)
            if outcome == "not_sent":
                _unmark_boost_start_submitted(
                    params, operation,
                    str(err) if getattr(err, "site_import_admission_denied", False)
                    else "Start was refused before reaching the car")
            raise
        car_refusal = phase.get("car_refusal") if operation == "start" else None
        if isinstance(car_refusal, Mapping) and result is not True:
            # The bridge correlated an explicit car refusal with this exact
            # Start: the car did not apply it. Retire the attempt as rejected
            # so no unconfirmed-command hold is created.
            reason = f"car refused Start: {car_refusal.get('reason') or 'unspecified'}"
            await async_finish_attempt(ticket, "rejected")
            _unmark_boost_start_submitted(params, operation, reason)
            params["_tesla_ble_car_refusal"] = reason
            _tesla_ble_note_start_refusal(hass, prefix, reason)
            return False, False
        if result is False and handoff["handed_off"]:
            # A helper may return False after a prior service handoff (for
            # example, an unstructured range exception followed by a refused
            # retry).  The request is then ambiguous and cannot retire its
            # journal ticket as not_sent.  Continue through the ordinary
            # unknown-result path so its durable hold remains in effect.
            result = None
        no_write_satisfied = result is True and params.get(
            "_tesla_ble_native_satisfied"
        ) is not None
        await async_finish_attempt(
            ticket,
            "not_sent"
            if no_write_satisfied
            else "confirmed"
            if result is True
            else "not_sent"
            if result is False
            else "sent_unknown",
        )
        if result is False:
            _unmark_boost_start_submitted(
                params, operation, "Start was refused before reaching the car")
    finally:
        _tesla_submission_handoff.reset(handoff_token)
        _tesla_submission_tracker.reset(tracker_token)
        _tesla_submission_guard.reset(guard_token)
        _tesla_ble_mutation_phase.reset(phase_token)
        _tesla_ble_effect_bound.reset(effect_bound_token)
    if result is not None:
        return result, False
    params["_tesla_transport_recovery_pending"] = True
    # The durable attempt blocks new writes. Keep the bridge available for
    # readback and let a later request enter the verified recovery flow.
    return None, False


async def _run_teslemetry_bt_transport_command(
    hass,
    entry,
    params,
    prefix,
    operation,
    send,
):
    """Journal the legacy VIN-scoped Teslemetry-BT service path.

    This adapter has no producer-fence operation equivalent to ESPHome BLE;
    an unresolved result therefore remains a Teslemetry-BT hazard and cannot
    silently fall through to another writer.
    """
    from ..tesla_ev_recovery import (
        async_begin_attempt,
        async_finish_attempt,
        async_track_submission,
        current_vehicle_generation,
        RecoverySubmissionDenied,
    )

    vehicle = params.get("vehicle_vin") or params.get("vehicle_id")
    if not vehicle:
        return False, False
    entity = {
        "start": TESLEMETRY_BT_SWITCH_CHARGE,
        "stop": TESLEMETRY_BT_SWITCH_CHARGE,
        "rate": TESLEMETRY_BT_NUMBER_CHARGE_AMPS,
    }.get(operation)
    if entity is None:
        return False, False
    entity = entity.format(prefix=prefix)
    generation = current_vehicle_generation(hass, entry, vehicle)
    authority = _tesla_transport_authority(
        hass,
        entry,
        params,
        cleanup=operation == "stop",
        operation=operation,
        generation=generation,
    )
    pinned_identity = _tesla_legacy_entity_identity(hass, (entity,))
    # Some older HA installations expose the VIN-scoped number state before
    # its registry row is created.  The legacy helper still pins the complete
    # available identity and refuses a row appearing/rebinding during its
    # admission; retain that compatibility path until a durable target can be
    # formed instead of suppressing a safe no-op test/installation path.
    if (
        operation == "stop"
        and params.get("_ev_cleanup_only") is True
        and (pinned_identity is None or any(
            len(item) != 6 or item[1] is None for item in pinned_identity
        ))
    ):
        return False, False
    if pinned_identity is None or any(
        len(item) != 6 or item[1] is None for item in pinned_identity
    ):
        async def direct_submission_guard():
            if not await _tesla_legacy_transport_authorized(authority):
                return False
            return _tesla_legacy_entity_identity(hass, (entity,)) == pinned_identity

        guard_token = _tesla_submission_guard.set(direct_submission_guard)
        try:
            return await send(), False
        except RecoverySubmissionDenied:
            return False, False
        finally:
            _tesla_submission_guard.reset(guard_token)
    command_route = {"kind": "teslemetry_bt", "prefix": prefix}
    command_route.update(_tesla_cleanup_route_metadata(params))
    try:
        ticket = await async_begin_attempt(
            hass,
            entry,
            vehicle,
            command_route,
            operation,
            entity,
            deadline=params.get("_boost_start_deadline"),
            allow_persist_refused_cleanup=(
                operation == "stop" and params.get("_ev_cleanup_only") is True
            ),
            cleanup_obligation_token=params.get("_quick_control_obligation_id"),
        )
    except Exception as err:
        if (
            operation == "stop"
            and params.get("_ev_cleanup_only") is True
            and _tesla_cleanup_persistence_refused(err, params)
        ):
            ticket = err
        else:
            raise
    entity_identity_unchanged = (
        _tesla_legacy_entity_identity(hass, (entity,)) == pinned_identity
    )
    _mark_boost_start_submitted(params, operation, ticket)
    if (
        _tesla_cleanup_persistence_marker(ticket)
        and (
            operation != "stop"
            or not _tesla_cleanup_persistence_refused(ticket, params)
        )
    ):
        return False, False
    if (
        operation == "stop"
        and params.get("_ev_cleanup_only") is True
        and _tesla_cleanup_persistence_refused(ticket, params)
    ):
        if not authority() or not entity_identity_unchanged:
            return False, False
        handoff = {"attempted": False, "handed_off": False}

        async def cleanup_guard():
            if not await _tesla_legacy_transport_authorized(authority):
                return False
            return _tesla_legacy_entity_identity(hass, (entity,)) == pinned_identity

        tracker_token = _tesla_submission_tracker.set(
            _tesla_cleanup_submission_tracker(
                hass,
                entry,
                handoff,
                refusal=ticket,
                vehicle_id=str(vehicle),
                generation=generation,
            )
        )
        handoff_token = _tesla_submission_handoff.set(handoff)
        guard_token = _tesla_submission_guard.set(cleanup_guard)
        try:
            try:
                await send()
            except asyncio.CancelledError:
                if handoff["handed_off"]:
                    params["_tesla_cleanup_fallback_consumed"] = True
                raise
            except Exception:
                if handoff["handed_off"]:
                    params["_tesla_cleanup_fallback_consumed"] = True
                    return None, False
                return False, False
            if handoff["handed_off"]:
                params["_tesla_cleanup_fallback_consumed"] = True
                return None, False
            return False, False
        finally:
            _tesla_submission_handoff.reset(handoff_token)
            _tesla_submission_tracker.reset(tracker_token)
            _tesla_submission_guard.reset(guard_token)
    if ticket is None or not authority() or _tesla_legacy_entity_identity(hass, (entity,)) != pinned_identity:
        if ticket is not None:
            await async_finish_attempt(ticket, "not_sent")
        return False, False

    handoff = {"attempted": False, "handed_off": False}

    async def final_submission_guard():
        """Recheck authority and the exact legacy target after ticket save."""
        if not await _tesla_legacy_transport_authorized(authority):
            return False
        return _tesla_legacy_entity_identity(hass, (entity,)) == pinned_identity

    async def track_submission(submit):
        handoff["attempted"] = True
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not isinstance(runtime, dict):
            return await submit()
        return await async_track_submission(
            hass,
            entry,
            submit,
            generation,
            vehicle_id=vehicle,
            operation=operation,
            metadata={"route": {"kind": "teslemetry_bt", "prefix": prefix},
                      "entity_id": entity},
        )

    tracker_token = _tesla_submission_tracker.set(track_submission)
    handoff_token = _tesla_submission_handoff.set(handoff)
    guard_token = _tesla_submission_guard.set(final_submission_guard)
    try:
        try:
            result = await send()
        except asyncio.CancelledError:
            await asyncio.shield(async_finish_attempt(
                ticket, "sent_unknown" if handoff["handed_off"] else "not_sent"
            ))
            raise
        except Exception as err:
            outcome = (
                "sent_unknown"
                if handoff["handed_off"]
                else "not_sent"
                if (
                    getattr(err, "site_import_admission_denied", False)
                    or (handoff["attempted"] and not handoff["handed_off"])
                )
                else "sent_unknown"
            )
            await async_finish_attempt(ticket, outcome)
            raise
        if result is False and handoff["handed_off"]:
            # Preserve the normal unknown-result handling below, including
            # its recovery marker and provider policy.
            result = None
        await async_finish_attempt(
            ticket,
            "accepted_unconfirmed" if result is True
            else "not_sent" if result is False
            else "sent_unknown",
        )
        if result is None:
            params["_tesla_transport_recovery_pending"] = True
        return result, False
    finally:
        _tesla_submission_handoff.reset(handoff_token)
        _tesla_submission_tracker.reset(tracker_token)
        _tesla_submission_guard.reset(guard_token)


@dataclass(frozen=True, slots=True)
class _TeslaNativeMutationResult:
    """Outcome of one journaled native HA service mutation."""

    outcome: str
    error: BaseException | None = None
    retryable_range: bool = False


def _tesla_native_deadline_token(value: Any) -> Any:
    """Return a stable comparison value for the request's optional deadline."""
    if isinstance(value, datetime):
        try:
            return value.timestamp()
        except (OverflowError, OSError, TypeError, ValueError):
            return value
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    return value


def _tesla_native_binding(hass: HomeAssistant, entity_id: str, vehicle: Any):
    """Pin registry identity and the provider device's exact canonical VIN."""
    snapshot = _tesla_legacy_entity_identity(hass, (entity_id,))
    if not snapshot or len(snapshot) != 1 or len(snapshot[0]) != 6:
        return None
    identity = snapshot[0]
    if identity[5] is not None or identity[1] not in {"tesla_fleet", "teslemetry", "tessie"}:
        return None
    if any(not isinstance(value, str) or not value.strip() for value in identity[1:5]):
        return None
    canonical_vehicle = str(vehicle or "").strip().upper()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", canonical_vehicle):
        return None
    try:
        device = dr.async_get(hass).async_get(identity[3])
    except Exception:
        return None
    identifiers = getattr(device, "identifiers", ()) if device is not None else ()
    provider_vins = set()
    for identifier in identifiers or ():
        if not isinstance(identifier, (tuple, list)) or len(identifier) < 2:
            continue
        if str(identifier[0]) == identity[1]:
            provider_vins.add(str(identifier[1]).strip().upper())
    if provider_vins != {canonical_vehicle}:
        return None
    return snapshot, canonical_vehicle


def _tesla_native_binding_identity(binding: Any) -> dict[str, Any] | None:
    """Return the six-field registry identity from a native binding snapshot."""
    try:
        identity = binding[0][0]
        return {
            key: identity[index]
            for index, key in enumerate((
                "entity_id", "platform", "config_entry_id", "device_id",
                "unique_id", "disabled_by",
            ))
        }
    except (IndexError, KeyError, TypeError):
        return None


def _tesla_native_anchor_binding(
    hass: HomeAssistant,
    params: Mapping[str, Any],
):
    """Return a transient native anchor only while its exact identity holds."""
    anchor = params.get("_tesla_command_entity_id")
    vehicle = str(
        params.get("vehicle_vin") or params.get("vehicle_id") or ""
    ).strip().upper()
    if not anchor or not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vehicle):
        return None
    binding = _tesla_native_binding(hass, str(anchor), vehicle)
    expected = params.get("_tesla_native_command_identity")
    if not isinstance(expected, Mapping):
        return None
    expected_identity = {
        key: expected.get(key)
        for key in (
            "entity_id",
            "platform",
            "config_entry_id",
            "device_id",
            "unique_id",
            "disabled_by",
        )
    }
    if (
        binding is None
        or _tesla_native_binding_identity(binding) != expected_identity
    ):
        return None
    return binding


def _quick_control_identity_rows(value: Any) -> tuple[tuple[Any, ...], ...] | None:
    """Normalize JSON-restored registry identity rows for exact comparison."""
    if not isinstance(value, (list, tuple)):
        return None
    rows = []
    for row in value:
        if not isinstance(row, (list, tuple)):
            return None
        rows.append(tuple(row))
    return tuple(rows)


async def _tesla_release_dead_route_before_finite_obligation(
    hass: HomeAssistant,
    entry: ConfigEntry,
    params: Mapping[str, Any],
) -> bool:
    """Release a pin that can no longer match before a finite Start journals.

    Boost and finite (Quick) Starts persist their cleanup obligation before
    dispatch, and every settled-route release refuses while the vehicle has
    such an obligation. A pin left by a Tesla control-method change (or by a
    session that ended unowned) therefore stayed ``route_identity_changed``:
    the Start's own obligation fenced the release it needed, so it was
    withheld and nothing reached the car. Run the same releases as Start
    route resolution first, under their own guards. Sends nothing.
    """
    from ..tesla_ev_recovery import (
        async_release_ended_native_route,
        async_release_stale_ble_route,
        async_release_stale_native_route,
        get_vehicle_route,
    )

    vehicle = str(params.get("vehicle_vin") or params.get("vehicle_id") or "").strip()
    if not vehicle:
        return False
    route = get_vehicle_route(hass, entry, vehicle)
    if not isinstance(route, Mapping) or route.get("reason") != "route_identity_changed":
        return False
    # The finite binding is captured after this release; an older one must
    # not make the authority refuse it.
    request = {key: value for key, value in params.items() if key != "_quick_control_binding"}
    request["vehicle_vin"] = vehicle
    authority = _tesla_transport_authority(
        hass, entry, request, operation="start", ignore_recovery_gate=True)
    return bool(
        await async_release_ended_native_route(hass, entry, vehicle, authorize=authority)
        or await async_release_stale_ble_route(hass, entry, vehicle, authorize=authority)
        or await async_release_stale_native_route(hass, entry, vehicle, authorize=authority)
    )


async def _tesla_quick_control_binding(
    hass: HomeAssistant,
    entry: ConfigEntry,
    params: Mapping[str, Any],
    vehicle_id: str,
) -> dict[str, Any]:
    """Capture immutable provider/pairing bindings before finite dispatch."""
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    provider = config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)
    binding: dict[str, Any] = {
        "vehicle_id": str(vehicle_id or "").strip().upper(),
        "provider": provider,
        "ble_prefixes": tuple(resolve_ble_prefixes(hass, config)),
        "ble_mapping": config.get(CONF_TESLA_BLE_VEHICLE_MAPPING),
    }

    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, entry, vehicle_id)
    if ble_prefix:
        binding["ble_prefix"] = ble_prefix
        binding["ble_entities"] = _tesla_legacy_entity_identity(
            hass,
            tuple(
                template.format(prefix=ble_prefix)
                for template in (
                    TESLA_BLE_SWITCH_CHARGER,
                    TESLA_BLE_NUMBER_CHARGING_AMPS,
                    TESLA_BLE_NUMBER_CHARGING_LIMIT,
                )
            ),
        )

    tbt_prefix = _resolve_teslemetry_bt_prefix_for_vehicle(
        hass, entry, vehicle_id
    )
    if tbt_prefix:
        binding["teslemetry_bt_prefix"] = tbt_prefix
        binding["teslemetry_bt_entities"] = _tesla_legacy_entity_identity(
            hass,
            (
                TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix),
                TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=tbt_prefix),
            ),
        )

    if provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        native_entity = await _tesla_ha_command_entity(
            hass,
            entry,
            {**params, "vehicle_vin": vehicle_id},
            "start",
        )
        native_binding = (
            _tesla_native_binding_identity(
                _tesla_native_binding(hass, native_entity, vehicle_id)
            )
            if native_entity
            else None
        )
        if native_binding is not None or provider == EV_PROVIDER_FLEET_API:
            binding["native_entity"] = native_binding

    return binding


def _tesla_quick_control_binding_current(
    hass: HomeAssistant,
    entry: ConfigEntry,
    params: Mapping[str, Any],
) -> bool:
    """Reject a reload cleanup whose original producer/pairing was rebound."""
    expected = params.get("_quick_control_binding")
    if not isinstance(expected, Mapping):
        return False
    vehicle_id = str(
        params.get("vehicle_vin") or params.get("vehicle_id") or ""
    ).strip()
    if not vehicle_id:
        return False
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    if expected.get("vehicle_id") != vehicle_id.upper():
        return False
    if expected.get("provider") != config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API):
        return False
    if tuple(expected.get("ble_prefixes") or ()) != tuple(
        resolve_ble_prefixes(hass, config)
    ):
        return False
    if expected.get("ble_mapping") != config.get(CONF_TESLA_BLE_VEHICLE_MAPPING):
        return False

    expected_ble = expected.get("ble_prefix")
    if expected_ble is not None:
        if _resolve_ble_prefix_for_vehicle(hass, entry, vehicle_id) != expected_ble:
            return False
        expected_rows = _quick_control_identity_rows(expected.get("ble_entities"))
        current_rows = _tesla_legacy_entity_identity(
            hass,
            tuple(
                template.format(prefix=expected_ble)
                for template in (
                    TESLA_BLE_SWITCH_CHARGER,
                    TESLA_BLE_NUMBER_CHARGING_AMPS,
                    TESLA_BLE_NUMBER_CHARGING_LIMIT,
                )
            ),
        )
        if expected_rows is None or current_rows != expected_rows:
            return False

    expected_tbt = expected.get("teslemetry_bt_prefix")
    if expected_tbt is not None:
        if _resolve_teslemetry_bt_prefix_for_vehicle(hass, entry, vehicle_id) != expected_tbt:
            return False
        expected_rows = _quick_control_identity_rows(
            expected.get("teslemetry_bt_entities")
        )
        current_rows = _tesla_legacy_entity_identity(
            hass,
            (
                TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=expected_tbt),
                TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=expected_tbt),
            ),
        )
        if expected_rows is None or current_rows != expected_rows:
            return False

    if "native_entity" in expected:
        expected_native = expected.get("native_entity")
        if not isinstance(expected_native, Mapping):
            return False
        native_entity = expected_native.get("entity_id") if isinstance(expected_native, Mapping) else None
        current_binding = (
            _tesla_native_binding_identity(
                _tesla_native_binding(hass, native_entity, vehicle_id)
            )
            if native_entity
            else None
        )
        if current_binding != dict(expected_native):
            return False
    return True


def _tesla_quick_control_binding_refusal(hass, entry, params) -> str:
    """Explain failed admission without turning a missing selection into a rebind."""
    changed = "Tesla finite EV producer binding changed before dispatch"
    expected = params.get("_quick_control_binding")
    vehicle = str(params.get("vehicle_vin") or params.get("vehicle_id") or "").strip()
    if (
        not isinstance(expected, Mapping)
        or "native_entity" not in expected
        or expected.get("native_entity") is not None
    ):
        return changed
    # Keep every provider, pairing and other producer identity check. Only the
    # unavailable native selection is diagnosed separately from a real rebind.
    identity_only = {key: value for key, value in expected.items() if key != "native_entity"}
    if not _tesla_quick_control_binding_current(
        hass, entry, {**params, "_quick_control_binding": identity_only}
    ):
        return changed
    from ..tesla_ev_recovery import get_vehicle_route

    route = get_vehicle_route(hass, entry, vehicle)
    reason = route.get("reason") if isinstance(route, Mapping) else None
    if reason == "native_recovery":
        return "Tesla finite EV control held by unresolved native command outcomes; recovery required"
    if reason in {"ble_recovery", "transport_recovery"}:
        return "Tesla finite EV control held by unresolved transport outcomes; recovery required"
    if reason == "malformed_recovery":
        return "Tesla finite EV control held by invalid retained recovery history"
    if reason == "route_identity_changed":
        # The pre-journal release refused: an earlier command, Boost or timed
        # charge (or another owner) still holds the route.
        return ("Tesla finite EV route from a previous control method or session "
                "is still held until earlier commands, Boost or timed charging finish")
    return "Tesla finite EV native command entity unavailable or disabled before dispatch"


def _tesla_native_anchor_entity(
    hass: HomeAssistant,
    params: Mapping[str, Any],
    operation: str,
) -> str | None:
    """Resolve a mutation-time native anchor for a same-session command."""
    if operation not in {"rate", "limit", "stop"}:
        return None
    anchor = params.get("_tesla_command_entity_id")
    binding = _tesla_native_anchor_binding(hass, params)
    if binding is None:
        return None
    from ..teslemetry_bluetooth_commands import native_command_entity

    return native_command_entity(hass, anchor, operation)


async def _tesla_native_authority_current(authorize: Callable[[], Any]) -> bool:
    """Evaluate the request authority without allowing an awaitable to leak."""
    try:
        result = authorize()
        if inspect.isawaitable(result):
            result = await result
        return bool(result)
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


def _mark_tesla_native_unknown(params: Dict[str, Any], operation: str) -> None:
    """Keep callers on their recovery/cleanup path after an ambiguous write."""
    params["_tesla_transport_recovery_pending"] = True
    if operation == "start":
        params["_tesla_allow_plan_recovery"] = True


def _tesla_native_deadline_current(value: Any) -> bool:
    """Reject a native write once its original request deadline has elapsed."""
    if value is None:
        return True
    if isinstance(value, datetime):
        try:
            token = value.timestamp()
        except (OverflowError, OSError, TypeError, ValueError):
            return False
    elif type(value) in (int, float):
        if not math.isfinite(value):
            return False
        token = float(value)
    else:
        return False
    return datetime.now(dt_timezone.utc).timestamp() < token


def _tesla_native_service_shape(
    operation: str,
    entity_id: str,
    domain: str,
    service: str,
    service_data: Mapping[str, Any],
) -> bool:
    """Keep a journal ticket bound to exactly one documented HA mutation."""
    expected = {
        "start": ("switch", "turn_on"),
        "stop": ("switch", "turn_off"),
        "rate": ("number", "set_value"),
        "limit": ("number", "set_value"),
    }.get(operation)
    return (
        expected == (domain, service)
        and entity_id.startswith(f"{domain}.")
        and isinstance(service_data, Mapping)
        and service_data.get("entity_id") == entity_id
        and (
            operation in {"start", "stop"}
            or (
                type(service_data.get("value")) in (int, float)
                and math.isfinite(service_data["value"])
                and service_data["value"] >= 0
                and (operation != "limit" or service_data["value"] <= 100)
            )
        )
    )


def _tesla_native_verified_range_rejection(
    error: BaseException,
    operation: str,
    entity_id: str,
    service_data: Mapping[str, Any],
) -> bool:
    """Recognize only HA's structured prewrite number range validation."""
    if operation != "rate" or service_data.get("value") is None:
        return False
    try:
        from homeassistant.exceptions import ServiceValidationError
    except (ImportError, AttributeError):
        return False
    if not isinstance(error, ServiceValidationError):
        return False
    if (
        getattr(error, "translation_domain", None) != "number"
        or getattr(error, "translation_key", None) != "out_of_range"
    ):
        return False
    placeholders = getattr(error, "translation_placeholders", None)
    if not isinstance(placeholders, Mapping) or placeholders.get("entity_id") != entity_id:
        return False
    try:
        return float(placeholders.get("value")) == float(service_data["value"])
    except (TypeError, ValueError, OverflowError):
        return False


def _tesla_credit_refusal(error: BaseException) -> bool:
    """Whether a provider refused a command for lack of account credits."""
    cause, seen = error, set()
    while isinstance(cause, BaseException) and id(cause) not in seen:
        seen.add(id(cause))
        if _is_api_credit_error(str(cause)):
            return True
        cause = cause.__cause__
    return False


def _tesla_vehicle_offline(error: BaseException) -> bool:
    """Whether tesla-fleet-api reported the car offline (HTTP 408)."""
    cause, seen = error, set()
    while isinstance(cause, BaseException) and id(cause) not in seen:
        seen.add(id(cause))
        cls = type(cause)
        if (str(getattr(cls, "__module__", "")).startswith("tesla_fleet_api")
                and cls.__name__ == "VehicleOffline"):
            return True
        cause = cause.__cause__
    return False


async def _run_native_tesla_service_command(
    hass: HomeAssistant,
    entry: ConfigEntry,
    params: Dict[str, Any],
    operation: str,
    entity_id: str,
    domain: str,
    service: str,
    service_data: Mapping[str, Any],
    authorize: Callable[[], Any],
) -> _TeslaNativeMutationResult:
    """Journal one native Tesla service write and fence its request scope."""
    from ..tesla_ev_recovery import (
        async_begin_attempt,
        async_finish_attempt,
        async_track_submission,
        current_vehicle_generation,
        recovery_control_allowed,
    )

    vehicle = params.get("vehicle_vin") or params.get("vehicle_id")
    generation = current_vehicle_generation(hass, entry, vehicle)
    binding = _tesla_native_binding(hass, entity_id, vehicle)
    deadline = params.get("_boost_start_deadline")
    deadline_current = (
        operation == "stop" or _tesla_native_deadline_current(deadline)
    )
    if (
        not vehicle
        or binding is None
        or not _tesla_native_service_shape(
            operation, entity_id, domain, service, service_data
        )
        or not deadline_current
    ):
        return _TeslaNativeMutationResult("not_sent")
    command_data = dict(service_data)
    # This is the requested HA service value, not a qualified physical bound
    # or readback. Provider/vehicle conversions need their own qualification.
    command_request = (
        {"operation": operation, "value": command_data["value"],
         "unit": "A" if operation == "rate" else "%"}
        if operation in {"rate", "limit"} else None
    )
    deadline_token = _tesla_native_deadline_token(params.get("_boost_start_deadline"))
    pinned_vehicle = str(vehicle).strip().upper()
    ticket = None
    try:
        if not await _tesla_native_authority_current(authorize):
            return _TeslaNativeMutationResult("not_sent")
        if (
            operation != "stop"
            and not _tesla_native_deadline_current(params.get("_boost_start_deadline"))
        ):
            return _TeslaNativeMutationResult("not_sent")
        command_route = {"kind": "ha", "entity_id": entity_id}
        command_route.update(_tesla_cleanup_route_metadata(params))
        if command_request is not None:
            command_route["command_request"] = dict(command_request)
        try:
            ticket = await async_begin_attempt(
                hass,
                entry,
                pinned_vehicle,
                command_route,
                operation,
                entity_id,
                deadline=deadline,
                allow_persist_refused_cleanup=(
                    operation == "stop" and params.get("_ev_cleanup_only") is True
                ),
                cleanup_obligation_token=params.get("_quick_control_obligation_id"),
            )
        except Exception as err:
            if (
                operation == "stop"
                and params.get("_ev_cleanup_only") is True
                and _tesla_cleanup_persistence_refused(err, params)
            ):
                ticket = err
            else:
                raise
    except asyncio.CancelledError:
        raise
    except Exception as err:
        # The journal admission itself failed before a service write.
        return _TeslaNativeMutationResult("not_sent", err)

    _mark_boost_start_submitted(params, operation, ticket)
    if (
        _tesla_cleanup_persistence_marker(ticket)
        and (
            operation != "stop"
            or not _tesla_cleanup_persistence_refused(ticket, params)
        )
    ):
        return _TeslaNativeMutationResult("not_sent")

    try:
        authority_current = await _tesla_native_authority_current(authorize)
        current_vehicle = str(
            params.get("vehicle_vin") or params.get("vehicle_id") or ""
        ).strip().upper()
        scope_current = (
            ticket is not None
            and authority_current
            and recovery_control_allowed(
                hass,
                entry,
                pinned_vehicle,
                generation,
                "stop" if operation == "stop" else operation,
            )
            and current_vehicle == pinned_vehicle
            and _tesla_native_binding(hass, entity_id, pinned_vehicle) == binding
            and (
                operation == "stop"
                or (
                    _tesla_native_deadline_token(params.get("_boost_start_deadline"))
                    == deadline_token
                    and _tesla_native_deadline_current(params.get("_boost_start_deadline"))
                )
            )
        )
    except asyncio.CancelledError:
        if ticket is not None:
            try:
                await asyncio.shield(async_finish_attempt(ticket, "not_sent"))
            except BaseException:
                pass
        raise
    if not scope_current:
        if ticket is not None and not _tesla_cleanup_persistence_marker(ticket):
            await async_finish_attempt(ticket, "not_sent")
        return _TeslaNativeMutationResult("not_sent")

    # Keep the mutation-time registry binding available to the dynamic-session
    # handoff below. It prevents a provider device rebind between an accepted
    # Start and the later ownership claim from pinning the replacement entity.
    cleanup_persistence_refused = (
        operation == "stop"
        and params.get("_ev_cleanup_only") is True
        and _tesla_cleanup_persistence_refused(ticket, params)
    )

    if operation == "start":
        try:
            identity = binding[0][0]
            params["_tesla_native_command_identity"] = {
                key: identity[index]
                for index, key in enumerate((
                    "entity_id", "platform", "config_entry_id", "device_id",
                    "unique_id", "disabled_by",
                ))
            }
        except (IndexError, KeyError, TypeError):
            params.pop("_tesla_native_command_identity", None)

    if operation == "start":
        params["_tesla_command_entity_id"] = entity_id
    handoff = {"attempted": False, "handed_off": False}

    async def final_submission_guard():
        """Recheck authority, generation, deadline, and exact native binding."""
        if command_request is not None and command_data.get("value") != command_request["value"]:
            return False
        if not await _tesla_native_authority_current(authorize):
            return False
        current_vehicle = str(
            params.get("vehicle_vin") or params.get("vehicle_id") or ""
        ).strip().upper()
        if current_vehicle != pinned_vehicle:
            return False
        if not recovery_control_allowed(
            hass,
            entry,
            pinned_vehicle,
            generation,
            "stop" if operation == "stop" else operation,
        ):
            return False
        if _tesla_native_binding(hass, entity_id, pinned_vehicle) != binding:
            return False
        return (
            operation == "stop"
            or (
                _tesla_native_deadline_token(params.get("_boost_start_deadline"))
                == deadline_token
                and _tesla_native_deadline_current(params.get("_boost_start_deadline"))
            )
        )

    async def track_submission(submit):
        handoff["attempted"] = True
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not isinstance(runtime, dict):
            return await submit()
        return await async_track_submission(
            hass,
            entry,
            submit,
            generation,
            vehicle_id=pinned_vehicle,
            operation=operation,
            metadata={"route": {"kind": "ha", "entity_id": entity_id}},
        )

    if cleanup_persistence_refused:
        if not await final_submission_guard():
            return _TeslaNativeMutationResult("not_sent")
        handoff = {"attempted": False, "handed_off": False}
        tracker_token = _tesla_submission_tracker.set(
            _tesla_cleanup_submission_tracker(
                hass,
                entry,
                handoff,
                refusal=ticket,
                vehicle_id=pinned_vehicle,
                generation=generation,
            )
        )
        handoff_token = _tesla_submission_handoff.set(handoff)
        guard_token = _tesla_submission_guard.set(final_submission_guard)
        try:
            try:
                await _tesla_call_service(
                    hass,
                    domain,
                    service,
                    command_data,
                    blocking=True,
                )
            except asyncio.CancelledError:
                if handoff["handed_off"]:
                    params["_tesla_cleanup_fallback_consumed"] = True
                raise
            except Exception as err:
                if handoff["handed_off"]:
                    params["_tesla_cleanup_fallback_consumed"] = True
                    return _TeslaNativeMutationResult("sent_unknown", err)
                return _TeslaNativeMutationResult("not_sent", err)
            if handoff["handed_off"]:
                params["_tesla_cleanup_fallback_consumed"] = True
                return _TeslaNativeMutationResult("sent_unknown")
            return _TeslaNativeMutationResult("not_sent")
        finally:
            _tesla_submission_handoff.reset(handoff_token)
            _tesla_submission_tracker.reset(tracker_token)
            _tesla_submission_guard.reset(guard_token)

    tracker_token = _tesla_submission_tracker.set(track_submission)
    handoff_token = _tesla_submission_handoff.set(handoff)
    guard_token = _tesla_submission_guard.set(final_submission_guard)
    try:
        await _tesla_call_service(
            hass,
            domain,
            service,
            command_data,
            blocking=True,
        )
    except asyncio.CancelledError:
        if handoff["handed_off"]:
            _mark_tesla_native_unknown(params, operation)
        try:
            await asyncio.shield(async_finish_attempt(
                ticket,
                "sent_unknown" if handoff["handed_off"] else "not_sent",
            ))
        except BaseException:
            pass
        finally:
            _tesla_submission_handoff.reset(handoff_token)
            _tesla_submission_tracker.reset(tracker_token)
            _tesla_submission_guard.reset(guard_token)
        raise
    except Exception as err:
        _tesla_submission_handoff.reset(handoff_token)
        _tesla_submission_tracker.reset(tracker_token)
        _tesla_submission_guard.reset(guard_token)
        if handoff["attempted"] and not handoff["handed_off"]:
            try:
                await asyncio.shield(async_finish_attempt(ticket, "not_sent"))
            except BaseException:
                pass
            return _TeslaNativeMutationResult("not_sent", err)
        if getattr(err, "site_import_admission_denied", False):
            await asyncio.shield(async_finish_attempt(ticket, "not_sent"))
            return _TeslaNativeMutationResult("rejected", err)
        if _tesla_native_verified_range_rejection(
            err, operation, entity_id, command_data
        ):
            await asyncio.shield(async_finish_attempt(ticket, "not_sent"))
            return _TeslaNativeMutationResult("not_sent", err, retryable_range=True)
        if _tesla_vehicle_offline(err):
            # Tesla refused the command because the car is not connected, so
            # nothing reached it. Treating this as unknown held the car's
            # charging until Fleet data arrived (live 2026-11-30).
            await asyncio.shield(async_finish_attempt(ticket, "not_sent"))
            return _TeslaNativeMutationResult("not_sent", err)
        if _tesla_credit_refusal(err):
            # The provider (Teslemetry) refuses a command it has no account
            # credits for before forwarding it, so nothing reached the car.
            # Treating this as unknown retained a recovery hazard on the
            # owner's TESSY (live 2026-12-01). Cool down only that provider so
            # the free Fleet route for the same car stays usable.
            _mark_api_credits_exhausted(_tesla_credit_scope(hass, entity_id))
            await asyncio.shield(async_finish_attempt(ticket, "not_sent"))
            return _TeslaNativeMutationResult("not_sent", err)
        _mark_tesla_native_unknown(params, operation)
        await asyncio.shield(async_finish_attempt(ticket, "sent_unknown"))
        _record_tesla_manual_key_failure(params, err)
        return _TeslaNativeMutationResult("sent_unknown", err)
    else:
        _tesla_submission_handoff.reset(handoff_token)
        _tesla_submission_tracker.reset(tracker_token)
        _tesla_submission_guard.reset(guard_token)

    try:
        finished = await asyncio.shield(async_finish_attempt(ticket, "accepted_unconfirmed"))
    except asyncio.CancelledError:
        _mark_tesla_native_unknown(params, operation)
        raise
    except Exception as err:
        _mark_tesla_native_unknown(params, operation)
        return _TeslaNativeMutationResult("sent_unknown", err)
    if finished is False:
        _mark_tesla_native_unknown(params, operation)
        return _TeslaNativeMutationResult("sent_unknown")
    return _TeslaNativeMutationResult("accepted_unconfirmed")


async def _fresh_tesla_command_observation(
    hass, entry, vehicle, params, *, timeout=10, start_recovery_after=None
):
    """Make one exact-vehicle provider read only during command recovery."""
    from ..tesla_ev_observation import (
        async_read_independent_tesla_vehicle,
        async_read_tesla_vehicle,
        get_tesla_vehicle_observation,
        independent_tesla_source_binding,
    )
    from ..tesla_ev_recovery import get_vehicle_route

    # Non-identifying reason for a missing observation, so a withheld command
    # can log which freshness check refused it (ticket 410).
    failure: dict[str, Any] = {}
    if isinstance(params, dict):
        params["_tesla_observation_failure"] = failure

    def fail(reason, **details):
        if "reason" not in failure:
            failure.update(reason=reason, **details)
        return None

    config = {**entry.data, **entry.options}
    try:
        canonical = canonical_tesla_vehicle_id(config, str(vehicle or ""))
    except (TypeError, ValueError):
        return fail("invalid_vehicle")
    authority = _tesla_transport_authority(hass, entry, params)
    if not authority():
        return fail("not_authorized")
    original_deadline = params.get("_boost_start_deadline")
    deadline_token = _tesla_native_deadline_token(original_deadline)

    def preferred_source_entity():
        preferred = params.get("_tesla_command_entity_id")
        if preferred:
            return preferred
        route = get_vehicle_route(hass, entry, canonical)
        route_entity = route.get("entity_id") if isinstance(route, Mapping) else None
        if route_entity and _tesla_native_binding(hass, route_entity, canonical) is not None:
            # A reload loses transient action params. Recover the exact native
            # producer from its durable attempt instead of choosing another
            # account/provider that happens to expose the same VIN.
            return route_entity
        return None

    preferred_entity = preferred_source_entity()
    source_binding = independent_tesla_source_binding(
        hass, canonical, preferred_entity_id=preferred_entity,
    )

    def scope_current():
        try:
            return (
                authority()
                and _tesla_native_deadline_token(params.get("_boost_start_deadline")) == deadline_token
                and preferred_source_entity() == preferred_entity
                and (source_binding is None or independent_tesla_source_binding(
                    hass, canonical, preferred_entity_id=preferred_entity,
                ) == source_binding)
            )
        except Exception:
            return False

    def remaining_timeout():
        if type(original_deadline) in (int, float) and math.isfinite(original_deadline):
            return min(timeout, max(0.001, original_deadline-datetime.now(dt_timezone.utc).timestamp()))
        return timeout

    def independent_read_allowed():
        current_config = {**entry.data, **entry.options}
        return (scope_current()
                and source_binding is not None
                and source_binding.get("domain") in {"tesla_fleet", "teslemetry", "tessie"}
                and current_config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API) in (
                    EV_PROVIDER_BOTH, EV_PROVIDER_FLEET_API,
                ))

    if not scope_current():
        return fail("scope_changed", stage="before_read")
    tessie_start_after = (
        start_recovery_after
        if independent_read_allowed() and source_binding.get("domain") == "tessie"
        else None
    )

    def tessie_recovery_snapshot():
        # A controller can receive Tessie's report while the Wake call is
        # still in flight. Use the vehicle's timestamp from the exact source.
        cached = get_tesla_vehicle_observation(
            hass, canonical, preferred_entity_id=preferred_entity,
            updated_after=tessie_start_after,
        )
        if (
            cached is not None
            and cached.charger_actual_current is not None
            and cached.charger_power is not None
            and cached.source_charge_timestamp <= datetime.now(dt_timezone.utc).timestamp()
            and _tesla_observed_command_state(cached) is not None
            and independent_read_allowed()
        ):
            return cached
        return None

    if tessie_start_after is not None:
        cached = tessie_recovery_snapshot()
        if cached is not None:
            return cached
    observation = await async_read_tesla_vehicle(hass, canonical,
        preferred_entity_id=preferred_entity, timeout=remaining_timeout())
    if not scope_current():
        return fail("scope_changed", stage="ha_read")
    if observation is not None:
        failure["ha_read"] = _tesla_observation_summary(observation, tessie_start_after)
    if tessie_start_after is not None and (
        observation is None or not (
            tessie_start_after < observation.source_charge_timestamp
            <= datetime.now(dt_timezone.utc).timestamp()
        )
    ):
        observation = tessie_recovery_snapshot()
        if observation is None:
            latest = get_tesla_vehicle_observation(
                hass, canonical, preferred_entity_id=preferred_entity)
            if latest is not None:
                failure["cached"] = _tesla_observation_summary(latest, tessie_start_after)
    if observation is not None:
        return observation
    if not independent_read_allowed():
        return fail(
            "independent_read_not_allowed",
            domain=(source_binding or {}).get("domain"),
        )
    # A native coordinator refresh can retain its old vehicle document. This
    # explicit command-recovery read stays on the exact cloud source. Only
    # Teslemetry needs paid refresh; routine observations never poll here.
    independent_failure: dict[str, Any] = {}
    observation = await async_read_independent_tesla_vehicle(
        hass, canonical, preferred_entity_id=preferred_entity,
        timeout=remaining_timeout(), allow_paid_refresh=source_binding.get("domain") == "teslemetry",
        authorize=independent_read_allowed,
        tessie_start_recovery_after=tessie_start_after,
        failure=independent_failure,
    )
    if not independent_read_allowed():
        return fail("scope_changed", stage="independent_read")
    if observation is None:
        return fail(
            str(independent_failure.get("reason") or "independent_read_empty"),
            domain=source_binding.get("domain"),
            independent={k: v for k, v in independent_failure.items() if k != "reason"},
        )
    return observation


def _tesla_observation_summary(observation, cutoff=None):
    """Describe a rejected observation without identifiers or raw values."""
    summary = {
        "charge_state": str(getattr(observation, "charge_state", "") or "").strip().lower() or None,
        "has_actual_current": getattr(observation, "charger_actual_current", None) is not None,
        "has_power": getattr(observation, "charger_power", None) is not None,
        "observed": _tesla_observed_command_state(observation),
    }
    stamp = getattr(observation, "source_charge_timestamp", None)
    if type(stamp) in (int, float) and math.isfinite(stamp):
        summary["sample_age_seconds"] = round(
            datetime.now(dt_timezone.utc).timestamp() - stamp, 1)
        if type(cutoff) in (int, float) and math.isfinite(cutoff):
            summary["seconds_after_cutoff"] = round(stamp - cutoff, 1)
    return summary


def _tesla_observed_command_state(observation):
    """Separate physical charging, physical stop and missing evidence."""
    if observation is None:
        return None
    measured = [value for value in (
        observation.charger_actual_current, observation.charger_power) if value is not None]
    state = observation.charge_state.strip().lower()
    if state == "charging" and any(value > 0 for value in measured):
        return "charging"
    if state in {"stopped", "complete", "disconnected"} and measured and all(value == 0 for value in measured):
        return "stopped"
    return None


def _tessie_handoff_observation(hass, vehicle_id, command_entity, max_amps):
    """Read an already charging Tessie vehicle within the incoming plan limit."""
    from ..tesla_ev_observation import get_tesla_vehicle_observation

    observation = get_tesla_vehicle_observation(
        hass, vehicle_id, preferred_entity_id=command_entity,
    )
    if (
        observation is None
        or observation.domain != "tessie"
        or _tesla_observed_command_state(observation) != "charging"
        or observation.charger_actual_current is None
        or not 0 < observation.charger_actual_current <= max_amps
        or observation.requested_current is None
        or not 0 < observation.requested_current <= max_amps
    ):
        return None
    return observation


async def _run_modern_teslemetry_bluetooth(hass, entry, params, operation, value=None):
    """Use the separate command-only integration with native readback."""
    from ..teslemetry_bluetooth_commands import native_command_entity, resolve_command
    from ..tesla_ev_dispatch import async_dispatch_bluetooth_command, DispatchOutcome
    from ..tesla_ev_recovery import (
        async_begin_attempt,
        async_finish_attempt,
        async_track_submission,
        current_vehicle_generation,
        recovery_control_allowed,
        RecoverySubmissionDenied,
    )
    config = {**entry.data, **entry.options}
    vehicle = canonical_tesla_vehicle_id(config, str(params.get("vehicle_vin") or params.get("vehicle_id") or ""))
    generation = current_vehicle_generation(hass, entry, vehicle)
    target = resolve_command(hass, vehicle, operation)
    if target is None:
        return False, False
    if config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH:
        # The native Teslemetry entity already routes Bluetooth first and
        # safely fails over to its cloud backend. Avoid nesting the separate
        # command-only adapter in front of that router for the Both provider.
        native_entity = native_command_entity(hass, target)
        if native_entity is not None:
            params["_tesla_native_router_selected"] = True
            params["_tesla_native_command_entity_id"] = native_entity
            params["_tesla_native_router_target"] = target
            return False, False
    authority = _tesla_transport_authority(
        hass,
        entry,
        params,
        cleanup=operation == "stop",
        operation=operation,
        generation=generation,
    )
    ticket = None
    handoff = {"handed_off": False}
    cleanup_direct = {"active": False}

    async def track_submission(submit):
        async def _tracked_submit():
            if not await _tesla_native_authority_current(authority):
                raise RecoverySubmissionDenied(
                    "Tesla Bluetooth authority changed before provider handover"
                )
            current_generation = current_vehicle_generation(hass, entry, vehicle)
            if (
                operation != "stop"
                and current_generation != generation
            ) or not recovery_control_allowed(
                hass,
                entry,
                vehicle,
                generation,
                "stop" if operation == "stop" else operation,
            ):
                raise RecoverySubmissionDenied(
                    "Tesla Bluetooth generation changed before provider handover"
                )
            if operation != "stop" and not _tesla_native_deadline_current(
                params.get("_boost_start_deadline")
            ):
                raise RecoverySubmissionDenied(
                    "Tesla Bluetooth deadline elapsed before provider handover"
                )
            if resolve_command(hass, vehicle, operation) != target:
                raise RecoverySubmissionDenied(
                    "Tesla Bluetooth target changed before provider handover"
                )
            handoff["handed_off"] = True
            return await submit()

        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if cleanup_direct["active"]:
            return await _tesla_cleanup_submission_tracker(
                hass,
                entry,
                handoff,
                refusal=ticket,
                vehicle_id=vehicle,
                generation=generation,
            )(_tracked_submit)
        if not isinstance(runtime, dict):
            return await _tracked_submit()
        return await async_track_submission(
            hass,
            entry,
            _tracked_submit,
            generation,
            vehicle_id=vehicle,
            operation=operation,
            metadata={"route": {"kind": "teslemetry_bluetooth"},
                      "entity_id": target.entity_id},
        )

    async def before_dispatch():
        nonlocal ticket
        command_route = {"kind": "teslemetry_bluetooth"}
        command_route.update(_tesla_cleanup_route_metadata(params))
        try:
            ticket = await async_begin_attempt(
                hass, entry, vehicle, command_route, operation,
                target.entity_id, target=target,
                deadline=params.get("_boost_start_deadline"),
                allow_persist_refused_cleanup=(
                    operation == "stop" and params.get("_ev_cleanup_only") is True
                ),
                cleanup_obligation_token=params.get("_quick_control_obligation_id"),
            )
        except Exception as err:
            if (
                operation == "stop"
                and params.get("_ev_cleanup_only") is True
                and _tesla_cleanup_persistence_refused(err, params)
            ):
                ticket = err
                cleanup_direct["active"] = True
                return True
            raise
        _mark_boost_start_submitted(params, operation, ticket)
        if (
            _tesla_cleanup_persistence_marker(ticket)
            and (
                operation != "stop"
                or not _tesla_cleanup_persistence_refused(ticket, params)
            )
        ):
            return False
        if (
            operation == "stop"
            and params.get("_ev_cleanup_only") is True
            and _tesla_cleanup_persistence_refused(ticket, params)
        ):
            cleanup_direct["active"] = True
            return True
        if ticket is None or not authority():
            return False
        if operation in ("start", "rate"):
            return await prepare_ev_submission(hass, target.entity_id,
                operation=operation, amps=value if operation == "rate" else None)
        return True
    try:
        receipt = await async_dispatch_bluetooth_command(
            hass,
            target,
            value=value,
            authorize=authority,
            before_dispatch=before_dispatch,
            submit=track_submission,
        )
    except asyncio.CancelledError:
        if cleanup_direct["active"]:
            if handoff["handed_off"]:
                params["_tesla_cleanup_fallback_consumed"] = True
            raise
        if ticket is not None:
            await asyncio.shield(async_finish_attempt(ticket, "sent_unknown"))
        raise
    except Exception as err:
        if cleanup_direct["active"]:
            if handoff["handed_off"]:
                params["_tesla_cleanup_fallback_consumed"] = True
                return True, None
            return True, False
        # The command service may have queued work before an adapter-side
        # exception escaped. Keep the exact attempt as an unresolved hazard;
        # callers must reconcile it before selecting another producer.
        if ticket is not None:
            await async_finish_attempt(
                ticket,
                "not_sent"
                if getattr(err, "site_import_admission_denied", False)
                and not handoff["handed_off"]
                else "sent_unknown"
            )
        raise
    if cleanup_direct["active"]:
        if handoff["handed_off"]:
            params["_tesla_cleanup_fallback_consumed"] = True
            return True, None
        return True, False
    if ticket is not None:
        await async_finish_attempt(ticket, receipt.outcome)
    if receipt.outcome is DispatchOutcome.CONFIRMED:
        return True, True
    if receipt.outcome is DispatchOutcome.ACCEPTED_UNCONFIRMED:
        # The provider returned a validated result, so this producer is
        # complete. Physical telemetry is still required before claiming a
        # Charging effect, but stale telemetry must not leave a phantom
        # producer hazard or force an unsafe fallback.
        params.pop("_tesla_transport_recovery_pending", None)
        if operation == "start":
            params["_tesla_command_entity_id"] = target.entity_id
            try:
                observation = await _fresh_tesla_command_observation(
                    hass, entry, vehicle, params)
            except asyncio.CancelledError:
                raise
            except Exception:
                observation = None
            if authority() and _tesla_observed_command_state(observation) == "charging":
                params["_tesla_start_observation"] = observation
                params["_tesla_start_live_read_required"] = True
                return True, True
            params["_tesla_physical_confirmation_pending"] = True
            params["_tesla_allow_plan_recovery"] = True
            return True, None
        return True, True
    if receipt.outcome is DispatchOutcome.SENT_UNKNOWN:
        if operation == "start":
            # A dispatcher unknown is not an HA-state acknowledgement. Read
            # the exact native Teslemetry source once and adopt charging only
            # when it reports fresh physical draw for this VIN.
            params["_tesla_command_entity_id"] = target.entity_id
            try:
                observation = await _fresh_tesla_command_observation(
                    hass, entry, vehicle, params)
            except asyncio.CancelledError:
                raise
            except Exception:
                observation = None
            if authority() and _tesla_observed_command_state(observation) == "charging":
                params["_tesla_start_observation"] = observation
                params["_tesla_start_live_read_required"] = True
                # Physical Charging proves that this command (or another
                # producer) took effect, but it cannot prove that the
                # command-only adapter did not queue a later packet. Keep the
                # original sent_unknown attempt as a durable hazard until a
                # producer-specific recovery fence resolves it.
                return True, True
        params["_tesla_transport_recovery_pending"] = True
        return True, None
    return True, False


async def _tesla_reconcile_native_history(hass, entry, params):
    """Attempt bounded recovery under this request's existing authority."""
    from ..tesla_native_recovery import async_reconcile_native_history
    from ..tesla_ev_recovery import get_vehicle_route

    vehicle = str(params.get("vehicle_vin") or params.get("vehicle_id") or "")
    route = get_vehicle_route(hass, entry, vehicle)
    if not route or route.get("reason") != "native_recovery":
        return False

    deadline_token = _tesla_native_deadline_token(params.get("_boost_start_deadline"))
    authority = _tesla_transport_authority(
        hass, entry, params, operation="start", ignore_recovery_gate=True,
    )
    def request_current():
        return (str(params.get("vehicle_vin") or params.get("vehicle_id") or "") == vehicle
                and _tesla_native_deadline_token(params.get("_boost_start_deadline")) == deadline_token)

    result = await async_reconcile_native_history(
        hass, entry, vehicle, authorize=lambda: request_current() and authority(),
    )
    if not request_current():
        from ..tesla_ev_recovery import RecoverySubmissionDenied
        raise RecoverySubmissionDenied("Tesla recovery request changed before dispatch")
    return result


async def _tesla_ha_command_entity(hass, entry, params, operation):
    """Keep a selected native producer bound across all command operations."""
    from ..tesla_ev_recovery import get_vehicle_route
    from ..teslemetry_bluetooth_commands import native_command_entity, resolve_command
    vehicle = params.get("vehicle_vin") or params.get("vehicle_id")
    target = params.get("_tesla_native_router_target")
    if target is not None:
        if resolve_command(hass, target.vin, operation) != target:
            return None
        return native_command_entity(hass, target, operation)
    route = get_vehicle_route(hass, entry, vehicle)
    if operation != "stop" and route and route.get("reason") == "native_recovery":
        await _tesla_reconcile_native_history(hass, entry, params)
        route = get_vehicle_route(hass, entry, vehicle)
    if route and route.get("kind") == "ha":
        entity_id = route.get("entity_id")
        # A durable cleanup-only route is an exact negative producer fence.
        # Its native entity may be ``unavailable`` while the integration is
        # waking/reloading, which makes the normal command resolver reject it
        # before the provider-specific wake/read can run.  Permit only the
        # persisted switch identity for Stop; positive operations must still
        # require an available native command entity and may never inherit a
        # stop-only route.
        if (
            operation == "stop"
            and route.get("cleanup_only") is True
            and isinstance(entity_id, str)
            and entity_id.startswith("switch.")
        ):
            binding = _tesla_native_binding(hass, entity_id, vehicle)
            expected_identity = route.get("entity_identity")
            current_identity = _tesla_native_binding_identity(binding)
            if (
                binding is not None
                and isinstance(expected_identity, Mapping)
                and current_identity == {
                    key: expected_identity.get(key)
                    for key in (
                        "entity_id",
                        "platform",
                        "config_entry_id",
                        "device_id",
                        "unique_id",
                        "disabled_by",
                    )
                }
            ):
                return entity_id
        return native_command_entity(hass, entity_id, operation) if entity_id else None
    if route is None:
        if params.get("_tesla_command_entity_id"):
            if _tesla_native_anchor_binding(hass, params) is None:
                return None
            return _tesla_native_anchor_entity(hass, params, operation)
    if route and route.get("kind") == "blocked":
        if operation != "stop":
            return None
        # Dynamic teardown releases the lease before dispatching its physical
        # Stop. Recover the previously pinned native entity only when its
        # exact provider/config/device/VIN binding is still current; a stale
        # route must never fall through to an arbitrary matching vehicle.
        if route.get("reason") == "route_identity_changed":
            entity_id = route.get("entity_id")
            binding = (
                _tesla_native_binding(hass, entity_id, vehicle)
                if entity_id
                else None
            )
            expected_identity = route.get("entity_identity")
            current_identity = None
            if binding is not None:
                try:
                    current = binding[0][0]
                    current_identity = {
                        key: current[index]
                        for index, key in enumerate((
                            "entity_id", "platform", "config_entry_id", "device_id",
                            "unique_id", "disabled_by",
                        ))
                    }
                except (IndexError, KeyError, TypeError):
                    current_identity = None
            if (
                binding is not None
                and isinstance(expected_identity, Mapping)
                and current_identity == {
                    key: expected_identity.get(key)
                    for key in current_identity
                }
            ):
                return native_command_entity(hass, entity_id, operation)
            return None
    pattern = {
        "start": r"switch\..*(?<!dis)charge(?:_\d+)?$",
        "stop": r"switch\..*(?<!dis)charge(?:_\d+)?$",
        "rate": r"number\..*(charging_amps|charge_current)(?:_\d+)?$",
        "limit": r"number\..*charge_limit(?:_\d+)?$",
    }[operation]
    return await _get_tesla_ev_entity(hass, pattern, vehicle)


async def _tesla_prepare_native_cleanup_handoff(
    hass: HomeAssistant,
    entry: ConfigEntry,
    params: Mapping[str, Any],
) -> bool:
    """Rebind one expired native session for its exact cleanup Stop.

    Finite-session expiry revokes the positive ownership lease before the
    physical Stop is submitted.  A native session route is intentionally
    scoped to that lease, so recovery reports ``route_identity_changed`` even
    though the persisted producer entity is still the exact current vehicle.
    Establish a short-lived stop-only lease from the already durable finite
    obligation, rebind that same producer, and let the normal native journal
    submit the Stop.  This path never creates a positive route or discovers a
    replacement provider.
    """
    if params.get("_ev_cleanup_only") is not True:
        return False
    vehicle = str(
        params.get("vehicle_vin") or params.get("vehicle_id") or ""
    ).strip().upper()
    token = params.get("_quick_control_obligation_id")
    if not vehicle or not isinstance(token, str) or not token:
        return False

    from .ev_ownership import (
        claim_ev_ownership,
        get_ev_ownership,
        get_ev_quick_control_obligation,
    )
    from ..tesla_ev_recovery import (
        async_rebind_native_session_route,
        get_vehicle_route,
    )

    # The cleanup lease and journal route belong to one live PowerSync
    # runtime generation.  A durable rebind awaits the sidecar Store; if the
    # entry is reloaded during that await, the replacement runtime must never
    # inherit this callback's lease or be mutated by its release path.
    runtime_store = hass.data.get(DOMAIN, {})
    original_runtime = (
        runtime_store.get(entry.entry_id)
        if isinstance(runtime_store, Mapping)
        else None
    )
    if not isinstance(original_runtime, dict):
        return False

    def runtime_current() -> bool:
        current_store = hass.data.get(DOMAIN, {})
        return (
            isinstance(current_store, Mapping)
            and current_store.get(entry.entry_id) is original_runtime
        )

    # A replacement owner must win over an old finite-session cleanup.  This
    # check and the synchronous claim below have no await between them, so a
    # concurrent replacement cannot be overwritten in this event-loop turn.
    _lease_id, current_owner = get_ev_ownership(hass, entry, vehicle)
    if current_owner is not None:
        return False
    obligation = get_ev_quick_control_obligation(hass, entry, vehicle)
    if not isinstance(obligation, Mapping) or obligation.get("obligation_id") != token:
        return False
    original_params = obligation.get("params")
    binding_params = (
        {**original_params, "vehicle_vin": vehicle}
        if isinstance(original_params, Mapping)
        else dict(params)
    )
    if not _tesla_quick_control_binding_current(hass, entry, binding_params):
        return False

    route = get_vehicle_route(hass, entry, vehicle)
    if not isinstance(route, Mapping) or route.get("kind") != "blocked":
        return False
    if route.get("reason") != "route_identity_changed":
        return False
    entity_id = str(route.get("entity_id") or "")
    expected_identity = route.get("entity_identity")
    if not entity_id or not isinstance(expected_identity, Mapping):
        return False
    # Recovery performs the same identity checks while rebinding.  Keep this
    # action-side check explicit so a malformed blocked route cannot create a
    # cleanup lease at all.
    if _tesla_native_binding(hass, entity_id, vehicle) is None:
        return False

    cleanup_lease = claim_ev_ownership(
        hass,
        entry,
        vehicle,
        owner_mode="tesla_cleanup",
        session_id=f"cleanup:{token}",
        reason="Finite Tesla cleanup Stop",
        command="stop",
        success=False,
        extra={
            "charger_type": "tesla",
            "quick_control": True,
            "_ev_cleanup_only": True,
            "_quick_control_obligation_id": token,
        },
    )

    def release_claim() -> None:
        if not runtime_current():
            return
        _lease_id, current = get_ev_ownership(hass, entry, vehicle)
        if current is cleanup_lease:
            from .ev_ownership import release_ev_ownership

            release_ev_ownership(
                hass,
                entry,
                vehicle,
                reason="Native cleanup producer handoff rejected",
                command="cleanup_route_release",
                success=False,
            )

    rebound = False
    try:
        rebound = await async_rebind_native_session_route(
            hass,
            entry,
            vehicle,
            entity_id=entity_id,
            expected_identity=expected_identity,
            mode="cleanup_stop",
        )
    except asyncio.CancelledError:
        release_claim()
        raise
    except Exception:
        rebound = False
    if not rebound:
        # Release only our exact temporary lease.  A replacement cannot be
        # cleared after the awaited rebind returns.
        release_claim()
        return False
    if not runtime_current():
        # async_rebind_native_session_route may have completed its old-runtime
        # Store write just as setup replaced the entry runtime.  Its route is
        # inert now; do not inspect or release a lease in the replacement.
        return False
    # The journal rebind awaited durable storage.  Revalidate the exact
    # obligation, original producer binding, and registry identity before
    # exposing the route to the command dispatcher; a reload/replacement
    # during that await must leave the cleanup blocked.
    current_obligation = get_ev_quick_control_obligation(hass, entry, vehicle)
    current_obligation_params = (
        current_obligation.get("params")
        if isinstance(current_obligation, Mapping)
        else None
    )
    if (
        not runtime_current()
        or get_ev_ownership(hass, entry, vehicle)[1] is not cleanup_lease
        or not isinstance(current_obligation, Mapping)
        or current_obligation.get("obligation_id") != token
        or not isinstance(current_obligation_params, Mapping)
        or current_obligation_params.get("_quick_control_binding")
        != binding_params.get("_quick_control_binding")
        or not _tesla_quick_control_binding_current(
            hass, entry, binding_params
        )
        or _tesla_native_binding_identity(
            _tesla_native_binding(hass, entity_id, vehicle)
        )
        != {
            key: expected_identity.get(key)
            for key in (
                "entity_id",
                "platform",
                "config_entry_id",
                "device_id",
                "unique_id",
                "disabled_by",
            )
        }
    ):
        release_claim()
        return False
    # The marker is request-local and never enters the durable obligation.
    # _action_stop_ev_charging releases it after the native mutation attempt.
    if isinstance(params, dict):
        params["_tesla_native_cleanup_lease"] = cleanup_lease
        params["_tesla_native_cleanup_runtime"] = original_runtime
        params["_tesla_native_cleanup_entity_id"] = entity_id
        original_binding = binding_params.get("_quick_control_binding")
        if isinstance(original_binding, Mapping):
            params["_quick_control_binding"] = dict(original_binding)
    return True


def _tesla_release_native_cleanup_handoff(
    hass: HomeAssistant,
    entry: ConfigEntry,
    params: Mapping[str, Any],
    *,
    success: bool = False,
) -> None:
    """Release the exact temporary cleanup lease without touching replacements."""
    lease = params.pop("_tesla_native_cleanup_lease", None) if isinstance(params, dict) else None
    runtime_marker = (
        params.pop("_tesla_native_cleanup_runtime", None)
        if isinstance(params, dict)
        else None
    )
    if lease is None:
        return
    vehicle = str(params.get("vehicle_vin") or params.get("vehicle_id") or "").strip().upper()
    if not vehicle:
        return
    from .ev_ownership import get_ev_ownership, release_ev_ownership

    current_runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime_marker is not None and current_runtime is not runtime_marker:
        return
    _lease_id, current = get_ev_ownership(hass, entry, vehicle)
    if current is lease:
        release_ev_ownership(
            hass,
            entry,
            vehicle,
            reason="Native cleanup Stop submitted",
            command="cleanup_route_release",
            success=success,
        )


async def execute_actions(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    actions: List[Dict[str, Any]],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Execute a list of automation actions.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry for this integration
        actions: List of action dicts to execute
        context: Optional context with time_window_start, time_window_end, timezone

    Returns:
        True if at least one action executed successfully
    """
    if any(item.get("action_type") in ("battery_output", "native_site_limits") for item in actions):
        from ..powerwall_local.automation_controls import validate_actions
        if error := validate_actions(actions):
            _LOGGER.warning("Automation action refused: %s", error)
            return False
    success_count = 0
    advanced_success = None

    for action_index, action in enumerate(actions):
        try:
            action_type = action.get("action_type")
            params = action.get("parameters", {})
            if isinstance(params, str):
                import json
                params = json.loads(params) if params else {}

            result = await _execute_single_action(hass, config_entry, action_type, params, {**(context or {}), "action_index": action_index})
            if action_type in ("battery_output", "native_site_limits"):
                advanced_success = result is True
            if result:
                success_count += 1
                _LOGGER.info(f"Executed action '{action_type}'")
            elif result is None:
                _LOGGER.debug(f"Action '{action_type}' skipped (not applicable for this system)")
            else:
                _LOGGER.warning(f"Action '{action_type}' returned False")
                try:
                    await _send_expo_push(hass, "⚠️ Automation Action Failed", f"Action '{action_type}' did not complete successfully", notification_type="automation_error")
                except Exception:
                    pass
        except Exception as e:
            if action.get("action_type") in ("battery_output", "native_site_limits"):
                advanced_success = False
            _LOGGER.error(f"Error executing action '{action.get('action_type')}': {e}")
            try:
                await _send_expo_push(hass, "⚠️ Automation Error", f"Action '{action.get('action_type')}' failed: {e}", notification_type="automation_error")
            except Exception:
                pass

    return advanced_success if advanced_success is not None else success_count > 0


def _ev_action_loadpoint_id(params: Dict[str, Any]) -> str:
    """Return the loadpoint id for direct EV start/stop automation actions."""
    vehicle_id = params.get("vehicle_id") or params.get("vehicle_vin")
    if vehicle_id:
        return str(vehicle_id)

    charger_type = params.get("charger_type")
    if charger_type == "generic":
        return "generic_ev"
    if charger_type == "ocpp":
        charger_id = str(params.get("ocpp_charger_id") or "ocpp_charger")
        return charger_id if charger_id.startswith("ocpp_") else f"ocpp_{charger_id}"
    if charger_type == "zaptec":
        return "zaptec_standalone"
    if charger_type == "sigenergy":
        return "sigenergy_charger"

    return DEFAULT_VEHICLE_ID


def _canonical_manual_stop_loadpoint_id(
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> str:
    """Map an OCPP stop to a matching generic-backed tracked loadpoint.

    A charger configured through PowerSync's generic entity adapter can also be
    discovered by the mobile app as an OCPP loadpoint.  Only collapse those two
    ids when the tracked generic controller names the exact same OCPP charger
    or charge-control switch; never infer equivalence from charger type alone.
    """
    loadpoint_id = _ev_action_loadpoint_id(params)
    if str(params.get("charger_type") or "").lower() != "ocpp":
        return loadpoint_id

    charger_id = str(params.get("ocpp_charger_id") or "").strip()
    if not charger_id:
        return loadpoint_id
    expected_switch = f"switch.{charger_id}_charge_control".lower()

    matches: list[str] = []
    for vehicle_id, state in _dynamic_ev_state.get(config_entry.entry_id, {}).items():
        if not isinstance(state, dict) or not state.get("active"):
            continue
        state_params = state.get("params") or {}
        if str(state_params.get("charger_type") or "").lower() != "generic":
            continue
        tracked_ocpp_id = str(state_params.get("ocpp_charger_id") or "").strip()
        tracked_switch = str(state_params.get("charger_switch_entity") or "").lower()
        if tracked_ocpp_id == charger_id or tracked_switch == expected_switch:
            matches.append(str(vehicle_id))

    if len(matches) == 1:
        _LOGGER.info(
            "Manual OCPP stop for %s matched tracked generic loadpoint %s",
            loadpoint_id,
            matches[0],
        )
        return matches[0]
    return loadpoint_id


async def _resolve_manual_stop_hold_vehicle_id(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    loadpoint_id: Optional[str] = None,
) -> Optional[str]:
    """Resolve which vehicle a no-VIN manual stop's restart-suppression hold
    should be scoped to.

    ``_ev_action_loadpoint_id`` falls back to DEFAULT_VEHICLE_ID (``_default``)
    whenever a ``stop_ev_charging`` call carries no vehicle_id/vin (Tesla or
    unset charger type). ``manual_stop_hold_reason`` treats ``_default`` as a
    fallback candidate for EVERY vin (see ``ev_ownership.py``), so recording
    the hold under ``_default`` suppresses every configured vehicle's
    automated restart for 15 minutes — not just the one the user actually
    stopped. Prefer the VIN of the vehicle that is actually charging; if that
    can't be determined and more than one vehicle is configured, return None
    so the caller skips the hold entirely rather than blocking a vehicle that
    was never touched. Single-vehicle installs keep falling back to
    ``_default`` exactly as before.
    """
    loadpoint_id = loadpoint_id or _ev_action_loadpoint_id(params)
    if loadpoint_id != DEFAULT_VEHICLE_ID:
        return loadpoint_id

    entry_id = config_entry.entry_id
    vehicles = _dynamic_ev_state.get(entry_id, {})
    active_vins = [
        vid
        for vid, state in vehicles.items()
        if vid != DEFAULT_VEHICLE_ID and isinstance(state, dict) and state.get("active")
    ]
    if len(active_vins) == 1:
        return active_vins[0]

    # No single actively-tracked session to attribute the stop to. If more
    # than one vehicle is configured we can't safely tell which one this stop
    # was for — skip the hold rather than scope it under "_default" and
    # accidentally block the other vehicle's scheduled/price start.
    try:
        from .ev_charging_planner import discover_all_tesla_vehicles

        configured = await discover_all_tesla_vehicles(hass, config_entry)
    except Exception as err:
        _LOGGER.debug("Manual stop hold: could not discover configured vehicles: %s", err)
        configured = []

    if len(configured) > 1:
        _LOGGER.info(
            "⚡ Manual stop hold: no VIN supplied, %d active dynamic session(s), "
            "%d vehicles configured — skipping restart-suppression hold to avoid "
            "blocking the other vehicle",
            len(active_vins),
            len(configured),
        )
        return None

    return loadpoint_id


def _session_energy_tracked_by_charger_poll(params: Dict[str, Any]) -> bool:
    """Return true when a charger poll provides authoritative session metering."""
    return str(params.get("charger_type") or "").lower() == "ocpp"


def _get_hass_state(hass: HomeAssistant | None, entity_id: str | None) -> Any:
    """Return a HA state object when available."""
    if not hass or not entity_id:
        return None
    try:
        return hass.states.get(entity_id)
    except Exception:
        return None


def _resolve_sigenergy_evdc_power_limit_entity(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    *,
    limit_type: str,
) -> str:
    """Resolve configured or auto-detected Sigenergy EVDC kW limit number entity."""
    from ..const import (
        CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
        CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
        DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY,
        DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY,
    )

    if limit_type == "discharge":
        key = CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY
        default_entity = DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY
    else:
        key = CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY
        default_entity = DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY

    opts = (
        {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
        if config_entry is not None
        else {}
    )
    configured = str(params.get(key) or opts.get(key) or "").strip()
    if configured:
        return configured

    return default_entity if _get_hass_state(hass, default_entity) else ""


def _sigenergy_charger_config(config_entry: ConfigEntry, params: Dict[str, Any]) -> dict:
    """Resolve Sigenergy EV charger Modbus connection details."""
    from ..const import (
        CONF_SIGENERGY_CHARGER_HOST,
        CONF_SIGENERGY_CHARGER_PORT,
        CONF_SIGENERGY_CHARGER_SLAVE_ID,
        CONF_SIGENERGY_CHARGER_TYPE,
        CONF_SIGENERGY_MODBUS_HOST,
        DEFAULT_SIGENERGY_CHARGER_PORT,
        DEFAULT_SIGENERGY_CHARGER_SLAVE_ID,
        SIGENERGY_CHARGER_EVAC,
    )

    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    host = (
        params.get("sigenergy_charger_host")
        or opts.get(CONF_SIGENERGY_CHARGER_HOST)
        or opts.get(CONF_SIGENERGY_MODBUS_HOST)
        or ""
    )
    return {
        "host": str(host).strip(),
        "port": int(
            params.get("sigenergy_charger_port")
            or opts.get(CONF_SIGENERGY_CHARGER_PORT)
            or DEFAULT_SIGENERGY_CHARGER_PORT
        ),
        "slave_id": int(
            params.get("sigenergy_charger_slave_id")
            or opts.get(CONF_SIGENERGY_CHARGER_SLAVE_ID)
            or DEFAULT_SIGENERGY_CHARGER_SLAVE_ID
        ),
        "charger_type": str(
            params.get("sigenergy_charger_type")
            or opts.get(CONF_SIGENERGY_CHARGER_TYPE)
            or SIGENERGY_CHARGER_EVAC
        ).lower(),
    }


def _sigenergy_charger_capability_payload(
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    hass: HomeAssistant | None = None,
) -> dict:
    """Return Sigenergy charger capability flags without touching Modbus."""
    charger_type = str(params.get("sigenergy_charger_type") or "").lower()
    if not charger_type and config_entry is not None:
        try:
            charger_type = _sigenergy_charger_config(config_entry, params)["charger_type"]
        except Exception:
            charger_type = ""

    try:
        from ..sigenergy_charger import (
            SIGENERGY_CHARGER_EVAC,
            sigenergy_charger_capabilities,
        )

        capabilities = sigenergy_charger_capabilities(charger_type or SIGENERGY_CHARGER_EVAC)
        payload = capabilities.as_dict()
    except Exception:
        normalized = charger_type or "evac"
        if normalized == "evdc":
            payload = {
                "charger_type": "evdc",
                "supports_start_stop": True,
                "supports_rate_control": False,
                "supports_restart_while_plugged": False,
                "control_strategy": "one_shot",
                "solar_control_strategy": "native_handoff",
            }
        else:
            payload = {
                "charger_type": "evac",
                "supports_start_stop": True,
                "supports_rate_control": True,
                "supports_restart_while_plugged": True,
                "control_strategy": "dynamic_rate",
                "solar_control_strategy": "dynamic_rate",
            }

    if payload.get("charger_type") == "evdc":
        from ..const import (
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
        )

        charge_entity = _resolve_sigenergy_evdc_power_limit_entity(
            hass,
            config_entry,
            params,
            limit_type="charge",
        )
        discharge_entity = _resolve_sigenergy_evdc_power_limit_entity(
            hass,
            config_entry,
            params,
            limit_type="discharge",
        )
        payload[CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY] = charge_entity
        payload[CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY] = discharge_entity
        if charge_entity:
            payload["supports_rate_control"] = True
            payload["solar_control_strategy"] = "dynamic_rate"

    return payload


def _with_sigenergy_charger_capabilities(
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    hass: HomeAssistant | None = None,
) -> Dict[str, Any]:
    """Attach Sigenergy charger capability flags to action params."""
    if str(params.get("charger_type") or "").lower() != "sigenergy":
        return params

    capabilities = _sigenergy_charger_capability_payload(config_entry, params, hass)
    params["sigenergy_charger_type"] = capabilities["charger_type"]
    params["supports_rate_control"] = capabilities["supports_rate_control"]
    params["supports_restart_while_plugged"] = capabilities["supports_restart_while_plugged"]
    params["control_strategy"] = capabilities["control_strategy"]
    params["solar_control_strategy"] = capabilities["solar_control_strategy"]
    params["charger_capabilities"] = capabilities
    for key in (
        "sigenergy_charger_charge_power_limit_entity",
        "sigenergy_charger_discharge_power_limit_entity",
    ):
        if capabilities.get(key):
            params[key] = capabilities[key]
    return params


def _is_sigenergy_evdc(params: Dict[str, Any]) -> bool:
    """Return true when params target a Sigenergy EVDC charger."""
    return (
        str(params.get("charger_type") or "").lower() == "sigenergy"
        and str(params.get("sigenergy_charger_type") or "").lower() == "evdc"
    )


def _sigenergy_evdc_runtime(hass: HomeAssistant, config_entry: ConfigEntry) -> dict:
    """Return runtime state for EVDC one-shot restart protection."""
    from ..const import DOMAIN

    return (
        hass.data.setdefault(DOMAIN, {})
        .setdefault(config_entry.entry_id, {})
        .setdefault("sigenergy_evdc_runtime", {})
    )


async def _sigenergy_evdc_start_allowed(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Block EVDC restarts after a managed stop until an unplug is observed."""
    params = _with_sigenergy_charger_capabilities(config_entry, dict(params))
    if hass is None or not _is_sigenergy_evdc(params):
        return True

    runtime = _sigenergy_evdc_runtime(hass, config_entry)
    if not runtime.get("blocked_until_unplugged"):
        return True

    config = _sigenergy_charger_config(config_entry, params)
    if not config.get("host"):
        _LOGGER.warning(
            "Sigenergy EVDC restart blocked until unplug/replug; no Modbus host available to clear lock"
        )
        return False

    controller = _new_sigenergy_charger(config)
    try:
        state = await controller.read_state()
        if state is not None and not state.is_connected and not state.is_charging:
            runtime.clear()
            _LOGGER.info("Sigenergy EVDC unplug/replug observed; clearing one-shot restart lock")
            return True
    except Exception as err:
        _LOGGER.debug("Sigenergy EVDC restart lock state read failed: %s", err)
    finally:
        await controller.disconnect()

    _LOGGER.warning(
        "Sigenergy EVDC restart blocked until the vehicle is physically unplugged/replugged"
    )
    return False


def _mark_sigenergy_evdc_started(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> None:
    """Remember that PowerSync has started an EVDC session on this plug-in."""
    params = _with_sigenergy_charger_capabilities(config_entry, dict(params))
    if hass is None or not _is_sigenergy_evdc(params):
        return

    runtime = _sigenergy_evdc_runtime(hass, config_entry)
    runtime["started_since_plug"] = True


def _mark_sigenergy_evdc_stopped(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> None:
    """Prevent EVDC restart until the next physical unplug/replug."""
    params = _with_sigenergy_charger_capabilities(config_entry, dict(params))
    if hass is None or not _is_sigenergy_evdc(params):
        return

    runtime = _sigenergy_evdc_runtime(hass, config_entry)
    if runtime.get("started_since_plug"):
        runtime["blocked_until_unplugged"] = True


def _new_sigenergy_charger(config: dict):
    """Return a configured Sigenergy EV charger controller."""
    from ..sigenergy_charger import SigenergyEVChargerController

    return SigenergyEVChargerController(**config)


async def _start_sigenergy_charger(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    amps: int | None = None,
) -> bool:
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    config = _sigenergy_charger_config(config_entry, params)
    if not config["host"]:
        _LOGGER.error("Sigenergy charger start: no Modbus host configured")
        return False

    if not await _sigenergy_evdc_start_allowed(hass, config_entry, params):
        return False

    start_amps = amps
    if config["charger_type"] == "evdc" and amps is not None:
        if not await _set_sigenergy_charger_amps(hass, config_entry, params, amps):
            return False
        start_amps = None

    controller = _new_sigenergy_charger(config)
    try:
        success = await controller.start_charging(amps=start_amps)
        if success:
            _mark_sigenergy_evdc_started(hass, config_entry, params)
        return success
    finally:
        await controller.disconnect()


async def _stop_sigenergy_charger(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    config = _sigenergy_charger_config(config_entry, params)
    if not config["host"]:
        _LOGGER.error("Sigenergy charger stop: no Modbus host configured")
        return False

    controller = _new_sigenergy_charger(config)
    try:
        success = await controller.stop_charging()
        if success:
            _mark_sigenergy_evdc_stopped(hass, config_entry, params)
        return success
    finally:
        await controller.disconnect()


async def _set_sigenergy_charger_amps(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    amps: int,
) -> bool:
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    config = _sigenergy_charger_config(config_entry, params)
    if config["charger_type"] == "evdc":
        return await _set_sigenergy_evdc_charge_power_limit(
            hass,
            config_entry,
            params,
            amps,
        )
    if not config["host"]:
        _LOGGER.error("Sigenergy charger set amps: no Modbus host configured")
        return False

    controller = _new_sigenergy_charger(config)
    try:
        return await controller.set_charging_amps(amps)
    finally:
        await controller.disconnect()


async def _set_sigenergy_evdc_charge_power_limit(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    amps: int,
) -> bool:
    """Set EVDC max charging power through the HA number entity when available."""
    entity_id = _resolve_sigenergy_evdc_power_limit_entity(
        hass,
        config_entry,
        params,
        limit_type="charge",
    )
    if not entity_id:
        _LOGGER.info(
            "Sigenergy EVDC charge power limit entity unavailable; keeping start/stop-only control"
        )
        return True

    if not hass:
        _LOGGER.error("Sigenergy EVDC charge power limit requires Home Assistant context")
        return False

    voltage = _coerce_positive_float(params.get("voltage")) or 240.0
    phases = _coerce_positive_int(params.get("phases"), 1) or 1
    target_kw = max(0.0, round((int(amps) * voltage * phases) / 1000, 2))

    state = _get_hass_state(hass, entity_id)
    min_kw = 0.0
    max_kw = SIGENERGY_EVDC_DEFAULT_POWER_LIMIT_KW
    if state is not None:
        try:
            min_kw = float(state.attributes.get("min", min_kw))
        except (TypeError, ValueError):
            min_kw = 0.0
        try:
            max_kw = float(state.attributes.get("max", max_kw))
        except (TypeError, ValueError):
            max_kw = SIGENERGY_EVDC_DEFAULT_POWER_LIMIT_KW
    target_kw = round(max(min_kw, min(max_kw, target_kw)), 2)

    try:
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": target_kw},
            blocking=True,
        )
        _LOGGER.info("Set Sigenergy EVDC charge power limit to %.2fkW via %s", target_kw, entity_id)
        return True
    except Exception as err:
        _LOGGER.error("Sigenergy EVDC charge power limit update failed via %s: %s", entity_id, err)
        return False




async def _execute_single_action(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    action_type: str,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Execute a single action.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        action_type: Type of action to execute
        params: Action parameters
        context: Optional context with time_window_start, time_window_end, timezone

    Returns:
        True if action executed successfully
    """
    if action_type in ("battery_output", "native_site_limits"):
        from ..powerwall_local.automation_controls import execute
        return await execute(hass, config_entry, action_type, params, context)
    elif action_type == "set_backup_reserve":
        return await _action_set_backup_reserve(hass, config_entry, params)
    elif action_type == "preserve_charge":
        return await _action_preserve_charge(hass, config_entry)
    elif action_type == "set_operation_mode":
        return await _action_set_operation_mode(hass, config_entry, params)
    elif action_type == "force_discharge":
        return await _action_force_discharge(hass, config_entry, params)
    elif action_type == "force_charge":
        return await _action_force_charge(hass, config_entry, params)
    elif action_type == "curtail_inverter":
        return await _action_curtail_inverter(hass, config_entry, params)
    elif action_type == "restore_inverter":
        return await _action_restore_inverter(hass, config_entry)
    elif action_type == "send_notification":
        return await _action_send_notification(hass, params)
    elif action_type == "set_grid_export":
        return await _action_set_grid_export(hass, config_entry, params)
    elif action_type == "set_grid_charging":
        return await _action_set_grid_charging(hass, config_entry, params)
    elif action_type == "set_storm_watch":
        return await _action_set_storm_watch(hass, config_entry, params)
    elif action_type == "set_off_grid_ev_reserve":
        return await _action_set_off_grid_ev_reserve(hass, config_entry, params)
    elif action_type == "set_vpp_enrollment":
        return await _action_set_vpp_enrollment(hass, config_entry, params)
    elif action_type == "restore_normal":
        return await _action_restore_normal(hass, config_entry)
    elif action_type == "set_amber_forecast_type":
        return await _action_set_amber_forecast_type(hass, config_entry, params)
    elif action_type == "set_charge_rate":
        return await _action_set_charge_rate(hass, config_entry, params)
    elif action_type == "set_discharge_rate":
        return await _action_set_discharge_rate(hass, config_entry, params)
    elif action_type == "set_export_limit":
        return await _action_set_export_limit(hass, config_entry, params)
    # EV Charging Actions (pass context for time window support)
    elif action_type == "start_ev_charging":
        if params.get("skip_ownership"):
            return await _action_start_ev_charging(
                hass,
                config_entry,
                params,
                context,
            )
        return await _start_manual_ev_charging(
            hass,
            config_entry,
            params,
            context,
        )
    elif action_type == "stop_ev_charging":
        from .ev_ownership import async_prepare_manual_stop_hold, record_manual_stop_hold

        context_vehicle_id = context.get("ev_vehicle_id") if context else None
        if (
            context_vehicle_id
            and not params.get("vehicle_id")
            and not params.get("vehicle_vin")
        ):
            params = {**params, "vehicle_vin": context_vehicle_id}
        reason = params.get("reason", "Manual automation stop")
        tesla_stop = params.get("charger_type", "tesla") == "tesla"
        loadpoint_id = (
            _canonical_manual_stop_loadpoint_id(config_entry, params)
            if not params.get("skip_ownership") else None
        )
        if loadpoint_id is not None and tesla_stop:
            hold_vehicle_id = await _resolve_manual_stop_hold_vehicle_id(
                hass, config_entry, params, loadpoint_id
            )
            if hold_vehicle_id is not None:
                await async_prepare_manual_stop_hold(
                    hass, config_entry, hold_vehicle_id, reason=reason
                )
        success = await _action_stop_ev_charging(hass, config_entry, params)
        if success and loadpoint_id is not None:
            # Resolve which vehicle to scope the restart-suppression hold to
            # BEFORE clearing tracked session state below — a "_default"
            # loadpoint_id makes clear_tracked_ev_charging_session drop every
            # tracked vehicle's dynamic-session entry (the "_default ↔ VIN
            # overlap" stop-all behavior), which would erase the very
            # "who was actively charging" signal this resolution depends on.
            hold_vehicle_id = (
                await _resolve_manual_stop_hold_vehicle_id(
                    hass, config_entry, params, loadpoint_id
                ) if not tesla_stop else None
            )
            await clear_tracked_ev_charging_session(
                hass,
                config_entry,
                loadpoint_id,
                reason=reason,
            )
            if hold_vehicle_id is not None:
                record_manual_stop_hold(hass, config_entry, hold_vehicle_id, reason=reason)
        return success
    elif action_type == "set_ev_charge_limit":
        return await _action_set_ev_charge_limit(hass, config_entry, params)
    elif action_type == "set_ev_charging_amps":
        return await _action_set_ev_charging_amps(hass, config_entry, params)
    elif action_type == "start_ev_charging_dynamic":
        return await _action_start_ev_charging_dynamic(hass, config_entry, params, context)
    elif action_type == "stop_ev_charging_dynamic":
        return await _action_stop_ev_charging_dynamic(hass, config_entry, params)
    elif action_type == "enable_optimizer":
        return await _action_enable_optimizer(hass, config_entry)
    elif action_type == "disable_optimizer":
        return await _action_disable_optimizer(hass, config_entry)
    elif action_type == "powerwall_go_off_grid":
        return await _action_powerwall_off_grid(hass, config_entry, "go_off_grid")
    elif action_type == "powerwall_reconnect_grid":
        return await _action_powerwall_off_grid(hass, config_entry, "reconnect")
    else:
        _LOGGER.warning(f"Unknown action type: {action_type}")
        return False


async def _action_powerwall_off_grid(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    action: str,
) -> bool:
    """Dispatch an automation into the Powerwall local off-grid service.

    Wraps ``power_sync.powerwall_go_off_grid`` / ``powerwall_reconnect_grid``
    with a single retry. Raises no exceptions — returns False on failure so
    the automation engine can surface a notification.
    """
    from ..const import DOMAIN
    service = (
        "powerwall_go_off_grid" if action == "go_off_grid" else "powerwall_reconnect_grid"
    )
    try:
        await hass.services.async_call(DOMAIN, service, {}, blocking=True)
        return True
    except Exception as e:
        _LOGGER.error(f"powerwall local {action} failed: {e}")
        return False


async def _action_set_backup_reserve(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set battery backup reserve percentage.

    Supports both Tesla Powerwall and SigEnergy systems.
    """
    from ..const import DOMAIN, SERVICE_SET_BACKUP_RESERVE

    # Accept both "percent" and "reserve_percent" for flexibility
    reserve_percent = params.get("percent") or params.get("reserve_percent")
    if reserve_percent is None:
        _LOGGER.error("set_backup_reserve: missing percent parameter")
        return False

    # Clamp to valid range
    reserve_percent = max(0, min(100, int(reserve_percent)))

    for attempt in range(10):
        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_BACKUP_RESERVE,
                {"percent": reserve_percent, "source": "automation"},
                blocking=True,
            )
            if attempt > 0:
                _LOGGER.info(f"set_backup_reserve succeeded on attempt {attempt + 1}")
            return True
        except Exception as e:
            delay = min(60, 5 * (2 ** attempt))  # 5, 10, 20, 40, 60, 60...
            _LOGGER.warning(f"set_backup_reserve attempt {attempt + 1}/10 failed: {e} — retrying in {delay}s")
            await asyncio.sleep(delay)
    _LOGGER.error(f"Failed to set backup reserve to {reserve_percent}% after 10 attempts")
    return False


async def _action_preserve_charge(
    hass: HomeAssistant,
    config_entry: ConfigEntry
) -> bool:
    """Prevent battery discharge."""
    if _is_sigenergy(config_entry):
        # Sigenergy: Set discharge rate limit to 0 to prevent discharge
        controller = await _get_sigenergy_controller(config_entry)
        if not controller:
            _LOGGER.error("preserve_charge: Sigenergy Modbus not configured")
            return False
        try:
            result = await controller.set_discharge_rate_limit(0)
            if result:
                _LOGGER.info("Sigenergy: Set discharge rate to 0 (preserve charge)")
            return result
        except Exception as e:
            _LOGGER.error(f"Failed to preserve charge (Sigenergy): {e}")
            return False
        finally:
            await controller.disconnect()

    from ..const import DOMAIN, SERVICE_SET_BACKUP_RESERVE
    if not _is_tesla_battery(config_entry):
        _LOGGER.debug("preserve_charge not supported for this non-Tesla system")
        return None

    current_soc = _get_current_home_battery_soc(hass, config_entry)
    if current_soc is None:
        _LOGGER.error("preserve_charge: could not determine current home battery SOC")
        return False

    reserve_percent = _tesla_preserve_reserve_percent(current_soc)
    if current_soc > 80 and reserve_percent == 80:
        _LOGGER.info(
            "preserve_charge: Tesla rejects backup reserve values 81-99%%; "
            "holding at 80%% for current SOC %d%%",
            current_soc,
        )

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_BACKUP_RESERVE,
            {
                "percent": reserve_percent,
                "source": "automation_preserve_charge",
            },
            blocking=True,
        )
        _LOGGER.info(
            "preserve_charge: set Tesla backup reserve to %d%% (current SOC %d%%)",
            reserve_percent,
            current_soc,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to preserve charge: {e}")
        return False


async def _action_set_operation_mode(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set battery operation mode (Tesla only)."""
    if _is_sigenergy(config_entry):
        _LOGGER.warning("set_operation_mode not supported for Sigenergy")
        return False

    from ..const import DOMAIN, SERVICE_SET_OPERATION_MODE

    mode = params.get("mode")
    if not mode:
        _LOGGER.error("set_operation_mode: missing mode parameter")
        return False

    valid_modes = ["self_consumption", "autonomous", "backup"]
    if mode not in valid_modes:
        _LOGGER.error(f"set_operation_mode: invalid mode '{mode}'")
        return False

    for attempt in range(10):
        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_OPERATION_MODE,
                {"mode": mode, "source": "automation"},
                blocking=True,
            )
            if attempt > 0:
                _LOGGER.info(f"set_operation_mode succeeded on attempt {attempt + 1}")
            return True
        except Exception as e:
            delay = min(60, 5 * (2 ** attempt))  # 5, 10, 20, 40, 60, 60...
            _LOGGER.warning(f"set_operation_mode attempt {attempt + 1}/10 failed: {e} — retrying in {delay}s")
            await asyncio.sleep(delay)
    _LOGGER.error(f"Failed to set operation mode to {mode} after 10 attempts")
    return False


async def _action_force_discharge(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Force battery discharge for a specified duration."""
    # Web app stores as "minutes", mobile app as "duration_minutes", HA automations as "duration"
    duration = params.get("duration") or params.get("duration_minutes") or params.get("minutes", 30)

    from ..const import DOMAIN, SERVICE_FORCE_DISCHARGE

    try:
        service_data: Dict[str, Any] = {"duration": duration, "source": "automation"}
        if config_entry.options.get("battery_system", config_entry.data.get("battery_system")) == "amber_smartshift":
            service_data["entry_id"] = config_entry.entry_id
        power_w = params.get("power_w")
        if power_w is not None:
            service_data["power_w"] = int(power_w)
        if _is_tesla_battery(config_entry):
            response = await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_DISCHARGE,
                service_data,
                blocking=True,
                return_response=True,
            )
            if not isinstance(response, Mapping) or response.get("success") is not True:
                error = response.get("error") if isinstance(response, Mapping) else None
                _LOGGER.warning(
                    "Tesla force discharge automation was not confirmed%s",
                    f": {error}" if error else "",
                )
                return False
        else:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_DISCHARGE,
                service_data,
                blocking=True,
            )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to activate force discharge: {e}")
        return False


async def _action_force_charge(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Force battery charge for a specified duration."""
    # Web app stores as "minutes", mobile app as "duration_minutes", HA automations as "duration"
    duration = params.get("duration") or params.get("duration_minutes") or params.get("minutes", 60)

    from ..const import DOMAIN, SERVICE_FORCE_CHARGE

    try:
        service_data: Dict[str, Any] = {"duration": duration, "source": "automation"}
        if config_entry.options.get("battery_system", config_entry.data.get("battery_system")) == "amber_smartshift":
            service_data["entry_id"] = config_entry.entry_id
        power_w = params.get("power_w")
        if power_w is not None:
            service_data["power_w"] = int(power_w)
        if _is_tesla_battery(config_entry):
            response = await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_CHARGE,
                service_data,
                blocking=True,
                return_response=True,
            )
            if not isinstance(response, Mapping) or response.get("success") is not True:
                error = response.get("error") if isinstance(response, Mapping) else None
                _LOGGER.warning(
                    "Tesla force charge automation was not confirmed%s",
                    f": {error}" if error else "",
                )
                return False
        else:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_CHARGE,
                service_data,
                blocking=True,
            )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to activate force charge: {e}")
        return False


async def _action_enable_optimizer(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> bool:
    """Enable the LP optimizer via opt_coordinator.set_settings().

    Uses the same code path as the mobile app to avoid triggering a full
    integration reload. The set_settings() method sets _skip_reload before
    updating the config entry, so the options listener skips the reload.
    """
    from ..const import DOMAIN

    try:
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        opt_coordinator = entry_data.get("optimization_coordinator")
        if opt_coordinator:
            await opt_coordinator.set_settings({"enabled": True})
            _LOGGER.info("Optimizer enabled via automation action (set_settings path)")
        else:
            # Fallback: no coordinator exists because Smart Optimization was
            # disabled at setup. Persist enabled state and let the options
            # listener reload so setup can create the coordinator.
            from ..const import CONF_OPTIMIZATION_ENABLED, CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_POWERSYNC
            new_data = dict(config_entry.data)
            new_options = dict(config_entry.options)
            new_data[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_POWERSYNC
            new_options[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_POWERSYNC
            new_options[CONF_OPTIMIZATION_ENABLED] = True
            hass.config_entries.async_update_entry(config_entry, data=new_data, options=new_options)
            _LOGGER.info("Optimizer enabled via automation action (direct config path; reload required)")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to enable optimizer: {e}")
        return False


async def _action_disable_optimizer(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> bool:
    """Disable the LP optimizer and restore normal battery operation.

    Uses opt_coordinator.set_settings() to avoid triggering a full
    integration reload (same path as the mobile app).
    """
    from ..const import DOMAIN, SERVICE_RESTORE_NORMAL

    try:
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        opt_coordinator = entry_data.get("optimization_coordinator")
        if opt_coordinator:
            await opt_coordinator.set_settings({"enabled": False})
            _LOGGER.info("Optimizer disabled via automation action (set_settings path)")
        else:
            # Fallback: no coordinator, update config directly with skip flag
            entry_data["_skip_reload"] = True
            from ..const import CONF_OPTIMIZATION_ENABLED, CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE
            new_data = dict(config_entry.data)
            new_options = dict(config_entry.options)
            new_data[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_NATIVE
            new_options[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_NATIVE
            new_options[CONF_OPTIMIZATION_ENABLED] = False
            hass.config_entries.async_update_entry(config_entry, data=new_data, options=new_options)
            _LOGGER.info("Optimizer disabled via automation action (direct config path)")
        # Restore normal battery operation so the battery isn't stuck in a forced mode
        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_RESTORE_NORMAL,
                {"source": "automation", "_native_control": True},
                blocking=True,
            )
        except Exception as restore_err:
            _LOGGER.warning(f"disable_optimizer: restore_normal failed (non-fatal): {restore_err}")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to disable optimizer: {e}")
        return False


async def _action_curtail_inverter(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Curtail AC-coupled solar inverter (works for both Tesla and Sigenergy)."""
    from ..const import DOMAIN, SERVICE_CURTAIL_INVERTER

    # Service expects "mode": "load_following" or "shutdown"
    # Accept both "mode" and "curtailment_mode" for flexibility
    # Default to "load_following" (limit to home load / zero-export)
    mode = params.get("mode") or params.get("curtailment_mode", "load_following")

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CURTAIL_INVERTER,
            {"mode": mode},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to curtail inverter: {e}")
        return False


async def _action_send_notification(
    hass: HomeAssistant,
    params: Dict[str, Any]
) -> bool:
    """Send push notification via Expo Push API to the PowerSync mobile app."""
    message = params.get("message", "Automation triggered")
    title = params.get("title", "PowerSync")

    try:
        # Send push notification to PowerSync app via Expo Push API
        await _send_expo_push(hass, title, message, notification_type="automation")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to send notification: {e}")
        return False


async def _send_expo_push(
    hass: HomeAssistant,
    title: str,
    message: str,
    *,
    notification_type: str | None = None,
    category_id: str | None = None,
    data: dict | None = None,
) -> None:
    """Send an Expo push to devices that accept this notification type.

    ``category_id`` selects the app's action buttons; ``data`` reaches the app
    when the notification or one of its buttons is tapped.
    """
    from ..const import DOMAIN
    import aiohttp

    _LOGGER.info(f"📱 PUSH DEBUG: Attempting to send notification - Title: '{title}', Message: '{message}'")

    # Get registered push tokens
    push_tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {})
    if not push_tokens:
        _LOGGER.warning("📱 PUSH DEBUG: No push tokens registered in hass.data[DOMAIN]['push_tokens'], skipping notification")
        return

    _LOGGER.info(f"📱 PUSH DEBUG: Found {len(push_tokens)} registered push token(s)")

    if notification_type is not None:
        from ..notification_preferences import push_notification_enabled

    # Prepare messages for Expo Push API
    messages = []
    skipped_tokens = 0
    for _device_id, token_data in push_tokens.items():
        token = token_data.get("token")
        if (
            notification_type is not None and token
            and not push_notification_enabled(hass, token, notification_type)
        ):
            continue
        platform = token_data.get("platform", "unknown")
        device = token_data.get("device_name", "unknown")
        registered_at = token_data.get("registered_at", "unknown")
        _LOGGER.info(
            "📱 PUSH DEBUG: Token entry - platform=%s, device=%s, registered_at=%s",
            platform,
            device,
            registered_at,
        )

        if token and token.startswith("ExponentPushToken"):
            messages.append({
                "to": token,
                "title": title,
                "body": message,
                "sound": "default",
                "priority": "high",
                "channelId": "default",  # Android channel ID
                **({"categoryId": category_id} if category_id else {}),
                **({"data": data} if data else {}),
            })
            _LOGGER.info(f"📱 PUSH DEBUG: Including token for {device} ({platform})")
        else:
            skipped_tokens += 1
            _LOGGER.warning(
                "📱 PUSH DEBUG: Skipping invalid push token for %s (%s)",
                device,
                platform,
            )

    if not messages:
        _LOGGER.debug("No eligible push devices (skipped %d invalid tokens)", skipped_tokens)
        return

    _LOGGER.info(f"📱 PUSH DEBUG: Sending {len(messages)} message(s) to Expo Push API")

    # Send to Expo Push API
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://exp.host/--/api/v2/push/send",
                json=messages,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                },
            ) as response:
                response_text = await response.text()
                _LOGGER.info(f"📱 PUSH DEBUG: Expo API response status: {response.status}")
                _LOGGER.info(f"📱 PUSH DEBUG: Expo API response body: {response_text}")

                if response.status == 200:
                    try:
                        result = await response.json()
                        # Check individual ticket status
                        data = result.get("data", [])
                        for i, ticket in enumerate(data):
                            status = ticket.get("status")
                            ticket_id = ticket.get("id", "no-id")
                            if status == "ok":
                                _LOGGER.info(f"📱 PUSH DEBUG: Ticket {i+1}/{len(data)} - SUCCESS (id={ticket_id})")
                            else:
                                # Error in ticket
                                error_msg = ticket.get("message", "unknown error")
                                error_details = ticket.get("details", {})
                                _LOGGER.error(f"📱 PUSH DEBUG: Ticket {i+1}/{len(data)} - FAILED: {error_msg}")
                                _LOGGER.error(f"📱 PUSH DEBUG: Error details: {error_details}")
                                # Common errors:
                                # - DeviceNotRegistered: FCM token is invalid/expired
                                # - MessageTooBig: Payload too large
                                # - MessageRateExceeded: Too many messages
                                # - MismatchSenderId: FCM sender ID mismatch
                                # - InvalidCredentials: FCM credentials not configured in Expo
                                if "InvalidCredentials" in str(error_details) or "InvalidCredentials" in error_msg:
                                    _LOGGER.error("📱 PUSH DEBUG: ⚠️ FCM credentials may not be configured in Expo! "
                                                "Upload google-services.json to Expo for Android push notifications.")
                                if "DeviceNotRegistered" in str(error_details) or "DeviceNotRegistered" in error_msg:
                                    _LOGGER.error("📱 PUSH DEBUG: ⚠️ Device token is no longer valid. "
                                                "App may need to re-register for push notifications.")
                    except Exception as parse_err:
                        _LOGGER.error(f"📱 PUSH DEBUG: Failed to parse Expo response: {parse_err}")
                else:
                    _LOGGER.error(f"📱 PUSH DEBUG: Expo Push API HTTP error: {response.status} - {response_text}")
    except Exception as e:
        _LOGGER.error(f"📱 PUSH DEBUG: Exception sending Expo push notification: {e}", exc_info=True)


async def _action_set_grid_export(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set grid export rule (Tesla only)."""
    from ..const import DOMAIN, SERVICE_SET_GRID_EXPORT
    if not _is_tesla_battery(config_entry):
        _LOGGER.debug("set_grid_export not supported for non-Tesla systems")
        return None

    # Accept both "rule" and "grid_export_rule" for flexibility
    rule = params.get("rule") or params.get("grid_export_rule")
    if not rule:
        _LOGGER.error("set_grid_export: missing rule parameter")
        return False

    valid_rules = ["never", "pv_only", "battery_ok"]
    if rule not in valid_rules:
        _LOGGER.error(f"set_grid_export: invalid rule '{rule}'")
        return False

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_GRID_EXPORT,
            {"rule": rule, "source": "automation"},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set grid export: {e}")
        return False


async def _action_set_grid_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Enable or disable grid charging (Tesla only)."""
    if _is_sigenergy(config_entry):
        _LOGGER.warning("set_grid_charging not supported for Sigenergy")
        return False

    from ..const import DOMAIN, SERVICE_SET_GRID_CHARGING

    enabled = params.get("enabled", True)

    try:
        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_GRID_CHARGING,
            {"enabled": enabled, "source": "automation"},
            blocking=True,
            return_response=True,
        )
        return isinstance(response, dict) and response.get("success") is True
    except Exception as e:
        _LOGGER.error(f"Failed to set grid charging: {e}")
        return False


async def _action_set_storm_watch(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Enable or disable Tesla Storm Watch via the set_storm_watch service."""
    from ..const import DOMAIN

    enabled = bool(params.get("enabled", True))
    try:
        await hass.services.async_call(
            DOMAIN, "set_storm_watch", {"enabled": enabled}, blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set Storm Watch: {e}")
        return False


async def _action_set_off_grid_ev_reserve(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Set off-grid vehicle charging reserve percent."""
    from ..const import DOMAIN

    percent = params.get("off_grid_ev_reserve_percent")
    if percent is None:
        percent = params.get("percent")
    if percent is None:
        _LOGGER.error("set_off_grid_ev_reserve: missing percent parameter")
        return False
    try:
        percent = int(percent)
    except (ValueError, TypeError):
        _LOGGER.error("set_off_grid_ev_reserve: invalid percent %r", percent)
        return False
    percent = max(0, min(100, percent))

    try:
        await hass.services.async_call(
            DOMAIN, "set_off_grid_ev_reserve", {"percent": percent}, blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set off-grid EV reserve: {e}")
        return False


async def _action_set_vpp_enrollment(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Enroll or unenroll the site in a Tesla VPP / grid-services program."""
    from ..const import DOMAIN

    program_id = params.get("vpp_program_id") or params.get("program_id")
    if not program_id:
        _LOGGER.error("set_vpp_enrollment: missing program_id parameter")
        return False
    # Automation UI reuses the `enabled` key for clarity alongside storm_watch/grid_charging
    enrolled = params.get("enrolled")
    if enrolled is None:
        enrolled = params.get("enabled", True)
    enrolled = bool(enrolled)

    try:
        await hass.services.async_call(
            DOMAIN,
            "set_vpp_enrollment",
            {"program_id": str(program_id), "enrolled": enrolled},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set VPP enrollment: {e}")
        return False


async def _action_set_amber_forecast_type(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Switch the Amber forecast type (predicted/low/high).

    Updates the config entry options and triggers a TOU sync so the new
    forecast type takes effect immediately.
    """
    from ..const import DOMAIN, CONF_AMBER_FORECAST_TYPE

    forecast_type = params.get("forecast_type", "predicted")
    if forecast_type not in ("predicted", "low", "high"):
        _LOGGER.error("Invalid Amber forecast type: %s (must be predicted, low, or high)", forecast_type)
        return False

    try:
        new_options = dict(config_entry.options)
        new_options[CONF_AMBER_FORECAST_TYPE] = forecast_type
        hass.config_entries.async_update_entry(config_entry, options=new_options)
        _LOGGER.info("Amber forecast type changed to '%s' via automation", forecast_type)

        # Trigger a TOU sync so the new forecast type takes effect immediately
        try:
            await hass.services.async_call(DOMAIN, "sync_tou", {}, blocking=True)
        except Exception:
            pass  # Non-critical — next scheduled sync will pick it up

        return True
    except Exception as e:
        _LOGGER.error("Failed to set Amber forecast type: %s", e)
        return False


async def _action_restore_normal(
    hass: HomeAssistant,
    config_entry: ConfigEntry
) -> bool:
    """Restore normal battery operation (cancel force charge/discharge)."""
    from ..const import DOMAIN, SERVICE_RESTORE_NORMAL

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESTORE_NORMAL,
            {"source": "automation", **({"entry_id": config_entry.entry_id} if config_entry.options.get("battery_system", config_entry.data.get("battery_system")) == "amber_smartshift" else {})},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to restore normal: {e}")
        return False


async def _action_set_charge_rate(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set charge rate limit (Sigenergy only)."""
    if not _is_sigenergy(config_entry):
        _LOGGER.warning("set_charge_rate only supported for Sigenergy")
        return False

    # Accept both "rate" and "rate_limit_kw" for flexibility
    rate_kw = params.get("rate") or params.get("rate_limit_kw")
    if rate_kw is None:
        _LOGGER.error("set_charge_rate: missing rate parameter")
        return False

    controller = await _get_sigenergy_controller(config_entry)
    if not controller:
        _LOGGER.error("set_charge_rate: Sigenergy Modbus not configured")
        return False

    try:
        # Clamp to valid range (0-10 kW typical)
        rate_kw = max(0, min(10, float(rate_kw)))
        result = await controller.set_charge_rate_limit(rate_kw)
        if result:
            _LOGGER.info(f"Set charge rate limit to {rate_kw} kW")
        return result
    except Exception as e:
        _LOGGER.error(f"Failed to set charge rate: {e}")
        return False
    finally:
        await controller.disconnect()


async def _action_set_discharge_rate(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set discharge rate limit (Sigenergy only)."""
    if not _is_sigenergy(config_entry):
        _LOGGER.warning("set_discharge_rate only supported for Sigenergy")
        return False

    # Accept both "rate" and "rate_limit_kw" for flexibility
    rate_kw = params.get("rate") or params.get("rate_limit_kw")
    if rate_kw is None:
        _LOGGER.error("set_discharge_rate: missing rate parameter")
        return False

    controller = await _get_sigenergy_controller(config_entry)
    if not controller:
        _LOGGER.error("set_discharge_rate: Sigenergy Modbus not configured")
        return False

    try:
        # Clamp to valid range (0-10 kW typical)
        rate_kw = max(0, min(10, float(rate_kw)))
        result = await controller.set_discharge_rate_limit(rate_kw)
        if result:
            _LOGGER.info(f"Set discharge rate limit to {rate_kw} kW")
        return result
    except Exception as e:
        _LOGGER.error(f"Failed to set discharge rate: {e}")
        return False
    finally:
        await controller.disconnect()


async def _action_set_export_limit(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set export power limit (Sigenergy only)."""
    if not _is_sigenergy(config_entry):
        _LOGGER.warning("set_export_limit only supported for Sigenergy")
        return False

    # Accept both "limit" and "export_limit_kw" for flexibility
    # None means unlimited
    limit_kw = params.get("limit") or params.get("export_limit_kw")

    controller = await _get_sigenergy_controller(config_entry)
    if not controller:
        _LOGGER.error("set_export_limit: Sigenergy Modbus not configured")
        return False

    try:
        if limit_kw is None:
            # Unlimited export
            result = await controller.restore_export_limit()
            _LOGGER.info("Restored unlimited export")
        else:
            # Clamp to valid range (0-10 kW typical)
            limit_kw = max(0, min(10, float(limit_kw)))
            result = await controller.set_export_limit(limit_kw)
            _LOGGER.info(f"Set export limit to {limit_kw} kW")
        return result
    except Exception as e:
        _LOGGER.error(f"Failed to set export limit: {e}")
        return False
    finally:
        await controller.disconnect()


async def _action_restore_inverter(
    hass: HomeAssistant,
    config_entry: ConfigEntry
) -> bool:
    """Restore inverter to normal operation."""
    from ..const import DOMAIN, SERVICE_RESTORE_INVERTER

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESTORE_INVERTER,
            {},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to restore inverter: {e}")
        return False


# =============================================================================
# EV Charging Actions (Tesla Fleet/Teslemetry or Tesla BLE via Home Assistant)
# =============================================================================


def _pre_charge_wake_entity(params: Dict[str, Any]) -> str:
    """Return the configured pre-charge wake entity, if any."""
    for key in PRE_CHARGE_WAKE_ENTITY_KEYS:
        value = str(params.get(key) or "").strip()
        if value:
            return value
    return ""


def _has_pre_charge_wake(params: Dict[str, Any]) -> bool:
    """Return whether a charger start should run a wake sequence first."""
    return bool(_pre_charge_wake_entity(params))


def _pre_charge_wake_duration(params: Dict[str, Any]) -> int:
    """Return the wake hold duration in seconds, clamped to a safe range."""
    raw_value = None
    for key in PRE_CHARGE_WAKE_DURATION_KEYS:
        if params.get(key) is not None:
            raw_value = params.get(key)
            break

    if raw_value is None:
        raw_value = DEFAULT_PRE_CHARGE_WAKE_DURATION_SECONDS

    try:
        seconds = int(float(raw_value))
    except (TypeError, ValueError):
        seconds = DEFAULT_PRE_CHARGE_WAKE_DURATION_SECONDS

    return max(0, min(MAX_PRE_CHARGE_WAKE_DURATION_SECONDS, seconds))


def _split_pre_charge_wake_service(
    entity_domain: str,
    configured: Any,
    default_domain: str,
    default_service: str,
) -> tuple[str, str]:
    """Resolve a wake service override into HA service domain/name."""
    value = str(configured or "").strip()
    if not value:
        return default_domain, default_service

    if "." in value:
        service_domain, service = value.split(".", 1)
    else:
        service_domain, service = entity_domain, value

    return service_domain.strip(), service.strip()


def _pre_charge_wake_service_data(params: Dict[str, Any], key: str) -> dict:
    """Return optional extra service data for the wake service."""
    value = params.get(key)
    return dict(value) if isinstance(value, dict) else {}


def _default_pre_charge_wake_services(
    entity_domain: str,
    params: Dict[str, Any],
) -> tuple[tuple[str, str], tuple[str, str] | None]:
    """Return default on/off service calls for a wake entity."""
    if entity_domain == "button":
        on_default = ("button", "press")
        off_default = None
    elif entity_domain in ("script", "scene"):
        on_default = (entity_domain, "turn_on")
        off_default = None
    else:
        on_default = (entity_domain, "turn_on")
        off_default = (entity_domain, "turn_off")

    on_service = _split_pre_charge_wake_service(
        entity_domain,
        params.get("pre_charge_wake_on_service"),
        on_default[0],
        on_default[1],
    )

    off_override = params.get("pre_charge_wake_off_service")
    if str(off_override or "").strip().lower() in ("none", "skip", "disabled"):
        off_service = None
    elif off_default is None and not off_override:
        off_service = None
    else:
        fallback = off_default or (entity_domain, "turn_off")
        off_service = _split_pre_charge_wake_service(
            entity_domain,
            off_override,
            fallback[0],
            fallback[1],
        )

    return on_service, off_service


async def _run_pre_charge_wake_sequence(
    hass: HomeAssistant,
    params: Dict[str, Any],
    charger_type: str,
) -> bool:
    """Run an optional EV wake action before enabling a non-Tesla charger."""
    entity_id = _pre_charge_wake_entity(params)
    if not entity_id:
        return True

    if params.get(PRE_CHARGE_WAKE_DONE_KEY) == entity_id:
        return True

    if "." not in entity_id:
        _LOGGER.error("Pre-charge wake entity is invalid: %s", entity_id)
        return False

    state = hass.states.get(entity_id)
    if state is None:
        _LOGGER.error("Pre-charge wake entity not found: %s", entity_id)
        return False

    entity_domain = entity_id.split(".", 1)[0]
    on_service, off_service = _default_pre_charge_wake_services(entity_domain, params)
    duration_seconds = _pre_charge_wake_duration(params)

    try:
        on_data = {"entity_id": entity_id}
        on_data.update(_pre_charge_wake_service_data(params, "pre_charge_wake_on_service_data"))
        off_data = {"entity_id": entity_id}
        off_data.update(_pre_charge_wake_service_data(params, "pre_charge_wake_off_service_data"))
        if (
            _targets_tesla_ble_connection(hass, on_data.get("entity_id"))
            or (off_service is not None and _targets_tesla_ble_connection(hass, off_data.get("entity_id")))
        ):
            _LOGGER.error("Pre-charge wake cannot control a Tesla Bluetooth connection switch")
            return False
        await hass.services.async_call(
            on_service[0],
            on_service[1],
            on_data,
            blocking=True,
        )
        _LOGGER.info(
            "Pre-charge wake: called %s.%s for %s before %s start",
            on_service[0],
            on_service[1],
            entity_id,
            charger_type,
        )

        if duration_seconds > 0:
            await asyncio.sleep(duration_seconds)

        if off_service is not None:
            if _targets_tesla_ble_connection(hass, off_data.get("entity_id")):
                _LOGGER.error("Pre-charge wake cleanup targeted a Tesla Bluetooth connection switch")
                return False
            await hass.services.async_call(
                off_service[0],
                off_service[1],
                off_data,
                blocking=True,
            )
            _LOGGER.info(
                "Pre-charge wake: called %s.%s for %s",
                off_service[0],
                off_service[1],
                entity_id,
            )

        params[PRE_CHARGE_WAKE_DONE_KEY] = entity_id
        return True
    except Exception as err:
        _LOGGER.error("Pre-charge wake failed for %s: %s", entity_id, err)
        return False


def _ocpp_charger_ready_for_wake(
    hass: HomeAssistant,
    charger_id: str,
) -> tuple[bool, str | None]:
    """Return whether an OCPP connector appears to have a vehicle plugged in."""
    connector_state = hass.states.get(f"sensor.{charger_id}_status_connector")
    if not connector_state or connector_state.state in ("unavailable", "unknown"):
        return True, None

    if connector_state.state.lower() in ("available", "disconnected"):
        return False, "Vehicle is not plugged in"

    return True, None


def _ocpp_charger_base_and_connector(charger_id: str) -> tuple[str, int | None]:
    """Return HACS OCPP base charge-point id and optional connector id."""
    from .ocpp_status import split_hacs_ocpp_connector_prefix

    return split_hacs_ocpp_connector_prefix(str(charger_id))


async def _call_hacs_ocpp_charger_state(
    hass: HomeAssistant,
    charger_id: str,
    service_name: str,
    state: bool,
) -> Optional[bool]:
    """Call HACS OCPP CentralSystem directly when available.

    The HA switch service path is optimistic from PowerSync's perspective: it
    does not return the charge point's RemoteStart/RemoteStop result. The
    CentralSystem API does, so prefer it when present.
    """
    base_id, connector_id = _ocpp_charger_base_and_connector(charger_id)
    target_connector = connector_id or 1
    found_api = False

    for central_system in (hass.data.get("ocpp") or {}).values():
        if not hasattr(central_system, "set_charger_state"):
            continue
        found_api = True
        try:
            success = await central_system.set_charger_state(
                base_id,
                service_name,
                state,
                connector_id=target_connector,
            )
            if success:
                return True
        except Exception as err:
            _LOGGER.error(
                "OCPP charger %s %s failed through HACS OCPP API: %s",
                charger_id,
                service_name,
                err,
            )

    if found_api:
        return False
    return None


async def _start_ocpp_charging(hass: HomeAssistant, charger_id: str) -> bool:
    """Start charging on an OCPP charger via its HA switch entity.

    When the connector is in "Finishing" (the post-stop state some chargers
    sit in until the cable is unplugged), a plain turn_on can be a no-op:
    HACS lbbrhzn/ocpp's charge_control switch caches its is_on state and the
    underlying RemoteStartTransaction never gets sent. Toggle off→on first
    in that case to force a fresh RemoteStartTransaction.
    """
    entity_id = f"switch.{charger_id}_charge_control"
    state = hass.states.get(entity_id)
    if not state:
        _LOGGER.error("OCPP start: entity %s not found", entity_id)
        return False

    connector_state = hass.states.get(f"sensor.{charger_id}_status_connector")
    needs_reset = (
        connector_state is not None
        and connector_state.state.lower() == "finishing"
    )
    if str(state.state).lower() == "on" and not needs_reset:
        _LOGGER.debug(
            "OCPP charger %s: %s already on; skipping duplicate start",
            charger_id,
            entity_id,
        )
        return True

    direct_result = await _call_hacs_ocpp_charger_state(
        hass,
        str(charger_id),
        "service_charge_start",
        True,
    )
    if direct_result is True:
        _LOGGER.info("OCPP charger %s: start charging via HACS OCPP API", charger_id)
        return True
    if direct_result is False:
        _LOGGER.warning("OCPP charger %s rejected remote start", charger_id)
        return False

    try:
        if needs_reset:
            try:
                await hass.services.async_call(
                    "switch", "turn_off", {"entity_id": entity_id}, blocking=True
                )
                await asyncio.sleep(1)
            except Exception as off_err:
                _LOGGER.debug("OCPP pre-start reset turn_off failed for %s: %s", charger_id, off_err)
        await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
        if needs_reset:
            _LOGGER.info(
                "OCPP charger %s: start charging via %s (reset from Finishing)",
                charger_id, entity_id,
            )
        else:
            _LOGGER.info("OCPP charger %s: start charging via %s", charger_id, entity_id)
        return True
    except Exception as e:
        _LOGGER.error("OCPP start charging failed for %s: %s", charger_id, e)
        return False


async def _stop_ocpp_charging(hass: HomeAssistant, charger_id: str) -> bool:
    """Stop charging on an OCPP charger via its HA switch entity."""
    entity_id = f"switch.{charger_id}_charge_control"
    state = hass.states.get(entity_id)
    if not state:
        _LOGGER.error("OCPP stop: entity %s not found", entity_id)
        return False
    direct_result = await _call_hacs_ocpp_charger_state(
        hass,
        str(charger_id),
        "service_charge_stop",
        False,
    )
    if direct_result is True:
        _LOGGER.info("OCPP charger %s: stop charging via HACS OCPP API", charger_id)
        return True
    if direct_result is False:
        _LOGGER.warning("OCPP charger %s rejected remote stop", charger_id)
        return False

    try:
        await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
        _LOGGER.info("OCPP charger %s: stop charging via %s", charger_id, entity_id)
        return True
    except Exception as e:
        _LOGGER.error("OCPP stop charging failed for %s: %s", charger_id, e)
        return False


def _find_ocpp_current_limit_entity(hass: HomeAssistant, charger_id: str) -> Optional[str]:
    """Find a HACS OCPP number entity that can set a charger's current limit."""
    charger_key = str(charger_id).lower()
    current_keys = (
        "maximum_current",
        "max_current",
        "current_limit",
        "charging_current",
        "charge_current",
        "current",
        "amps",
    )

    def _matches(entity_id: str) -> bool:
        entity_lower = entity_id.lower()
        if not entity_lower.startswith("number."):
            return False
        object_id = entity_lower.split(".", 1)[1]
        if not object_id.startswith(f"{charger_key}_"):
            return False
        return any(key in object_id for key in current_keys)

    candidates: List[str] = []

    try:
        entity_reg = er.async_get(hass)
        for entity in entity_reg.entities.values():
            if getattr(entity, "platform", None) != "ocpp":
                continue
            if _matches(entity.entity_id):
                candidates.append(entity.entity_id)
    except Exception:
        pass

    if not candidates:
        try:
            for entity_id in hass.states.async_entity_ids("number"):
                if _matches(entity_id):
                    candidates.append(entity_id)
        except Exception:
            pass

    if not candidates:
        return None

    def _priority(entity_id: str) -> int:
        object_id = entity_id.lower().split(".", 1)[1]
        for idx, key in enumerate(current_keys):
            if object_id.endswith(key) or f"_{key}_" in object_id:
                return idx
        return len(current_keys)

    return sorted(set(candidates), key=_priority)[0]


def _generic_charger_ready_for_start(
    hass: HomeAssistant,
    params: Dict[str, Any],
) -> tuple[bool, str | None]:
    """Return whether a generic charger appears to have a vehicle connected."""
    status_entity = params.get("charger_status_entity")
    if not status_entity:
        return True, None

    state = hass.states.get(status_entity)
    if not state or state.state in ("unavailable", "unknown"):
        return True, None

    status_lower = state.state.lower()
    if status_lower not in (
        "available",
        "disconnected",
        "not_plugged_in",
        "unplugged",
    ):
        return True, None

    car_present_states = {
        "preparing",
        "charging",
        "suspendedev",
        "suspendedevse",
        "suspended_ev",
        "suspended_evse",
        "finishing",
    }
    car_on_connector = any(
        s.state.lower() in car_present_states
        for s in hass.states.async_all()
        if s.entity_id.startswith("sensor.")
        and s.entity_id.endswith("_status_connector")
        and s.state not in ("unavailable", "unknown")
    )
    if car_on_connector:
        _LOGGER.debug(
            "Generic charger: %s=%s but connector shows car present",
            status_entity,
            state.state,
        )
        return True, None

    return False, "Vehicle is not plugged in"


def _get_zaptec_standalone(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
) -> Optional[Dict[str, Any]]:
    """Return the configured Zaptec standalone client and cached charger state."""
    from ..const import (
        CONF_ZAPTEC_CHARGER_ID,
        CONF_ZAPTEC_INSTALLATION_ID_CLOUD,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
    )

    candidates = [config_entry] if config_entry is not None else []
    try:
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry is not config_entry:
                candidates.append(entry)
    except Exception:
        pass

    for entry in candidates:
        opts = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
        if not (
            opts.get(CONF_ZAPTEC_STANDALONE_ENABLED)
            and opts.get(CONF_ZAPTEC_USERNAME)
        ):
            continue

        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        client = entry_data.get("zaptec_client")
        charger_id = opts.get(CONF_ZAPTEC_CHARGER_ID, "")
        if not client or not charger_id:
            continue

        return {
            "client": client,
            "charger_id": charger_id,
            "installation_id": opts.get(CONF_ZAPTEC_INSTALLATION_ID_CLOUD, ""),
            "cached_state": entry_data.get("zaptec_cached_state", {}),
        }

    return None


def _zaptec_state_value(cached_state: Dict[str, Any], key: str, default: Any = None) -> Any:
    """Read Zaptec cached state defensively; tests use simple dict stubs."""
    value = cached_state.get(key, default)
    return default if value is None else value


async def _set_zaptec_charging_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    amps: int,
) -> bool:
    """Set Zaptec standalone installation current."""
    zaptec = _get_zaptec_standalone(hass, config_entry)
    if not zaptec:
        _LOGGER.error("Zaptec set amps: standalone charger is not configured")
        return False

    installation_id = zaptec.get("installation_id")
    if not installation_id:
        _LOGGER.error("Zaptec set amps: no installation ID configured")
        return False

    target_amps = max(0, min(80, int(amps)))
    try:
        if not await zaptec["client"].validate_charger_installation(
            zaptec["charger_id"], installation_id,
        ):
            _LOGGER.warning("Zaptec set amps: configured installation could not be verified for this charger")
            return False
        await zaptec["client"].set_installation_current(installation_id, target_amps)
        _LOGGER.info("Zaptec charger set to %dA", target_amps)
        return True
    except Exception as e:
        _LOGGER.error("Zaptec set amps failed: %s", e)
        return False


async def _start_zaptec_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    amps: Optional[int] = None,
    params: Dict[str, Any] | None = None,
) -> bool:
    """Start Zaptec standalone charging with state-aware command selection."""
    from ..zaptec_state import zaptec_power_draw

    zaptec = _get_zaptec_standalone(hass, config_entry)
    if not zaptec:
        _LOGGER.error("Zaptec start: standalone charger is not configured")
        return False

    cached_state = zaptec.get("cached_state") or {}
    charger_mode = str(_zaptec_state_value(cached_state, "charger_operation_mode", "")).lower()
    drawing_power = zaptec_power_draw(cached_state) is True
    waiting = charger_mode in ("connected_waiting", "charging")
    if not drawing_power and (
        cached_state.get("schedule_active") or not (waiting or charger_mode == "charging_paused")
    ):
        _LOGGER.info("Zaptec start deferred: charger mode %s is not startable", charger_mode or "unknown")
        return False

    target_amps = int(amps) if amps is not None else None

    if drawing_power:
        if target_amps is not None:
            return await _set_zaptec_charging_amps(hass, config_entry, target_amps)
        _LOGGER.info("Zaptec charger is already charging")
        return True

    if params is not None and not await _run_pre_charge_wake_sequence(hass, params, "zaptec"):
        return False

    if waiting:
        if not await _set_zaptec_charging_amps(hass, config_entry, target_amps or 16):
            _LOGGER.warning("Zaptec start: waiting charger could not be assigned current")
            return False
        _LOGGER.info("Zaptec charger waiting: set installation current instead of resume")
    else:
        try:
            if target_amps is not None and zaptec.get("installation_id"):
                if not await _set_zaptec_charging_amps(hass, config_entry, target_amps):
                    return False
            await zaptec["client"].resume_charging(zaptec["charger_id"])
            _LOGGER.info("Zaptec resume accepted; waiting for charger power")
        except Exception as e:
            _LOGGER.error("Zaptec start charging failed: %s", e)
            return False

    if params is not None:
        params["_zaptec_pending_start"] = True
    return True


async def _stop_zaptec_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    *,
    pending_start: bool = False,
) -> bool:
    """Stop Zaptec standalone charging, treating already-idle states as success."""
    from ..zaptec_state import zaptec_charge_state

    zaptec = _get_zaptec_standalone(hass, config_entry)
    if not zaptec:
        _LOGGER.error("Zaptec stop: standalone charger is not configured")
        return False

    cached_state = zaptec.get("cached_state") or {}
    charger_mode = str(_zaptec_state_value(cached_state, "charger_operation_mode", "")).lower()
    charge_state = zaptec_charge_state(cached_state)
    if charge_state is False and (
        not pending_start or charger_mode == "disconnected"
    ):
        _LOGGER.info("Zaptec charger already in %s mode, skipping stop command", charger_mode)
        return True
    if charge_state is None and not pending_start:
        _LOGGER.warning("Zaptec stop could not verify charger state")
        return False

    try:
        # Pause with StopChargingFinal, which keeps the charger session
        # authorized so a later ResumeCharging can restart it.  Deauthorizing
        # here would force the owner to re-authorize the charger (app/RFID)
        # after every price-driven stop.
        await zaptec["client"].stop_charging(zaptec["charger_id"])
        _LOGGER.info("Zaptec stop accepted by Cloud API")
        return True
    except Exception as e:
        _LOGGER.error("Zaptec stop charging failed: %s", e)
        return False


def _record_tesla_manual_key_failure(params: Dict[str, Any], error: Exception) -> None:
    """Expose only a recognized authorization failure to the manual UI."""
    failure = params.get("_manual_command_failure")
    if isinstance(failure, dict) and (
        "vehicle did not recognize the key used to authorize command"
        in str(error).lower()
    ):
        failure.update(provider="tesla", code="key_not_paired")


@guard_ev_control
async def _action_start_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Start EV charging via Tesla, OCPP, generic, or Zaptec charger.

    Dispatches based on charger_type parameter. Tesla uses BLE/Fleet API,
    OCPP uses HA switch entities, generic uses configured switch entity,
    Zaptec uses the standalone Cloud client.

    Parameters:
        stop_outside_window: If True, schedule charging to stop at end of time window
    """
    # A controller may retain its params dictionary for a later retry.  The
    # stock-reset hook is one-shot for this concrete positive action, not for
    # the whole managed plan; route-internal retries retain the marker.
    params.pop("_tesla_stock_recovery_attempted", None)
    charger_type = params.get("charger_type", "tesla")

    from .shared_generic_charger import start_allowed
    if not start_allowed(hass, config_entry, params):
        return False

    if charger_type == "tesla" and not params.get("vehicle_vin") and params.get(
        "vehicle_id"
    ) in (None, DEFAULT_VEHICLE_ID):
        # The skip-ownership/manual command seam can call this low-level
        # action directly.  Resolve an anonymous Tesla before any hardware
        # command so it cannot fall back to the first configured device.
        from .ev_charging_planner import _resolve_unspecified_tesla_start_vin

        resolved_vehicle_id = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            None,
        )
        if resolved_vehicle_id is None:
            _LOGGER.info(
                "Tesla EV start blocked because the default loadpoint is not uniquely resolved"
            )
            return False
        params = {
            **params,
            "vehicle_id": resolved_vehicle_id,
            "vehicle_vin": resolved_vehicle_id,
        }

    bind_vehicle(params.get("vehicle_vin") or params.get("vehicle_id"))
    owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    if charger_type == "tesla" and owner_mode:
        from .ev_ownership import owner_family

        if owner_family(owner_mode) != "manual":
            vehicle_id = (
                params.get("vehicle_vin")
                or params.get("vehicle_id")
                or DEFAULT_VEHICLE_ID
            )
            away_location = await _tesla_vehicle_away_location(
                hass,
                config_entry,
                vehicle_id,
                params,
            )
            if away_location:
                _LOGGER.info(
                    "Automated Tesla start blocked for %s because the vehicle is away (%s)",
                    vehicle_id,
                    away_location,
                )
                return False

    if owner_mode == "solar_surplus":
        vehicle_id = params.get("vehicle_vin") or params.get("vehicle_id") or DEFAULT_VEHICLE_ID
        reason = await _dynamic_ev_full_soc_reason(hass, config_entry, vehicle_id, params)
        if reason:
            _LOGGER.info("Solar Surplus start blocked for %s: %s", vehicle_id, reason)
            return False

    # OCPP charger: use HA switch entity
    if charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP start: no charger ID configured")
            return False
        if _has_pre_charge_wake(params):
            entity_id = f"switch.{ocpp_charger_id}_charge_control"
            if not hass.states.get(entity_id):
                _LOGGER.error("OCPP start: entity %s not found", entity_id)
                return False
            ready, block_reason = _ocpp_charger_ready_for_wake(hass, str(ocpp_charger_id))
            if not ready:
                _LOGGER.warning("OCPP pre-charge wake blocked: %s", block_reason)
                return False
            if not await _run_pre_charge_wake_sequence(hass, params, "ocpp"):
                return False
        return await _start_ocpp_charging(hass, ocpp_charger_id)

    # Zaptec standalone charger: use configured Cloud API client
    if charger_type == "zaptec":
        amps = params.get("amps")
        if amps is None:
            amps = params.get("charging_amps")
        return await _start_zaptec_charging(
            hass,
            config_entry,
            int(amps) if amps is not None else None,
            params,
        )

    # Sigenergy EVAC/EVDC direct Modbus charger.
    if charger_type == "sigenergy":
        amps = params.get("amps")
        if amps is None:
            amps = params.get("charging_amps")
        return await _start_sigenergy_charger(
            hass,
            config_entry,
            params,
            int(amps) if amps is not None else None,
        )

    # Generic charger: use configured switch entity
    if charger_type == "generic":
        ready, block_reason = _generic_charger_ready_for_start(hass, params)
        if not ready:
            _LOGGER.warning("Generic charger start blocked: %s", block_reason)
            return False

        switch_entity = (params.get("charger_switch_entity") or "").strip()
        if not switch_entity:
            _LOGGER.error("Generic charger start: no switch entity configured")
            return False
        if _generic_charger_switch_domain(switch_entity) is None:
            _LOGGER.error("Generic charger start: invalid switch entity %s", switch_entity)
            return False
        if not await _run_pre_charge_wake_sequence(hass, params, "generic"):
            return False
        if await _start_generic_charger_switch(hass, switch_entity):
            _LOGGER.info("Generic charger started via %s", switch_entity)
            return True
        return False

    # HA-native charger integrations: Wallbox, Easee, native Zaptec, ev_charger,
    # and similar entities that expose service-domain start/stop methods.
    if _is_ha_native_charger_type(charger_type):
        amps = params.get("amps")
        if amps is None:
            amps = params.get("charging_amps")
        if amps is not None:
            amps_ok = await _set_ha_native_charging_amps(hass, params, int(amps))
            if not amps_ok:
                _LOGGER.debug(
                    "HA-native charger start will continue although current limit update failed"
                )
        if not await _run_pre_charge_wake_sequence(hass, params, str(charger_type)):
            return False
        return await _start_ha_native_charger(hass, params)

    # Tesla charger: existing logic below
    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    stop_outside_window = params.get("stop_outside_window", False)
    # Reconciliation advances the producer generation. Capture this new
    # request's authority afterwards; an older closure must stay revoked.
    await _tesla_reconcile_native_history(hass, config_entry, params)
    request_authority = _tesla_transport_authority(
        hass, config_entry, params, operation="start"
    )
    route = await _tesla_transport_route(hass, config_entry, params, "start")
    if not request_authority():
        _LOGGER.debug("Tesla Start withheld: authority_lost_before_read")
        return False
    recovering_route = route and route.get("kind") in {"blocked", "ha"}
    tessie_wake_anchor = None
    if (
        ev_provider == EV_PROVIDER_TESLA_BLE
        and params.get("_tesla_plan_recovery_attempt")
        and not recovering_route
    ):
        # The durable hold is gone. Require current vehicle evidence from the
        # selected local bridge, then use the normal Start admission below.
        observed = _tesla_ble_recovery_start_state(hass, ble_prefix)
        if observed == "charging":
            return True
        if observed != "stopped":
            params["_tesla_transport_recovery_pending"] = True
            return None
    elif recovering_route or params.get("_tesla_plan_recovery_attempt"):
        # A previous command may already have taken effect. Reconcile its
        # physical state before selecting another write.
        observation = await _fresh_tesla_command_observation(
            hass, config_entry, vehicle_vin, params,
            start_recovery_after=datetime.now(dt_timezone.utc).timestamp(),
        )
        observed = _tesla_observed_command_state(observation)
        if not request_authority():
            _LOGGER.debug("Tesla Start withheld: authority_lost_after_read")
            return None
        if observed == "charging":
            params["_tesla_start_observation"] = observation
            return True
        observation, observed, recovery_ok, tessie_wake_anchor = (
            await _tesla_recovery_wake_read_if_missing(
                hass, config_entry, vehicle_vin, params, route, request_authority,
                observation, observed,
            )
        )
        if not recovery_ok:
            _LOGGER.debug("Tesla Start withheld: recovery_step_failed")
            params["_tesla_transport_recovery_pending"] = True
            return None
        if observed == "charging":
            params["_tesla_start_observation"] = observation
            return True
        route_blocked = bool(route and route.get("kind") == "blocked")
        if (
            not route_blocked
            and observed != "stopped"
            and route
            and route.get("kind") == "ha"
            and ev_provider == EV_PROVIDER_BOTH
        ):
            from ..tesla_ev_recovery import async_release_native_route_bridge_stopped

            if await async_release_native_route_bridge_stopped(
                hass, config_entry, vehicle_vin, authorize=request_authority
            ):
                # The car's own bridge says it is stopped; start over BLE.
                # The released route's wake anchor no longer applies.
                tessie_wake_anchor = None
                route = await _tesla_transport_route(hass, config_entry, params, "start")
                if route and route.get("kind") == "blocked":
                    route_blocked = True
                elif not route or route.get("kind") != "ha":
                    observed = "stopped"
        if route_blocked or observed != "stopped":
            if route_blocked:
                reason = f"route_blocked ({route.get('reason') or 'unspecified'})"
            else:
                reason = "read_unavailable" if observation is None else "read_unconfirmed"
            _LOGGER.debug(
                "Tesla Start withheld: %s (source_charge_timestamp=%s, read=%s)",
                reason,
                getattr(observation, "source_charge_timestamp", None),
                params.get("_tesla_observation_failure")
                or (_tesla_observation_summary(observation) if observation is not None else None),
            )
            params["_tesla_transport_recovery_pending"] = True
            return None
    if route and route.get("kind") == "ha" and ev_provider == EV_PROVIDER_BOTH:
        ev_provider = EV_PROVIDER_FLEET_API

    # Get time window from context
    time_window_start = context.get("time_window_start") if context else None
    time_window_end = context.get("time_window_end") if context else None
    timezone = context.get("timezone", "UTC") if context else "UTC"

    charging_started = False

    # Prefer the free, explicitly paired ESPHome BLE control path.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        params.pop("_tesla_ble_car_refusal", None)
        refused = _tesla_ble_start_refusal_backoff(hass, ble_prefix)
        if refused is not None:
            if params.get("_user_initiated"):
                _tesla_ble_clear_start_refusal(hass, ble_prefix)
            else:
                # The car refused the last Start itself; any route would get
                # the same answer. Wait out the backoff instead of re-sending.
                if _ble_block_report_due(hass, ble_prefix, "start_refusal_backoff"):
                    _LOGGER.info(
                        "Tesla BLE %s: start not sent - %s; retrying later",
                        ble_prefix, refused,
                    )
                params["_tesla_ble_car_refusal"] = refused
                _unmark_boost_start_submitted(params, "start", refused)
                from .ev_ownership import record_ev_refusal

                record_ev_refusal(
                    hass, config_entry, _ev_action_loadpoint_id(params),
                    command="start", reason=refused, source="vehicle",
                )
                return False
        if _is_ble_available(hass, ble_prefix):
            hass.data.setdefault(DOMAIN, {}).setdefault("_ev_ble_start_dispatched_at", {}).pop(ble_prefix, None)
            command_started_at = datetime.now(dt_timezone.utc)
            result, _ = await _run_ble_transport_command(
                hass, config_entry, params, ble_prefix, "start",
                lambda: _run_tesla_legacy_with_authority(
                    request_authority,
                    lambda: _start_ev_charging_ble(
                        hass,
                        ble_prefix,
                        allow_backoff=not bool(params.get("_user_initiated")),
                    ),
                    hass=hass,
                    entity_ids=(TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix),),
                ))
            if result is None:
                if not request_authority():
                    return None
                try:
                    observation = await _fresh_tesla_command_observation(
                        hass, config_entry, vehicle_vin, params)
                except asyncio.CancelledError:
                    await asyncio.shield(_action_stop_ev_charging(
                        hass, config_entry, {**params, "_force_tesla_stop_request": True}))
                    raise
                if not request_authority():
                    return None
                observed = _tesla_observed_command_state(observation)
                if observed == "charging":
                    params["_tesla_start_observation"] = observation
                    result = True
                else:
                    params["_tesla_transport_recovery_pending"] = True
                    return None
            if result:
                charging_started = True
                _tesla_ble_clear_start_refusal(hass, ble_prefix)
            elif params.get("_tesla_ble_car_refusal"):
                # The car itself refused: a cloud or other fallback route
                # would be refused the same way, so do not try one.
                from .ev_ownership import record_ev_refusal

                record_ev_refusal(
                    hass, config_entry, _ev_action_loadpoint_id(params),
                    command="start", reason=params["_tesla_ble_car_refusal"],
                    source="vehicle",
                )
                return False
            elif ev_provider == EV_PROVIDER_TESLA_BLE:
                return False

    # Teslemetry Bluetooth is the next local fallback. Its entity prefix is a
    # VIN, so never apply one vehicle's bridge to a different requested VIN.
    if not charging_started and ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        if not request_authority():
            return None
        found, result = await _run_modern_teslemetry_bluetooth(
            hass, config_entry, params, "start")
        if found and result is None:
            return None
        if found and result:
            charging_started = True
        elif found and ev_provider == EV_PROVIDER_TESLEMETRY_BT:
            return False
        tbt_prefix = _resolve_teslemetry_bt_prefix_for_vehicle(hass, config_entry, vehicle_vin)
        if (not charging_started and not params.get("_tesla_native_router_selected")
                and _is_teslemetry_bt_available(hass, tbt_prefix)):
            result, _ = await _run_teslemetry_bt_transport_command(
                hass,
                config_entry,
                params,
                tbt_prefix,
                "start",
                lambda: _run_tesla_legacy_with_authority(
                    request_authority,
                    lambda: _start_ev_charging_teslemetry_bt(hass, tbt_prefix),
                    hass=hass,
                    entity_ids=(TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix),),
                ),
            )
            if result:
                charging_started = True
            elif ev_provider == EV_PROVIDER_TESLEMETRY_BT:
                return False

    # Use Fleet API
    if not charging_started and ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # Tesla Fleet uses switch.X_charge, not button.X_charge_start
        charge_switch_entity = await _tesla_ha_command_entity(hass, config_entry, params, "start")

        if not charge_switch_entity:
            _LOGGER.error("Could not find Tesla charge switch entity (switch.*charge)")
            return False

        try:
            # Check the selected provider's API credits before attempting
            if not _is_api_credit_available(
                _tesla_credit_scope(hass, charge_switch_entity)
            ):
                _LOGGER.warning("Skipping EV charging start - API credits exhausted, in cooldown period")
                return False

            if tessie_wake_anchor:
                from ..teslemetry_bluetooth_commands import native_command_entity

                # The exact Tessie Wake and subsequent read prepared this
                # source. A different Start entity cannot reuse that proof.
                current_anchor = _tesla_native_binding_identity(
                    _tesla_native_binding(hass, tessie_wake_anchor, vehicle_vin)
                )
                if (
                    current_anchor != route.get("entity_identity")
                    or native_command_entity(hass, tessie_wake_anchor, "start") != charge_switch_entity
                ):
                    params["_tesla_transport_recovery_pending"] = True
                    return None
            elif not await _wake_tesla_ev_for_command(
                hass, vehicle_vin, charge_switch_entity, config_entry.entry_id
            ):
                _LOGGER.warning("Wake failed (possibly due to API credits), skipping charge command")
                return False

            if not request_authority():
                return None
            if await _tesla_ha_command_entity(hass, config_entry, params, "start") != charge_switch_entity:
                return False
            try:
                admitted = await prepare_ev_submission(hass, charge_switch_entity, operation="start")
            except SiteImportAdmissionDenied as error:
                # A Fleet-only route has no earlier local Start to reconcile.
                # This exact admission check runs before the Fleet writer.
                boost_result = params.get("_boost_start_result")
                if ev_provider != EV_PROVIDER_FLEET_API or not isinstance(boost_result, dict):
                    raise
                boost_result["not_submitted"] = str(error)
                return False
            if not admitted:
                return False
            if not request_authority():
                return None
            mutation = await _run_native_tesla_service_command(
                hass,
                config_entry,
                params,
                "start",
                charge_switch_entity,
                "switch",
                "turn_on",
                {"entity_id": charge_switch_entity},
                request_authority,
            )
            if mutation.outcome == "sent_unknown":
                _LOGGER.error("Tesla start outcome is unknown for %s: %s", charge_switch_entity, mutation.error)
                return None
            if mutation.outcome == "rejected":
                if getattr(mutation.error, "site_import_admission_denied", False):
                    raise mutation.error
                return False
            if mutation.outcome != "accepted_unconfirmed":
                return False
            params["_tesla_command_entity_id"] = charge_switch_entity
            params["_tesla_start_live_read_required"] = True
            params["_tesla_allow_plan_recovery"] = True
            _LOGGER.info(f"Started EV charging via {charge_switch_entity}")
            charging_started = True
        except Exception as e:
            if getattr(e, "site_import_admission_denied", False):
                raise
            err_str = str(e).lower()
            # If the car is already charging, treat as success
            if "is_charging" in err_str or "already" in err_str:
                _LOGGER.info(f"EV is already charging — proceeding with session")
                charging_started = True
            elif "complete" in err_str:
                # Vehicle has reached its charge limit — not an error
                _LOGGER.info(f"EV charging is complete (at target SOC) — skipping start")
                return False
            elif "disconnected" in str(e).lower() or "not_plugged" in str(e).lower():
                _LOGGER.info(f"EV not plugged in — skipping start charge")
                return False
            else:
                _LOGGER.error(f"Failed to start EV charging: {e}")
                _record_tesla_manual_key_failure(params, e)

                # Check if this is a credit/payment error
                if _is_api_credit_error(str(e)):
                    _mark_api_credits_exhausted(
                        _tesla_credit_scope(hass, charge_switch_entity)
                    )

                return False

    if not charging_started:
        return False

    # Schedule stop at end of time window if requested
    if stop_outside_window and time_window_end:
        entry_id = config_entry.entry_id

        # Cancel any existing scheduled stop
        if entry_id in _ev_scheduled_stop:
            cancel_func = _ev_scheduled_stop[entry_id].get("cancel")
            if cancel_func:
                cancel_func()
            del _ev_scheduled_stop[entry_id]

        # Calculate when the window ends
        end_datetime = _get_window_end_datetime(time_window_end, time_window_start, timezone)
        if end_datetime:
            scheduled_stop_token = object()

            async def stop_charging_at_window_end(now) -> None:
                """Stop charging when time window ends."""
                current_stop = _ev_scheduled_stop.get(entry_id)
                if (
                    not isinstance(current_stop, dict)
                    or current_stop.get("token") is not scheduled_stop_token
                ):
                    _LOGGER.debug(
                        "Skipping stale EV window-end callback for %s",
                        entry_id,
                    )
                    return
                _LOGGER.info(f"⏰ Time window ended, stopping EV charging")
                stop_success = await _action_stop_ev_charging(hass, config_entry, params)
                if stop_success and not params.get("skip_ownership"):
                    await clear_tracked_ev_charging_session(
                        hass,
                        config_entry,
                        _ev_action_loadpoint_id(params),
                        reason="time window ended",
                    )
                if stop_success:
                    await _send_expo_push(
                        hass, "EV Charging", "Stopped - time window ended",
                        notification_type="ev_charge_stopped",
                    )
                else:
                    # This path uses the non-dynamic stop action, so it does
                    # not pass through the dynamic action's command recorder.
                    # Keep the failed actuator result visible to the shared
                    # command/event pipeline and never announce success.
                    from .ev_ownership import record_ev_command

                    record_ev_command(
                        hass,
                        config_entry,
                        _ev_action_loadpoint_id(params),
                        command="stop",
                        success=False,
                        reason="time window ended; physical stop failed",
                    )
                    _LOGGER.warning(
                        "EV charging stop failed at time-window end for %s",
                        _ev_action_loadpoint_id(params),
                    )
                # Clean up the scheduled stop entry
                current_stop = _ev_scheduled_stop.get(entry_id)
                if (
                    isinstance(current_stop, dict)
                    and current_stop.get("token") is scheduled_stop_token
                ):
                    del _ev_scheduled_stop[entry_id]

            cancel_func = async_track_point_in_time(
                hass,
                stop_charging_at_window_end,
                end_datetime,
            )

            _ev_scheduled_stop[entry_id] = {
                "cancel": cancel_func,
                "end_time": end_datetime,
                "token": scheduled_stop_token,
            }
            _LOGGER.info(f"⚡ EV charging started, will stop at {end_datetime.strftime('%H:%M')}")
        else:
            _LOGGER.warning("Could not parse time window for scheduled stop")

    return True


# "No Power" is not here: charging can still be enabled and resume when the
# charger's power returns, so that Stop must still be sent.
_BLE_STOP_SKIP_STATES = frozenset({"stopped", "complete", "disconnected"})
_BLE_STOP_SKIP_MAX_AGE_SECONDS = 60
_BLE_STOP_SKIP_SETTLE_SECONDS = 5


def _ble_reads_not_charging(hass, config_entry, prefix, vehicle_id) -> str | None:
    """Return the car's state when its bridge freshly reads it stopped.

    The charging state and a 0 kW power packet must both come from the car's
    own bridge, be under a minute old and be newer than PowerSync's last
    command to the car (plus settling), so a just-sent Start is never masked.
    """
    if not prefix:
        return None
    from ..tesla_ble import (
        get_tesla_ble_charge_power_state, get_tesla_ble_charging_state,
        get_tesla_ble_native_sample_time, tesla_ble_states_share_bridge,
    )
    from .ev_ownership import _ownership_loadpoint_id, get_ev_last_commands

    charging = get_tesla_ble_charging_state(hass, prefix)
    power = get_tesla_ble_charge_power_state(hass, prefix)
    if charging is None or power is None or not tesla_ble_states_share_bridge(hass, prefix, charging, power):
        return None
    state = str(charging.state or "").strip().lower().replace(" ", "").replace("_", "")
    if state not in _BLE_STOP_SKIP_STATES:
        return None
    try:
        if float(power.state) != 0:
            return None
    except (TypeError, ValueError):
        return None
    now = datetime.now(dt_timezone.utc)
    sampled = [get_tesla_ble_native_sample_time(hass, item) for item in (charging, power)]
    if any(at is None or (now - at).total_seconds() > _BLE_STOP_SKIP_MAX_AGE_SECONDS for at in sampled):
        return None
    last = get_ev_last_commands(hass, config_entry).get(
        _ownership_loadpoint_id(hass, config_entry, vehicle_id)) or {}
    if last.get("at"):
        try:
            commanded = datetime.fromisoformat(str(last["at"]).replace("Z", "+00:00"))
            if commanded.tzinfo is None:
                commanded = commanded.replace(tzinfo=dt_timezone.utc)
        except (TypeError, ValueError):
            return None
        if any(at <= commanded + timedelta(seconds=_BLE_STOP_SKIP_SETTLE_SECONDS) for at in sampled):
            return None
    return state


_STOP_LOG_REPEAT_SECONDS = 30 * 60


def _log_stop_request(hass: HomeAssistant, config_entry: ConfigEntry, vehicle: Any, reason: Any) -> None:
    """Log a stop request once per reason, not on every 30 s controller tick.

    Live 2026-12-03 the Solar controller re-requested a 0 A stop every cycle,
    logging the same line every 30 s with only the live numbers changing.
    """
    import re
    from .ev_ownership import EV_DECISION_LOGGER

    reason = str(reason)
    # Live figures (kW, %, A) change every tick; compare the reason without them.
    key = re.sub(r"-?\d+(?:\.\d+)?", "#", reason)
    runtime = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    logged = runtime.setdefault("_ev_stop_request_logged", {})
    now = time.monotonic()
    previous = logged.get(str(vehicle))
    if previous and previous[0] == key and now - previous[1] < _STOP_LOG_REPEAT_SECONDS:
        return
    logged[str(vehicle)] = (key, now)
    EV_DECISION_LOGGER.info("EV decision: %s -> stop requested: %s", vehicle, reason)


@guard_ev_control
async def _action_stop_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Stop EV charging via Tesla, OCPP, generic, or Zaptec charger.

    Dispatches based on charger_type parameter.
    Also cancels any scheduled stop from stop_outside_window.
    """
    from .shared_generic_charger import stop_allowed
    if not stop_allowed(hass, config_entry, params):
        return False
    # Every PowerSync stop is visible on a default (WARNING) install with its
    # reason; live 2026-12-02 a stop left no log line at all.
    _log_stop_request(
        hass, config_entry,
        params.get("vehicle_vin") or params.get("vehicle_id") or "EV",
        params.get("stop_reason")
        or params.get("reason")
        or (f"{params.get('owner_mode')} control" if params.get("owner_mode") else "no reason given"),
    )
    entry_id = config_entry.entry_id
    charger_type = params.get("charger_type", "tesla")
    force_tesla_stop_request = bool(
        charger_type == "tesla"
        and params.get("_force_tesla_stop_request")
    )
    # This marker is scoped to one Stop request and suppresses provider
    # fallthrough only after the exact cleanup fallback has handed off.
    params.pop("_tesla_cleanup_fallback_consumed", None)

    # Cancel any scheduled stop
    if not force_tesla_stop_request and entry_id in _ev_scheduled_stop:
        cancel_func = _ev_scheduled_stop[entry_id].get("cancel")
        if cancel_func:
            cancel_func()
            _LOGGER.debug("Cancelled scheduled EV charging stop")
        del _ev_scheduled_stop[entry_id]

    owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    if charger_type == "tesla" and owner_mode and not force_tesla_stop_request:
        from .ev_ownership import owner_family

        if owner_family(owner_mode) != "manual":
            vehicle_id = (
                params.get("vehicle_vin")
                or params.get("vehicle_id")
                or DEFAULT_VEHICLE_ID
            )
            away_location = await _tesla_vehicle_away_location(
                hass,
                config_entry,
                vehicle_id,
                params,
            )
            if away_location:
                _LOGGER.info(
                    "Automated Tesla stop skipped for %s because the vehicle is away (%s)",
                    vehicle_id,
                    away_location,
                )
                return True

    # OCPP charger
    if charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP stop: no charger ID configured")
            return False
        return await _stop_ocpp_charging(hass, ocpp_charger_id)

    # Zaptec standalone charger
    if charger_type == "zaptec":
        return await _stop_zaptec_charging(hass, config_entry)

    # Sigenergy EVAC/EVDC direct Modbus charger
    if charger_type == "sigenergy":
        return await _stop_sigenergy_charger(hass, config_entry, params)

    # Generic charger
    if charger_type == "generic":
        switch_entity = (params.get("charger_switch_entity") or "").strip()
        if not switch_entity:
            _LOGGER.error("Generic charger stop: no switch entity configured")
            return False
        if _generic_charger_switch_domain(switch_entity) is None:
            _LOGGER.error("Generic charger stop: invalid switch entity %s", switch_entity)
            return False
        if not hass.states.get(switch_entity):
            _LOGGER.error("Generic charger stop: switch entity %s is not available", switch_entity)
            return False
        try:
            if not await _stop_generic_charger_switch(hass, switch_entity):
                return False
            _LOGGER.info("Generic charger stopped via %s", switch_entity)
            return True
        except Exception as e:
            _LOGGER.error("Generic charger stop failed: %s", e)
            return False

    # HA-native charger integrations
    if _is_ha_native_charger_type(charger_type):
        return await _stop_ha_native_charger(hass, params)

    # Tesla charger: existing logic below
    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)

    user_initiated = bool(
        params.get("_user_initiated")
        or params.get("manual_stop")
        or params.get("quick_control")
    )
    if (not force_tesla_stop_request and not user_initiated
            and not params.get("stop_untracked") and params.get("_ev_cleanup_only") is not True):
        # Live 2026-12-01: Stops sent to an already stopped car came back
        # unconfirmed and held its commands. Nothing to stop: done.
        idle_state = _ble_reads_not_charging(
            hass, config_entry, ble_prefix, vehicle_vin or params.get("vehicle_id"))
        if idle_state:
            _LOGGER.info(
                "Tesla stop not sent for %s: its BLE bridge freshly reads %s at 0 kW",
                vehicle_vin or params.get("vehicle_id"), idle_state,
            )
            return True
    route = await _tesla_transport_route(hass, config_entry, params, "stop")
    cleanup_authority = _tesla_transport_authority(
        hass, config_entry, params, cleanup=True, operation="stop"
    )
    if route and route.get("kind") == "ha" and ev_provider == EV_PROVIDER_BOTH:
        ev_provider = EV_PROVIDER_FLEET_API
    native_cleanup_handoff = False
    if (
        ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH)
        and params.get("_ev_cleanup_only") is True
    ):
        native_cleanup_handoff = await _tesla_prepare_native_cleanup_handoff(
            hass, config_entry, params
        )
        if native_cleanup_handoff:
            # The handoff claims a temporary negative-only lease after the
            # outer action admission. Reacquire the cleanup authority against
            # that current runtime/lease before the provider handover.
            cleanup_authority = _tesla_transport_authority(
                hass, config_entry, params, cleanup=True, operation="stop"
            )
            # A successful handoff is an exact native-producer cleanup scope.
            # Do not allow a Both-mode request to revisit BLE/Teslemetry-BT
            # merely because the pre-rebind route snapshot was generic.
            ev_provider = EV_PROVIDER_FLEET_API
            route = {
                "kind": "ha",
                "entity_id": params.get("_tesla_native_cleanup_entity_id"),
            }
    async def _dispatch_post_native_handoff() -> bool:
        try:
            charging_entity = await _get_tesla_ev_entity(
                hass, r"sensor\..*_charging(?:_\d+)?$", vehicle_vin
            )
        except BaseException:
            raise
        # A cached noncharging state cannot acknowledge an explicit user stop.
        # Dispatch it and let the actuator result determine success instead.
        if charging_entity and route is None and not force_tesla_stop_request and not user_initiated:
            charging_state = hass.states.get(charging_entity)
            if charging_state and charging_state.state not in ("unavailable", "unknown"):
                state_lower = charging_state.state.lower()
                if state_lower and state_lower != "charging":
                    if params.get("stop_untracked"):
                        _LOGGER.info(
                            "EV charging state is %s, but independent charging "
                            "detection requested an untracked stop; sending the "
                            "stop command",
                            state_lower,
                        )
                    else:
                        _LOGGER.info(
                            "EV is not charging (state: %s) - treating stop as complete",
                            state_lower,
                        )
                        return True

        # Prefer the free, explicitly paired ESPHome BLE control path.
        if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
            local_control = hass.states.get(f"switch.{ble_prefix}_ble_connection")
            strict_cleanup = (ev_provider == EV_PROVIDER_TESLA_BLE
                and route is not None and (local_control is None or local_control.state != "off")
                and hass.states.get(TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)) is not None)
            # A known route/incident is also an owned negative cleanup scope.  It
            # may use the exact charger Stop even when the optional connection
            # switch is off or unavailable; positive wake/mutations remain gated.
            owned_cleanup = (
                route is not None
                and hass.states.get(TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix))
                is not None
            )
            if _is_ble_available(hass, ble_prefix) or strict_cleanup or owned_cleanup:
                # An explicit user stop must always attempt the wake: the shared
                # failed-bridge backoff is armed by the automatic surplus loop and
                # would otherwise discard the command before dispatch.
                cleanup_token = _tesla_ble_cleanup_without_session.set(route is not None)
                try:
                    result, _ = await _run_ble_transport_command(
                        hass, config_entry, params, ble_prefix, "stop",
                        lambda: _run_tesla_legacy_with_authority(
                            cleanup_authority,
                            lambda: _stop_ev_charging_ble(
                                hass,
                                ble_prefix,
                                allow_backoff=not user_initiated,
                            ),
                            hass=hass,
                            entity_ids=(TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix),),
                        ),
                    )
                finally:
                    _tesla_ble_cleanup_without_session.reset(cleanup_token)
                if params.get("_tesla_cleanup_fallback_consumed"):
                    return None
                if result or ev_provider == EV_PROVIDER_TESLA_BLE:
                    return result

        # Teslemetry Bluetooth is the next local, vehicle-specific fallback.
        if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
            found, result = await _run_modern_teslemetry_bluetooth(hass, config_entry, params, "stop")
            if params.get("_tesla_cleanup_fallback_consumed"):
                return None
            if found and (result or ev_provider == EV_PROVIDER_TESLEMETRY_BT):
                return result
            tbt_prefix = _resolve_teslemetry_bt_prefix_for_vehicle(hass, config_entry, vehicle_vin)
            if not params.get("_tesla_native_router_selected") and _is_teslemetry_bt_available(hass, tbt_prefix):
                result, _ = await _run_teslemetry_bt_transport_command(
                    hass,
                    config_entry,
                    params,
                    tbt_prefix,
                    "stop",
                    lambda: _run_tesla_legacy_with_authority(
                    cleanup_authority,
                    lambda: _stop_ev_charging_teslemetry_bt(hass, tbt_prefix),
                    hass=hass,
                    entity_ids=(TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix),),
                    ),
                )
                if params.get("_tesla_cleanup_fallback_consumed"):
                    return None
                if result or ev_provider == EV_PROVIDER_TESLEMETRY_BT:
                    return result

        # Use Fleet API
        if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
            # Tesla Fleet uses switch.X_charge, not button.X_charge_stop
            try:
                charge_switch_entity = await _tesla_ha_command_entity(
                    hass, config_entry, params, "stop"
                )
            except BaseException:
                raise

            if not charge_switch_entity:
                _LOGGER.error("Could not find Tesla charge switch entity (switch.*charge)")
                return False

            # Check the selected provider's API credits before attempting
            if not _is_api_credit_available(
                _tesla_credit_scope(hass, charge_switch_entity)
            ):
                _LOGGER.warning("Skipping EV charging stop - API credits exhausted, in cooldown period")
                return False

            mutation = None
            try:
                # The official Fleet Charge switch owns its own wake-up.  A
                # separate metadata refresh can fail while the registered command
                # entity remains valid, which must not veto cleanup Stop.  Keep the
                # existing preparation for non-Fleet providers.
                command_registration = er.async_get(hass).entities.get(charge_switch_entity)
                if getattr(command_registration, "platform", None) != "tesla_fleet":
                    wake_success = await _wake_tesla_ev_for_command(
                        hass, vehicle_vin, charge_switch_entity, config_entry.entry_id
                    )
                    if not wake_success:
                        _LOGGER.warning("Wake failed (possibly due to API credits), skipping stop charge command")
                        return False

                if await _tesla_ha_command_entity(
                    hass, config_entry, params, "stop"
                ) != charge_switch_entity:
                    return False
                mutation = await _run_native_tesla_service_command(
                    hass,
                    config_entry,
                    params,
                    "stop",
                    charge_switch_entity,
                    "switch",
                    "turn_off",
                    {"entity_id": charge_switch_entity},
                    cleanup_authority,
                )
                if mutation.outcome == "sent_unknown":
                    _LOGGER.error("Tesla stop outcome is unknown for %s: %s", charge_switch_entity, mutation.error)
                    return None
                if mutation.outcome == "rejected":
                    if getattr(mutation.error, "site_import_admission_denied", False):
                        raise mutation.error
                    return False
                if mutation.outcome != "accepted_unconfirmed":
                    return False
                _LOGGER.info(f"Stopped EV charging via {charge_switch_entity}")
                return True
            except Exception as e:
                _LOGGER.error(f"Failed to stop EV charging: {e}")
                _record_tesla_manual_key_failure(params, e)

                # Check if this is a credit/payment error
                if _is_api_credit_error(str(e)):
                    _mark_api_credits_exhausted(
                        _tesla_credit_scope(hass, charge_switch_entity)
                    )

                return False

        return False
    try:
        return await _dispatch_post_native_handoff()
    finally:
        if native_cleanup_handoff:
            _tesla_release_native_cleanup_handoff(
                hass, config_entry, params
            )



@guard_ev_control
async def _action_set_ev_charge_limit(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Set EV charge limit percentage via Tesla Fleet/Teslemetry or Tesla BLE.
    OCPP, generic, and Zaptec chargers don't support vehicle charge limits — returns True (no-op).
    """
    params.pop("_tesla_stock_recovery_attempted", None)
    charger_type = params.get("charger_type", "tesla")
    if charger_type in ("ocpp", "generic", "zaptec"):
        _LOGGER.info("set_ev_charge_limit: not supported for %s chargers (no-op)", charger_type)
        return True

    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    # Reconciliation advances the producer generation. Capture this new
    # request's authority afterwards; an older closure must stay revoked.
    await _tesla_reconcile_native_history(hass, config_entry, params)
    request_authority = _tesla_transport_authority(
        hass, config_entry, params, operation="limit"
    )

    # Accept multiple parameter names for flexibility
    percent = params.get("percent") or params.get("limit") or params.get("charge_limit_percent")
    if percent is None:
        _LOGGER.error("set_ev_charge_limit: missing percent parameter")
        return False

    # Clamp to valid range (50-100%)
    percent = max(50, min(100, int(percent)))

    route = await _tesla_transport_route(hass, config_entry, params, "limit")
    if route and route.get("kind") == "blocked":
        return None
    if route and route.get("kind") == "ha" and ev_provider == EV_PROVIDER_BOTH:
        ev_provider = EV_PROVIDER_FLEET_API

    # Try ESPHome BLE if configured
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        if _is_ble_available(hass, ble_prefix):
            result, _ = await _run_ble_transport_command(hass, config_entry, params,
                ble_prefix, "limit", lambda: _run_tesla_legacy_with_authority(
                    request_authority,
                    lambda: _set_ev_charge_limit_ble(
                        hass,
                        ble_prefix,
                        percent,
                        allow_backoff=not bool(params.get("_user_initiated")),
                        **({"passive_only": True} if "_target_sync_current" in params else {}),
                    ),
                    hass=hass,
                    entity_ids=(TESLA_BLE_NUMBER_CHARGING_LIMIT.format(prefix=ble_prefix),),
                ),
                effect_bound={"kind": "limit", "min_percent": percent, "max_percent": percent},
            )
            if result is None:
                return None
            if result or ev_provider == EV_PROVIDER_TESLA_BLE:
                return result

    if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        found, result = await _run_modern_teslemetry_bluetooth(
            hass, config_entry, params, "limit", percent)
        if found and (result is not False or ev_provider == EV_PROVIDER_TESLEMETRY_BT):
            return result

    # Legacy Tesla Bluetooth lacks charge-limit control; keep its HA exception.
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        charge_limit_entity = await _tesla_ha_command_entity(hass, config_entry, params, "limit")

        if not charge_limit_entity:
            _LOGGER.error("Could not find Tesla charge_limit number entity")
            return False

        # Check the selected provider's API credits before attempting
        if not _is_api_credit_available(
            _tesla_credit_scope(hass, charge_limit_entity)
        ):
            _LOGGER.debug("Skipping set EV charge limit - API credits exhausted, in cooldown period")
            return False

        try:
            # Target sync only dispatches from a fresh vehicle report. Leave a
            # sleeping vehicle pending for its next natural report.
            if "_target_sync_current" not in params:
                wake_success = await _wake_tesla_ev_for_command(
                    hass, vehicle_vin, charge_limit_entity, config_entry.entry_id
                )
                if not wake_success:
                    _LOGGER.debug("Wake failed (possibly due to API credits), skipping set charge limit command")
                    return False

            if (not request_authority() or await _tesla_ha_command_entity(
                    hass, config_entry, params, "limit") != charge_limit_entity):
                return False
            mutation = await _run_native_tesla_service_command(
                hass,
                config_entry,
                params,
                "limit",
                charge_limit_entity,
                "number",
                "set_value",
                {"entity_id": charge_limit_entity, "value": percent},
                request_authority,
            )
            if mutation.outcome == "sent_unknown":
                _LOGGER.error("Tesla charge-limit outcome is unknown for %s: %s", charge_limit_entity, mutation.error)
                return None
            if mutation.outcome == "rejected":
                if getattr(mutation.error, "site_import_admission_denied", False):
                    raise mutation.error
                return False
            if mutation.outcome != "accepted_unconfirmed":
                return False
            _LOGGER.info(f"Set EV charge limit to {percent}% via {charge_limit_entity}")
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to set EV charge limit: {e}")

            # Check if this is a credit/payment error
            if _is_api_credit_error(str(e)):
                _mark_api_credits_exhausted(
                    _tesla_credit_scope(hass, charge_limit_entity)
                )

            return False

    return False


@guard_ev_control
async def _action_set_ev_charging_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Set EV charging amperage via Tesla, OCPP, generic, or Zaptec charger.
    """
    params.pop("_tesla_stock_recovery_attempted", None)
    params.pop("_tesla_native_submitted_amps", None)
    # Accept both "amps" and "charging_amps" for flexibility. Preserve 0A
    # values for charger APIs that use amps=0 as a pause/stop command.
    amps = params.get("amps")
    if amps is None:
        amps = params.get("charging_amps")
    if amps is None:
        _LOGGER.error("set_ev_charging_amps: missing amps parameter")
        return False

    charger_type = params.get("charger_type", "tesla")

    # OCPP charger
    if charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP set amps: no charger ID configured")
            return False
        return await _set_ocpp_charging_amps(hass, ocpp_charger_id, int(amps))

    # Zaptec standalone charger
    if charger_type == "zaptec":
        return await _set_zaptec_charging_amps(hass, config_entry, int(amps))

    # Sigenergy EVAC direct Modbus charger
    if charger_type == "sigenergy":
        params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
        if not params.get("supports_rate_control", True):
            _LOGGER.info(
                "Sigenergy EVDC does not expose writable charge-current control; ignoring amps update"
            )
            return True
        return await _set_sigenergy_charger_amps(hass, config_entry, params, int(amps))

    # HA-native charger integrations
    if _is_ha_native_charger_type(charger_type):
        return await _set_ha_native_charging_amps(hass, params, int(amps))

    # Generic charger
    if charger_type == "generic":
        amps_entity = params.get("charger_amps_entity")
        if not amps_entity:
            _LOGGER.error("Generic charger set amps: no amps entity configured")
            return False
        applied_amps = _normalize_generic_charger_amps(hass, amps_entity, int(amps))
        if applied_amps is None:
            return False
        if await _set_generic_charger_amps_entity(hass, amps_entity, int(amps)):
            _LOGGER.info("Generic charger set to %dA via %s", applied_amps, amps_entity)
            return True
        return False

    # Tesla charger: existing logic below
    params.pop("_tesla_entity_range_fallback_amps", None)
    params.pop("_tesla_ble_applied_amps", None)
    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    # Reconciliation advances the producer generation. Capture this new
    # request's authority afterwards; an older closure must stay revoked.
    await _tesla_reconcile_native_history(hass, config_entry, params)
    request_authority = _tesla_transport_authority(
        hass, config_entry, params, operation="rate"
    )
    configured_max_amps = _coerce_positive_int(params.get("max_charge_amps"))
    allow_stale_entity_max_override = bool(
        params.get("allow_stale_entity_max_override")
    )

    # Tesla current entities can expose and sustain a positive current below
    # the conventional 5A floor. Each command helper validates the selected
    # entity's own positive minimum and otherwise falls back conservatively.
    amps = max(1, min(80, int(amps)))
    if configured_max_amps is not None:
        amps = min(configured_max_amps, amps)

    route = await _tesla_transport_route(hass, config_entry, params, "rate")
    if route and route.get("kind") == "blocked":
        return _refuse_rate(
            params,
            f"Tesla command route is blocked ({route.get('reason') or 'no reason given'})",
            None,
        )
    if route and route.get("kind") == "ha" and ev_provider == EV_PROVIDER_BOTH:
        ev_provider = EV_PROVIDER_FLEET_API

    # Prefer the free, explicitly paired ESPHome BLE control path.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        if _is_ble_available(hass, ble_prefix):
            ble_amps_entity = TESLA_BLE_NUMBER_CHARGING_AMPS.format(prefix=ble_prefix)
            ble_effect_bound = _tesla_ble_rate_effect_bound(
                hass,
                ble_amps_entity,
                amps,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
            )
            result, _ = await _run_ble_transport_command(hass, config_entry, params,
                ble_prefix, "rate", lambda: _run_tesla_legacy_with_authority(
                    request_authority,
                    lambda: _set_ev_charging_amps_ble(
                        hass,
                        ble_prefix,
                        amps,
                        allow_stale_entity_max_override=allow_stale_entity_max_override,
                        configured_max_amps=configured_max_amps,
                        params=params,
                        allow_backoff=not bool(params.get("_user_initiated")),
                    ),
                    hass=hass,
                    entity_ids=(ble_amps_entity,),
                ),
                effect_bound=ble_effect_bound,
            )
            if result is None:
                return None
            range_fallback_applied = (
                params.get("_tesla_entity_range_fallback_amps") is not None
            )
            if (
                result
                and range_fallback_applied
                and ev_provider == EV_PROVIDER_BOTH
                and params.get("prefer_vin_scoped_current_control")
            ):
                params["max_charge_amps"] = configured_max_amps
                _LOGGER.info(
                    "Tesla BLE accepted a temporary entity-range fallback; "
                    "trying the VIN-scoped provider for %dA",
                    amps,
                )
            elif result or ev_provider == EV_PROVIDER_TESLA_BLE:
                return result

    # Teslemetry Bluetooth is the next local, vehicle-specific fallback.
    if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        found, result = await _run_modern_teslemetry_bluetooth(hass, config_entry, params, "rate", amps)
        if found and (result is not False or ev_provider == EV_PROVIDER_TESLEMETRY_BT):
            return result
        tbt_prefix = _resolve_teslemetry_bt_prefix_for_vehicle(hass, config_entry, vehicle_vin)
        if not params.get("_tesla_native_router_selected") and _is_teslemetry_bt_available(hass, tbt_prefix):
            result, _ = await _run_teslemetry_bt_transport_command(
                hass,
                config_entry,
                params,
                tbt_prefix,
                "rate",
                lambda: _run_tesla_legacy_with_authority(
                    request_authority,
                    lambda: _set_ev_charging_amps_teslemetry_bt(
                        hass,
                        tbt_prefix,
                        amps,
                        allow_stale_entity_max_override=allow_stale_entity_max_override,
                        configured_max_amps=configured_max_amps,
                        params=params,
                    ),
                    hass=hass,
                    entity_ids=(
                        TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix),
                        TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=tbt_prefix),
                    ),
                ),
            )
            range_fallback_applied = (
                params.get("_tesla_entity_range_fallback_amps") is not None
            )
            if (
                result
                and range_fallback_applied
                and ev_provider == EV_PROVIDER_BOTH
                and params.get("prefer_vin_scoped_current_control")
            ):
                params["max_charge_amps"] = configured_max_amps
                _LOGGER.info(
                    "Teslemetry BT accepted a temporary entity-range fallback; "
                    "trying the VIN-scoped provider for %dA",
                    amps,
                )
            elif result or ev_provider == EV_PROVIDER_TESLEMETRY_BT:
                return result

    # Use Fleet API
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # Tesla Fleet uses charge_current, some versions use charging_amps
        charging_amps_entity = await _tesla_ha_command_entity(hass, config_entry, params, "rate")

        if not charging_amps_entity:
            _LOGGER.error("Could not find Tesla charge_current/charging_amps number entity")
            return _refuse_rate(params, "no Tesla charge-current entity found for this vehicle")

        # Check the selected provider's API credits before attempting
        if not _is_api_credit_available(
            _tesla_credit_scope(hass, charging_amps_entity)
        ):
            return _refuse_rate(params, "Tesla API credits exhausted; in cooldown")

        entity_min = TESLA_UNKNOWN_CHARGER_SAFE_AMPS
        entity_max = 32
        try:
            # Check entity's actual min/max limits and clamp accordingly
            entity_state = hass.states.get(charging_amps_entity)
            if entity_state:
                entity_min = (
                    _tesla_charge_current_positive_floor(
                        hass,
                        charging_amps_entity,
                    )
                    or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
                )
                entity_max = _coerce_positive_int(entity_state.attributes.get("max"), 32) or 32
                effective_max = entity_max
                if (
                    allow_stale_entity_max_override
                    and configured_max_amps is not None
                    and configured_max_amps > entity_max
                ):
                    effective_max = configured_max_amps
                    _LOGGER.debug(
                        "Tesla charging amps using configured max %dA over entity max %dA",
                        configured_max_amps,
                        entity_max,
                    )
                original_amps = amps
                amps = max(entity_min, min(effective_max, amps))
                if amps != original_amps:
                    _LOGGER.info(
                        f"Clamped charging amps from {original_amps}A to {amps}A "
                        f"(entity range: {entity_min}-{entity_max}A)"
                    )

            wake_success = await _wake_tesla_ev_for_command(
                hass, vehicle_vin, charging_amps_entity, config_entry.entry_id
            )
            if not wake_success:
                return _refuse_rate(params, f"could not wake the vehicle for {charging_amps_entity}")

            # Waking the vehicle can invalidate the Fleet number entity while
            # HA refreshes its state. Never send a command using the stale
            # pre-wake entity snapshot.
            entity_state = hass.states.get(charging_amps_entity)
            entity_state_value = str(
                getattr(entity_state, "state", "") or ""
            ).strip().lower()
            if entity_state is None or entity_state_value in {
                "",
                "unknown",
                "unavailable",
            }:
                _LOGGER.error(
                    "Tesla charge-current entity %s unavailable after wake; "
                    "refusing to set charging amps",
                    charging_amps_entity,
                )
                return _refuse_rate(params, f"{charging_amps_entity} is unavailable after wake")

            if not request_authority():
                return _refuse_rate(params, "command authority changed before the rate was sent")
            if await _tesla_ha_command_entity(
                    hass, config_entry, params, "rate") != charging_amps_entity:
                return _refuse_rate(params, "Tesla charge-current entity changed before the rate was sent")
            if not await prepare_ev_submission(hass, charging_amps_entity, operation="rate", amps=amps):
                return _refuse_rate(
                    params,
                    "site import admission refused: "
                    f"{last_ev_submission_refusal() or 'no reason given'}",
                )
            if not request_authority():
                return _refuse_rate(params, "command authority changed before the rate was sent")
            mutation = await _run_native_tesla_service_command(
                hass,
                config_entry,
                params,
                "rate",
                charging_amps_entity,
                "number",
                "set_value",
                {"entity_id": charging_amps_entity, "value": amps},
                request_authority,
            )
            if mutation.outcome == "sent_unknown":
                _LOGGER.error("Tesla charging-amps outcome is unknown for %s: %s", charging_amps_entity, mutation.error)
                return None
            if mutation.outcome == "rejected":
                if getattr(mutation.error, "site_import_admission_denied", False):
                    raise mutation.error
                return _refuse_rate(params, f"Tesla rejected {amps}A: {mutation.error}")
            if mutation.outcome == "not_sent" and mutation.retryable_range:
                fallback_amps = _tesla_entity_max_fallback_amps(
                    amps,
                    entity_min,
                    entity_max,
                    allow_stale_entity_max_override=allow_stale_entity_max_override,
                    configured_max_amps=configured_max_amps,
                )
                if fallback_amps is None:
                    return _refuse_rate(
                        params,
                        f"{amps}A is outside {charging_amps_entity}'s range and no fallback fits",
                    )
                if not await prepare_ev_submission(
                    hass,
                    charging_amps_entity,
                    operation="rate",
                    amps=fallback_amps,
                ):
                    return _refuse_rate(
                        params,
                        "site import admission refused: "
                        f"{last_ev_submission_refusal() or 'no reason given'}",
                    )
                if not request_authority():
                    return _refuse_rate(params, "command authority changed before the rate was sent")
                fallback_mutation = await _run_native_tesla_service_command(
                    hass,
                    config_entry,
                    params,
                    "rate",
                    charging_amps_entity,
                    "number",
                    "set_value",
                    {"entity_id": charging_amps_entity, "value": fallback_amps},
                    request_authority,
                )
                if fallback_mutation.outcome == "sent_unknown":
                    _LOGGER.error(
                        "Tesla charging-amps fallback outcome is unknown for %s: %s",
                        charging_amps_entity,
                        fallback_mutation.error,
                    )
                    return None
                if fallback_mutation.outcome == "rejected":
                    if getattr(fallback_mutation.error, "site_import_admission_denied", False):
                        raise fallback_mutation.error
                    return _refuse_rate(
                        params, f"Tesla rejected {fallback_amps}A: {fallback_mutation.error}",
                    )
                if fallback_mutation.outcome != "accepted_unconfirmed":
                    return _refuse_rate(
                        params,
                        f"{fallback_amps}A was not sent ({fallback_mutation.outcome}: "
                        f"{fallback_mutation.error or 'no detail'})",
                    )
                params["_tesla_native_submitted_amps"] = fallback_amps
                params["max_charge_amps"] = fallback_amps
                params["_tesla_entity_range_fallback_amps"] = fallback_amps
                _LOGGER.info(
                    "Set EV charging amps to %dA via %s after structured entity range validation",
                    fallback_amps,
                    charging_amps_entity,
                )
                return True
            if mutation.outcome != "accepted_unconfirmed":
                return _refuse_rate(
                    params,
                    f"{amps}A was not sent ({mutation.outcome}: {mutation.error or 'no detail'})",
                )
            params["_tesla_native_submitted_amps"] = amps
            params.pop("_tesla_entity_range_fallback_amps", None)
            if configured_max_amps is not None:
                params["max_charge_amps"] = configured_max_amps
            _LOGGER.info(f"Set EV charging amps to {amps}A via {charging_amps_entity}")
            return True
        except Exception as e:
            if getattr(e, "site_import_admission_denied", False):
                raise
            _LOGGER.error(f"Failed to set EV charging amps: {e}")
            _record_tesla_manual_key_failure(params, e)

            # Check if this is a credit/payment error
            if _is_api_credit_error(str(e)):
                _mark_api_credits_exhausted(
                    _tesla_credit_scope(hass, charging_amps_entity)
                )

            return _refuse_rate(params, f"rate command failed: {e}")

    return _refuse_rate(params, f"no rate-control path for Tesla provider {ev_provider!r}")


# =============================================================================
# Dynamic EV Charging (adjusts amps based on battery discharge and grid import)
# =============================================================================

# Global storage for dynamic EV charging state per config entry
# Structure: { entry_id: { vehicle_id: { state... }, ... }, ... }
_dynamic_ev_state: Dict[str, Dict[str, Dict[str, Any]]] = {}
_smart_schedule_effective_authorizations: Dict[
    str, Dict[str, Dict[str, Any]]
] = {}
_SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS = 90
from ..solar_surplus_config import BATTERY_FULL_RESERVE_BYPASS_SOC as _BATTERY_FULL_RESERVE_BYPASS_SOC  # noqa: E402
_BATTERY_TAPER_BYPASS_SOC = 95.0
_BATTERY_TARGET_SHORTFALL_KW = 0.2
_SITE_HEADROOM_EPSILON_KW = 0.1
_BATTERY_ACCEPTANCE_MATCH_KW = 0.5
_BATTERY_ACCEPTANCE_MARGIN_KW = 0.3
_BATTERY_ACCEPTANCE_STABLE_SAMPLES = 2
_BATTERY_ACCEPTANCE_EMA_ALPHA = 0.35
_ACTIVE_EV_POWER_EPSILON_KW = 0.05
_BATTERY_FLOOR_STOP_RETRY_SECONDS = 30
_NO_GRID_BATTERY_RETRY_SECONDS = 300
_NO_GRID_BATTERY_RETRY_MARGIN_PCT = 2.0
_NO_GRID_BATTERY_RAMP_STEP_KW = 2.0
# A Tesla integration accepts a charge-current write without confirming that
# the car applied it. Readback is compared only after the car and cloud have
# had time to report, and only when the mismatch persists while it charges.
_TESLA_RATE_READBACK_SETTLE_SECONDS = 60
_TESLA_RATE_READBACK_CONFIRM_SECONDS = 60
_TESLA_RATE_READBACK_RETRY_SECONDS = 300
_TESLA_RATE_READBACK_MAX_RETRY_SECONDS = 1800

# Lock to prevent duplicate dynamic EV charging sessions from concurrent triggers
_start_dynamic_lock = asyncio.Lock()
_dynamic_ev_update_locks: Dict[str, asyncio.Lock] = {}
_dynamic_ev_solar_update_locks: Dict[str, asyncio.Lock] = {}
_phase_load_management_locks: Dict[str, asyncio.Lock] = {}
_phase_load_management_targets: Dict[str, Dict[str, Dict[str, Any]]] = {}

# Global storage for regular EV charging scheduled stop (for stop_outside_window)
_ev_scheduled_stop: Dict[str, Any] = {}

# Default vehicle ID for single-vehicle setups
DEFAULT_VEHICLE_ID = "_default"


def cleanup_dynamic_ev_entry(hass: HomeAssistant, entry_id: str) -> None:
    """Cancel and remove dynamic EV runtime state for one config entry.

    This is deliberately command-neutral: unload must not send a charger
    command, release ownership belonging to another/newer runtime, or touch
    another config entry.  Persistence is performed by the caller before this
    helper runs; this helper only invalidates local callbacks and mirrors.
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    for state in list(vehicles.values()):
        if not isinstance(state, dict):
            continue
        state["active"] = False
        for timer_key in ("cancel_timer", "quick_stop_timer"):
            cancel_timer = state.get(timer_key)
            if callable(cancel_timer):
                try:
                    cancel_timer()
                except Exception as err:
                    _LOGGER.debug(
                        "Dynamic EV: failed to cancel %s for %s: %s",
                        timer_key,
                        entry_id,
                        err,
                    )
            state[timer_key] = None

    scheduled_stop = _ev_scheduled_stop.pop(entry_id, None)
    if isinstance(scheduled_stop, dict):
        cancel_timer = scheduled_stop.get("cancel")
        if callable(cancel_timer):
            try:
                cancel_timer()
            except Exception as err:
                _LOGGER.debug(
                    "Dynamic EV: failed to cancel scheduled stop for %s: %s",
                    entry_id,
                    err,
                )

    _dynamic_ev_state.pop(entry_id, None)
    _smart_schedule_effective_authorizations.pop(entry_id, None)
    _dynamic_ev_update_locks.pop(entry_id, None)
    for lock_key in tuple(_dynamic_ev_solar_update_locks):
        if lock_key.startswith(f"{entry_id}:"):
            _dynamic_ev_solar_update_locks.pop(lock_key, None)
    _phase_load_management_locks.pop(entry_id, None)
    _phase_load_management_targets.pop(entry_id, None)

    entry_data = (
        hass.data.get(DOMAIN, {}).get(entry_id)
        if isinstance(getattr(hass, "data", None), dict)
        else None
    )
    if isinstance(entry_data, dict):
        entry_data.pop("dynamic_ev_state", None)


def record_smart_schedule_effective_authorization(
    config_entry: ConfigEntry,
    vehicle_id: str,
    *,
    allowed: bool,
    source: str,
) -> None:
    """Publish one exact-VIN Smart Schedule execution decision.

    The optimizer plan is intentionally separate from the live executor. This
    short-lived record lets dynamic rate control recognize the one case where
    the live executor authorizes free grid charging outside its stored plan.
    """
    normalized_vin = str(vehicle_id or "").upper()
    if not _is_explicit_tesla_vin(normalized_vin):
        return
    _smart_schedule_effective_authorizations.setdefault(
        config_entry.entry_id, {}
    )[normalized_vin] = {
        "allowed": bool(allowed),
        "source": str(source or ""),
        "recorded_at": time.monotonic(),
    }


def _smart_schedule_has_fresh_free_grid_authorization(
    config_entry: ConfigEntry,
    vehicle_id: str,
) -> bool:
    """Return whether the exact VIN has a fresh live free-grid decision."""
    normalized_vin = str(vehicle_id or "").upper()
    if not _is_explicit_tesla_vin(normalized_vin):
        return False
    record = _smart_schedule_effective_authorizations.get(
        config_entry.entry_id, {}
    ).get(normalized_vin)
    if not isinstance(record, dict):
        return False
    try:
        age = time.monotonic() - float(record["recorded_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return bool(
        record.get("allowed")
        and record.get("source") == "grid_free"
        and -1 <= age <= _SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS
    )


def reset_phase_load_management_runtime(
    hass: HomeAssistant,
    entry_id: str,
    *,
    enabled: bool,
) -> None:
    """Discard remembered allocations after Home Power settings change."""
    _phase_load_management_targets.pop(entry_id, None)
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if isinstance(entry_data, dict):
        entry_data["phase_load_management_status"] = {
            "enabled": enabled,
            "available": None,
            "reason": "awaiting_control_cycle" if enabled else "disabled",
        }

# Internal charger type for HA-native charger integrations that expose their
# own service domains rather than the generic switch/number model.
HA_NATIVE_CHARGER_TYPES = {
    "ha_native",
    "native",
    "ev_charger",
    "wallbox",
    "easee",
    "zaptec_native",
}


def _is_ha_native_charger_type(charger_type: Any) -> bool:
    """Return whether params refer to a HA-native charger integration."""
    return str(charger_type or "").lower() in HA_NATIVE_CHARGER_TYPES


def _ha_native_charger_entity(params: Dict[str, Any]) -> str:
    """Return the HA entity id used by a HA-native charger adapter."""
    return str(
        params.get("charger_entity_id")
        or params.get("entity_id")
        or params.get("charger_switch_entity")
        or ""
    ).strip()


def _ha_native_charger_domain(params: Dict[str, Any], entity_id: str) -> str:
    """Return the HA service domain for a native charger entity."""
    configured_domain = str(params.get("charger_domain") or "").strip()
    if configured_domain:
        return configured_domain
    if "." in entity_id:
        return entity_id.split(".", 1)[0]
    charger_type = str(params.get("charger_type") or "").strip()
    if charger_type in HA_NATIVE_CHARGER_TYPES and charger_type not in ("ha_native", "native", "zaptec_native"):
        return charger_type
    if charger_type == "zaptec_native":
        return "zaptec"
    return "homeassistant"


def _ha_native_charger_amps_entity(hass: HomeAssistant, params: Dict[str, Any], entity_id: str) -> str:
    """Find a number entity that controls HA-native charger amps."""
    explicit_entity = str(params.get("charger_amps_entity") or "").strip()
    if explicit_entity:
        return explicit_entity

    candidates: list[str] = []
    if entity_id:
        candidates.append(
            entity_id.replace("switch.", "number.").replace("_charger", "_charging_amps")
        )
        candidates.extend(
            entity_id.replace("switch.", "number.") + suffix
            for suffix in ("_amps", "_charging_amps", "_current", "_charging_current")
        )

    for number_entity in candidates:
        if hass.states.get(number_entity):
            return number_entity
    return ""


async def _set_ha_native_charging_amps(
    hass: HomeAssistant,
    params: Dict[str, Any],
    amps: int,
) -> bool:
    """Set charging current for HA-native charger integrations."""
    entity_id = _ha_native_charger_entity(params)
    domain = _ha_native_charger_domain(params, entity_id)

    if not entity_id and domain != "zaptec":
        _LOGGER.error("HA-native charger set amps: no charger entity configured")
        return False

    try:
        if domain == "wallbox":
            await hass.services.async_call(
                "wallbox",
                "set_charging_current",
                {"entity_id": entity_id, "charging_current": amps},
                blocking=True,
            )
            _LOGGER.debug("Set Wallbox charging amps to %dA", amps)
            return True

        if domain == "easee":
            await hass.services.async_call(
                "easee",
                "set_charger_dynamic_limit",
                {"entity_id": entity_id, "current": amps},
                blocking=True,
            )
            _LOGGER.debug("Set Easee charging amps to %dA", amps)
            return True

        if domain == "zaptec":
            installation_id = str(
                params.get("zaptec_installation_id")
                or params.get("zaptec_installation_id_cloud")
                or ""
            ).strip()
            if installation_id:
                await hass.services.async_call(
                    "zaptec",
                    "limit_current",
                    {"device_id": installation_id, "available_current": amps},
                    blocking=True,
                )
                _LOGGER.debug("Set HA Zaptec charging amps to %dA", amps)
                return True

        if domain == "ocpp":
            await hass.services.async_call(
                "ocpp",
                "set_charge_rate",
                {"entity_id": entity_id, "limit_amps": amps},
                blocking=True,
            )
            _LOGGER.debug("Set native OCPP charging amps to %dA", amps)
            return True

        amps_entity = _ha_native_charger_amps_entity(hass, params, entity_id)
        if amps_entity:
            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": amps_entity, "value": amps},
                blocking=True,
            )
            _LOGGER.debug("Set HA-native charger amps via %s to %dA", amps_entity, amps)
            return True
    except Exception as err:
        _LOGGER.error("Failed to set HA-native charger amps: %s", err)
        return False

    _LOGGER.debug("No HA-native charger amp control found for %s", entity_id or domain)
    return False


async def _start_ha_native_charger(
    hass: HomeAssistant,
    params: Dict[str, Any],
) -> bool:
    """Start charging through a HA-native charger integration."""
    entity_id = _ha_native_charger_entity(params)
    domain = _ha_native_charger_domain(params, entity_id)

    if not entity_id or _targets_tesla_ble_connection(hass, entity_id):
        _LOGGER.error("HA-native charger start: no usable charger entity configured")
        return False

    try:
        if domain == "switch":
            service_domain = "switch"
            service = "turn_on"
        elif domain in ("ev_charger", "ocpp", "wallbox", "easee", "zaptec"):
            service_domain = domain
            service = "resume_charging" if domain == "zaptec" else "start_charging"
        else:
            service_domain = "homeassistant"
            service = "turn_on"

        await hass.services.async_call(
            service_domain,
            service,
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info("Started HA-native charger via %s.%s for %s", service_domain, service, entity_id)
        return True
    except Exception as err:
        _LOGGER.error("HA-native charger start failed: %s", err)
        return False


async def _stop_ha_native_charger(
    hass: HomeAssistant,
    params: Dict[str, Any],
) -> bool:
    """Stop charging through a HA-native charger integration."""
    entity_id = _ha_native_charger_entity(params)
    domain = _ha_native_charger_domain(params, entity_id)

    if not entity_id or _targets_tesla_ble_connection(hass, entity_id):
        _LOGGER.error("HA-native charger stop: no usable charger entity configured")
        return False

    try:
        if domain == "switch":
            service_domain = "switch"
            service = "turn_off"
        elif domain in ("ev_charger", "ocpp", "wallbox", "easee", "zaptec"):
            service_domain = domain
            service = "stop_charging"
        else:
            service_domain = "homeassistant"
            service = "turn_off"

        await hass.services.async_call(
            service_domain,
            service,
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info("Stopped HA-native charger via %s.%s for %s", service_domain, service, entity_id)
        return True
    except Exception as err:
        _LOGGER.error("HA-native charger stop failed: %s", err)
        return False


async def _manual_session_target_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Mapping[str, Any],
) -> int:
    """Resolve the fixed rate a manual session should hold.

    An explicit request wins.  Otherwise adopt the rate the charger is already
    delivering — a manual start on an already-charging car, and a session
    restored after a restart, must not be silently sped up to the configured
    maximum.  Only a genuinely idle charger falls back to that maximum.
    """
    requested_amps = _coerce_positive_int(
        params.get("phase_requested_amps")
        or params.get("fixed_charge_amps")
        or params.get("amps")
        or params.get("charging_amps")
    )
    if requested_amps is not None:
        return requested_amps

    observed_amps = await _observed_owned_charge_amps(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    observed_int = _coerce_positive_int(observed_amps)
    if observed_int is not None:
        return min(observed_int, _effective_max_charge_amps(dict(params), hass))

    resolved_amps, _amps_source = _resolve_dynamic_max_charge_amps(
        hass,
        config_entry,
        dict(params),
    )
    return resolved_amps


async def record_manual_ev_charging_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    reason: str = "Manual charging",
) -> dict[str, Any] | None:
    """Record a user-started EV session so automation modes do not fight it."""
    from ..const import DOMAIN

    entry_id = config_entry.entry_id
    resolved_vehicle_id = vehicle_id or DEFAULT_VEHICLE_ID

    # If another PowerSync mode owned this loadpoint, release its timers and
    # session bookkeeping without sending another physical stop command.
    await clear_tracked_ev_charging_session(
        hass,
        config_entry,
        resolved_vehicle_id,
        reason="manual override",
    )

    full_params = {
        "dynamic_mode": "manual",
        "owner_mode": "manual",
        "vehicle_id": resolved_vehicle_id,
        "vehicle_vin": None if resolved_vehicle_id == DEFAULT_VEHICLE_ID else resolved_vehicle_id,
        **(params or {}),
    }

    # Manual sessions run through the same dynamic controller as every other
    # mode.  Without one the session never re-evaluates its rate: it holds
    # whatever current the charger was left on, and under phase management it
    # spends headroom the shared allocator can never reclaim.  The rate stays
    # the one the user asked for -- fixed_charge_amps short-circuits the
    # battery-target balancing -- but every tick re-applies it through the
    # command wrapper, which is where the phase clamp lives.
    requested_amps = await _manual_session_target_amps(
        hass,
        config_entry,
        resolved_vehicle_id,
        full_params,
    )
    # dynamic_mode stays "manual": _dynamic_ev_update routes everything except
    # solar_surplus through the battery-target logic, and fixed_charge_amps
    # short-circuits that to "hold this rate".  Rewriting the mode would only
    # lose the session's identity in status payloads.
    full_params.update(
        {
            "owner_mode": "manual",
            "fixed_charge_amps": requested_amps,
            "requested_fixed_charge_amps": requested_amps,
            "phase_requested_amps": requested_amps,
            "phase_load_management_required": True,
        }
    )
    # This function adopts a session that is already charging -- a takeover, or
    # a restore after restart.  Reconciling the charger immediately is only
    # warranted when there is a budget to enforce; otherwise the adoption stays
    # silent, which is the documented contract (see
    # test_manual_session_replaces_existing_owner_without_physical_stop).
    reconcile_now = _phase_load_management_applies(
        hass,
        config_entry,
        full_params,
    )

    if entry_id not in _dynamic_ev_state:
        _dynamic_ev_state[entry_id] = {}

    session_id = None
    session_manager = None
    try:
        from .ev_charging_session import get_session_manager
        session_manager = get_session_manager()
        if session_manager:
            session = await session_manager.start_session(
                vehicle_id=resolved_vehicle_id,
                mode="manual",
            )
            session_id = session.id
    except Exception as e:
        _LOGGER.debug("Manual EV: could not start session tracking: %s", e)

    async def _manual_restore_authority_current() -> bool:
        callback = full_params.get("_manual_restore_authority")
        if not callable(callback):
            return True
        try:
            result = callback()
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _end_started_manual_session(reason: str) -> None:
        if session_manager is None or not session_id:
            return
        try:
            await session_manager.end_session(
                vehicle_id=resolved_vehicle_id,
                reason=reason,
                expected_session_id=session_id,
            )
        except Exception as err:
            _LOGGER.debug(
                "Manual EV: could not end rejected session %s: %s",
                session_id,
                err,
            )

    # Restore may have awaited teardown, telemetry, and session tracking. Do
    # not claim a new owner if the original finite producer/deadline changed
    # during that window.
    if not await _manual_restore_authority_current():
        await _end_started_manual_session("manual restore authority changed")
        return

    # The fixed-rate branch of _dynamic_ev_update only commands when the target
    # differs from current_amps.  When a clamp is due, seed 0 so the first pass
    # actually re-applies the rate through the phase wrapper; otherwise seed the
    # rate the charger is already on so the controller holds it silently.
    manual_state = {
        "active": True,
        "params": full_params,
        "current_amps": 0 if reconcile_now else requested_amps,
        "target_amps": requested_amps,
        "cancel_timer": None,
        "priority": 0,
        "paused": False,
        "paused_reason": None,
        "charging_started": True,
        "entity_max_rechecked": True,
        "allocated_surplus_kw": 0,
        "reason": reason,
        "vehicle_name": full_params.get("vehicle_name"),
        "session_id": session_id,
    }
    _dynamic_ev_state[entry_id][resolved_vehicle_id] = manual_state
    from .ev_ownership import (
        claim_ev_ownership,
        get_ev_ownership,
        release_ev_ownership,
    )
    manual_ownership = claim_ev_ownership(
        hass,
        config_entry,
        resolved_vehicle_id,
        owner_mode="manual",
        session_id=session_id,
        reason=reason,
        command="start",
        extra={
            "charger_type": full_params.get("charger_type", "tesla"),
            "source_mode": full_params.get("source_mode"),
            "duration_minutes": full_params.get("duration_minutes"),
            "expires_at": full_params.get("expires_at"),
            "quick_control": full_params.get("quick_control"),
        },
    )
    manual_state["ownership"] = manual_ownership

    def _manual_registration_is_current() -> bool:
        current_state = _dynamic_ev_state.get(entry_id, {}).get(resolved_vehicle_id)
        _lease_id, current_ownership = get_ev_ownership(
            hass, config_entry, resolved_vehicle_id
        )
        return current_state is manual_state and current_ownership is manual_ownership

    async def _rollback_manual_registration(reason: str) -> None:
        # The session ID is checked under the session manager lock, so an
        # intervening replacement cannot be ended by this rollback.
        await _end_started_manual_session(reason)
        if not _manual_registration_is_current():
            return
        cancel_timer = manual_state.get("cancel_timer")
        if callable(cancel_timer):
            cancel_timer()
        manual_state["active"] = False
        if _dynamic_ev_state.get(entry_id, {}).get(resolved_vehicle_id) is manual_state:
            _dynamic_ev_state[entry_id].pop(resolved_vehicle_id, None)
        release_ev_ownership(
            hass,
            config_entry,
            resolved_vehicle_id,
            reason=reason,
            command="restore_registration_rejected",
            success=False,
        )

    # A restored finite Tesla session may have a native HA route whose old
    # session scope was invalidated when runtime ownership was rehydrated.
    # Re-pin that exact persisted producer to the newly claimed lease before
    # scheduling or reconciling any positive Rate command.  A current config
    # lookup is unsafe here because it can select another vehicle/provider.
    restored_native_route = full_params.get("_tesla_restored_native_route")
    if restored_native_route is not None:
        from ..tesla_ev_recovery import (
            async_rebind_native_session_route,
            get_vehicle_route,
        )

        route_bound = False
        try:
            current_route = get_vehicle_route(
                hass, config_entry, resolved_vehicle_id
            )
        except Exception:
            current_route = None
        if isinstance(restored_native_route, Mapping) and isinstance(
            current_route, Mapping
        ):
            expected_entity = restored_native_route.get("entity_id")
            expected_identity = restored_native_route.get("entity_identity")
            current_identity = current_route.get("entity_identity")
            route_matches = (
                current_route.get("kind") == "ha"
                and str(current_route.get("entity_id") or "")
                == str(expected_entity or "")
                and isinstance(expected_identity, Mapping)
                and dict(current_identity or {}) == dict(expected_identity)
            )
            # After restore the previous route normally reports
            # route_identity_changed because its old lease scope is gone.
            # If the route is already compatible, accepting the same exact
            # identity is also safe and makes this handoff idempotent.
            if not route_matches and current_route.get("kind") == "blocked":
                route_matches = (
                    current_route.get("reason") == "route_identity_changed"
                    and str(current_route.get("entity_id") or "")
                    == str(expected_entity or "")
                    and isinstance(expected_identity, Mapping)
                    and dict(current_route.get("entity_identity") or {})
                    == dict(expected_identity)
                )
            if route_matches:
                try:
                    route_bound = await async_rebind_native_session_route(
                        hass,
                        config_entry,
                        resolved_vehicle_id,
                        entity_id=str(expected_entity),
                        expected_identity=expected_identity,
                        mode="positive_resume",
                    )
                except asyncio.CancelledError:
                    await asyncio.shield(
                        _rollback_manual_registration(
                            "restored native producer handoff cancelled"
                        )
                    )
                    raise
                except Exception:
                    route_bound = False
        params["_manual_restore_native_route_bound"] = route_bound
        full_params["_manual_restore_native_route_bound"] = route_bound
        if not route_bound:
            # Keep the durable finite obligation for its exact cleanup path,
            # but release the newly created manual lease and state so periodic
            # updates cannot attempt a positive Rate against an old route.
            await _rollback_manual_registration(
                "restored native producer handoff failed"
            )
            return

    if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
        hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = _dynamic_ev_state[entry_id]

    async def periodic_update(_now) -> None:
        await _dynamic_ev_update(
            hass,
            config_entry,
            entry_id,
            resolved_vehicle_id,
        )

    _dynamic_ev_state[entry_id][resolved_vehicle_id]["cancel_timer"] = (
        async_track_time_interval(
            hass,
            periodic_update,
            timedelta(seconds=30),
        )
    )
    if reconcile_now:
        if not await _manual_restore_authority_current():
            await _rollback_manual_registration(
                "Restored finite EV producer binding changed"
            )
            return
        await _dynamic_ev_update(
            hass,
            config_entry,
            entry_id,
            resolved_vehicle_id,
        )

    _LOGGER.info("Manual EV charging session recorded for %s", resolved_vehicle_id)
    return {
        "state": manual_state,
        "ownership": manual_ownership,
        "session_id": session_id,
        "rollback": _rollback_manual_registration,
    }


async def clear_tracked_ev_charging_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: Optional[str] = None,
    reason: str = "manual stop",
) -> None:
    """Clear PowerSync EV ownership without sending a physical stop command."""
    await _action_stop_ev_charging_dynamic(
        hass,
        config_entry,
        {
            "vehicle_id": vehicle_id or DEFAULT_VEHICLE_ID,
            "stop_charging": False,
            "manual_stop": True,
            "stop_reason": reason,
        },
    )


async def _start_manual_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> bool:
    """Start a manual session through the shared dynamic controller."""
    loadpoint_id = _ev_action_loadpoint_id(params)
    if params.get("charger_type", "tesla") == "tesla" and loadpoint_id == DEFAULT_VEHICLE_ID:
        # Resolve an anonymous Tesla manual start before ownership bookkeeping
        # or the physical command path.  Ambiguous/default starts fail closed
        # and never create a default lease/session.
        from .ev_charging_planner import _resolve_unspecified_tesla_start_vin

        resolved_vehicle_id = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            None,
        )
        if resolved_vehicle_id is None:
            _LOGGER.info(
                "Manual EV start blocked because the Tesla default loadpoint "
                "is not uniquely resolved"
            )
            return False
        params = {
            **params,
            "vehicle_id": resolved_vehicle_id,
            "vehicle_vin": resolved_vehicle_id,
        }
        loadpoint_id = resolved_vehicle_id

    # Manual starts take the same dynamic path as every other mode.  That path
    # already serializes on _start_dynamic_lock, claims ownership, and clamps
    # the initial command, so a manual start is gated by the shared phase
    # budget before the charger is energized rather than after.
    requested_amps = await _manual_session_target_amps(
        hass,
        config_entry,
        loadpoint_id,
        params,
    )
    return await _action_start_ev_charging_dynamic(
        hass,
        config_entry,
        {
            **params,
            "vehicle_id": loadpoint_id,
            "vehicle_vin": (
                None if loadpoint_id == DEFAULT_VEHICLE_ID else loadpoint_id
            ),
            "dynamic_mode": "battery_target",
            "owner_mode": "manual",
            "fixed_charge_amps": requested_amps,
            "start_amps": requested_amps,
            "phase_requested_amps": requested_amps,
            "phase_load_management_required": True,
            "reason": params.get("reason", "Manual automation start"),
        },
        context,
    )


async def stop_solar_surplus_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    *,
    reason: str = "Solar surplus disabled",
) -> bool:
    """Stop only Solar Surplus sessions and release any orphaned leases."""
    from .ev_ownership import (
        get_ev_ownerships,
        owner_family,
        release_ev_ownership,
    )

    entry_id = config_entry.entry_id
    all_stopped = True
    async with _start_dynamic_lock:
        vehicles = _dynamic_ev_state.get(entry_id, {})
        solar_vehicle_ids = [
            vehicle_id
            for vehicle_id, state in list(vehicles.items())
            if state.get("active")
            and owner_family(
                (state.get("params") or {}).get("owner_mode")
                or (state.get("params") or {}).get("dynamic_mode")
            )
            == "solar_surplus"
        ]
        for vehicle_id in solar_vehicle_ids:
            state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
            state_params = (state or {}).get("params") or {}
            if (
                not state
                or owner_family(
                    state_params.get("owner_mode")
                    or state_params.get("dynamic_mode")
                )
                != "solar_surplus"
            ):
                continue
            stopped = await _action_stop_ev_charging_dynamic(
                hass,
                config_entry,
                {
                    "vehicle_id": vehicle_id,
                    "stop_charging": True,
                    "stop_reason": reason,
                    "_expected_state": state,
                    "_automatic_solar_disable": True,
                },
            )
            all_stopped = bool(stopped) and all_stopped

        # A prior interrupted teardown can leave a lease after its runtime
        # session has disappeared. Clear only Solar Surplus leases; a manual
        # takeover that won the transition lock must remain untouched.
        for vehicle_id, lease in list(
            get_ev_ownerships(hass, config_entry).items()
        ):
            if owner_family(lease.get("owner_mode")) == "solar_surplus":
                release_ev_ownership(
                    hass,
                    config_entry,
                    vehicle_id,
                    reason=reason,
                    command="release",
                )

    return all_stopped


def _parallel_battery_reserve_kw(
    live_status: dict,
    config: dict,
    method: str,
    battery_charge_kw: float,
    reserve_key: str | None = None,
) -> float:
    """Return the extra battery charge reserve to withhold from EV surplus."""
    from ..solar_surplus_config import parallel_battery_reserve_kw

    grid_power = live_status.get("grid_power")
    grid_kw = (
        grid_power / 1000
        if isinstance(grid_power, (int, float)) and not isinstance(grid_power, bool)
        else None
    )
    return parallel_battery_reserve_kw(
        config, live_status.get("battery_soc"), battery_charge_kw, method,
        grid_kw=grid_kw, acceptance_key=reserve_key,
    )


def _curtailed_full_battery_active_ev(
    live_status: dict,
    current_ev_power_kw: float,
) -> bool:
    """Return true when zero-export curtailment is hiding active EV headroom."""
    battery_soc = live_status.get("battery_soc")
    try:
        battery_soc = float(battery_soc) if battery_soc is not None else None
    except (TypeError, ValueError):
        battery_soc = None

    return (
        bool(live_status.get("is_curtailed"))
        and battery_soc is not None
        and battery_soc >= _BATTERY_FULL_RESERVE_BYPASS_SOC
        and current_ev_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
    )


def _curtailed_full_battery_idle_ev_probe_kw(
    live_status: dict,
    current_ev_power_kw: float,
    config: dict,
    hass: Optional[HomeAssistant] = None,
) -> float:
    """Return a minimum-amp probe when curtailment hides idle EV headroom."""
    if current_ev_power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
        return 0.0
    if not bool(live_status.get("is_curtailed")):
        return 0.0

    battery_soc = live_status.get("battery_soc")
    try:
        battery_soc = float(battery_soc) if battery_soc is not None else None
    except (TypeError, ValueError):
        battery_soc = None
    if battery_soc is None or not math.isfinite(battery_soc) or battery_soc < _BATTERY_FULL_RESERVE_BYPASS_SOC:
        return 0.0

    # A probe must not turn missing telemetry or battery-supported load into
    # apparent solar. These values are admission evidence, not display defaults.
    readings = [live_status.get(key) for key in ("solar_power", "grid_power", "battery_power")]
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) for value in readings):
        return 0.0
    solar_kw, grid_kw, battery_kw = (value / 1000 for value in readings)
    if solar_kw <= 0.05:
        return 0.0
    if battery_kw > 0.05:
        return 0.0
    grid_import_tolerance_kw = config.get("grid_import_tolerance_kw", 0.1)
    if grid_kw > grid_import_tolerance_kw:
        return 0.0

    min_amps = _effective_min_charge_amps(config, hass)
    voltage = config.get("voltage", 240)
    phases = config.get("phases", 1)
    return max(0.0, (min_amps * voltage * phases) / 1000)


_EV_RATE_SETTLE_SECONDS = 15.0


def _site_sample_predates_ev_rate_change(live_status: Optional[dict], state: dict) -> bool:
    """Return True when the site reading cannot yet include the last EV rate change.

    The dynamic controller adds measured headroom to the commanded current.
    A cached site total measured before (or just after) the last change
    already excludes the car's new draw, so adding its headroom again counts
    the same capacity twice. Ticket 220: 3.4 kW became 6.8 kW on the next
    tick and stacked on a battery grid charge until the main breaker tripped.
    Unknown timestamps keep the existing behaviour.
    """
    changed_at = state.get("_ev_rate_changed_at")
    measured_at = (live_status or {}).get("site_measured_at") or (live_status or {}).get(
        "site_observed_at"
    )
    if not isinstance(changed_at, datetime) or not isinstance(measured_at, datetime):
        return False
    if changed_at.tzinfo is None or measured_at.tzinfo is None:
        return False
    return measured_at < changed_at + timedelta(seconds=_EV_RATE_SETTLE_SECONDS)


def _ev_rate_cut_missing_from_site_sample_kw(
    live_status: Optional[dict],
    state: dict,
    voltage: float,
    phases: int,
    observed_ev_kw: Optional[float],
) -> float:
    """Return the EV power already shed that a stale site reading still shows.

    A site reading measured before the last rate *cut* still counts the car at
    its old, higher draw. Without this the controller saw the same overshoot
    again on every tick and cut again: one 0.8 kW excess took a car from 18 A
    to 5 A (owner site, 2026-12-08). Increases are left to
    ``_site_sample_predates_ev_rate_change``, and any overload the reading
    shows beyond the cut is still shed at once.

    Lowering a limit the car is not using sheds nothing, so the discount is the
    measured fall in EV draw since the cut, bounded by the commanded cut.
    Without a measured draw at both times there is no discount.
    """
    previous_amps = state.get("_ev_rate_previous_amps")
    previous_draw_kw = state.get("_ev_rate_previous_draw_kw")
    current_amps = state.get("current_amps")
    changed_at = state.get("_ev_rate_changed_at")
    measured_at = (live_status or {}).get("site_measured_at") or (live_status or {}).get(
        "site_observed_at"
    )
    if not isinstance(changed_at, datetime) or not isinstance(measured_at, datetime):
        return 0.0
    if changed_at.tzinfo is None or measured_at.tzinfo is None:
        return 0.0
    if measured_at >= changed_at:
        return 0.0
    try:
        shed_kw = (float(previous_amps) - float(current_amps)) * float(voltage) * int(phases) / 1000
        fall_kw = float(previous_draw_kw) - float(observed_ev_kw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(shed_kw) or not math.isfinite(fall_kw):
        return 0.0
    return max(0.0, min(shed_kw, fall_kw))


def _measured_ev_kw(observed_ev_power_kw: float) -> Optional[float]:
    """Return a measured EV draw, or None when the car reports none."""
    return observed_ev_power_kw if observed_ev_power_kw > 0.05 else None


def _ev_power_drift_since_site_sample_kw(live_status: dict) -> float:
    """Return how far the EV draw has moved since the site aggregate was measured.

    Positive means the car is drawing more now than the cached site telemetry
    accounted for. Zero when the coordinator publishes single-vintage telemetry
    or the reading is unusable, so brands without the split are unaffected.
    """
    sampled_w = live_status.get("ev_power_at_site_sample")
    observed_w = live_status.get("ev_power")
    if sampled_w is None or observed_w is None:
        return 0.0
    try:
        return (float(observed_w) - float(sampled_w)) / 1000
    except (TypeError, ValueError):
        return 0.0


_NO_SOLAR_GENERATION_W = 50.0


def _no_solar_generation(live_status: Optional[dict]) -> bool:
    """True only when a solar reading exists and shows no meaningful output."""
    raw = (live_status or {}).get("solar_power")
    if raw is None or isinstance(raw, bool):
        return False
    try:
        solar_w = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(solar_w) and solar_w < _NO_SOLAR_GENERATION_W


def _calibration_drain_active(hass: Optional[HomeAssistant], entry_id: str | None) -> bool:
    """Return True while Tesla's explicit calibration alert owns the battery.

    During a Tesla calibration the gateway discharges the battery on its own
    and ignores charge commands. That energy is exported unless something on
    site uses it, so Solar Surplus may treat it as available for the EV. Only
    the local alert counts; the older operation-mode inference does not.
    """
    if hass is None or not entry_id:
        return False
    from ..tesla_calibration import CALIBRATION_SOURCE_LOCAL_ALERT, calibration_sources

    entry_data = getattr(hass, "data", {}).get(DOMAIN, {}).get(entry_id)
    if not isinstance(entry_data, dict):
        return False
    return CALIBRATION_SOURCE_LOCAL_ALERT in calibration_sources(entry_data)


def _calculate_solar_surplus(
    live_status: dict,
    current_ev_power_kw: float,
    config: dict,
    hass: Optional[HomeAssistant] = None,
    *,
    calibration_drain: bool = False,
    reserve_key: str | None = None,
) -> float:
    """
    Calculate available solar surplus for EV charging.

    Two methods are supported:
    - direct: surplus = solar - load - battery_charge - buffer
    - grid_based (AmpPilot style): surplus = -grid + current_ev + battery_charge
    When parallel charging is enabled, the configured battery charge rate is
    reserved before EV amps are calculated.

    Args:
        live_status: Dict with solar_power, grid_power, battery_power, load_power (all in W)
        current_ev_power_kw: Current EV charging power in kW (sum of all EVs currently charging)
        config: Dict with surplus_calculation method and household_buffer_kw

    Returns:
        Available surplus in kW (always >= 0)
    """
    # Convert from W to kW
    solar_kw = (live_status.get("solar_power") or 0) / 1000
    grid_kw = (live_status.get("grid_power") or 0) / 1000  # Positive = import, Negative = export
    battery_kw = (live_status.get("battery_power") or 0) / 1000  # Positive = discharge, Negative = charge
    from ..solar_surplus_config import get_household_buffer_kw

    buffer_kw = get_household_buffer_kw(config)
    if _curtailed_full_battery_active_ev(live_status, current_ev_power_kw):
        buffer_kw = 0.0

    method = config.get("surplus_calculation", "grid_based")

    # The direct method cannot distinguish household consumption from solar
    # without Home Load.  Fail closed instead of treating unavailable as a
    # measured zero and potentially starting or increasing EV charging.
    if method != "grid_based" and live_status.get("load_power") is None:
        _LOGGER.debug(
            "Surplus calc (direct): Home Load unavailable, no safe surplus"
        )
        return 0.0

    load_kw = (live_status.get("load_power") or 0) / 1000

    if method == "grid_based":
        # AmpPilot style: what's being exported + EV power + battery charge
        # If grid_kw is negative (exporting), -grid_kw is positive (available surplus)
        # Add back current EV power (since we want to know what's available if EV wasn't charging)
        # Add battery charging power (we can redirect it to EV instead)
        battery_charge_kw = max(0, -battery_kw)  # Only count when charging (negative = charging)
        battery_discharge_kw = max(0, battery_kw)  # Positive = discharging
        # The grid term and the EV term have to describe the same instant: the
        # formula adds the EV draw back precisely because the meter already
        # netted it off. Tesla's cloud aggregate is cached ~60s while the wall
        # connector reading updates every poll, so every watt the car ramped up
        # since the aggregate was measured was added to a grid reading that
        # never saw it - surplus tracked the car's own draw one-for-one and
        # drove the amps up until the aggregate refreshed and collapsed them.
        # Discount that drift when the coordinator reports both. Discord #284.
        ev_term_kw = current_ev_power_kw
        ev_drift_kw = _ev_power_drift_since_site_sample_kw(live_status)
        if ev_drift_kw:
            ev_term_kw = max(0.0, current_ev_power_kw - ev_drift_kw)
            # The drift is measured on the site EV reading, but the value it
            # corrects can come from another source, such as a charger
            # meter or the commanded amps standing in for an idle reading.
            # When the two disagree, a downward drift would count the same car
            # twice: once as its stand-in draw and again as the draw at the
            # sample. The aggregate can only have netted off one of them.
            # Discord #481.
            try:
                sampled_ev_kw = float(live_status.get("ev_power_at_site_sample")) / 1000
            except (TypeError, ValueError):
                sampled_ev_kw = 0.0
            if not math.isfinite(sampled_ev_kw):
                sampled_ev_kw = 0.0
            ev_term_kw = min(
                ev_term_kw, max(current_ev_power_kw, sampled_ev_kw, 0.0)
            )
        # Subtract battery discharge: grid export from battery isn't solar surplus.
        # A Tesla calibration discharges the battery regardless of PowerSync, so
        # that export may go to the EV instead. The grid term still limits the EV
        # to energy that is actually being exported.
        discharge_penalty_kw = 0.0 if calibration_drain else battery_discharge_kw
        surplus = -grid_kw + ev_term_kw + battery_charge_kw - discharge_penalty_kw
        battery_reserve_kw = _parallel_battery_reserve_kw(
            live_status, config, method, battery_charge_kw, reserve_key
        )
        available_kw = max(0, surplus - buffer_kw - battery_reserve_kw)
        _LOGGER.debug(
            f"Surplus calc (grid_based): grid={grid_kw:.2f}kW, ev={ev_term_kw:.2f}kW "
            f"(observed={current_ev_power_kw:.2f}kW, drift={ev_drift_kw:.2f}kW), "
            f"bat_charge={battery_charge_kw:.2f}kW, bat_discharge={battery_discharge_kw:.2f}kW → "
            f"raw={surplus:.2f}kW, buffer={buffer_kw:.2f}kW, "
            f"battery_reserve={battery_reserve_kw:.2f}kW, available={available_kw:.2f}kW"
        )
    else:  # direct method
        # Direct calculation: what solar is producing minus what's being used
        # IMPORTANT: If load sensor includes EV power (e.g., mobile connector), we need to
        # subtract it to get the "real" household load, then calculate true surplus
        battery_charge_kw = max(0, -battery_kw)
        real_household_load_kw = (
            load_kw
            if live_status.get("home_load_basis") == "excludes_ev"
            else load_kw - current_ev_power_kw
        )
        surplus = solar_kw - real_household_load_kw - battery_charge_kw
        if calibration_drain and grid_kw <= config.get("grid_import_tolerance_kw", 0.1):
            # Calibration discharge is otherwise exported; offer it to the EV.
            surplus += max(0.0, battery_kw)
        battery_reserve_kw = _parallel_battery_reserve_kw(
            live_status, config, method, battery_charge_kw, reserve_key
        )
        available_kw = max(0, surplus - buffer_kw - battery_reserve_kw)
        _LOGGER.debug(
            f"Surplus calc (direct): solar={solar_kw:.2f}kW, load={load_kw:.2f}kW (real={real_household_load_kw:.2f}kW), "
            f"bat_charge={battery_charge_kw:.2f}kW → raw={surplus:.2f}kW, "
            f"buffer={buffer_kw:.2f}kW, battery_reserve={battery_reserve_kw:.2f}kW, "
            f"available={available_kw:.2f}kW"
        )

    # Speculative discovery belongs to the bounded controller path. Never
    # replace measured surplus with a charger's minimum electrical load.
    return available_kw


def _is_ev_charging_from_solar(live_status: dict, ev_power_kw: float) -> bool | None:
    """Classify dynamic EV history only when the meters support the source."""
    if not math.isfinite(ev_power_kw) or ev_power_kw <= 0:
        return None
    try:
        grid_kw = float(live_status["grid_power"]) / 1000
        if not math.isfinite(grid_kw):
            return None
        if grid_kw >= ev_power_kw * 0.2:
            return False
        solar_kw = float(live_status["solar_power"]) / 1000
        battery_kw = float(live_status["battery_power"]) / 1000
    except (KeyError, TypeError, ValueError):
        return None
    if (
        math.isfinite(solar_kw)
        and math.isfinite(battery_kw)
        and solar_kw >= ev_power_kw * 0.8
        and battery_kw < ev_power_kw * 0.2
    ):
        return True
    return None


def _get_current_ev_prices(hass, entry_id: str) -> tuple:
    """Get current import/export prices with multi-source fallback.

    Returns:
        (import_price_cents, export_price_cents) tuple with defaults of (30.0, 8.0)
    """
    from .ev_pricing import get_current_ev_prices

    return get_current_ev_prices(hass, entry_id)


def _get_current_ev_export_price(hass, entry_id: str) -> float | None:
    """Get an authoritative live export value without synthetic fallbacks."""
    from .ev_pricing import get_current_export_price

    return get_current_export_price(hass, entry_id)


def get_price_recommendation(
    import_price_cents: float,
    export_price_cents: float,
    surplus_kw: float,
    battery_soc: float,
    min_battery_soc: float = DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    prefer_export_threshold_cents: float = 15.0,
) -> dict:
    """
    Get a charging recommendation based on current prices and surplus.

    Logic:
    - If surplus > 0 and battery SoC >= min: recommend charge (free solar)
    - If export price > threshold and surplus > 0: recommend export (sell high)
    - If import price < export price (negative spread): recommend charge (arbitrage)
    - If import price very low (< 5c): recommend charge (cheap grid)
    - Otherwise: recommend wait

    Args:
        import_price_cents: Current import price in cents/kWh
        export_price_cents: Current export price (feed-in tariff) in cents/kWh
        surplus_kw: Current solar surplus in kW
        battery_soc: Current battery SoC (0-100)
        min_battery_soc: Home battery must be at least this % before EV charging (default 80)
        prefer_export_threshold_cents: Export price above which to prefer selling (default 15c)

    Returns:
        Dictionary with recommendation, reason, and prices
    """
    recommendation = "wait"
    reason = "No clear advantage to charge now"

    # Exporting valuable solar can be cheaper than consuming it in the EV.
    if surplus_kw > 0 and export_price_cents > prefer_export_threshold_cents:
        recommendation = "export"
        reason = f"High export rate ({export_price_cents:.1f}c/kWh) - sell to grid instead"
    elif surplus_kw >= 1.0 and battery_soc >= min_battery_soc:
        recommendation = "charge"
        reason = f"Solar surplus available ({surplus_kw:.1f}kW)"
    elif surplus_kw >= 1.0 and battery_soc < min_battery_soc:
        recommendation = "wait"
        reason = f"Solar surplus available but battery only at {battery_soc:.0f}% (need {min_battery_soc}%)"
    # Check for arbitrage opportunity (import < export is rare but possible)
    elif import_price_cents < export_price_cents:
        recommendation = "charge"
        reason = f"Arbitrage: import ({import_price_cents:.1f}c) cheaper than export ({export_price_cents:.1f}c)"
    # Check for very cheap grid power (off-peak)
    elif import_price_cents < 10:
        recommendation = "charge"
        reason = f"Very cheap grid power ({import_price_cents:.1f}c/kWh) - good time to charge"
    # Check for cheap-ish grid power
    elif import_price_cents < 20:
        recommendation = "charge"
        reason = f"Reasonable grid price ({import_price_cents:.1f}c/kWh)"
    # High import price - wait for cheaper
    elif import_price_cents > 35:
        recommendation = "wait"
        reason = f"High grid price ({import_price_cents:.1f}c/kWh) - wait for cheaper rates"
    else:
        recommendation = "wait"
        reason = f"Grid at {import_price_cents:.1f}c/kWh - consider waiting for solar or off-peak"

    return {
        "import_price_cents": round(import_price_cents, 2),
        "export_price_cents": round(export_price_cents, 2),
        "surplus_kw": round(surplus_kw, 2),
        "recommendation": recommendation,
        "reason": reason,
    }


# A car below this current mostly feeds its own overhead, so a split that
# leaves a car under it is not worth making.
_SPLIT_MIN_USEFUL_AMPS = 6
# Whether each entry is currently splitting surplus between cars. Splitting
# again after a single-car period needs 10% more than the cars' minimums, so a
# surplus near the threshold does not flip allocation every cycle.
_surplus_split_active: Dict[str, bool] = {}
_SPLIT_RESUME_MARGIN = 1.1
_EV_NO_POWER_STATES = frozenset({"nopower", "disconnected", "notpluggedin", "unplugged"})
_EV_BRIDGE_STATE_MAX_AGE_SECONDS = 600


def _ev_can_take_power(hass, config_entry, vehicle_id: str, params: dict, charging_state) -> bool:
    """Whether a Tesla can draw power now: plugged in, powered and commandable.

    A fresh reading from the car's own BLE bridge wins over the HA charging
    state, which can stay at an old "No Power" while the car sleeps.
    """
    def norm(value):
        return str(value or "").strip().lower().replace(" ", "").replace("_", "")

    vin = _dynamic_ev_vehicle_vin(vehicle_id, params)
    observed = charging_state
    if vin:
        try:
            from ..tesla_ble import get_tesla_ble_charging_state, get_tesla_ble_native_sample_time

            prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vin)
            bridge = get_tesla_ble_charging_state(hass, prefix) if prefix else None
            sampled = get_tesla_ble_native_sample_time(hass, bridge) if bridge is not None else None
            if (sampled is not None
                    and (datetime.now(dt_timezone.utc) - sampled).total_seconds()
                    <= _EV_BRIDGE_STATE_MAX_AGE_SECONDS):
                observed = bridge.state
        except Exception as err:  # mapping is optional; the HA state still applies
            _LOGGER.debug("Solar split: bridge state unavailable for %s: %s", vehicle_id, err)
    if norm(observed) in _EV_NO_POWER_STATES:
        return False
    if not vin:
        return True
    try:
        from ..tesla_ev_recovery import get_vehicle_route

        route = get_vehicle_route(hass, config_entry, vin, include_in_flight=False)
        if isinstance(route, dict) and route.get("kind") == "blocked":
            return False
    except Exception as err:
        _LOGGER.debug("Solar split: route unavailable for %s: %s", vehicle_id, err)
    return True


def _distribute_surplus(entry_id: str, vehicle_id: str, total_surplus_kw: float, strategy: str) -> float:
    """
    Distribute available surplus between the cars that can take power.

    Strategies: even, priority_first, priority_only. When the surplus cannot
    give every car at least a useful charge, it goes to cars in priority order
    instead of being split into trickles; a lower-priority car only gets the
    remainder when that meets its minimum.

    Returns:
        Allocated surplus for this vehicle in kW
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    my_vehicle = vehicles.get(vehicle_id, {})
    if my_vehicle.get("can_take_power") is False:
        _LOGGER.debug(f"Distribute surplus: {vehicle_id[:8]}... cannot take power; gets 0kW")
        return 0.0
    active_vehicles = [
        (vid, v) for vid, v in vehicles.items()
        if v.get("active") and not v.get("paused") and v.get("can_take_power") is not False
    ]
    # A car left out of the split (e.g. its route is blocked) may still be
    # drawing; the surplus counts that draw as reusable, so keep it reserved.
    reserved_kw = sum(
        max(0.0, float(v.get("split_draw_kw") or 0.0))
        for vid, v in vehicles.items()
        if v.get("active") and not v.get("paused") and v.get("can_take_power") is False
    )
    total_surplus_kw = max(0.0, total_surplus_kw - reserved_kw)

    if len(active_vehicles) <= 1:
        _surplus_split_active.pop(entry_id, None)
        _LOGGER.debug(f"Distribute surplus: single vehicle {vehicle_id[:8]}... gets all {total_surplus_kw:.2f}kW")
        return total_surplus_kw

    def kw(v, amps):
        p = v.get("params", {})
        return amps * p.get("voltage", 240) * p.get("phases", 1) / 1000

    def min_kw(v):
        return kw(v, max(_effective_min_charge_amps(v.get("params", {})), _SPLIT_MIN_USEFUL_AMPS))

    def max_kw(v):
        return kw(v, _effective_max_charge_amps(v.get("params", {})))

    # Priority first; among equals the car already charging keeps it.
    ordered = sorted(active_vehicles, key=lambda x: (
        x[1].get("priority", 1), 0 if x[1].get("current_amps", 0) > 0 else 1, x[0]))
    _LOGGER.debug(
        f"Distribute surplus: {len(ordered)} vehicles active: "
        f"{[(vid[:8], v.get('priority', 1)) for vid, v in ordered]}, strategy={strategy}"
    )

    def by_priority():
        remaining, result = max(0.0, total_surplus_kw), {}
        for index, (vid, v) in enumerate(ordered):
            give = min(remaining, max_kw(v))
            if index > 0 and give < min_kw(v):
                give = 0.0
            result[vid] = give
            remaining -= give
        # A car dropped to 0 keeps drawing until its stop delay ends; keep
        # that draw out of the cars that still get surplus.
        unfunded = sum(max(0.0, float(v.get("split_draw_kw") or 0.0))
                       for vid, v in ordered if result[vid] <= 0)
        for vid, _v in ordered:
            if unfunded <= 0:
                break
            if result[vid] > 0:
                taken = min(result[vid], unfunded)
                result[vid] -= taken
                unfunded -= taken
        return result

    if strategy == "priority_only":
        allocations = {vid: (max(0.0, total_surplus_kw) if index == 0 else 0.0)
                       for index, (vid, _v) in enumerate(ordered)}
    elif strategy == "even":
        need = sum(min_kw(v) for _vid, v in ordered)
        threshold = need if _surplus_split_active.get(entry_id) else need * _SPLIT_RESUME_MARGIN
        if total_surplus_kw >= threshold:
            _surplus_split_active[entry_id] = True
            # Even split; a car capped at its max passes the rest on.
            remaining, pending, allocations = total_surplus_kw, list(ordered), {}
            while pending:
                share = remaining / len(pending)
                capped = [(vid, v) for vid, v in pending if max_kw(v) <= share]
                if not capped:
                    allocations.update({vid: share for vid, _v in pending})
                    break
                for item in capped:
                    allocations[item[0]] = max_kw(item[1])
                    remaining -= max_kw(item[1])
                    pending.remove(item)
        else:
            _surplus_split_active[entry_id] = False
            allocations = by_priority()
    elif strategy == "priority_first":
        allocations = by_priority()
    else:
        allocations = {vehicle_id: total_surplus_kw}

    allocated = allocations.get(vehicle_id, 0.0)
    _LOGGER.debug(
        f"Distribute surplus: {vehicle_id[:8]}... (priority={my_vehicle.get('priority', 1)}) "
        f"gets {allocated:.2f}kW of {total_surplus_kw:.2f}kW ({strategy})"
    )
    return allocated


def _dynamic_ev_vehicle_vin(vehicle_id: str, params: Dict[str, Any]) -> Optional[str]:
    """Return the specific vehicle identifier used by plug-status checks."""
    return (
        params.get("vehicle_vin")
        or params.get("vehicle_id")
        or (vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None)
    )


# Number of CONSECUTIVE "not plugged in" reads required before tearing down an
# active NON-BLE dynamic session. ``is_ev_plugged_in`` returns False both for a
# genuine unplug AND for a transient loss of telemetry (cloud integration
# momentarily down, empty entity registry, OCPP "no connector shows present").
# Clearing on a single False would falsely stop an actively-charging car and
# drop its lease on any brief telemetry blip — worse than the lease leak we are
# fixing. Requiring 2 consecutive reads makes a one-cycle blip harmless while a
# genuinely unplugged car still clears ~one cycle (~30-60s) later.
#
# BLE sessions are exempt: their plug status is a direct local ESPHome read
# (``binary_sensor.{prefix}_status`` + charge-cable sensor), not a cloud/
# registry lookup, so it was already trusted for single-cycle clearing before
# OB-18 generalized this helper. Keeping BLE on clear-on-first-read preserves
# that established behavior.
_DYNAMIC_UNPLUG_DEBOUNCE_CYCLES = 2


async def _ev_seen_charging(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_vin: Optional[str],
) -> bool:
    """Whether current evidence shows the car charging (contradicts unplugged/unknown-away).

    A fresh Wall Connector disconnect is a confirmed unplug and always wins,
    and only charging readings from the last few minutes count.
    """
    try:
        from .ev_charging_planner import (
            CONTRADICTING_CHARGE_MAX_AGE_SECONDS,
            is_ev_actively_charging,
        )

        if _fresh_wall_connector_unplugged_at(hass, config_entry, vehicle_vin) is not None:
            return False
        return await is_ev_actively_charging(
            hass, config_entry, vehicle_vin=vehicle_vin,
            max_age_s=CONTRADICTING_CHARGE_MAX_AGE_SECONDS,
        ) is True
    except Exception as err:  # evidence only; never blocks the normal path
        _LOGGER.debug("Dynamic EV: charging probe failed for %s: %s", vehicle_vin, err)
        return False


async def _clear_ble_dynamic_session_if_unplugged(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
    expected_state: Optional[Dict[str, Any]] = None,
) -> bool:
    """Clear a stale dynamic session when the vehicle is definitively unplugged.

    Despite the name (kept to avoid touching every call site), this checks
    plug state for ALL providers via ``is_ev_plugged_in`` — not just BLE.
    ``is_ev_plugged_in`` itself dispatches to the right provider (Sigenergy,
    Zaptec, OCPP, generic charger, Fleet/Teslemetry, or Tesla BLE) and already
    treats an asleep/unavailable vehicle as "assume plugged in" rather than
    unplugged, so this is safe to call unconditionally from both the
    battery-target and solar-surplus dynamic loops. Without this, only BLE
    vehicles ever had their mid-session unplug detected — Fleet/Teslemetry/
    OCPP/generic loadpoints kept a stale ev_ownership lease (blocking the
    other vehicle's cross-family start) and kept issuing amp commands against
    an unplugged car.

    Non-BLE teardown is debounced: the session is only cleared after
    ``_DYNAMIC_UNPLUG_DEBOUNCE_CYCLES`` CONSECUTIVE unplugged reads, tracked on
    ``state["consecutive_unplugged"]`` in the dynamic-session dict. A single
    unplugged read (which may just be a momentary cloud-telemetry gap) keeps the
    session; a plugged read resets the counter. BLE sessions (local plug read)
    keep the original clear-on-first-read behavior. Return True when the
    update must stop, including when the final EVAC check is inconclusive
    and cleanup must wait for fresh evidence.
    """
    vehicle_vin = _dynamic_ev_vehicle_vin(vehicle_id, params)
    is_ble = bool(vehicle_vin) and str(vehicle_vin).startswith("ble_")

    try:
        from .ev_charging_planner import is_ev_plugged_in

        plugged_in = await is_ev_plugged_in(hass, config_entry, vehicle_vin=vehicle_vin)
    except Exception as err:
        _LOGGER.debug("Dynamic EV: could not verify plug state for %s: %s", vehicle_id, err)
        return False

    state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
    if expected_state is not None and state is not expected_state:
        _LOGGER.debug(
            "Dynamic EV: session changed during plug-state check for %s; "
            "discarding stale result",
            vehicle_id,
        )
        return False

    if plugged_in:
        # Reset the debounce counter on any confirmed-plugged read.
        if isinstance(state, dict) and state.get("consecutive_unplugged"):
            state["consecutive_unplugged"] = 0
        return False

    # Not plugged in — for non-BLE providers this could be a genuine unplug OR a
    # transient cloud-telemetry gap, so debounce over consecutive reads. BLE
    # reads locally and clears on the first unplugged read (original behavior).
    if not is_ble:
        consecutive = 0
        if isinstance(state, dict):
            consecutive = int(state.get("consecutive_unplugged", 0) or 0) + 1
            state["consecutive_unplugged"] = consecutive

        if consecutive < _DYNAMIC_UNPLUG_DEBOUNCE_CYCLES:
            _LOGGER.debug(
                "⚡ Dynamic EV: %s read as not plugged in (%d/%d) — keeping "
                "session in case plug telemetry is momentarily unavailable",
                vehicle_id,
                consecutive,
                _DYNAMIC_UNPLUG_DEBOUNCE_CYCLES,
            )
            return False

    # Phase 2: "not plugged in" is often an offline bridge or unavailable
    # entity, not a real unplug. A car seen actively charging is plugged in;
    # releasing it would leave that charge running with nothing in control.
    if await _ev_seen_charging(hass, config_entry, vehicle_vin):
        if _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) is not state:
            return False
        if isinstance(state, dict) and not state.get("plug_reading_contradicted"):
            state["plug_reading_contradicted"] = True
            _LOGGER.info(
                "⚡ Dynamic EV: %s reads as not plugged in but is charging; "
                "keeping the session until a real unplug",
                vehicle_id,
            )
        return False
    if isinstance(state, dict):
        state.pop("plug_reading_contradicted", None)

    from .ev_ownership import owner_family

    price_level_evac = (
        params.get("charger_type") == "sigenergy"
        and params.get("sigenergy_charger_type", "evac") == "evac"
        and owner_family(params.get("owner_mode")) == "price_level"
    )
    if price_level_evac:
        from .ev_charging_planner import _is_disconnected_sigenergy_evac

        read_started = datetime.now(dt_timezone.utc)
        observed = await _read_dynamic_sigenergy_charger_state(config_entry, params)
        if not (
            is_current_ev_power_observation(read_started)
            and _is_disconnected_sigenergy_evac(observed)
        ):
            return True
        if _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) is not state:
            return True

    _LOGGER.info(
        "⚡ Dynamic EV: clearing stale session for %s because vehicle is not "
        "plugged in",
        vehicle_id,
    )
    stop_params = {
        "vehicle_id": vehicle_id,
        "stop_charging": False,
        "stop_reason": "vehicle unplugged",
    }
    if price_level_evac:
        stop_params["_expected_state"] = state
        stop_params["_confirmed_evac_unplug"] = True
    await _action_stop_ev_charging_dynamic(
        hass, config_entry, stop_params,
    )
    return True


# One "charge complete" notice per vehicle per completion. Cleared when a
# Solar Surplus start is accepted for that vehicle again.
_CHARGE_COMPLETE_NOTICE_SUPPRESS_SECONDS = 6 * 3600
_charge_complete_notified_at: Dict[tuple, float] = {}


def _clear_charge_complete_notice(entry_id: str, vehicle_id: Any) -> None:
    _charge_complete_notified_at.pop((entry_id, vehicle_id), None)


def _claim_charge_complete_notice(entry_id: str, vehicle_id: Any) -> bool:
    """Return True only for the first completion notice in the window."""
    now = time.time()
    key = (entry_id, vehicle_id)
    last = _charge_complete_notified_at.get(key)
    if last is not None and now - last < _CHARGE_COMPLETE_NOTICE_SUPPRESS_SECONDS:
        return False
    _charge_complete_notified_at[key] = now
    return True


async def _solar_surplus_switch_to_next_vehicle(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    completed_vehicle_id: str,
    current_params: Dict[str, Any],
) -> None:
    """
    When a vehicle finishes charging in solar surplus mode, stop its session
    and try to start surplus charging on the next available vehicle.
    """
    from .ev_charging_planner import discover_all_tesla_vehicles, is_ev_plugged_in

    completed_name = _get_vehicle_name_from_vin(hass, completed_vehicle_id) or completed_vehicle_id[:8]

    # Stop the completed vehicle's dynamic session (don't send stop command — it's already done)
    await _action_stop_ev_charging_dynamic(
        hass, config_entry,
        {
            "vehicle_id": completed_vehicle_id,
            "stop_charging": False,
            "stop_reason": f"charge complete",
        }
    )

    # Send notification about completion, once per completion.
    if _claim_charge_complete_notice(entry_id, completed_vehicle_id):
        try:
            await _send_expo_push(
                hass, "EV Charging",
                f"{completed_name} charge complete — checking other vehicles",
                notification_type="ev_charge_completed",
            )
        except Exception:
            pass
    else:
        _LOGGER.debug(
            "Solar surplus EV: charge-complete notice for %s already sent",
            completed_vehicle_id[:8],
        )

    # Discover all Tesla vehicles and find one that's plugged in and not complete
    try:
        all_vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    except Exception as e:
        _LOGGER.warning(f"Solar surplus: Could not discover vehicles for fallback: {e}")
        return

    for vehicle in all_vehicles:
        vin = vehicle["vin"]
        name = vehicle["name"]

        # Skip the completed vehicle
        if vin == completed_vehicle_id:
            continue

        # Check if plugged in
        plugged_in = await is_ev_plugged_in(hass, config_entry, vehicle_vin=vin)
        if not plugged_in:
            _LOGGER.debug(f"Solar surplus fallback: {name} ({vin[:8]}...) not plugged in, skipping")
            continue

        new_params = {**current_params, "vehicle_vin": vin, "vehicle_id": vin, "vehicle_name": name}
        if await _is_vehicle_charge_complete(hass, vin):
            continue
        if await _dynamic_ev_full_soc_reason(hass, config_entry, vin, new_params):
            continue

        try:
            if not await _action_start_ev_charging_dynamic(hass, config_entry, new_params, context=None):
                continue
            await _send_expo_push(
                hass, "EV Charging",
                f"Solar surplus switching to {name}",
                notification_type="ev_vehicle_switched",
            )
        except Exception as e:
            _LOGGER.error(f"Solar surplus fallback: Failed to start {name}: {e}")
        return

    _LOGGER.info(f"⚡ Solar surplus EV: No other vehicles available for charging")


def _refuse_rate(params: Any, reason: str, result: Optional[bool] = False) -> Optional[bool]:
    """Record why a rate command was not sent, so the caller can report it."""
    if isinstance(params, dict):
        params["_rate_refusal_reason"] = reason
    _LOGGER.info("Dynamic EV: rate command not sent: %s", reason)
    return result


def _stamp_dynamic_rate_command(
    config_entry: ConfigEntry | None, vehicle_id: str, result: Any
) -> Any:
    """Record that a rate was submitted, so readback waits for it to settle."""
    if result is not False and config_entry is not None:
        active_state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
        if isinstance(active_state, dict):
            active_state["rate_command_at"] = time.time()
    return result


@guard_ev_control
async def _set_vehicle_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    amps: int,
    params: dict,
) -> bool:
    """Apply the final per-phase clamp to an owned rate command."""
    from .shared_generic_charger import start_allowed, stop_allowed
    params.pop("_tesla_native_submitted_amps", None)
    params.pop("_tesla_entity_range_fallback_amps", None)
    params.pop("_tesla_ble_applied_amps", None)
    params.pop("_phase_load_management_applied_amps", None)
    params.pop("_rate_refusal_reason", None)
    if amps <= 0 and config_entry is not None and not stop_allowed(hass, config_entry, params):
        return _refuse_rate(params, "shared charger profile does not allow this stop")
    if amps > 0 and config_entry is not None and not start_allowed(hass, config_entry, params):
        return _refuse_rate(params, "shared charger profile does not allow this start")
    # A shared physical charger is intentionally inert until the user chooses
    # one connected profile.  Explicit/manual commands retain their historical
    # behavior, but background controllers must never apply one profile's
    # target/limits to a different connected vehicle.
    if config_entry is not None and not params.get("_user_initiated"):
        try:
            from .ev_loadpoint_profiles import profile_is_effective

            store = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get(
                "automation_store"
            )
            stored_data = getattr(store, "_data", {}) or {}
            profiles = [
                item
                for item in stored_data.get("vehicle_charging_configs", [])
                if isinstance(item, Mapping)
            ]
            if not profile_is_effective(profiles, stored_data, vehicle_id):
                return _refuse_rate(
                    params, f"{vehicle_id} is not the selected shared loadpoint profile"
                )
        except Exception:
            # A missing store cannot prove that this is a shared profile; keep
            # the established command path for partial-startup compatibility.
            pass
    if not _phase_load_management_applies(hass, config_entry, params):
        return await _set_vehicle_amps_unchecked(
            hass, config_entry, vehicle_id, amps, params
        )

    entry_id = config_entry.entry_id
    lock = _phase_load_management_locks.setdefault(entry_id, asyncio.Lock())
    async with lock:
        applied_amps = await _phase_load_managed_target_amps(
            hass,
            config_entry,
            vehicle_id,
            amps,
            params,
        )
        params["_phase_load_management_applied_amps"] = applied_amps
        active_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        current_amps = int(
            (active_state or {}).get(
                "current_amps", params.get("current_charge_amps", 0)
            )
            or 0
        )
        if amps > 0 and applied_amps <= 0 and current_amps <= 0:
            return _refuse_rate(
                params, "phase load management left no headroom for this start"
            )
        success = await _set_vehicle_amps_unchecked(
            hass, config_entry, vehicle_id, applied_amps, params
        )
        if success:
            entry_targets = _phase_load_management_targets.setdefault(entry_id, {})
            if applied_amps > 0:
                target_params = dict(params)
                target_params.pop("_user_initiated", None)
                entry_targets[vehicle_id] = {
                    "amps": applied_amps,
                    "params": target_params,
                }
            else:
                entry_targets.pop(vehicle_id, None)
        return success


def _prioritise_switch_only_price_level(hass, config_entry, params) -> bool:
    from .ev_ownership import owner_family

    return (
        config_entry is not None
        and params.get("charger_type") == "generic"
        and bool(params.get("charger_switch_entity"))
        and not params.get("charger_amps_entity")
        and owner_family(params.get("owner_mode")) == "price_level"
        and not params.get("no_grid_import", False)
        and config_entry.options.get(
            CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
            config_entry.data.get(CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV),
        ) is True
        and not _phase_load_management_enabled(hass, config_entry)
    )


async def _switch_only_start_fits_budget(hass, config_entry, vehicle_id, params) -> bool:
    """A switch adds its entire configured load. Delayed EV power cannot offset it."""
    limit_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
    site = await _get_initial_smart_schedule_live_status(hass, config_entry)
    grid_w = (site or {}).get("grid_power")
    voltage = _coerce_positive_float(params.get("voltage", 240))
    if (
        isinstance(grid_w, bool)
        or not isinstance(grid_w, (int, float))
        or not math.isfinite(grid_w)
        or voltage is None
    ):
        _LOGGER.info("Price Level: waiting for valid site import and charger voltage before switch-on")
        return False

    amps = _effective_max_charge_amps(params, hass)
    phases = _get_phases_from_config(hass, config_entry, params)
    full_w = amps * voltage * phases
    headroom_w = (limit_kw if limit_kw is not None else 12.5) * 1000 - grid_w
    plan_kw = _optimizer_planned_ev_charge_kw(hass, config_entry, vehicle_id)
    if full_w > headroom_w + 1e-6 or (plan_kw is not None and full_w > plan_kw * 1000 + 1e-6):
        _LOGGER.info(
            "Price Level: holding switch off (full rate %.0f W, site headroom %.0f W, EV plan %s kW)",
            full_w, headroom_w, plan_kw,
        )
        return False
    return True


async def _set_vehicle_amps_unchecked(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    amps: int,
    params: dict
) -> bool:
    """
    Set charging amps for any charger type (Tesla, OCPP, generic HA entities, Zaptec).

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_id: Vehicle identifier (VIN for Tesla, charger ID for OCPP)
        amps: Target charging amperage (0 = stop charging)
        params: Charger parameters including charger_type

    Returns:
        True if successful
    """
    charger_type = params.get("charger_type", "tesla")

    if charger_type == "tesla":
        params.pop("_rate_refusal_reason", None)
        owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
        if owner_mode:
            from .ev_ownership import owner_family

            if owner_family(owner_mode) != "manual":
                away_location = await _tesla_vehicle_away_location(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )
                if away_location:
                    return _refuse_rate(
                        params, f"vehicle is away ({away_location})"
                    )
        if amps == 0:
            return await _action_stop_ev_charging(hass, config_entry, {
                "vehicle_vin": vehicle_id,
                "stop_reason": params.get("_amps_zero_reason") or "charging rate set to 0 A",
            })
        command_params = {
            **params,
            "amps": amps,
            "vehicle_vin": vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None,
            "max_charge_amps": params.get("max_charge_amps"),
            "allow_stale_entity_max_override": params.get(
                "allow_stale_entity_max_override",
                False,
            ),
        }
        if params.get("owner_mode") == "scheduled":
            from .ev_ownership import get_ev_ownership
            state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
            if state and state.get("params") is params and state.get("transport_recovery_pending"):
                owner = state.get("ownership")

                def still_owns_scheduled_retry():
                    return (owner is not None and owner.get("owner_mode") == "scheduled"
                            and state.get("active") and state.get("transport_recovery_pending")
                            and _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) is state
                            and get_ev_ownership(hass, config_entry, vehicle_id)[1] is owner)

                command_params["_tesla_scheduled_rate_recovery_current"] = still_owns_scheduled_retry
        success = _stamp_dynamic_rate_command(
            config_entry,
            vehicle_id,
            await _action_set_ev_charging_amps(
                hass,
                config_entry,
                command_params,
            ),
        )
        params["max_charge_amps"] = command_params.get("max_charge_amps")
        for key in (
            "_tesla_native_submitted_amps",
            "_tesla_entity_range_fallback_amps",
            "_tesla_ble_applied_amps",
            "_rate_refusal_reason",
        ):
            if key in command_params:
                params[key] = command_params[key]
            else:
                params.pop(key, None)
        return success

    elif charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP charger ID not configured")
            return False
        if amps == 0:
            return await _stop_ocpp_charging(hass, ocpp_charger_id)
        # Transaction availability can change after a failed attempt.  Retry
        # with backoff, always requiring accepted current control before start.
        params.pop("_ocpp_current_limit_unsupported", None)
        entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(
            getattr(config_entry, "entry_id", "_default"), {}
        )
        retries = entry_data.setdefault("_ocpp_current_limit_retry_after", {})
        retry_key = str(ocpp_charger_id)
        if time.time() < retries.get(retry_key, 0):
            _LOGGER.debug(
                "OCPP charger %s: deferring managed start to %sA during current-limit retry backoff",
                ocpp_charger_id,
                amps,
            )
            return False
        amps_ok = await _set_ocpp_charging_amps(hass, ocpp_charger_id, amps)
        if not amps_ok:
            retries[retry_key] = time.time() + 60
            _LOGGER.warning(
                "OCPP charger %s: current limit update to %sA failed; refusing managed start",
                ocpp_charger_id,
                amps,
            )
            return False
        retries.pop(retry_key, None)
        if _has_pre_charge_wake(params):
            ready, block_reason = _ocpp_charger_ready_for_wake(hass, str(ocpp_charger_id))
            if not ready:
                _LOGGER.warning("OCPP charger wake/start blocked: %s", block_reason)
                return False
            if not await _run_pre_charge_wake_sequence(hass, params, "ocpp"):
                return False
        start_ok = await _start_ocpp_charging(hass, ocpp_charger_id)
        if not amps_ok:
            _LOGGER.debug(
                "OCPP charger %s start command %s even though current limit update failed",
                ocpp_charger_id, "succeeded" if start_ok else "failed",
            )
        return start_ok

    elif charger_type == "zaptec":
        if amps == 0:
            return await _stop_zaptec_charging(
                hass,
                config_entry,
                pending_start=bool(
                    params.get("_zaptec_pending_start")
                    or params.get("zaptec_pending_start")
                ),
            )
        return await _start_zaptec_charging(hass, config_entry, amps, params)

    elif charger_type == "sigenergy":
        if config_entry is None:
            _LOGGER.error("Sigenergy charger control requires a config entry")
            return False
        params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
        if amps == 0:
            return await _stop_sigenergy_charger(hass, config_entry, params)
        config = _sigenergy_charger_config(config_entry, params)
        if config["charger_type"] == "evdc":
            if not await _set_sigenergy_charger_amps(hass, config_entry, params, amps):
                return False
            if params.get("_sigenergy_start_after_rate_limit"):
                return await _start_sigenergy_charger(hass, config_entry, params)
            return True
        if not await _set_sigenergy_charger_amps(hass, config_entry, params, amps):
            return False
        return await _start_sigenergy_charger(hass, config_entry, params)

    elif _is_ha_native_charger_type(charger_type):
        if amps == 0:
            return await _stop_ha_native_charger(hass, params)

        amps_ok = await _set_ha_native_charging_amps(hass, params, amps)
        if not await _run_pre_charge_wake_sequence(hass, params, str(charger_type)):
            return False
        start_ok = await _start_ha_native_charger(hass, params)
        if not amps_ok:
            _LOGGER.debug(
                "HA-native charger start command %s even though current limit update failed",
                "succeeded" if start_ok else "failed",
            )
        return start_ok

    elif charger_type == "generic":
        # Use HA service calls to switch and number entities
        # Supports two modes:
        #   1) Switch + optional amps: switch on/off to start/stop, amps to set rate
        #   2) Amps-only (no switch): set amps to 0 to pause, >0 to charge
        #      (e.g. Evnex pauses at <=5A — the min_charge_amps floor handles this)
        switch_entity = params.get("charger_switch_entity")
        amps_entity = params.get("charger_amps_entity")
        applied_amps = amps
        manual_failure = params.get("_manual_command_failure")
        confirmation_started_at = (
            datetime.now(dt_timezone.utc)
            if amps > 0 and params.get("require_physical_start_confirmation")
            else None
        )

        if not switch_entity and not amps_entity:
            _LOGGER.error(
                "Generic charger control requires a switch or amps entity"
            )
            _record_manual_generic_failure(manual_failure, "control_validation")
            return False

        try:
            if amps == 0:
                # Stop/pause charging
                if switch_entity:
                    if not await _stop_generic_charger_switch(hass, switch_entity):
                        return False
                elif amps_entity and not await _set_generic_charger_amps_entity(
                    hass, amps_entity, 0, manual_failure
                ):
                    return False
            else:
                # Set amps and ensure charger is on
                ready, block_reason = _generic_charger_ready_for_start(hass, params)
                if not ready:
                    _LOGGER.warning("Generic charger set amps blocked: %s", block_reason)
                    _record_manual_generic_failure(
                        manual_failure, "readiness", params.get("charger_status_entity")
                    )
                    return False
                prioritise_switch = _prioritise_switch_only_price_level(hass, config_entry, params)
                if prioritise_switch:
                    session = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
                    ownership = (session or {}).get("ownership")
                if not await _run_pre_charge_wake_sequence(hass, params, "generic"):
                    _record_manual_generic_failure(
                        manual_failure, "pre_charge_wake", params.get("pre_charge_wake_entity")
                    )
                    return False
                if confirmation_started_at is not None and not switch_entity:
                    confirmation_started_at = datetime.now(dt_timezone.utc)
                if amps_entity:
                    normalized_amps = _normalize_generic_charger_amps(
                        hass,
                        amps_entity,
                        amps,
                    )
                    if normalized_amps is None:
                        return False
                    applied_amps = normalized_amps
                    if not await _set_generic_charger_amps_entity(
                        hass,
                        amps_entity,
                        applied_amps,
                        manual_failure,
                    ):
                        return False
                if confirmation_started_at is not None and switch_entity:
                    # Setup/wake/current writes can take time. Their telemetry
                    # must not confirm the later switch start.
                    confirmation_started_at = datetime.now(dt_timezone.utc)
                before_turn_on = None
                if prioritise_switch:
                    async def admit_switch_start() -> bool:
                        nonlocal confirmation_started_at
                        if not await _switch_only_start_fits_budget(hass, config_entry, vehicle_id, params):
                            return False
                        current = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
                        if current is not session or (
                            current is not None and (
                                not current.get("active") or current.get("ownership") is not ownership
                            )
                        ):
                            return False
                        pending = params.get("_generic_pending_start") or {}
                        if pending.get("cancelled") or not _generic_start_cleanup_is_current(
                            hass, config_entry, vehicle_id, params
                        ):
                            return False
                        if confirmation_started_at is not None:
                            confirmation_started_at = datetime.now(dt_timezone.utc)
                        return True

                    before_turn_on = admit_switch_start

                if switch_entity and not await _start_generic_charger_switch(
                    hass, switch_entity, manual_failure, before_turn_on=before_turn_on
                ):
                    return False
                if confirmation_started_at is not None:
                    confirmed = False
                    confirmation_params = dict(params)
                    entry_options = getattr(config_entry, "options", {}) or {}
                    entry_data = getattr(config_entry, "data", {}) or {}
                    confirmation_params.setdefault(
                        CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                        entry_options.get(
                            CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                            entry_data.get(
                                CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                                DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                            ),
                        ),
                    )
                    try:
                        confirmed, evidence = await _wait_for_generic_physical_start(
                            hass,
                            confirmation_params,
                            confirmation_started_at,
                        )
                    finally:
                        # Cancellation during cloud settlement must compensate
                        # the accepted start before propagating to the caller.
                        if (
                            not confirmed
                            and _generic_start_cleanup_is_current(
                                hass,
                                config_entry,
                                vehicle_id,
                                params,
                            )
                        ):
                            cleanup_params = dict(params)
                            cleanup_params.pop("require_physical_start_confirmation", None)
                            try:
                                await _set_vehicle_amps_unchecked(
                                    hass,
                                    config_entry,
                                    vehicle_id,
                                    0,
                                    cleanup_params,
                                )
                            except Exception as cleanup_error:
                                _LOGGER.warning(
                                    "Generic charger start cleanup failed for %s: %s",
                                    vehicle_id,
                                    cleanup_error,
                                )
                        elif not confirmed:
                            _LOGGER.info(
                                "Skipping superseded Generic charger start cleanup "
                                "for %s",
                                vehicle_id,
                            )
                    if not confirmed:
                        _LOGGER.warning(
                            "Generic charger start was not promoted to a session: %s",
                            evidence,
                        )
                        _record_manual_generic_failure(
                            manual_failure,
                            "start_readback",
                            params.get("charger_power_entity")
                            or params.get("charger_status_entity"),
                        )
                        return False
            _LOGGER.info(
                "Set generic charger to %sA via %s",
                applied_amps,
                amps_entity or switch_entity,
            )
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to set generic charger amps: {e}")
            return False

    _LOGGER.warning(f"Unknown charger type: {charger_type}")
    return False


def _effective_max_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the configured max current, capped by a generic HA entity max."""
    configured_max = _coerce_positive_int(params.get("max_charge_amps"), 32) or 32
    if params.get("charger_type", "tesla") != "generic" or hass is None:
        return configured_max
    _effective_min, effective_max, bounds_valid = _generic_charger_effective_integer_bounds(
        hass,
        params,
        configured_max,
    )
    if bounds_valid:
        return effective_max
    return configured_max


def _effective_min_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the minimum current the selected charger can actually accept."""
    configured_min = _coerce_positive_int(params.get("min_charge_amps"), 5) or 5
    charger_type = params.get("charger_type", "tesla")
    if charger_type == "tesla":
        return max(
            configured_min,
            _tesla_hardware_min_charge_amps(params, hass),
        )
    if charger_type == "ocpp":
        # OCPP AC charging follows the EVSE/J1772 6A floor. Some HACS OCPP
        # entities expose a stale or capability range below that; do not let
        # dynamic control chase invalid 0-5A targets.
        return max(configured_min, OCPP_MIN_CHARGE_AMPS)
    if charger_type == "sigenergy":
        return max(configured_min, OCPP_MIN_CHARGE_AMPS)
    if charger_type == "generic" and hass is not None:
        effective_min, _effective_max, bounds_valid = _generic_charger_effective_integer_bounds(
            hass,
            params,
        )
        if not bounds_valid:
            configured_max = _coerce_positive_int(params.get("max_charge_amps"), 32) or 32
            return max(configured_min, configured_max) + 1
        configured_min = effective_min
    return configured_min


def _hardware_min_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the physical floor independently of the configured start floor."""
    if params.get("charger_type", "tesla") == "tesla":
        return _tesla_hardware_min_charge_amps(params, hass)
    return _effective_min_charge_amps(params, hass)


async def _set_ocpp_charging_amps(
    hass: HomeAssistant,
    charger_id: int,
    amps: int,
) -> bool:
    """Set charging amps for an OCPP charger.

    HACS OCPP 0.12+ exposes a transaction-bound session-current API alongside
    the station-wide maximum API.  Per-EV rate control must use the former
    whenever it is available; a station maximum is not connector-scoped and
    OCPP 2.x rejects its default relative profile.
    """
    from ..const import DOMAIN

    charger_id = str(charger_id)
    base_id, connector_id = _ocpp_charger_base_and_connector(charger_id)
    server_found = False
    hacs_server_found = False
    session_api_found = False

    central_systems = tuple((hass.data.get("ocpp") or {}).values())

    for central_system in central_systems:
        session_rate_api = getattr(central_system, "set_session_charge_rate_amps", None)
        if session_rate_api is not None:
            session_api_found = True
            target_connector = connector_id or 1
            session_available = getattr(central_system, "session_limit_available", None)
            if session_available is None:
                _LOGGER.warning(
                    "OCPP charger %s exposes transaction current control without "
                    "an availability check; refusing a station-wide fallback",
                    charger_id,
                )
                continue
            try:
                if not session_available(base_id, target_connector):
                    _LOGGER.debug(
                        "OCPP charger %s session current limit is unavailable for connector %s; "
                        "an active transaction is required",
                        charger_id,
                        target_connector,
                    )
                    continue
                success = await session_rate_api(
                    base_id,
                    target_connector,
                    float(amps),
                )
                if success:
                    _LOGGER.info(
                        "Set OCPP charger %s connector %s to %dA via HACS OCPP session API",
                        charger_id,
                        target_connector,
                        amps,
                    )
                    return True
            except Exception as e:
                _LOGGER.error(
                    "Failed to set OCPP session charging amps through HACS OCPP API: %s",
                    e,
                )

    if session_api_found:
        _LOGGER.warning(
            "OCPP charger %s transaction current limit was unavailable or rejected; "
            "not using the station-wide maximum API",
            charger_id,
        )
        return False

    for central_system in central_systems:
        if not hasattr(central_system, "set_max_charge_rate_amps"):
            continue
        hacs_server_found = True
        try:
            kwargs = {}
            if connector_id is not None:
                kwargs["connector_id"] = connector_id
            success = await central_system.set_max_charge_rate_amps(
                base_id,
                float(amps),
                **kwargs,
            )
            if success:
                _LOGGER.info("Set OCPP charger %s to %dA via HACS OCPP API", charger_id, amps)
                return True
        except Exception as e:
            _LOGGER.error("Failed to set OCPP charging amps through HACS OCPP API: %s", e)

    if hacs_server_found:
        _LOGGER.warning(
            "OCPP charger %s current limit rejected by HACS OCPP/charge point",
            charger_id,
        )
        return False

    try:
        # Find the OCPP charger controller in hass.data
        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
            if isinstance(entry_data, dict) and "ocpp_server" in entry_data:
                ocpp_server = entry_data["ocpp_server"]
                if hasattr(ocpp_server, "set_charging_profile"):
                    server_found = True
                    success = await ocpp_server.set_charging_profile(charger_id, amps)
                    if success:
                        _LOGGER.info(f"Set OCPP charger {charger_id} to {amps}A")
                        return True

    except Exception as e:
        _LOGGER.error(f"Failed to set OCPP charging amps through server: {e}")

    current_entity = _find_ocpp_current_limit_entity(hass, charger_id)
    if current_entity:
        try:
            target_amps = max(OCPP_MIN_CHARGE_AMPS, int(amps))
            entity_state = hass.states.get(current_entity)
            if entity_state:
                entity_min = entity_state.attributes.get("min")
                entity_max = entity_state.attributes.get("max")
                if entity_max is not None and int(entity_max) < OCPP_MIN_CHARGE_AMPS:
                    _LOGGER.warning(
                        "OCPP charger %s current-limit entity %s reports max=%sA below the 6A EVSE minimum; treating current limiting as unsupported",
                        charger_id,
                        current_entity,
                        entity_max,
                    )
                    return False
                if entity_min is not None:
                    target_amps = max(int(entity_min), target_amps)
                if entity_max is not None:
                    target_amps = min(int(entity_max), target_amps)

            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": current_entity, "value": target_amps},
                blocking=True,
            )
            _LOGGER.info(
                "Set OCPP charger %s to %dA via %s",
                charger_id, target_amps, current_entity,
            )
            return True
        except Exception as e:
            _LOGGER.error("Failed to set OCPP amps via %s: %s", current_entity, e)

    if server_found:
        _LOGGER.warning(
            "OCPP charger %s current limit not updated: server command failed and no current-limit number entity was found",
            charger_id,
        )
    else:
        _LOGGER.warning(
            "OCPP charger %s current limit not updated: no OCPP server or current-limit number entity found",
            charger_id,
        )
    return False


def _parse_time_window(time_str: str) -> Optional[dt_time]:
    """Parse time string (HH:MM) to time object."""
    if not time_str:
        return None
    try:
        parts = time_str.split(":")
        return dt_time(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        return None


def _get_window_end_datetime(
    window_end_str: str,
    window_start_str: str,
    timezone_str: str
) -> Optional[datetime]:
    """Calculate the datetime when the time window ends.

    Handles windows that cross midnight (e.g., 22:00 - 06:00).
    Returns None if parsing fails.
    """
    from zoneinfo import ZoneInfo

    window_end = _parse_time_window(window_end_str)
    window_start = _parse_time_window(window_start_str)

    if not window_end:
        return None

    try:
        tz = ZoneInfo(timezone_str)
    except Exception:
        tz = ZoneInfo("UTC")

    now = datetime.now(tz)
    today = now.date()

    # Create end datetime for today
    end_datetime = datetime.combine(today, window_end, tzinfo=tz)

    # Handle cross-midnight windows
    if window_start and window_end < window_start:
        # Window crosses midnight (e.g., 22:00 - 06:00)
        # If we're past midnight (current time < start time), end is today
        # If we're before midnight (current time >= start time), end is tomorrow
        if now.time() >= window_start:
            # We're in the first part of the window (before midnight)
            # End is tomorrow
            from datetime import timedelta as td
            end_datetime = end_datetime + td(days=1)

    # If end time has already passed today, move to tomorrow
    if end_datetime <= now:
        from datetime import timedelta as td
        end_datetime = end_datetime + td(days=1)

    return end_datetime


def _is_inside_time_window(
    window_start_str: str,
    window_end_str: str,
    timezone_str: str
) -> bool:
    """Check if current time is inside the specified time window."""
    from zoneinfo import ZoneInfo

    window_start = _parse_time_window(window_start_str)
    window_end = _parse_time_window(window_end_str)

    if not window_start or not window_end:
        return True  # No window defined, always inside

    try:
        tz = ZoneInfo(timezone_str)
    except Exception:
        tz = ZoneInfo("UTC")

    now = datetime.now(tz).time()

    # Handle cross-midnight windows
    if window_end < window_start:
        # Window crosses midnight (e.g., 22:00 - 06:00)
        return now >= window_start or now < window_end
    else:
        # Normal window (e.g., 06:00 - 22:00)
        return window_start <= now < window_end


def _coordinator_has_normalized_ev_live_data(coordinator: Any) -> bool:
    """Return whether a battery coordinator has a usable normalized snapshot."""
    from .live_status import coordinator_snapshot_is_usable

    return coordinator_snapshot_is_usable(coordinator, dt_util.utcnow())


async def _get_tesla_live_status(hass: HomeAssistant, config_entry: ConfigEntry) -> Optional[Dict[str, Any]]:
    """Get live status from Tesla API for battery and grid power.

    Returns:
        Dict with battery_power, grid_power, solar_power, load_power, battery_soc
        - battery_power: Positive = discharging, Negative = charging
        - grid_power: Positive = importing, Negative = exporting
    """
    from ..const import DOMAIN
    from .live_status import site_live_status

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})

    # Normalized coordinator data first (cached, no API call needed).
    live_status, coordinator_found = site_live_status(entry_data, dt_util.utcnow())
    if live_status is not None:
        return live_status

    # A configured but unhealthy coordinator must not be bypassed by a raw
    # provider API call.  The coordinator is the canonical site telemetry path.
    if coordinator_found:
        return None

    # Fall back to direct API call
    token_getter = entry_data.get("token_getter")
    site_id = entry_data.get("site_id")

    if not token_getter or not site_id:
        _LOGGER.debug("No Tesla token getter or site_id available")
        return None

    try:
        current_token, current_provider = token_getter()
        if not current_token:
            return None

        import aiohttp

        if current_provider == "teslemetry":
            url = f"https://api.teslemetry.com/api/energy_sites/{site_id}/live_status"
        else:
            url = f"https://fleet-api.prd.na.vn.cloud.tesla.com/api/1/energy_sites/{site_id}/live_status"

        headers = {"Authorization": f"Bearer {current_token}"}

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status == 200:
                    data = await response.json()
                    site_status = data.get("response", {})
                    return {
                        "battery_soc": site_status.get("percentage_charged"),
                        "grid_power": site_status.get("grid_power"),  # Positive = importing
                        "solar_power": site_status.get("solar_power"),
                        "battery_power": site_status.get("battery_power"),  # Positive = discharging
                        "load_power": site_status.get("load_power"),
                    }
                else:
                    _LOGGER.debug(f"Failed to get live_status: {response.status}")
                    return None
    except Exception as e:
        _LOGGER.debug(f"Error getting Tesla live status: {e}")
        return None


def _coordinator_has_usable_ev_start_snapshot(
    coordinator: Any,
    *,
    freshly_refreshed: bool = False,
) -> bool:
    """Return whether cached coordinator data is safe for an initial EV write."""
    if getattr(coordinator, "last_update_success", False) is not True:
        return False

    data = getattr(coordinator, "data", None)
    if not isinstance(data, dict) or data.get("telemetry_ready") is False:
        return False
    for key in ("grid_power", "solar_power", "battery_power"):
        value = data.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            return False

    last_update = getattr(coordinator, "last_update_success_time", None)
    update_interval = getattr(coordinator, "update_interval", None)
    if last_update is None:
        return freshly_refreshed
    try:
        stale_after = max(
            update_interval * 4
            if update_interval is not None
            else timedelta(seconds=120),
            timedelta(seconds=60),
        )
        now = dt_util.utcnow()
        if (
            getattr(now, "tzinfo", None) is None
            and getattr(last_update, "tzinfo", None) is not None
        ):
            now = now.replace(tzinfo=last_update.tzinfo)
        elif (
            getattr(now, "tzinfo", None) is not None
            and getattr(last_update, "tzinfo", None) is None
        ):
            last_update = last_update.replace(tzinfo=now.tzinfo)
        return (now - last_update) <= stale_after
    except Exception:
        return False


async def _get_initial_smart_schedule_live_status(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> Optional[Dict[str, Any]]:
    """Return a fresh, complete live snapshot before the first EV command."""
    from ..const import DOMAIN
    from .live_status import coordinator_data_to_ev_live_status

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    coordinator_found = False
    for coord_key in EV_LIVE_STATUS_COORDINATOR_KEYS:
        coordinator = entry_data.get(coord_key)
        if coordinator is None:
            continue
        coordinator_found = True
        refresh = getattr(coordinator, "async_refresh", None)
        freshly_refreshed = False
        if callable(refresh):
            try:
                await refresh()
                freshly_refreshed = True
            except Exception as err:
                _LOGGER.debug(
                    "Dynamic EV: Site coordinator refresh failed before start: %s",
                    err,
                )
                return None
        if _coordinator_has_usable_ev_start_snapshot(
            coordinator,
            freshly_refreshed=freshly_refreshed,
        ):
            return coordinator_data_to_ev_live_status(coordinator.data)
        return None

    # Never route around a known unhealthy cached site coordinator. Without a
    # coordinator, the normal helper may still obtain a fresh Tesla API sample.
    if coordinator_found:
        return None
    return await _get_tesla_live_status(hass, config_entry)


def _live_status_power_kw(live_status: dict, key: str) -> float:
    """Return a live_status power value in kW."""
    try:
        return (float(live_status.get(key) or 0.0)) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def _non_ev_home_load_kw(live_status: dict, current_ev_power_kw: float) -> float:
    """Derive non-EV home load from site balance when possible."""
    ev_kw = max(0.0, current_ev_power_kw)
    balance_keys = ("solar_power", "grid_power", "battery_power")
    if all(key in live_status and live_status.get(key) is not None for key in balance_keys):
        balanced_total_kw = (
            _live_status_power_kw(live_status, "solar_power")
            + _live_status_power_kw(live_status, "grid_power")
            + _live_status_power_kw(live_status, "battery_power")
        )
        return max(0.0, balanced_total_kw - ev_kw)

    load_power_kw = _live_status_power_kw(live_status, "load_power")
    if live_status.get("home_load_basis") == "excludes_ev":
        return max(0.0, load_power_kw)
    return max(0.0, load_power_kw - ev_kw)


def _optimizer_planned_battery_charge_kw(hass, config_entry) -> Optional[float]:
    """Return the LP's planned home-battery charge power for this interval.

    ``None`` means the optimizer cannot answer (disabled, no schedule, stale
    plan); callers then fall back to the session's start-time target. A live
    plan of 0 kW is a real answer — the battery is not scheduled to charge, so
    the EV may use the whole import envelope.
    """
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        if not coordinator or not getattr(coordinator, "_enabled", True):
            return None
        get_action = getattr(coordinator, "_get_current_action", None)
        if not callable(get_action):
            return None
        action = get_action()
        if action is None:
            return None
        charge_w = float(getattr(action, "battery_charge_w", 0.0) or 0.0)
        if charge_w <= 0 and str(getattr(action, "action", "")) == "charge":
            # Older schedule rows only carry the generic command power.
            charge_w = float(getattr(action, "power_w", 0.0) or 0.0)
        if not math.isfinite(charge_w):
            return None
        return max(0.0, charge_w / 1000.0)
    except Exception as err:
        _LOGGER.debug("Could not read planned battery charge power: %s", err)
        return None


def _optimizer_planned_ev_charge_kw(
    hass, config_entry, vehicle_id: Optional[str] = None
) -> Optional[float]:
    """Return the EV charge power the LP planned for this interval.

    ``None`` means there is no fresh, exact-vehicle optimizer directive, so the
    EV controller keeps its own reactive rate control. ``0.0`` is an explicit
    pause for this slot, while a positive value is that vehicle's ceiling. The
    aggregate is never an execution fallback: using a fleet total for one
    loadpoint lets a single car ramp toward every charger on site.
    """
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        if not coordinator or not getattr(coordinator, "_enabled", True):
            return None
        get_action = getattr(coordinator, "_get_current_action", None)
        if not callable(get_action):
            return None
        action = get_action()
        if action is None or not vehicle_id:
            return None

        executor = entry_data.get("auto_schedule_executor")
        if executor is not None:
            settings = executor._settings.get(str(vehicle_id))
            if settings is None or not settings.enabled:
                return None  # The car can already be under a different EV mode.

        schedule = getattr(coordinator, "_current_schedule", None)
        actions = getattr(schedule, "actions", None) or []
        schedule_updated = getattr(schedule, "last_updated", None)
        adopted_updated = getattr(
            coordinator, "_last_ev_charge_schedule_updated", None
        )
        if schedule_updated is None or adopted_updated != schedule_updated:
            return None

        interval_minutes = max(
            1,
            int(
                getattr(
                    getattr(coordinator, "_config", None),
                    "interval_minutes",
                    5,
                )
                or 5
            ),
        )
        now = dt_util.now()
        age_seconds = (now - schedule_updated).total_seconds()
        if age_seconds < -60 or age_seconds > interval_minutes * 120:
            return None

        by_vehicle = getattr(coordinator, "_last_ev_charge_by_vehicle_w", None)
        if str(vehicle_id) in (getattr(coordinator, "_historical_ev_plans", {}) or {}):
            # A speculative visit can shape battery planning but never an EV
            # ceiling, even if an older directive is still cached.
            return None
        if by_vehicle is None or str(vehicle_id) not in by_vehicle:
            return None
        series = by_vehicle[str(vehicle_id)]
        for index, candidate in enumerate(actions):
            if candidate is not action:
                continue
            if index >= len(series):
                return None
            planned_w = float(series[index])
            if not math.isfinite(planned_w) or planned_w < 0:
                return None
            return planned_w / 1000.0
        return None
    except Exception as err:
        _LOGGER.debug("Could not read planned EV charge power: %s", err)
        return None


def _optimizer_ev_policy_source_now(coordinator, vehicle_id) -> Optional[str]:
    """Return the optimizer EV policy window source covering now, if any."""
    try:
        policies = getattr(coordinator, "_last_ev_optimizer_policy", None)
        policy = policies.get(str(vehicle_id)) if isinstance(policies, dict) else None
        segments = policy.get("segments") if isinstance(policy, dict) else None
        if not isinstance(segments, list):
            return None
        now = dt_util.now()
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            start = datetime.fromisoformat(str(segment.get("start")))
            end = datetime.fromisoformat(str(segment.get("end")))
            if start.tzinfo is None or end.tzinfo is None:
                continue
            if start <= now < end:
                return str(segment.get("window_source") or "")
    except Exception:
        return None
    return None


def _optimizer_ev_slot_outside_planned_window(
    hass, config_entry, vehicle_id: Optional[str]
) -> bool:
    """Return whether the optimizer planned no EV window for this car now.

    The joint LP only models a car inside its Smart Schedule windows, so a
    zero outside every window is the absence of a plan, not an explicit pause.
    Live Solar Surplus control may then use measured surplus. Any slot the
    optimizer did describe (a planned window, or an ``unavailable_now`` gate)
    keeps its ceiling, and missing or unreadable policy keeps it too.
    """
    try:
        from ..const import DOMAIN

        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        policies = getattr(coordinator, "_last_ev_optimizer_policy", None)
        if not vehicle_id or not isinstance(policies, dict):
            return False
        policy = policies.get(str(vehicle_id))
        if not isinstance(policy, dict):
            return False
        segments = policy.get("segments")
        if not isinstance(segments, list):
            return False
        now = dt_util.now()
        for segment in segments:
            if not isinstance(segment, dict):
                return False
            start = datetime.fromisoformat(str(segment.get("start")))
            end = datetime.fromisoformat(str(segment.get("end")))
            if start.tzinfo is None or end.tzinfo is None:
                return False
            if start <= now < end:
                return False
        return True
    except Exception as err:
        _LOGGER.debug("Could not read optimizer EV window policy: %s", err)
        return False


def _optimizer_ev_ceiling_amps(
    planned_kw: Optional[float],
    *,
    voltage: float,
    phases: int,
    min_amps: int,
    max_amps: int,
) -> Optional[int]:
    """Convert an optimizer power ceiling to an executable current ceiling."""
    if planned_kw is None:
        return None
    try:
        unit_w = max(1.0, float(voltage) * max(1, int(phases)))
        ceiling_amps = int(math.floor(float(planned_kw) * 1000.0 / unit_w + 1e-9))
    except (TypeError, ValueError, OverflowError):
        return None
    if ceiling_amps < max(1, int(min_amps)):
        return 0
    return min(max(0, int(max_amps)), ceiling_amps)


def _battery_target_available_kw(
    grid_headroom_kw: float,
    effective_battery_target_kw: float,
    battery_charging_kw: float,
    *,
    acceptance_learned: bool,
) -> float:
    """Return the EV power delta after reserving the battery's shortfall.

    Once live acceptance is learned the reserve is the battery's observed
    intake plus ``_BATTERY_ACCEPTANCE_MARGIN_KW`` of room to grow back into.
    That margin may legitimately soak up spare headroom, but it must never
    push the EV *below* its current rate: on an import-limited site the margin
    never fills, so the car sheds an amp, the battery absorbs it, the reserve
    rises with the new intake, and the identical gap reappears next cycle —
    ratcheting the car to its minimum. A shortfall larger than the margin is
    real and still reduces the EV.
    """
    gap_kw = max(
        0.0,
        float(effective_battery_target_kw) - float(battery_charging_kw),
    )
    available_kw = float(grid_headroom_kw) - gap_kw
    if (
        acceptance_learned
        and available_kw < 0.0
        and gap_kw <= _BATTERY_ACCEPTANCE_MARGIN_KW + 1e-9
    ):
        return 0.0
    return available_kw


def _resolve_battery_reservation_kw(
    *,
    session_target_kw: Any,
    planned_charge_kw: Optional[float],
    max_battery_charge_rate_kw: Any = None,
    reserve_battery_charge: bool = True,
) -> float:
    """Return the battery charge reserve to protect from EV load.

    The LP's planned charge power for the current interval wins over the
    session's start-time target. That start-time value is the battery's
    *hardware maximum*, and it is 0 whenever the session did not start inside
    a grid window — which let the EV read the battery's own grid-charging draw
    as spare surplus. The result feeds ``_effective_battery_charge_reserve_kw``,
    so live BMS taper still releases headroom the battery cannot accept.
    """
    if not reserve_battery_charge:
        return 0.0
    reservation = planned_charge_kw
    if reservation is None:
        try:
            reservation = float(session_target_kw or 0.0)
        except (TypeError, ValueError):
            reservation = 0.0
    if not math.isfinite(reservation) or reservation <= 0:
        return 0.0

    max_rate = _coerce_positive_float(max_battery_charge_rate_kw)
    if max_rate is not None:
        reservation = min(reservation, max_rate)
    return max(0.0, reservation)


def _initial_smart_schedule_battery_target_amps(
    live_status: dict,
    *,
    max_grid_import_kw: float,
    target_battery_charge_kw: float,
    min_amps: int,
    max_amps: int,
    voltage: float,
    phases: int,
    acceptance_learner: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Return a safe first Tesla rate from one usable live site sample."""
    if not isinstance(live_status, dict):
        return None

    powers_kw: Dict[str, float] = {}
    for key in ("grid_power", "solar_power", "battery_power"):
        value = live_status.get(key)
        if value is None:
            return None
        try:
            value_kw = float(value) / 1000.0
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value_kw):
            return None
        powers_kw[key] = value_kw

    try:
        max_grid_import_kw = float(max_grid_import_kw)
        target_battery_charge_kw = max(0.0, float(target_battery_charge_kw))
        voltage = float(voltage)
        phases = int(phases)
        min_amps = int(min_amps)
        max_amps = int(max_amps)
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(max_grid_import_kw)
        or not math.isfinite(target_battery_charge_kw)
        or not math.isfinite(voltage)
        or max_grid_import_kw <= 0
        or voltage <= 0
        or phases <= 0
        or min_amps <= 0
        or max_amps < min_amps
    ):
        return None

    try:
        battery_soc = float(live_status.get("battery_soc", 0) or 0)
    except (TypeError, ValueError):
        battery_soc = 0.0
    if not math.isfinite(battery_soc):
        return None

    # No EV command has been sent yet, so the current grid import is the
    # complete pre-start site baseline. Never add EV load above that envelope.
    site_budget_kw = max(
        0.0,
        max_grid_import_kw - powers_kw["grid_power"],
    )
    effective_battery_target_kw, _acceptance_learned = (
        _effective_battery_charge_reserve_kw(
            acceptance_learner,
            battery_power_kw=powers_kw["battery_power"],
            battery_soc=battery_soc,
            target_battery_charge_kw=target_battery_charge_kw,
            grid_headroom_kw=site_budget_kw,
            allow_provisional=True,
        )
    )
    budget_kw = site_budget_kw
    if effective_battery_target_kw > 0:
        non_ev_home_kw = max(
            0.0,
            powers_kw["solar_power"]
            + powers_kw["grid_power"]
            + powers_kw["battery_power"],
        )
        battery_target_budget_kw = max(
            0.0,
            max_grid_import_kw
            + powers_kw["solar_power"]
            - non_ev_home_kw
            - effective_battery_target_kw,
        )
        budget_kw = min(site_budget_kw, battery_target_budget_kw)

    unit_kw = voltage * phases / 1000.0
    safe_amps = min(max_amps, int((budget_kw + 1e-9) / unit_kw))
    return safe_amps if safe_amps >= min_amps else 0


def _effective_battery_charge_reserve_kw(
    learner: Optional[Dict[str, Any]],
    *,
    battery_power_kw: float,
    battery_soc: float,
    target_battery_charge_kw: float,
    grid_headroom_kw: float,
    allow_provisional: bool = False,
) -> tuple[float, bool]:
    """Learn the battery's live acceptance and return its protected reserve.

    The configured target remains authoritative until a shortfall is first
    observed with unused site-import headroom and then confirmed by a second
    consistent sample. Once learned, reductions are smoothed while increases
    are adopted immediately. This lets an EV use genuine BMS taper headroom at
    any SOC without learning a temporary site constraint as battery behavior.
    The learner is deliberately session-local so temperature or hardware
    conditions from an old charge do not become a permanent capacity limit.
    """
    try:
        battery_power_kw = float(battery_power_kw)
        battery_soc = float(battery_soc)
        target_battery_charge_kw = max(
            0.0,
            float(target_battery_charge_kw),
        )
        grid_headroom_kw = float(grid_headroom_kw)
    except (TypeError, ValueError):
        return 0.0, False
    if not all(
        math.isfinite(value)
        for value in (
            battery_power_kw,
            battery_soc,
            target_battery_charge_kw,
            grid_headroom_kw,
        )
    ):
        return target_battery_charge_kw, False
    if target_battery_charge_kw <= 0:
        if learner is not None:
            learner.clear()
        return 0.0, battery_soc >= _BATTERY_TAPER_BYPASS_SOC

    actual_charge_kw = max(0.0, -battery_power_kw)
    if learner is None:
        learner = {}

    previous_target = learner.get("target_kw")
    previous_soc = learner.get("last_soc")
    if (
        previous_target is not None
        and abs(float(previous_target) - target_battery_charge_kw)
        > _BATTERY_TARGET_SHORTFALL_KW
    ) or (
        previous_soc is not None
        and battery_soc < float(previous_soc) - 2.0
    ):
        learner.clear()
    learner["target_kw"] = target_battery_charge_kw
    learner["last_soc"] = battery_soc

    # Meeting the configured request proves that any earlier taper estimate is
    # stale. Restore the full reserve immediately.
    if (
        actual_charge_kw
        >= target_battery_charge_kw - _BATTERY_TARGET_SHORTFALL_KW
    ):
        learner.pop("candidate_kw", None)
        learner.pop("candidate_samples", None)
        learner.pop("learned_kw", None)
        return target_battery_charge_kw, False

    # The long-standing near-full behavior remains immediate. Below this SOC,
    # zero battery power is not treated as taper because a control transition
    # or unavailable battery could otherwise give its whole reserve to the EV.
    if battery_soc >= _BATTERY_TAPER_BYPASS_SOC:
        learner["learned_kw"] = actual_charge_kw
        learner.pop("candidate_kw", None)
        learner.pop("candidate_samples", None)
        return min(target_battery_charge_kw, actual_charge_kw), True

    learned_kw = learner.get("learned_kw")
    if learned_kw is not None:
        learned_kw = max(0.0, min(target_battery_charge_kw, float(learned_kw)))
        # Battery demand can recover quickly as operating conditions change;
        # reserve that observed increase immediately before offering more to
        # the EV. Lower acceptance needs spare grid headroom and confirmation.
        if actual_charge_kw > learned_kw + _BATTERY_TARGET_SHORTFALL_KW:
            learned_kw = actual_charge_kw
            learner["learned_kw"] = learned_kw

    candidate_kw = learner.get("candidate_kw")
    candidate_samples = int(learner.get("candidate_samples", 0) or 0)
    can_start_candidate = bool(
        actual_charge_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and grid_headroom_kw > _SITE_HEADROOM_EPSILON_KW
    )
    can_continue_candidate = bool(
        candidate_kw is not None
        and actual_charge_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and abs(actual_charge_kw - float(candidate_kw))
        <= _BATTERY_ACCEPTANCE_MATCH_KW
    )
    should_sample_lower = bool(
        learned_kw is None
        or actual_charge_kw < learned_kw - _BATTERY_TARGET_SHORTFALL_KW
    )

    if should_sample_lower and (can_start_candidate or can_continue_candidate):
        if can_continue_candidate:
            candidate_samples += 1
            candidate_kw = (
                float(candidate_kw) * (candidate_samples - 1)
                + actual_charge_kw
            ) / candidate_samples
        else:
            candidate_kw = actual_charge_kw
            candidate_samples = 1
        learner["candidate_kw"] = candidate_kw
        learner["candidate_samples"] = candidate_samples
        if candidate_samples >= _BATTERY_ACCEPTANCE_STABLE_SAMPLES:
            if learned_kw is None:
                learned_kw = candidate_kw
            else:
                learned_kw = (
                    (1.0 - _BATTERY_ACCEPTANCE_EMA_ALPHA) * learned_kw
                    + _BATTERY_ACCEPTANCE_EMA_ALPHA * candidate_kw
                )
            learner["learned_kw"] = learned_kw
            learner.pop("candidate_kw", None)
            learner.pop("candidate_samples", None)
    elif candidate_kw is not None and not can_continue_candidate:
        learner.pop("candidate_kw", None)
        learner.pop("candidate_samples", None)

    if learned_kw is not None:
        reserve_kw = min(
            target_battery_charge_kw,
            max(learned_kw, actual_charge_kw)
            + _BATTERY_ACCEPTANCE_MARGIN_KW,
        )
        return reserve_kw, True

    if allow_provisional and can_start_candidate:
        return min(
            target_battery_charge_kw,
            actual_charge_kw + _BATTERY_ACCEPTANCE_MARGIN_KW,
        ), False

    return target_battery_charge_kw, False


def _smart_schedule_battery_target_states(
    entry_id: str,
) -> list[tuple[str, Dict[str, Any]]]:
    """Return adaptive Smart Schedule sessions sharing the site meter."""
    states: list[tuple[str, Dict[str, Any]]] = []
    for vehicle_id, state in _dynamic_ev_state.get(entry_id, {}).items():
        params = state.get("params") or {}
        if (
            state.get("active")
            and params.get("dynamic_mode", "battery_target") == "battery_target"
            and params.get("owner_mode") == "smart_schedule"
            and params.get("charger_type", "tesla") == "tesla"
            and not params.get("no_grid_import", False)
            and not _coerce_positive_int(params.get("fixed_charge_amps"))
        ):
            states.append((vehicle_id, state))
    return sorted(states, key=lambda item: (item[1].get("priority", 1), item[0]))


def _dynamic_ev_commanded_power_kw(state: Dict[str, Any]) -> float:
    """Return the power implied by one dynamic session's commanded amps."""
    params = state.get("params") or {}
    try:
        return max(
            0.0,
            float(state.get("current_amps", 0) or 0)
            * float(params.get("voltage", 240) or 240)
            * float(params.get("phases", 1) or 1)
            / 1000.0,
        )
    except (TypeError, ValueError):
        return 0.0


def _allocate_dynamic_ev_site_budget(
    sessions: list[tuple[str, Dict[str, Any]]],
    budget_kw: float,
    *,
    max_amps_by_vehicle: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Allocate one aggregate site budget without rounding above it."""
    records: list[dict[str, Any]] = []
    for vehicle_id, state in sessions:
        params = state.get("params") or {}
        voltage = max(1.0, float(params.get("voltage", 240) or 240))
        phases = max(1.0, float(params.get("phases", 1) or 1))
        min_amps = max(1, int(params.get("min_charge_amps", 5) or 5))
        max_amps = max(min_amps, int(params.get("max_charge_amps", 32) or 32))
        if max_amps_by_vehicle is not None and vehicle_id in max_amps_by_vehicle:
            max_amps = min(max_amps, max_amps_by_vehicle[vehicle_id])
            if max_amps < min_amps:
                min_amps = 0
                max_amps = 0
        unit_kw = voltage * phases / 1000.0
        records.append(
            {
                "vehicle_id": vehicle_id,
                "state": state,
                "unit_kw": unit_kw,
                "min_amps": min_amps,
                "max_amps": max_amps,
                "min_kw": min_amps * unit_kw,
                "max_kw": max_amps * unit_kw,
                "allocated_kw": 0.0,
            }
        )

    remaining_kw = max(0.0, float(budget_kw or 0.0))
    minimum_total_kw = sum(record["min_kw"] for record in records)
    selected = records
    if remaining_kw + 1e-9 >= minimum_total_kw:
        for record in records:
            record["allocated_kw"] = record["min_kw"]
            remaining_kw -= record["min_kw"]
    else:
        selected = []
        for record in records:
            if remaining_kw + 1e-9 < record["min_kw"]:
                continue
            record["allocated_kw"] = record["min_kw"]
            remaining_kw -= record["min_kw"]
            selected.append(record)

    # Water-fill only sessions that received their physical minimum. When the
    # site can run just one car, keeping that stable avoids alternating stops.
    unsaturated = list(selected)
    while remaining_kw > 1e-9 and unsaturated:
        share_kw = remaining_kw / len(unsaturated)
        consumed_kw = 0.0
        next_unsaturated: list[dict[str, Any]] = []
        for record in unsaturated:
            capacity_kw = record["max_kw"] - record["allocated_kw"]
            addition_kw = min(share_kw, capacity_kw)
            record["allocated_kw"] += addition_kw
            consumed_kw += addition_kw
            if capacity_kw - addition_kw > 1e-9:
                next_unsaturated.append(record)
        if consumed_kw <= 1e-9:
            break
        remaining_kw -= consumed_kw
        unsaturated = next_unsaturated

    targets: Dict[str, int] = {}
    for record in records:
        # Floor rather than round: the sum of commanded phase power must never
        # exceed the shared site budget.
        amps = int((record["allocated_kw"] + 1e-9) / record["unit_kw"])
        if amps < record["min_amps"]:
            amps = 0
        targets[record["vehicle_id"]] = min(record["max_amps"], amps)
    return targets


async def _tesla_vehicle_away_location(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
) -> Optional[str]:
    """Return an explicit away location for a Tesla loadpoint, if known."""
    if params.get("charger_type", "tesla") != "tesla":
        return None

    try:
        from .ev_charging_planner import get_ev_location

        vehicle_vin = params.get("vehicle_vin") or (
            vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None
        )
        location = await get_ev_location(
            hass,
            config_entry,
            vehicle_vin=vehicle_vin,
        )
    except Exception as err:
        _LOGGER.debug(
            "Dynamic EV: Could not check vehicle location for %s: %s",
            vehicle_id,
            err,
        )
        return None

    return location if location not in ("home", "unknown") else None


async def _release_dynamic_tesla_if_away(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str,
    state: Dict[str, Any],
    *,
    log_prefix: str = "Dynamic EV",
) -> bool:
    """Passively release an away Tesla session without touching its charger."""
    params = state.get("params") or {}
    location = await _tesla_vehicle_away_location(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    if not location or current_state is not state or not current_state.get("active"):
        return False
    if location == "unavailable":
        # Phase 2: an offline tracker is not "away". A car seen charging keeps
        # its session; only a real away reading (e.g. not_home) releases it.
        vehicle_vin = params.get("vehicle_vin") or (
            vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None
        )
        if await _ev_seen_charging(hass, config_entry, vehicle_vin):
            if not state.get("location_reading_contradicted"):
                state["location_reading_contradicted"] = True
                _LOGGER.info(
                    "%s %s location tracker is unavailable but the car is charging; "
                    "keeping the session",
                    log_prefix,
                    vehicle_id,
                )
            return False
    state.pop("location_reading_contradicted", None)

    _LOGGER.info(
        "%s leaving %s outside automation scope while away (%s); "
        "releasing the PowerSync session without a charger command",
        log_prefix,
        vehicle_id,
        location,
    )
    await _action_stop_ev_charging_dynamic(
        hass,
        config_entry,
        {
            "vehicle_id": vehicle_id,
            "stop_charging": False,
            "stop_reason": f"vehicle away ({location})",
            "_expected_state": state,
        },
    )
    return True


async def _update_smart_schedule_battery_target_group(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    sessions: list[tuple[str, Dict[str, Any]]],
) -> None:
    """Allocate and apply one atomic battery-target decision for all EVs."""
    plan_tokens = {
        vehicle_id: {
            "state": state,
            "owner_mode": (state.get("params") or {}).get("owner_mode"),
            "ownership": state.get("ownership"),
        }
        for vehicle_id, state in sessions
    }

    def _plan_still_owns_vehicle(vehicle_id: str) -> bool:
        token = plan_tokens[vehicle_id]
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        current_params = (
            current_state.get("params") or {}
            if isinstance(current_state, dict)
            else {}
        )
        return bool(
            token["owner_mode"] == "smart_schedule"
            and current_state is token["state"]
            and current_state.get("active")
            and current_params.get("owner_mode") == "smart_schedule"
            and current_params.get("dynamic_mode", "battery_target")
            == "battery_target"
            and current_params.get("charger_type", "tesla") == "tesla"
            and not current_params.get("no_grid_import", False)
            and not _coerce_positive_int(current_params.get("fixed_charge_amps"))
            and current_state.get("ownership") is token["ownership"]
        )

    def _plan_is_current() -> bool:
        return all(
            _plan_still_owns_vehicle(vehicle_id)
            for vehicle_id, _state in sessions
        )

    if not _plan_is_current():
        return

    for vehicle_id, state in sessions:
        if await _release_dynamic_tesla_if_away(
            hass,
            config_entry,
            entry_id,
            vehicle_id,
            state,
            log_prefix="Smart Schedule",
        ):
            # Rebuild the group on the next timer tick after removing the away
            # vehicle. This keeps the current group decision command-neutral.
            return

    live_status = await _get_tesla_live_status(hass, config_entry)
    if not live_status or not _plan_is_current():
        _LOGGER.debug(
            "Dynamic EV group: live site status unavailable or ownership changed"
        )
        return

    # Refresh each VIN independently after the shared lifecycle/ownership
    # boundary. This lets two simultaneous vehicles follow different active
    # charging sources without allowing a stale group plan to write either car.
    for vehicle_id, state in sessions:
        if not await _refresh_dynamic_tesla_charger_capability(
            hass,
            config_entry,
            entry_id,
            vehicle_id,
            state,
        ):
            return
        if not _plan_is_current():
            return
        await _reconcile_stopped_smart_schedule_tesla(
            hass,
            config_entry,
            vehicle_id,
            state,
        )
        if not _plan_is_current():
            return

    max_grid_limits = []
    for _vehicle_id, state in sessions:
        params = state.get("params") or {}
        resolved_import_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
        max_grid_limits.append(12.5 if resolved_import_kw is None else resolved_import_kw)
        if not _plan_is_current():
            return
    max_grid_import_kw = min(max_grid_limits)

    session_ids = {vehicle_id for vehicle_id, _state in sessions}
    group_commanded_kw = sum(
        _dynamic_ev_commanded_power_kw(state) for _vehicle_id, state in sessions
    )
    other_commanded_kw = sum(
        _dynamic_ev_commanded_power_kw(state)
        for vehicle_id, state in _dynamic_ev_state.get(entry_id, {}).items()
        if vehicle_id not in session_ids and state.get("active")
    )
    observed_ev_kw = _live_status_power_kw(live_status, "ev_power")
    commanded_site_ev_kw = group_commanded_kw + other_commanded_kw
    effective_site_ev_kw = (
        min(observed_ev_kw, commanded_site_ev_kw)
        if observed_ev_kw > _ACTIVE_EV_POWER_EPSILON_KW
        else commanded_site_ev_kw
    )

    grid_power_kw = _live_status_power_kw(live_status, "grid_power")
    battery_power_kw = _live_status_power_kw(live_status, "battery_power")
    base_grid_kw = grid_power_kw - effective_site_ev_kw
    site_budget_kw = max(
        0.0,
        max_grid_import_kw - base_grid_kw - other_commanded_kw,
    )

    params_list = [(state.get("params") or {}) for _vehicle_id, state in sessions]
    # Same reservation rule as the single-vehicle path.
    target_battery_charge_kw = _resolve_battery_reservation_kw(
        # A deadline takes priority over a shared discretionary battery reserve.
        reserve_battery_charge=all(
            params.get("reserve_battery_charge", True) for params in params_list
        ),
        session_target_kw=max(
            float(params.get("target_battery_charge_kw", 0) or 0)
            for params in params_list
        ),
        planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
        max_battery_charge_rate_kw=max(
            (
                _coerce_positive_float(params.get("max_battery_charge_rate_kw")) or 0.0
                for params in params_list
            ),
            default=0.0,
        )
        or None,
    )
    try:
        battery_soc = float(live_status.get("battery_soc", 0) or 0)
    except (TypeError, ValueError):
        battery_soc = 0.0
    grid_headroom_kw = max_grid_import_kw - grid_power_kw
    acceptance_learner = sessions[0][1].setdefault(
        "_battery_acceptance_learner",
        {},
    )
    effective_battery_target_kw, acceptance_learned = (
        _effective_battery_charge_reserve_kw(
            acceptance_learner,
            battery_power_kw=battery_power_kw,
            battery_soc=battery_soc,
            target_battery_charge_kw=target_battery_charge_kw,
            grid_headroom_kw=grid_headroom_kw,
        )
    )

    if effective_battery_target_kw > 0:
        actual_battery_charge_kw = max(0.0, -battery_power_kw)
        effective_group_ev_kw = max(
            0.0,
            effective_site_ev_kw - other_commanded_kw,
        )
        budget_kw = min(
            site_budget_kw,
            max(
                0.0,
                effective_group_ev_kw
                + _battery_target_available_kw(
                    grid_headroom_kw,
                    effective_battery_target_kw,
                    actual_battery_charge_kw,
                    acceptance_learned=acceptance_learned,
                ),
            ),
        )
    elif acceptance_learned:
        budget_kw = site_budget_kw
    else:
        target_battery_power_kw = -target_battery_charge_kw
        battery_deficit_kw = target_battery_power_kw - battery_power_kw
        if battery_deficit_kw > 0.1:
            budget_kw = group_commanded_kw + battery_deficit_kw
        elif battery_deficit_kw < -0.2:
            budget_kw = (
                group_commanded_kw + battery_deficit_kw + grid_headroom_kw
            )
        else:
            budget_kw = group_commanded_kw + grid_headroom_kw
        budget_kw = min(site_budget_kw, max(0.0, budget_kw))

    optimizer_ceilings: Dict[str, int] = {}
    planned_group_kw = []
    lendable_group_kw = []
    for vehicle_id, state in sessions:
        params = state.get("params") or {}
        planned_kw = _optimizer_planned_ev_charge_kw(
            hass, config_entry, vehicle_id
        )
        if (
            planned_kw == 0
            and params.get("owner_mode") == "smart_schedule"
            and _smart_schedule_has_fresh_free_grid_authorization(
                config_entry, vehicle_id
            )
        ):
            planned_kw = None
        ceiling_amps = _optimizer_ev_ceiling_amps(
            planned_kw,
            voltage=params.get("voltage", 240),
            phases=params.get("phases", 1),
            min_amps=_effective_min_charge_amps(params, hass),
            max_amps=_effective_max_charge_amps(params, hass),
        )
        if ceiling_amps is not None:
            optimizer_ceilings[vehicle_id] = ceiling_amps
        planned_group_kw.append(planned_kw)
        lendable_group_kw.append(managed_borrowable_w(hass, config_entry, vehicle_id, params)/1000)
    if (planned_group_kw and min(lendable_group_kw) > 0
            and all(value is not None for value in planned_group_kw)):
        # This is a request for the final two-phase admission, never a claim
        # that battery draw is already free grid capacity. One battery's
        # lendable power is shared by the whole group, not added per vehicle.
        budget_kw = max(budget_kw, min(sum(planned_group_kw),
            site_budget_kw+min(lendable_group_kw)))
    targets = _allocate_dynamic_ev_site_budget(
        sessions,
        budget_kw,
        max_amps_by_vehicle=optimizer_ceilings,
    )
    previous_amps = {
        vehicle_id: int(state.get("current_amps", 0) or 0)
        for vehicle_id, state in sessions
    }
    if not _plan_is_current():
        return
    for vehicle_id, state in sessions:
        state["target_amps"] = targets[vehicle_id]
        state.setdefault(
            "charging_started",
            int(state.get("current_amps", 0) or 0) > 0,
        )

    _LOGGER.debug(
        "Dynamic EV group: grid=%.1fkW max=%.1fkW base=%.1fkW "
        "battery_reserve=%.1fkW learned=%s budget=%.1fkW targets=%s",
        grid_power_kw,
        max_grid_import_kw,
        base_grid_kw,
        effective_battery_target_kw,
        acceptance_learned,
        budget_kw,
        targets,
    )

    async def _apply_target(vehicle_id: str, state: Dict[str, Any]) -> bool:
        params = state.get("params") or {}
        current_amps = int(state.get("current_amps", 0) or 0)
        target_amps = targets[vehicle_id]
        if not _plan_still_owns_vehicle(vehicle_id) or _tesla_plan_expired(params):
            return False
        physical_restart_required = bool(
            state.get("physical_restart_required")
        )
        recovering = bool(state.get("transport_recovery_pending"))
        if (
            (current_amps <= 0 or recovering) and target_amps > 0
            and physical_restart_required
            and not _tesla_dynamic_restart_due(state)
        ):
            state["target_amps"] = current_amps
            return True

        if recovering:
            state["last_physical_restart_attempt_at"] = datetime.now().astimezone()

        amps_set = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            target_amps,
            params,
        )
        target_amps = _phase_applied_amps(
            params, target_amps, native_rate_accepted=bool(amps_set)
        )
        if not _plan_still_owns_vehicle(vehicle_id):
            return False

        success = amps_set
        if amps_set is None or params.get("_tesla_transport_recovery_pending"):
            _mark_tesla_plan_pending(state, target_amps)
        if (
            amps_set
            and params.get("charger_type", "tesla") == "tesla"
            and (current_amps <= 0 or recovering) and target_amps > 0
        ):
            if physical_restart_required:
                state["last_physical_restart_attempt_at"] = (
                    datetime.now().astimezone()
                )
            success = await _restart_owned_tesla(hass, config_entry, vehicle_id, state, target_amps)
            if not _plan_still_owns_vehicle(vehicle_id):
                return False

        if success:
            state["current_amps"] = target_amps
            state["target_amps"] = target_amps
            state["charging_started"] = target_amps > 0
            if (current_amps <= 0 or recovering) and target_amps > 0:
                state["last_start_command_at"] = datetime.now().astimezone()
                state.pop("physical_restart_required", None)
            return True

        if _plan_still_owns_vehicle(vehicle_id):
            state["target_amps"] = current_amps
        return False

    changes = sorted(
        sessions,
        key=lambda item: (item[1].get("priority", 1), item[0]),
    )
    decreases = [
        item
        for item in changes
        if targets[item[0]] < int(item[1].get("current_amps", 0) or 0)
    ]
    increases = [
        item
        for item in changes
        if (targets[item[0]] > int(item[1].get("current_amps", 0) or 0)
            or (targets[item[0]] > 0 and item[1].get("transport_recovery_pending")
                and targets[item[0]] == int(item[1].get("current_amps", 0) or 0)))
    ]

    decreases_succeeded = True
    for vehicle_id, state in decreases:
        if not await _apply_target(vehicle_id, state):
            decreases_succeeded = False

    if decreases_succeeded:
        for vehicle_id, state in increases:
            if not await _apply_target(vehicle_id, state):
                break
    elif increases:
        _LOGGER.warning(
            "Dynamic EV group: rate decrease failed; withholding %d increase(s)",
            len(increases),
        )

    # A target is only a reservation for this decision. Do not leave a stale
    # increase behind for another callback after a prerequisite write failed.
    for vehicle_id, state in sessions:
        if (
            _plan_still_owns_vehicle(vehicle_id)
            and int(state.get("current_amps", 0) or 0) != targets[vehicle_id]
        ):
            state["target_amps"] = int(state.get("current_amps", 0) or 0)

    try:
        from .ev_charging_session import get_session_manager

        session_manager = get_session_manager()
        if session_manager:
            import_price, export_price = _get_current_ev_prices(hass, entry_id)
            for vehicle_id, state in sessions:
                params = state.get("params") or {}
                if (params.get("owner_mode") == "scheduled" and state.get("transport_recovery_pending")
                        or _session_energy_tracked_by_charger_poll(params)):
                    continue
                prior_amps = previous_amps[vehicle_id]
                current_amps = int(state.get("current_amps", 0) or 0)
                if prior_amps > 0 and current_amps <= 0:
                    await session_manager.end_session(
                        vehicle_id=vehicle_id,
                        reason="battery_target_stop",
                        end_soc=await _ev_session_soc(hass, config_entry, vehicle_id, params),
                        expected_session_id=state.get("session_id"),
                    )
                elif current_amps > 0:
                    power_kw = _dynamic_ev_commanded_power_kw(state)
                    await session_manager.update_session(
                        vehicle_id=vehicle_id,
                        power_kw=power_kw,
                        amps=current_amps,
                        is_solar=_is_ev_charging_from_solar(live_status, power_kw),
                        import_price_cents=import_price,
                        export_price_cents=export_price,
                    )
    except Exception as err:
        _LOGGER.debug("Dynamic EV group: session tracking failed: %s", err)


def _solar_surplus_vehicle_opted_out(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
) -> bool:
    from .ev_ownership import external_control_vehicle_ids_match

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    store = entry_data.get("automation_store")
    stored_data = getattr(store, "_data", {}) or {}
    configs = stored_data.get("vehicle_charging_configs")
    if not configs or not isinstance(configs, list):
        return False
    options = {**config_entry.data, **config_entry.options}
    profiles = coalesce_paired_vehicle_configs(
        options, configs, resolve_ble_prefixes(hass, options)
    )
    return any(
        config.get("solar_charging_enabled") is False
        and external_control_vehicle_ids_match(
            hass, config_entry, config.get("vehicle_id"), vehicle_id
        )
        for config in profiles
    )


def _refresh_solar_surplus_runtime_params(
    hass: HomeAssistant,
    entry_id: str,
    params: dict,
) -> dict:
    """Apply the latest persisted Solar Surplus policy to an active session."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
    store = entry_data.get("automation_store") if isinstance(entry_data, dict) else None
    stored_data = getattr(store, "_data", {}) or {}
    raw_config = stored_data.get("solar_surplus_config")
    if not isinstance(raw_config, dict):
        return params

    config = normalize_solar_surplus_config(raw_config)
    params.update(
        {
            "household_buffer_kw": config.get("household_buffer_kw", 0.5),
            "surplus_calculation": config.get("surplus_calculation", "grid_based"),
            "sustained_surplus_minutes": config.get("sustained_surplus_minutes", 2),
            "stop_delay_minutes": config.get("stop_delay_minutes", 5),
            "dual_vehicle_strategy": config.get("dual_vehicle_strategy", "priority_first"),
            "allow_parallel_charging": config.get("allow_parallel_charging", False),
            "max_battery_charge_rate_kw": config.get("max_battery_charge_rate_kw", 5.0),
            "max_export_price_cents": get_solar_surplus_max_export_price_cents(config),
        }
    )
    # Smart Schedule supplies the home-battery floor for its solar-surplus
    # handoff. Do not let the standalone Solar Surplus store (including a
    # disabled/stale value) overwrite that policy on the next update tick.
    if params.get("owner_mode") != "smart_schedule_solar_surplus":
        min_battery_soc = get_solar_surplus_min_battery_soc(config)
        params.update(
            {
                "home_battery_minimum": min_battery_soc,
                "min_battery_soc": min_battery_soc,
                "pause_below_soc": max(0, min_battery_soc - 10),
            }
        )
    return params


def _is_explicit_tesla_vin(vehicle_id: Any) -> bool:
    """Return whether an identifier can safely scope Tesla telemetry/commands."""
    return bool(re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_id or "").upper()))


async def _refresh_dynamic_tesla_charger_capability(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str,
    state: dict,
) -> bool:
    """Refresh one active VIN's EVSE limit and immediately enforce a lower cap."""
    params = state.get("params") or {}
    if (
        params.get("charger_type") != "tesla"
        or not _is_explicit_tesla_vin(vehicle_id)
    ):
        return True

    active_charger = await _resolve_tesla_active_charger_capability(
        hass,
        config_entry,
        vehicle_id,
        configured_max_amps=_coerce_positive_int(
            params.get(
                "configured_max_charge_amps",
                params.get("max_charge_amps"),
            ),
            32,
        ),
        configured_voltage=_coerce_positive_int(
            params.get("voltage"),
            240,
        )
        or 240,
        configured_phases=(
            params.get("phases") if params.get("phases") in (1, 3) else 1
        ),
    )
    current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    if current_state is not state or not current_state.get("active"):
        return False

    old_max = _coerce_positive_int(params.get("max_charge_amps"), 32) or 32
    new_max = active_charger["max_charge_amps"]
    params.update(
        {
            "max_charge_amps": new_max,
            "max_charge_amps_source": active_charger[
                "max_charge_amps_source"
            ],
            "voltage": active_charger["voltage"],
            "phases": active_charger["phases"],
            "active_charger_association_known": active_charger[
                "association_known"
            ],
            "active_charger_capability_known": active_charger[
                "capability_known"
            ],
            "allow_stale_entity_max_override": bool(
                active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger.get("prefer_vin_scoped_current_control")
            ),
        }
    )
    ev_provider = _get_ev_config(config_entry)["ev_provider"]
    charge_current_entity = await _resolve_tesla_charge_current_entity(
        hass,
        config_entry,
        vehicle_id,
    )
    current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    if current_state is not state or not current_state.get("active"):
        return False
    if charge_current_entity:
        params["tesla_charge_current_entity"] = charge_current_entity
    else:
        params.pop("tesla_charge_current_entity", None)
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        charging_state_entity = await _get_tesla_ev_entity(
            hass,
            r"sensor\..*(charging_state|charging)(?:_\d+)?$",
            vehicle_id,
            warn_on_missing=False,
        )
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if current_state is not state or not current_state.get("active"):
            return False
        if charging_state_entity:
            params["tesla_charging_state_entity"] = charging_state_entity
        else:
            params.pop("tesla_charging_state_entity", None)
    else:
        params.pop("tesla_charging_state_entity", None)
    requested_fixed_amps = _coerce_positive_int(
        params.get("requested_fixed_charge_amps", params.get("fixed_charge_amps"))
    )
    if requested_fixed_amps is not None:
        params["requested_fixed_charge_amps"] = requested_fixed_amps
        params["fixed_charge_amps"] = min(new_max, requested_fixed_amps)
    if new_max != old_max:
        _LOGGER.info(
            "Dynamic EV: active charger cap changed %dA -> %dA (%s)",
            old_max,
            new_max,
            active_charger["max_charge_amps_source"],
        )

    current_amps = _coerce_positive_int(state.get("current_amps"), 0) or 0
    if current_amps > new_max:
        success = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            new_max,
            params,
        )
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if current_state is not state or not current_state.get("active"):
            return False
        if success:
            submitted_amps = _phase_applied_amps(params, new_max)
            state["current_amps"] = submitted_amps
            state["target_amps"] = min(
                _coerce_positive_int(state.get("target_amps"), submitted_amps) or submitted_amps,
                submitted_amps,
            )

    state["entity_max_rechecked"] = True
    return True



# An external manual override ends after this long without measured draw.
EXTERNAL_MANUAL_OVERRIDE_STALE_SECONDS = 30 * 60


def _external_manual_override_stale(
    state: Dict[str, Any],
    *,
    power_available: bool,
    power_kw: float,
    now: float | None = None,
) -> bool:
    """Whether a suspended Solar Surplus session lost its evidence of charging.

    ``external_manual_override_since`` marks the latest evidence: the override
    start, then each measured draw. A telemetry gap therefore only ends the
    override after a full window without draw, however long it has run.
    """
    now = time.time() if now is None else now
    since = state.get("external_manual_override_since")
    if not isinstance(since, (int, float)) or not math.isfinite(since):
        # Restored/legacy state: start the window now rather than never.
        state["external_manual_override_since"] = now
        return False
    if power_available and power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
        state["external_manual_override_since"] = now
        return False
    return now - since >= EXTERNAL_MANUAL_OVERRIDE_STALE_SECONDS


async def _dynamic_ev_update_surplus(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str,
) -> None:
    """
    Solar surplus mode update - adjusts EV charging amps based on available solar surplus.

    This mode prioritizes battery SoC and only charges the EV when there's excess solar
    that would otherwise be exported to the grid.
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    state = vehicles.get(vehicle_id)
    if not state or not state.get("active"):
        return

    def _session_was_replaced(stage: str) -> bool:
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if current_state is state and current_state.get("active"):
            return False
        _LOGGER.debug(
            "Solar surplus EV: Session changed during %s for %s; "
            "discarding stale update",
            stage,
            vehicle_id,
        )
        return True

    from .ev_ownership import owner_family

    params = state.get("params", {})
    if (
        owner_family(params.get("owner_mode") or params.get("dynamic_mode"))
        == "solar_surplus"
        and _solar_surplus_vehicle_opted_out(hass, config_entry, vehicle_id)
    ):
        await _action_stop_ev_charging_dynamic(
            hass,
            config_entry,
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "stop_reason": "Solar Surplus disabled for this vehicle",
                "_expected_state": state,
                "_automatic_solar_disable": True,
            },
        )
        return
    params = _refresh_solar_surplus_runtime_params(hass, entry_id, params)
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    state["params"] = params

    if await _release_dynamic_tesla_if_away(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
        log_prefix="Solar surplus",
    ):
        return
    if _session_was_replaced("location check"):
        return

    if params.get("charger_type", "tesla") == "generic":
        _effective_min, _effective_max, bounds_valid = (
            _generic_charger_effective_integer_bounds(hass, params)
        )
        if not bounds_valid:
            _LOGGER.error(
                "Solar surplus EV: stopping generic charger session with invalid current bounds"
            )
            await _action_stop_ev_charging_dynamic(
                hass,
                config_entry,
                {
                    "vehicle_id": vehicle_id,
                    "stop_charging": True,
                    "stop_reason": "invalid charger current range",
                },
            )
            return

    unplugged = await _clear_ble_dynamic_session_if_unplugged(
        hass,
        config_entry,
        vehicle_id,
        params,
        expected_state=state,
    )
    if unplugged or _session_was_replaced("plug-state check"):
        return

    full_soc_reason = await _dynamic_ev_full_soc_reason(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    if _session_was_replaced("charge-limit check"):
        return
    soc_unknown = bool(full_soc_reason) and full_soc_reason.startswith(
        _SOLAR_CEILING_SOC_UNAVAILABLE
    )
    if (
        soc_unknown
        and state.get("charging_started")
        and not state.get("paused")
        and not missing_data_grace_expired(state, "ev_soc", missing=True)
    ):
        # Phase 2: an unknown car level cannot show the car crossed its
        # ceiling. Keep charging through a short gap; stop only if it lasts.
        minutes = missing_data_grace_minutes_left(state, "ev_soc")
        reason = (
            f"{full_soc_reason}; continuing for up to {minutes} min "
            "while it returns"
        )
        if not str(state.get("reason") or "").startswith(full_soc_reason):
            _LOGGER.info("⚡ Solar surplus EV %s: %s", vehicle_id, reason)
        state["reason"] = reason
        full_soc_reason = None
    elif not soc_unknown:
        missing_data_grace_expired(state, "ev_soc", missing=False)
    if full_soc_reason:
        from .ev_ownership import get_ev_ownership

        _, lease = get_ev_ownership(hass, config_entry, vehicle_id)
        if state.get("external_manual_override") or (lease and lease.get("owner") != "powersync"):
            state["reason"] = full_soc_reason
            return
        if full_soc_reason.startswith(_SOLAR_CEILING_SOC_UNAVAILABLE) and (
            _solar_session_held_stopped_without_charge(
                hass, config_entry, vehicle_id, state, params,
            )
        ):
            # An unknown SoC cannot show the car crossed its ceiling, and the
            # car is already stopped at 0 A. A Stop to a sleeping Tesla cannot
            # be confirmed; its retained recovery history would block every
            # later command. Keep holding without raising the rate.
            reason = f"{full_soc_reason}; already stopped at 0 A, no Stop sent"
            if state.get("reason") != reason:
                _LOGGER.info("Solar surplus EV %s: %s", vehicle_id, reason)
            state["reason"] = reason
            return
        _LOGGER.info("⚡ Solar surplus EV: Stopping - %s", full_soc_reason)
        await _action_stop_ev_charging_dynamic(
            hass,
            config_entry,
            {
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "_expected_state": state,
                "_expected_lease": lease,
                "_solar_ceiling_stop": True,
                "stop_reason": "already full" if full_soc_reason.endswith("already full") else full_soc_reason,
            },
        )
        return

    # Get live status
    live_status = await _get_tesla_live_status(hass, config_entry)
    if _session_was_replaced("live-status lookup"):
        return
    if not live_status:
        _LOGGER.debug("Solar surplus EV: Could not get live status")
        return

    # Re-resolve the VIN-scoped EVSE capability every cycle. This follows the
    # vehicle when it moves between charging sources and enforces a lower pilot
    # or site limit before surplus-control calculations can issue another rate.
    # The live read above is an intentional lifecycle boundary: cleanup during
    # that await makes this callback command-neutral.
    if not await _refresh_dynamic_tesla_charger_capability(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
    ):
        return

    if (
        params.get("charger_type") == "sigenergy"
        and params.get("solar_control_strategy") == "native_handoff"
    ):
        await _dynamic_ev_update_sigenergy_evdc_native_solar(
            hass,
            config_entry,
            vehicle_id,
            state,
            params,
            live_status,
        )
        return

    battery_soc = known_home_battery_soc(live_status)

    # Battery priority check
    min_soc = get_solar_surplus_min_battery_soc(params)
    pause_soc = params.get("pause_below_soc", max(0, min_soc - 10))
    floor_stop_pending = bool(
        state.get("paused")
        and (
            (_coerce_positive_int(state.get("current_amps"), 0) or 0) > 0
            or state.get("stop_outcome")
        )
    )
    if battery_soc is None and floor_stop_pending:
        # A battery-floor pause whose stop is not confirmed may still be
        # charging. An unknown level cannot lift it: keep retrying the stop.
        battery_soc = float(max(0, pause_soc - 1))
    if battery_soc is None:
        # Phase 2: an unknown home-battery level is not 0%. It may hold a
        # start or a battery-floor pause, but must not stop a running charge.
        if not state.get("charging_started") or state.get("paused"):
            if not state.get("charging_started"):
                state["paused"] = True
            reason = "Waiting for the home battery level (currently unknown)"
            if state.get("paused_reason") != reason:
                state["paused_reason"] = reason
                _LOGGER.info("⚡ Solar surplus EV: %s", reason)
            return
        if not state.get("home_battery_soc_unknown_logged"):
            state["home_battery_soc_unknown_logged"] = True
            _LOGGER.info(
                "⚡ Solar surplus EV: home battery level unknown; following surplus "
                "without the battery-floor rules until it returns"
            )
        # Above every floor, so the battery rules below stay out of the way.
        battery_soc = float(max(min_soc, pause_soc))
    else:
        state.pop("home_battery_soc_unknown_logged", None)

    # Tesla drains the battery during a calibration whatever PowerSync does, so
    # battery-priority floors cannot protect it. Let the EV absorb the drain
    # (still subject to the export-value limit) instead of exporting it.
    calibration_drain = _calibration_drain_active(hass, entry_id)
    if calibration_drain:
        min_soc = 0
        pause_soc = 0
    if bool(state.get("calibration_drain")) != calibration_drain:
        state["calibration_drain"] = calibration_drain
        _LOGGER.info(
            "Solar surplus EV: Tesla calibration %s - %s",
            "active" if calibration_drain else "ended",
            "calibration discharge may charge the EV instead of exporting"
            if calibration_drain
            else "normal battery floors restored",
        )

    # Parallel charging parameters
    allow_parallel = params.get("allow_parallel_charging", False)
    max_battery_charge_kw = params.get("max_battery_charge_rate_kw", 5.0)

    # For parallel charging check, we need to calculate surplus early
    # Calculate current EV power for THIS vehicle
    voltage = params.get("voltage", 240)
    phases = params.get("phases", 1)
    current_amps = state.get("current_amps", 0)

    # Calculate TOTAL EV power from ALL active vehicles
    total_ev_power_kw = 0.0
    all_vehicles = _dynamic_ev_state.get(entry_id, {})
    active_vehicles = [
        (vid, v_state)
        for vid, v_state in all_vehicles.items()
        if v_state.get("active") and not v_state.get("paused")
    ]
    observed_current_power_kw = 0.0
    current_vehicle_power_available = False
    current_vehicle_charging_state = None
    current_vehicle_charging_state_changed_at = None
    # Sigenergy publishes no power meter entity, so read its charger meter
    # once per tick and share it across the loop. Without it, surplus
    # accounting falls back to commanded amps, which are zero after a reload
    # while the charger keeps delivering.
    sigenergy_charger_power_kw = None
    sigenergy_params = next(
        (
            v_state.get("params") or {}
            for _vid, v_state in active_vehicles
            if str((v_state.get("params") or {}).get("charger_type") or "").lower()
            == "sigenergy"
        ),
        None,
    )
    if sigenergy_params is not None:
        sigenergy_charger_power_kw = await _read_sigenergy_charger_power_kw(
            hass,
            config_entry,
            sigenergy_params,
        )
        if _session_was_replaced("Sigenergy charger-power read"):
            return
    for vid, v_state in all_vehicles.items():
        if not v_state.get("active"):
            continue
        if v_state.get("paused") and not (
            vid == vehicle_id
            and v_state.get("stop_outcome")
        ):
            continue
        v_params = v_state.get("params", {})
        v_amps = v_state.get("current_amps", 0)
        v_voltage = v_params.get("voltage", 240)
        v_phases = v_params.get("phases", 1)
        commanded_power_kw = (v_amps * v_voltage * v_phases) / 1000
        observed_power_kw, observed_power_available = await _get_observed_ev_power_reading_kw(
            hass,
            vid,
            v_params,
            allow_wall_connector_fallback=len(active_vehicles) == 1,
            charger_meter_power_kw=sigenergy_charger_power_kw,
        )
        if _session_was_replaced("charger-power lookup"):
            return
        charging_state = None
        waiting_for_start_readback = _tesla_restart_telemetry_pending(v_state)
        if v_params.get("charger_type", "tesla") == "tesla":
            vin = _dynamic_ev_vehicle_vin(vid, v_params)
            charging_state = _get_tesla_charging_state(
                hass,
                vin,
                v_params.get("tesla_charging_state_entity"),
            )
            one_amp_kw = v_voltage * v_phases / 1000
            if (
                not waiting_for_start_readback and observed_power_available
                and _ACTIVE_EV_POWER_EPSILON_KW < observed_power_kw < one_amp_kw
                and (
                    (
                        v_params.get("owner_mode") == "solar_surplus"
                        and (charging_state is None or charging_state in _TESLA_NON_CHARGING_STATES)
                        and _solar_controller_waited_without_start(v_state)
                    ) or (
                        charging_state == "stopped"
                        and _exact_wall_connector_confirms_standby(
                            hass, config_entry, vin, v_params, one_amp_kw,
                        )
                    )
                )
            ):
                # Sub-amp standby draw cannot become a controllable amp for
                # a waiting Tesla or one with a confirmed open contactor.
                observed_power_kw = 0.0
        # Only a car that can actually take power shares the solar split.
        v_state["can_take_power"] = (
            _ev_can_take_power(hass, config_entry, vid, v_params, charging_state)
            if v_params.get("charger_type", "tesla") == "tesla" else True
        )
        if vid == vehicle_id:
            observed_current_power_kw = observed_power_kw
            current_vehicle_power_available = observed_power_available
            current_vehicle_charging_state = charging_state
            if charging_state is not None:
                current_vehicle_charging_state_changed_at = (
                    _get_tesla_charging_state_changed_at(
                        hass,
                        _dynamic_ev_vehicle_vin(vid, v_params),
                        v_params.get("tesla_charging_state_entity"),
                    )
                )
        actual_power_kw = _effective_ev_power_kw(
            commanded_power_kw,
            observed_power_kw,
            observed_power_available,
            charging_state=charging_state,
            restart_telemetry_pending=waiting_for_start_readback,
        )
        if (v_params.get("charger_type", "tesla") == "tesla"
                and v_state.get("transport_recovery_pending")
                and not observed_power_available):
            # Retain possible commanded draw for electrical admission, but
            # never count an unobserved uncertain Start as reusable solar.
            actual_power_kw = 0.0
        total_ev_power_kw += actual_power_kw
        v_state["split_draw_kw"] = actual_power_kw

    restart_telemetry_pending = _tesla_restart_telemetry_pending(state)
    external_tesla_charge_active = (
        params.get("charger_type", "tesla") == "tesla"
        and current_amps <= 0
        and current_vehicle_power_available
        and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and current_vehicle_charging_state == "charging"
        and not restart_telemetry_pending
    )
    external_start_after_last_stop = _datetime_is_after(
        current_vehicle_charging_state_changed_at,
        state.get("last_stop_command_at"),
    )
    from .ev_ownership import (
        EXTERNAL_CONTROL_POLICY_YIELD,
        can_claim_ev_ownership,
        claim_ev_ownership,
        ensure_external_ev_ownership,
        get_external_control_policy,
        get_ev_ownership,
        record_ev_command,
        release_ev_ownership,
        release_external_ev_ownership,
    )

    yield_external_control = (
        get_external_control_policy(hass, config_entry, vehicle_id)
        == EXTERNAL_CONTROL_POLICY_YIELD
    )

    generic_stop_readback_confirmed = (
        params.get("charger_type", "tesla") == "generic"
        and bool(state.get("external_generic_session"))
        and bool(state.get("stop_outcome"))
        and current_vehicle_power_available
        and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
    )
    if generic_stop_readback_confirmed:
        state.pop("stop_outcome", None)
        state.pop("external_generic_session", None)
        state.pop("last_stop_command_at", None)
        state["current_amps"] = 0
        state["target_amps"] = 0
        state["charging_started"] = False
        state["external_start_detection_armed"] = True
        state["reason"] = "Generic Charger stop confirmed by fresh power readback"
        current_amps = 0

    async def _request_external_generic_stop(stop_reason: str) -> bool | None:
        """Request a stop while retaining the physical session until readback."""
        if not (
            params.get("charger_switch_entity")
            or params.get("charger_amps_entity")
        ):
            state["stop_outcome"] = {
                "status": "failed",
                "requested_at": datetime.now(dt_timezone.utc),
                "reason": (
                    "Generic Charger is still drawing power, but no configured "
                    "stop entity is available"
                ),
            }
            return False

        state["stop_outcome"] = {
            "status": "pending",
            "requested_at": datetime.now(dt_timezone.utc),
            "reason": "Stop requested; awaiting fresh zero-power readback",
        }
        success = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            0,
            params,
        )
        if _session_was_replaced("external Generic Charger stop"):
            return None

        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command="stop",
            success=bool(success),
            reason=stop_reason,
        )
        if success:
            state["target_amps"] = 0
            state["last_stop_command_at"] = datetime.now().astimezone()
            state["stop_outcome"].update(
                status="unconfirmed",
                reason=(
                    "Stop command accepted; awaiting fresh zero-power readback; "
                    "retry pending"
                ),
            )
        else:
            state["stop_outcome"].update(
                status="unconfirmed" if success is None else "failed",
                reason=(
                    "Stop unconfirmed; retry pending"
                    if success is None
                    else "Stop unsuccessful; retry pending"
                ),
            )
        return success

    if state.get("external_manual_override") and not yield_external_control:
        release_external_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="PowerSync control policy restored",
            command="external_policy_override",
            source="powersync",
        )
        state["ownership"] = claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
            reason="Solar Surplus resumed under PowerSync control policy",
        )
        state["external_manual_override"] = False
        state["external_start_detection_armed"] = True
        _LOGGER.info(
            "Solar surplus EV: PowerSync control policy restored for %s; "
            "resuming automated rate control",
            vehicle_id,
        )
    if state.get("external_manual_override"):
        external_manual_charge_ended = (
            current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
            or (
                current_vehicle_charging_state != "charging"
                and current_vehicle_power_available
                and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
            )
        )
        if not external_manual_charge_ended and _external_manual_override_stale(
            state,
            power_available=current_vehicle_power_available,
            power_kw=observed_current_power_kw,
        ):
            # A sleeping car sends no charge-end telemetry. Past the window,
            # only a measured draw keeps Solar Surplus suspended; if the
            # external session is real, the yield path re-detects it.
            _LOGGER.info(
                "Solar surplus EV: external manual override for %s has no "
                "measured draw after %d min; resuming automated control",
                vehicle_id,
                EXTERNAL_MANUAL_OVERRIDE_STALE_SECONDS // 60,
            )
            external_manual_charge_ended = True
        if not external_manual_charge_ended:
            state["reason"] = (
                "External manual charging active; Solar Surplus rate control suspended"
            )
            return
        state["external_manual_override"] = False
        state["external_start_detection_armed"] = True
        state["charging_started"] = False
        state["current_amps"] = 0
        state["target_amps"] = 0
        state["low_surplus_start"] = None
        state["high_surplus_start"] = None
        release_external_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="External vehicle charge ended",
        )
        state["ownership"] = claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
            reason="Solar Surplus resumed after external charge ended",
        )
        _LOGGER.info(
            "Solar surplus EV: external manual charge ended for %s; "
            "resuming automated control",
            vehicle_id,
        )
    elif (
        yield_external_control
        and external_tesla_charge_active
        and (
            state.get(
                "external_start_detection_armed",
                not state.get("charging_started"),
            )
            or external_start_after_last_stop
        )
    ):
        release_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="Solar Surplus yielded to external charging",
            command="external_handoff",
            source="external",
        )
        ensure_external_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="Tesla charging started outside PowerSync Solar Surplus",
            observed_at=current_vehicle_charging_state_changed_at,
        )
        state["ownership"] = get_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
        )[1]
        state["external_manual_override"] = True
        state["external_manual_override_since"] = time.time()
        state["external_start_detection_armed"] = False
        state["reason"] = (
            "External manual charging active; Solar Surplus rate control suspended"
        )
        _LOGGER.info(
            "Solar surplus EV: detected external manual start for %s at %.2fkW; "
            "suspending automated rate control",
            vehicle_id,
            observed_current_power_kw,
        )
        return
    elif (
        params.get("charger_type", "tesla") == "tesla"
        and current_amps <= 0
        and current_vehicle_power_available
        and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
        and current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
        and not restart_telemetry_pending
    ):
        state["external_start_detection_armed"] = True

    external_generic_charge_active = (
        params.get("charger_type", "tesla") == "generic"
        and current_amps <= 0
        and current_vehicle_power_available
        and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
    )
    if external_generic_charge_active:
        if yield_external_control:
            release_ev_ownership(
                hass,
                config_entry,
                vehicle_id,
                reason="Solar Surplus yielded to external Generic Charger",
                command="external_handoff",
                source="external",
            )
            if not ensure_external_ev_ownership(
                hass,
                config_entry,
                vehicle_id,
                reason="Generic Charger is charging outside PowerSync",
            ):
                state["reason"] = (
                    "Generic Charger is charging; awaiting external ownership "
                    "reconciliation"
                )
                return
            state["external_manual_override"] = True
            state["external_manual_override_since"] = time.time()
            state["external_start_detection_armed"] = False
            state["reason"] = (
                "External manual charging active; Solar Surplus rate control suspended"
            )
            _LOGGER.info(
                "Solar surplus EV: detected external Generic Charger start for %s at %.2fkW; "
                "suspending automated rate control",
                vehicle_id,
                observed_current_power_kw,
            )
            return

        if not (
            params.get("charger_switch_entity")
            or params.get("charger_amps_entity")
        ):
            state["paused"] = True
            state["paused_reason"] = (
                "Observed Generic Charger power, but no configured stop/control entity "
                "is available"
            )
            state["reason"] = state["paused_reason"]
            return

        can_claim, _lease_id, _lease, block_reason = can_claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
        )
        if not can_claim:
            state["reason"] = (
                block_reason
                or "Generic Charger session is owned by another PowerSync mode"
            )
            return

        observed_amps = max(
            1,
            int(round((observed_current_power_kw * 1000) / (voltage * phases))),
        )
        normalized_observed_amps = _normalize_generic_charger_amps(
            hass,
            params.get("charger_amps_entity"),
            observed_amps,
        )
        if normalized_observed_amps is None:
            state["paused"] = True
            state["paused_reason"] = (
                "Observed Generic Charger power, but its current range is invalid"
            )
            state["reason"] = state["paused_reason"]
            return

        state["current_amps"] = normalized_observed_amps
        state["target_amps"] = normalized_observed_amps
        state["charging_started"] = True
        state["external_generic_session"] = True
        state["external_start_detection_armed"] = False
        state["ownership"] = claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
            reason="Adopted fresh power from an externally started Generic Charger",
            extra={"observed": True},
        )
        current_amps = normalized_observed_amps
        _LOGGER.info(
            "Solar surplus EV: adopted external Generic Charger session for %s at %sA",
            vehicle_id,
            normalized_observed_amps,
        )

    export_price_cents = _get_current_ev_export_price(hass, entry_id)
    deadline_override = bool(
        params.get("solar_export_price_deadline_override", False)
    )
    price_allows_charging = solar_surplus_price_allows_charging(
        export_price_cents,
        params,
        deadline_override=deadline_override,
    )
    price_unknown = export_price_cents is None and not price_allows_charging
    if (
        price_unknown
        and current_amps > 0
        and not state.get("paused")
        and not missing_data_grace_expired(state, "export_price", missing=True)
    ):
        # Phase 2: a short gap in the export price must not pause a running
        # solar charge. Pause only if the price stays missing.
        minutes = missing_data_grace_minutes_left(state, "export_price")
        reason = (
            "Export price unavailable; continuing for up to "
            f"{minutes} min while it returns"
        )
        if not str(state.get("reason") or "").startswith("Export price unavailable; continuing"):
            _LOGGER.info("⚡ Solar surplus EV %s: %s", vehicle_id, reason)
        state["reason"] = reason
        price_allows_charging = True
    elif not price_unknown:
        missing_data_grace_expired(state, "export_price", missing=False)
    if not price_allows_charging:
        limit = get_solar_surplus_max_export_price_cents(params)
        if _no_solar_generation(live_status):
            # With nothing generating (night) the export limit is not what
            # stops solar charging; reporting it reads as a fault.
            paused_reason = "No solar generation right now"
        elif export_price_cents is None:
            paused_reason = "Export price unavailable; automatic solar charging paused"
        else:
            paused_reason = (
                f"Export value {export_price_cents:.1f}c/kWh exceeds "
                f"Solar Surplus limit {limit:.1f}c/kWh"
            )
        state["paused"] = True
        state["paused_by_export_price"] = True
        state["paused_reason"] = paused_reason
        state["reason"] = paused_reason
        state["high_surplus_start"] = None
        if state.get("external_generic_session") and current_amps > 0:
            await _request_external_generic_stop(paused_reason)
            return
        if current_amps > 0:
            success = await _set_vehicle_amps(
                hass,
                config_entry,
                vehicle_id,
                0,
                params,
            )
            if _session_was_replaced("export-value pause"):
                return
            if success:
                state["current_amps"] = 0
                state["target_amps"] = 0
        return

    if state.pop("paused_by_export_price", False):
        state["paused"] = False
        state["paused_reason"] = None
        state["reason"] = "Export value permits Solar Surplus charging"
        state["low_surplus_start"] = None
        state["high_surplus_start"] = None

    waiting_tesla_power_at: datetime | None = None

    async def _request_battery_floor_stop(*, waiting_tesla: bool = False) -> None:
        """Retain unsuccessful stops and reconcile them while the floor holds."""
        stop_outcome = state.get("stop_outcome") or {}
        if waiting_tesla and stop_outcome and not _datetime_is_after(
            waiting_tesla_power_at, stop_outcome.get("requested_at"),
        ):
            return
        if (
            stop_outcome
            and params.get("charger_type", "tesla") == "tesla"
            and current_vehicle_power_available
            and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
            and current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
            and not restart_telemetry_pending
            and _datetime_is_after(
                current_vehicle_charging_state_changed_at,
                stop_outcome.get("requested_at"),
            )
        ):
            # Independent readback settles the physical state without claiming
            # that the earlier failed/unconfirmed request caused the stop.
            state.pop("stop_outcome", None)
            state.pop("_battery_floor_stop_retry_at", None)
            state["current_amps"] = 0
            state["target_amps"] = 0
            return
        if waiting_tesla:
            if not (
                current_vehicle_power_available
                and observed_current_power_kw >= voltage * phases / 1000
                and current_vehicle_charging_state == "charging"
            ):
                return
        elif state.get("current_amps", 0) <= 0 and not stop_outcome:
            return
        if (
            stop_outcome.get("battery_floor")
            and time.monotonic() < state.get("_battery_floor_stop_retry_at", 0)
        ):
            return

        state["target_amps"] = 0
        state["stop_outcome"] = {
            "status": "pending",
            "requested_at": datetime.now(dt_timezone.utc),
            "reason": "Battery floor stop requested; awaiting result",
            "battery_floor": True,
        }
        # Keep retries slower than the BLE update loop and preserve the
        # actuator's own wake/backoff gates.
        state["_battery_floor_stop_retry_at"] = (
            time.monotonic() + _BATTERY_FLOOR_STOP_RETRY_SECONDS
        )
        success = await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params)
        if _session_was_replaced("battery-floor stop"):
            return
        record_ev_command(
            hass, config_entry, vehicle_id, command="stop",
            success=bool(success), reason=state.get("paused_reason"),
        )
        if success and not waiting_tesla:
            state.pop("stop_outcome", None)
            state.pop("_battery_floor_stop_retry_at", None)
            state["current_amps"] = 0
        else:
            state["stop_outcome"].update(
                status="failed" if success is False else "unconfirmed",
                reason=(
                    "Battery floor stop unconfirmed; retry pending"
                    if success is not False
                    else "Battery floor stop unsuccessful; retry pending"
                ),
            )

    # Calculate available surplus after the household buffer and any configured
    # parallel battery reserve.
    raw_surplus_kw = _calculate_solar_surplus(
        live_status,
        total_ev_power_kw,
        params,
        hass,
        calibration_drain=calibration_drain,
        reserve_key=entry_id,
    )

    # Check if parallel charging is possible below the battery floor. At this
    # point raw_surplus_kw is already the amount left for EV charging after
    # reserving max_battery_charge_kw for the battery.
    battery_power_kw = (live_status.get("battery_power", 0) or 0) / 1000
    grid_power_kw = (live_status.get("grid_power", 0) or 0) / 1000
    grid_import_tolerance_kw = params.get("grid_import_tolerance_kw", 0.1)
    battery_charge_kw = max(0.0, -battery_power_kw)
    battery_discharge_kw = max(0.0, battery_power_kw)
    strict_surplus_available = (
        allow_parallel and
        battery_soc < min_soc and
        battery_charge_kw > 0.05 and
        battery_discharge_kw <= 0.05 and
        grid_power_kw <= grid_import_tolerance_kw and
        raw_surplus_kw > 0
    )
    parallel_charging_available = (
        allow_parallel and
        battery_soc < min_soc and
        strict_surplus_available
    )

    if allow_parallel and battery_soc < min_soc and state.get("charging_started"):
        unsafe_reason = None
        if battery_discharge_kw > 0.05:
            unsafe_reason = (
                f"battery is discharging {battery_discharge_kw:.1f}kW below "
                f"the {min_soc}% floor"
            )
        elif grid_power_kw > grid_import_tolerance_kw:
            unsafe_reason = (
                f"grid import {grid_power_kw:.1f}kW exceeds "
                f"{grid_import_tolerance_kw:.1f}kW tolerance below the {min_soc}% floor"
            )
        elif battery_charge_kw <= 0.05:
            unsafe_reason = (
                f"battery is not charging below the {min_soc}% floor"
            )

        if unsafe_reason:
            if not state.get("paused"):
                state["paused"] = True
                state["paused_reason"] = f"Strict surplus paused - {unsafe_reason}"
                _LOGGER.info(f"⚡ Solar surplus EV: {state['paused_reason']}")
            await _request_battery_floor_stop()
            return

    # Don't start charging until battery reaches min_soc (unless strict solar surplus is available)
    external_generic_floor_stop = (
        bool(state.get("external_generic_session"))
        and battery_soc < min_soc
        and not parallel_charging_available
    )
    if not state.get("charging_started") or external_generic_floor_stop:
        if battery_soc < min_soc:
            if parallel_charging_available:
                state["paused"] = False
                state["paused_reason"] = None
                state["parallel_charging_mode"] = True
                _LOGGER.info(
                    f"⚡ Solar surplus EV: Strict surplus below floor - "
                    f"{raw_surplus_kw:.1f}kW remains after reserving "
                    f"{max_battery_charge_kw}kW for the battery "
                    f"(battery at {battery_soc:.0f}%, charging {battery_charge_kw:.1f}kW)"
                )
            else:
                state["paused"] = True
                if allow_parallel:
                    state["paused_reason"] = (
                        f"Waiting for battery to reach {min_soc}% or strict solar surplus "
                        f"(battery charging {battery_charge_kw:.1f}kW, grid {grid_power_kw:.1f}kW, "
                        f"available after {max_battery_charge_kw}kW reserve {raw_surplus_kw:.1f}kW)"
                    )
                else:
                    state["paused_reason"] = f"Waiting for battery to reach {min_soc}% (currently {battery_soc:.0f}%)"
                _LOGGER.debug(f"Solar surplus EV: {state['paused_reason']}")
                if external_generic_floor_stop:
                    await _request_external_generic_stop(state["paused_reason"])
                elif (
                    params.get("charger_type") == "tesla"
                    and _is_explicit_tesla_vin(vehicle_id)
                    and _dynamic_ev_vehicle_vin(vehicle_id, params) == vehicle_id
                    and not yield_external_control
                    and not restart_telemetry_pending
                ):
                    # A waiting Tesla can auto-start on plug-in, even though
                    # Solar Surplus has never set a positive charging rate.
                    # Read this VIN without the shared Wall Connector fallback.
                    power_entity = await _get_tesla_ev_entity(
                        hass,
                        r"sensor\..*(charger_power|charging_power|charge_power)(?:_\d+)?$",
                        vehicle_id,
                        warn_on_missing=False,
                    )
                    if _session_was_replaced("waiting Tesla charge observation"):
                        return
                    lease_id, lease = get_ev_ownership(hass, config_entry, vehicle_id)
                    if (
                        lease_id == vehicle_id.upper()
                        and lease
                        and lease.get("owner") == "powersync"
                        and owner_family(lease.get("owner_mode")) == "solar_surplus"
                        and owner_family(params.get("owner_mode") or params.get("dynamic_mode"))
                        == "solar_surplus"
                        and get_external_control_policy(hass, config_entry, vehicle_id)
                        != EXTERNAL_CONTROL_POLICY_YIELD
                        and not config_entry.options.get(
                            CONF_MONITORING_MODE,
                            config_entry.data.get(CONF_MONITORING_MODE, False),
                        )
                    ):
                        power = hass.states.get(power_entity) if power_entity else None
                        waiting_tesla_power_at = (
                            getattr(power, "last_reported", None)
                            or getattr(power, "last_updated", None)
                        )
                        observed_current_power_kw, current_vehicle_power_available = (
                            _power_state_kw_reading(power)
                        )
                        current_vehicle_power_available &= is_current_ev_power_observation(
                            waiting_tesla_power_at,
                        )
                        # The Powerwall site meter is also usable when it
                        # explicitly names this VIN in a current sample.
                        if not current_vehicle_power_available:
                            entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
                            coordinator = entry_data.get("tesla_coordinator")
                            data = getattr(coordinator, "data", None) or {}
                            if is_current_ev_power_observation(data.get("last_update")):
                                power_kw = (data.get("ev_power_fallback_by_physical_key") or {}).get(
                                    f"vehicle:{vehicle_id.lower()}"
                                )
                                if type(power_kw) in (int, float) and math.isfinite(power_kw) and power_kw >= 0:
                                    observed_current_power_kw = power_kw
                                    current_vehicle_power_available = True
                                    waiting_tesla_power_at = data["last_update"]
                        entity_id = params.get("tesla_charging_state_entity") or (
                            f"sensor.{vehicle_id.lower()}_charging_state"
                        )
                        charging = hass.states.get(entity_id)
                        current_vehicle_charging_state = None
                        current_vehicle_charging_state_changed_at = None
                        if is_current_ev_power_observation(
                            getattr(charging, "last_reported", None)
                            or getattr(charging, "last_updated", None)
                        ):
                            current_vehicle_charging_state = str(charging.state).strip().lower()
                            current_vehicle_charging_state_changed_at = charging.last_changed
                        await _request_battery_floor_stop(waiting_tesla=True)
                return
        else:
            state["paused"] = False
            state["paused_reason"] = None
            state["parallel_charging_mode"] = False

    # Pause if battery drops below pause threshold. In parallel mode, a plain
    # loss of reserved surplus is handled by the stop-delay hysteresis below.
    if state.get("charging_started") and battery_soc < pause_soc:
        # In parallel mode, keep the session active long enough for the stop
        # delay to absorb short cloud dips when only reserved surplus is gone.
        if state.get("parallel_charging_mode"):
            if raw_surplus_kw <= 0:
                state["paused"] = False
                state["paused_reason"] = None
        else:
            # Normal mode: pause below pause_soc threshold
            newly_paused = not state.get("paused")
            if newly_paused:
                state["paused"] = True
                state["paused_reason"] = f"Battery dropped to {battery_soc:.0f}% (pause threshold: {pause_soc}%)"
                _LOGGER.info(f"⚡ Solar surplus EV: Pausing - {state['paused_reason']}")
            await _request_battery_floor_stop()
            if _session_was_replaced("battery-floor pause"):
                return
            if newly_paused:
                # Send pause notification
                notify_on_error = params.get("notify_on_error", True)
                if notify_on_error:
                    try:
                        vehicle_name = params.get("vehicle_name")
                        if not vehicle_name and vehicle_id:
                            vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
                        if not vehicle_name:
                            vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
                        await _send_expo_push(
                            hass,
                            "EV Charging",
                            f"{vehicle_name} {'stop pending' if state.get('stop_outcome') else 'paused'} "
                            f"- battery low ({battery_soc:.0f}%)",
                            notification_type=(
                                "ev_charge_stop_pending"
                                if state.get("stop_outcome")
                                else "ev_charge_paused"
                            ),
                        )
                    except Exception as e:
                        _LOGGER.debug(f"Could not send pause notification: {e}")
            return

    # Resume logic
    if state.get("paused"):
        stop_at_floor = params.get("stop_at_battery_floor", True)
        can_resume = False
        if battery_soc >= min_soc:
            # Battery recovered above start threshold - always resume
            can_resume = True
            state["parallel_charging_mode"] = False
            _LOGGER.info(f"⚡ Solar surplus EV: Resuming - battery at {battery_soc:.0f}%")
        elif stop_at_floor and battery_soc < pause_soc:
            # stop_at_battery_floor=True: don't resume until battery recovers above min_soc
            _LOGGER.debug(
                f"Solar surplus EV: Not resuming - stop_at_floor=True, "
                f"battery {battery_soc:.0f}% < floor {pause_soc}%"
            )
        elif not stop_at_floor and battery_soc >= pause_soc:
            # Normal pause policy resumes once the pause threshold is met.
            can_resume = True
            _LOGGER.info(
                f"⚡ Solar surplus EV: Resuming - battery recovered to "
                f"{battery_soc:.0f}% (pause threshold: {pause_soc}%)"
            )
        elif state.get("parallel_charging_mode") and strict_surplus_available:
            # Parallel mode: surplus recovered
            can_resume = True
            _LOGGER.info(
                f"⚡ Solar surplus EV: Resuming strict surplus below floor - "
                f"{raw_surplus_kw:.1f}kW remains after battery reserve"
            )

        if can_resume:
            was_paused = state.get("paused")
            state["paused"] = False
            state["paused_reason"] = None

            # Send resume notification
            if was_paused:
                notify_on_start = params.get("notify_on_start", True)
                if notify_on_start:
                    try:
                        vehicle_name = params.get("vehicle_name")
                        if not vehicle_name and vehicle_id:
                            vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
                        if not vehicle_name:
                            vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
                        await _send_expo_push(
                            hass,
                            "EV Charging",
                            f"{vehicle_name} resumed",
                            notification_type="ev_charge_resumed",
                        )
                    except Exception as e:
                        _LOGGER.debug(f"Could not send resume notification: {e}")
                    if _session_was_replaced("resume notification"):
                        return
        else:
            # A paused session must not fall through to the surplus allocator.
            # Otherwise sustained solar can issue a new current/start command
            # while the battery is still below its resume threshold.
            if (state.get("stop_outcome") or {}).get("battery_floor"):
                await _request_battery_floor_stop()
            return

    # Calculate current EV power for THIS vehicle. Prefer measured charger
    # power so an already-active charge is treated as controllable load.
    current_ev_kw = _effective_ev_power_kw(
        (current_amps * voltage * phases) / 1000,
        observed_current_power_kw,
        current_vehicle_power_available,
        charging_state=current_vehicle_charging_state,
        restart_telemetry_pending=restart_telemetry_pending,
    )
    effective_current_amps = current_amps
    stopped_without_restart_lag = (
        params.get("charger_type", "tesla") == "tesla"
        and current_vehicle_power_available
        and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
        and current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
        and not restart_telemetry_pending
    )
    if stopped_without_restart_lag:
        current_ev_kw = 0.0
        effective_current_amps = 0
        stop_outcome = state.get("stop_outcome") or {}
        if stop_outcome and _datetime_is_after(
            current_vehicle_charging_state_changed_at,
            stop_outcome.get("requested_at"),
        ):
            # A later independent stopped observation retires the warning,
            # without attributing that stop to our unsuccessful command.
            state.pop("stop_outcome", None)
            state["low_surplus_start"] = None
        if state.pop("transport_recovery_pending", None):
            # Fresh Stopped at 0 kW after the post-command grace settles an
            # uncertain Start. Keeping the flag reserved draw the car does not
            # have and kept solar headroom discovery refused, so on a zero-export
            # site the hidden surplus could never let the session start again.
            # A later Start follows the normal sustained-surplus path.
            state["current_amps"] = 0
            state["target_amps"] = 0
            _LOGGER.info(
                "Solar surplus EV: %s reports stopped at 0 kW; the uncertain Start is settled",
                vehicle_id,
            )
    elif current_amps <= 0 and observed_current_power_kw > 0.05:
        effective_current_amps = max(1, int(round((observed_current_power_kw * 1000) / (voltage * phases))))

    if params.get("charger_type", "tesla") == "generic" and effective_current_amps > 0:
        normalized_current_amps = _normalize_generic_charger_amps(
            hass,
            params.get("charger_amps_entity"),
            effective_current_amps,
        )
        if normalized_current_amps is None:
            _LOGGER.error(
                "Solar surplus EV: refusing generic charger update with invalid current bounds"
            )
            await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params)
            if _session_was_replaced("invalid generic current bounds stop"):
                return
            state["current_amps"] = 0
            state["target_amps"] = 0
            return
        effective_current_amps = normalized_current_amps

    # Determine available surplus for EV. _calculate_solar_surplus already
    # applies the household buffer and any configured parallel battery reserve.
    if state.get("parallel_charging_mode") and battery_soc < min_soc:
        surplus_kw = raw_surplus_kw
        _LOGGER.debug(
            f"Solar surplus EV (parallel mode): available_after_battery_reserve={surplus_kw:.2f}kW"
        )
    else:
        surplus_kw = raw_surplus_kw

    # Apply dual vehicle distribution strategy
    strategy = params.get("dual_vehicle_strategy", "priority_first")
    my_surplus_kw = _distribute_surplus(entry_id, vehicle_id, surplus_kw, strategy)

    # Convert to amps (P = V × I × phases for AC charging)
    available_amps = (my_surplus_kw * 1000) / (voltage * phases)

    # Apply constraints
    min_amps = _effective_min_charge_amps(params, hass)
    hardware_min_amps = _hardware_min_charge_amps(params, hass)
    max_amps = _effective_max_charge_amps(params, hass)
    # A timed manual Solar Surplus session owns this vehicle. Its live
    # surplus limit applies independently of the Smart Schedule allocation.
    planned_ev_charge_kw = None
    if params.get("owner_mode") != "manual_solar_surplus":
        planned_ev_charge_kw = _optimizer_planned_ev_charge_kw(
            hass, config_entry, vehicle_id
        )
    if planned_ev_charge_kw == 0 and _optimizer_ev_slot_outside_planned_window(
        hass, config_entry, vehicle_id
    ):
        # Smart Schedule may charge from live surplus outside its planned
        # windows; the LP's zero there means "not modeled", not "pause".
        _LOGGER.debug(
            "Solar surplus EV: ignoring optimizer zero outside any planned "
            "window for %s",
            vehicle_id,
        )
        planned_ev_charge_kw = None
    if (
        planned_ev_charge_kw == 0
        and effective_current_amps > 0
        and _optimizer_ev_policy_source_now(
            hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get(
                "optimization_coordinator"
            ),
            vehicle_id,
        ) == "unavailable_now"
    ):
        # The solve ran while the car was away or unplugged; it is charging
        # now. That gate may hold off a Start until the next rolling solve,
        # but must not stop a car that is drawing (live 2026-12-02: a car
        # plugged in between solves was stopped 30 s after its solar start).
        planned_ev_charge_kw = None
    optimizer_ceiling_amps = _optimizer_ev_ceiling_amps(
        planned_ev_charge_kw,
        voltage=voltage,
        phases=phases,
        min_amps=min_amps,
        max_amps=max_amps,
    )
    executable_available_amps = available_amps
    if optimizer_ceiling_amps is not None:
        executable_available_amps = min(
            executable_available_amps,
            optimizer_ceiling_amps,
        )

    entry_data = hass.data.get("power_sync", {}).get(entry_id, {})
    headroom = entry_data.get("solar_ev_headroom")
    if headroom is not None:
        lease = headroom.lease
        if lease and lease["candidate"][0] == vehicle_id and lease["candidate"][1] is state:
            await headroom.observe(
                lease["candidate"], live_status, power_kw=observed_current_power_kw,
                power_available=current_vehicle_power_available,
                safe_amps=int(max(0, executable_available_amps)),
            )
            if _session_was_replaced("headroom observation"):
                return
            if headroom.lease is not lease or headroom.phase == "closing":
                return  # Wait for a post-closure sample before another command.
        elif (not lease and optimizer_ceiling_amps != 0
              and executable_available_amps < effective_current_amps + 1
              and (effective_current_amps == 0 or current_vehicle_power_available)
              and effective_current_amps < max_amps):
            if effective_current_amps == 0 and await _is_vehicle_charge_complete(
                hass, vehicle_id, params.get("tesla_charging_state_entity")
            ):
                if _session_was_replaced("headroom completion check"):
                    return
                return
            if _session_was_replaced("headroom admission"):
                return
            from ..solar_ev_headroom import candidate_token
            candidate = (vehicle_id, state, candidate_token(state))
            if await headroom.request(
                candidate, live_status,
                sustained_seconds=max(0, float(params.get("sustained_surplus_minutes", 2))) * 60,
                baseline_amps=effective_current_amps if observed_current_power_kw > 0.05 else 0,
                baseline_power_kw=observed_current_power_kw if current_vehicle_power_available else 0,
            ):
                if not _session_was_replaced("headroom discovery"):
                    state["reason"] = "Discovering solar headroom under a bounded export-limit lease"
                return

    load_probe_amps = None
    from ..solar_surplus_config import get_stored_solar_surplus_config
    legacy_probe_allowed = headroom is None or (
        not get_stored_solar_surplus_config(entry_data).get("enabled", False)
        and headroom.lease is None and not headroom.saved.get("pending")
    )
    if legacy_probe_allowed and optimizer_ceiling_amps != 0:
        from ..solar_ev_headroom import idle_load_probe

        def _schedule_load_probe(record, seconds):
            def expired(_when):
                if (hass.data.get("power_sync", {}).get(entry_id) is not entry_data
                        or entry_data.get("solar_ev_load_probe") is not record):
                    return
                record["phase"] = "expired"
                if (_dynamic_ev_state.get(entry_id) or {}).get(vehicle_id) is state:
                    hass.async_create_task(_dynamic_ev_update(hass, config_entry, entry_id, vehicle_id))
            return async_track_point_in_time(
                hass, expired, datetime.now(dt_timezone.utc) + timedelta(seconds=seconds)
            )

        load_probe_amps = idle_load_probe(
            entry_data, vehicle_id, state, live_status,
            eligible=_curtailed_full_battery_idle_ev_probe_kw(
                live_status, current_ev_kw, params, hass
            ) > 0,
            min_amps=min_amps, power_kw=observed_current_power_kw,
            power_available=current_vehicle_power_available,
            clock=time.monotonic, utcnow=lambda: datetime.now(dt_timezone.utc),
            schedule=_schedule_load_probe,
        )
        if load_probe_amps:
            # This is explicitly a finite experiment, never measured surplus.
            executable_available_amps = max(executable_available_amps, min(load_probe_amps, max_amps))
            if optimizer_ceiling_amps is not None:
                executable_available_amps = min(executable_available_amps, optimizer_ceiling_amps)

    new_amps = int(round(max(0, min(max_amps, executable_available_amps))))

    # Hysteresis: don't start unless we have sustained surplus
    sustained_minutes = params.get("sustained_surplus_minutes", 2)
    stop_delay_minutes = params.get("stop_delay_minutes", 5)

    # Keep the existing nearest-amp targeting once charging is viable, but do
    # not let rounding manufacture the minimum needed to start or continue.
    # For example, 5.5 A of physical surplus cannot satisfy a 6 A floor.
    if optimizer_ceiling_amps == 0 or load_probe_amps == 0:
        # An exact LP zero is a slot boundary, not a transient solar dip. Pause
        # immediately while leaving the owned controller alive for a later
        # positive slot.
        state["low_surplus_start"] = None
        state["high_surplus_start"] = None
        new_amps = 0
    elif executable_available_amps + 1e-9 < min_amps:
        # A later Start must build a new uninterrupted surplus window.
        state["high_surplus_start"] = None
        if effective_current_amps > 0:
            # Track how long we've been below threshold
            low_surplus_start = state.get("low_surplus_start")
            if low_surplus_start is None:
                state["low_surplus_start"] = datetime.now()
                # Preserve the active charging session during the stop-delay
                # grace period, but shed any current above the charger's real
                # minimum immediately. Holding the previous target here can
                # needlessly draw from the home battery or grid for the full
                # delay even though the surplus has already disappeared.
                new_amps = min(effective_current_amps, hardware_min_amps)
            elif (datetime.now() - low_surplus_start).total_seconds() >= stop_delay_minutes * 60:
                # Stop charging after delay
                _LOGGER.info(f"⚡ Solar surplus EV: Stopping - insufficient surplus for {stop_delay_minutes} min")
                new_amps = 0
            else:
                # Keep charging at no more than the hardware floor during the
                # grace period so a transient dip does not stop the session.
                new_amps = min(effective_current_amps, hardware_min_amps)
        else:
            new_amps = 0
    else:
        # Sufficient surplus - reset low surplus timer
        state["low_surplus_start"] = None
        state.pop("stop_outcome", None)

        tesla_start_pending = (
            params.get("charger_type", "tesla") == "tesla"
            and state.get("transport_recovery_pending")
        )
        if effective_current_amps == 0 or tesla_start_pending:
            # An uncertain Start retains possible draw in current_amps. Missing
            # telemetry must not let that reservation bypass fresh-read recovery.
            high_surplus_start = state.get("high_surplus_start")
            if high_surplus_start is None:
                state["high_surplus_start"] = datetime.now()
            if (
                high_surplus_start is not None
                and (datetime.now() - high_surplus_start).total_seconds() >= sustained_minutes * 60
            ):
                # Start charging after sustained surplus
                _LOGGER.info(f"⚡ Solar surplus EV: Starting - sustained surplus for {sustained_minutes} min")

                # Check if this vehicle's charge is already complete before trying
                if await _is_vehicle_charge_complete(
                    hass,
                    vehicle_id,
                    params.get("tesla_charging_state_entity"),
                ):
                    _LOGGER.info(
                        f"⚡ Solar surplus EV: {vehicle_id[:8]}... is charge complete — "
                        f"looking for next vehicle"
                    )
                    await _solar_surplus_switch_to_next_vehicle(
                        hass, config_entry, entry_id, vehicle_id, params
                    )
                    return

                # Send the actual start-charging command to the vehicle.
                if (
                    state.get("transport_recovery_pending")
                    or state.get("physical_restart_required")
                ) and not _tesla_dynamic_restart_due(state):
                    # Restarts stay bounded after an uncertain Start is settled.
                    return
                start_params = dict(params)
                if start_params.get("charger_type") in {"sigenergy", "tesla"}:
                    start_params["amps"] = new_amps
                if headroom is not None and headroom.lease:
                    trial = headroom.lease["candidate"]
                    if trial[0] == vehicle_id and trial[1] is state:
                        if not await headroom.command_started(trial, new_amps * voltage * phases / 1000) or _session_was_replaced("headroom trial persistence"):
                            return
                if params.get("charger_type", "tesla") == "tesla":
                    start_success = await _restart_owned_tesla(
                        hass, config_entry, vehicle_id, state, new_amps)
                else:
                    start_success = await _action_start_ev_charging(
                        hass, config_entry, start_params, context=None)
                if _session_was_replaced("solar charging start"):
                    return
                if not start_success:
                    # Check if failure was due to charge complete
                    if await _is_vehicle_charge_complete(
                        hass,
                        vehicle_id,
                        params.get("tesla_charging_state_entity"),
                    ):
                        _LOGGER.info(
                            f"⚡ Solar surplus EV: {vehicle_id[:8]}... charge complete — "
                            f"looking for next vehicle"
                        )
                        await _solar_surplus_switch_to_next_vehicle(
                            hass, config_entry, entry_id, vehicle_id, params
                        )
                    elif (
                        params.get("charger_type", "tesla") == "tesla"
                        and state.get("transport_recovery_pending")
                    ):
                        _LOGGER.warning(
                            "⚡ Solar surplus EV: Tesla Start is waiting for fresh charging-state confirmation"
                        )
                    else:
                        _LOGGER.warning("⚡ Solar surplus EV: Failed to send start charging command")
                    return

                state["last_start_command_at"] = datetime.now()
                state["charging_started"] = True
                _clear_charge_complete_notice(entry_id, vehicle_id)
                # The physical restart satisfied this sustained-surplus
                # window. If Tesla telemetry remains stopped, require a new
                # window after the post-command grace period instead of
                # replaying the start command on every update.
                state["high_surplus_start"] = None

                # Send notification when solar charging actually begins
                notify_on_start = params.get("notify_on_start", True)
                if notify_on_start:
                    try:
                        vehicle_name = params.get("vehicle_name")
                        if not vehicle_name and vehicle_id:
                            vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
                        if not vehicle_name:
                            vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
                        await _send_expo_push(
                            hass,
                            "EV Charging",
                            (f"{vehicle_name}: solar availability trial started"
                             if load_probe_amps else f"{vehicle_name} started - {surplus_kw:.1f}kW solar"),
                            notification_type=(
                                "ev_solar_trial_started"
                                if load_probe_amps
                                else "ev_charge_started"
                            ),
                        )
                    except Exception as e:
                        _LOGGER.debug(f"Could not send solar start notification: {e}")
                    if _session_was_replaced("start notification"):
                        return
            else:
                # A pending Start's possible draw is not a reason to send Stop
                # while sufficient surplus is rebuilding the Start delay.
                if tesla_start_pending and effective_current_amps > 0:
                    return
                new_amps = 0
        else:
            state["high_surplus_start"] = None

    # Store decision reason
    state["allocated_surplus_kw"] = my_surplus_kw
    state["reason"] = (
        f"Surplus: {surplus_kw:.1f}kW, Allocated: {my_surplus_kw:.1f}kW, "
        f"Battery: {battery_soc:.0f}%, Target: {new_amps}A"
    )
    if load_probe_amps is not None:
        state["reason"] = "Bounded solar availability trial; " + state["reason"]

    # Update charging session with current power reading
    if effective_current_amps > 0 and not _session_energy_tracked_by_charger_poll(params):
        try:
            from .ev_charging_session import get_session_manager
            session_manager = get_session_manager()
            if session_manager:
                is_solar = _is_ev_charging_from_solar(live_status, current_ev_kw)

                import_price, export_price = _get_current_ev_prices(hass, config_entry.entry_id)

                await session_manager.update_session(
                    vehicle_id=vehicle_id,
                    power_kw=current_ev_kw,
                    amps=effective_current_amps,
                    is_solar=is_solar,
                    import_price_cents=import_price,
                    export_price_cents=export_price,
                    battery_soc=int(battery_soc) if battery_soc else None,
                )
        except Exception as e:
            _LOGGER.debug(f"Could not update session: {e}")
        if _session_was_replaced("session accounting"):
            return

    # Only update if change is significant (>= 1 amp)
    if abs(new_amps - effective_current_amps) >= 1 or load_probe_amps == 0:
        if new_amps > 0 and headroom is not None and headroom.lease:
            trial = headroom.lease["candidate"]
            if trial[0] == vehicle_id and trial[1] is state:
                if not await headroom.command_started(trial, new_amps * voltage * phases / 1000) or _session_was_replaced("headroom rate persistence"):
                    return
        _LOGGER.info(
            f"⚡ Solar surplus EV: {effective_current_amps}A -> {new_amps}A "
            f"(surplus={my_surplus_kw:.1f}kW, battery={battery_soc:.0f}%)"
        )
        if new_amps == 0:
            state["stop_outcome"] = {
                "status": "pending",
                "requested_at": datetime.now(dt_timezone.utc),
                "reason": "Stop requested; awaiting result",
            }
        if new_amps == 0:
            params["_amps_zero_reason"] = (
                "Solar Surplus: optimizer planned 0 kW for this slot"
                if optimizer_ceiling_amps == 0
                else f"Solar Surplus: {state.get('reason')}"
            )
        try:
            success = await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, params)
        finally:
            params.pop("_amps_zero_reason", None)
        if _session_was_replaced("amp adjustment"):
            return
        if new_amps == 0 and not success:
            # False can mean a pre-command block OR a backend error after
            # dispatch. None is explicitly unconfirmed. Neither proves a
            # physical stop, nor warrants clearing commanded amps/ownership.
            state["stop_outcome"].update(
                status="unconfirmed" if success is None else "failed",
                reason=(
                    "Stop unconfirmed; retry pending"
                    if success is None else "Stop unsuccessful; retry pending"
                ),
            )
        if success:
            state.pop("stop_outcome", None)
            applied_amps = _phase_applied_amps(params, new_amps)
            max_after_set = _coerce_positive_int(params.get("max_charge_amps"))
            if max_after_set is not None and applied_amps > 0:
                applied_amps = min(applied_amps, max_after_set)
            state["current_amps"] = applied_amps
            state["target_amps"] = applied_amps
            from .ev_ownership import update_ev_ownership_details

            updated_ownership = update_ev_ownership_details(
                hass,
                config_entry,
                vehicle_id,
                last_commanded_amps=applied_amps,
            )
            if updated_ownership is not None:
                state["ownership"] = updated_ownership
            if applied_amps > 0:
                state["external_start_detection_armed"] = False
                state["charging_started"] = True
                state.pop("last_stop_command_at", None)
            else:
                # Wait for a confirmed stopped observation before treating a
                # later positive draw as an external manual start. This avoids
                # mistaking post-stop telemetry lag for a driver override.
                state["external_start_detection_armed"] = False
                state["charging_started"] = False
                # A successful Stop settles an earlier uncertain Start: there is
                # no possible draw left to reserve. Leaving the flag set kept
                # solar headroom discovery refused, so on a zero-export site
                # the hidden surplus could never let the session start again.
                state.pop("transport_recovery_pending", None)
                state["last_stop_command_at"] = datetime.now().astimezone()
            if applied_amps != new_amps:
                state["reason"] = state["reason"].replace(
                    f"Target: {new_amps}A",
                    f"Target: {applied_amps}A",
                )

            # End session when transitioning to 0 amps (stopping charging)
            if new_amps == 0 and effective_current_amps > 0:
                try:
                    from .ev_charging_session import get_session_manager
                    session_manager = get_session_manager()
                    if session_manager:
                        reason = "insufficient_surplus"
                        if state.get("paused"):
                            reason = "battery_low"
                        await session_manager.end_session(
                            vehicle_id=vehicle_id,
                            reason=reason,
                            end_soc=await _ev_session_soc(hass, config_entry, vehicle_id, params),
                            expected_session_id=state.get("session_id"),
                        )
                        _LOGGER.debug(f"Solar surplus EV: Ended session for {vehicle_id} ({reason})")
                except Exception as e:
                    _LOGGER.debug(f"Could not end session: {e}")


def _get_home_power_settings(hass, config_entry) -> dict:
    """Return app-managed home power settings from automation storage."""
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        store = entry_data.get("automation_store")
        if store:
            stored = getattr(store, '_data', {}) or {}
            settings = stored.get("home_power_settings", {})
            if isinstance(settings, dict):
                return settings
    except Exception:
        pass
    return {}


def _phase_load_management_enabled(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
) -> bool:
    """Return whether the opt-in per-phase EV load manager is configured on."""
    if config_entry is None:
        return False
    settings = normalize_home_power_settings(
        _get_home_power_settings(hass, config_entry)
    )
    return bool(settings.get("phase_load_management_enabled"))


def _phase_load_management_applies(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    params: Mapping[str, Any],
) -> bool:
    """Return whether this is an owned command covered by phase management."""
    if not _phase_load_management_enabled(hass, config_entry):
        return False
    owner_mode = params.get("owner_mode") or params.get("_phase_owner_mode")
    if not owner_mode:
        return False
    # Manual and Boost starts opt in explicitly.  They only carry this flag once
    # they run under the dynamic controller, which is what makes their current
    # commandable; an uncontrolled manual command must still bypass the clamp
    # rather than be counted as a reservation PowerSync cannot actually honour.
    if params.get("phase_load_management_required"):
        return True
    try:
        from .ev_ownership import owner_family

        return owner_family(str(owner_mode)) != "manual"
    except Exception:
        return False


def _phase_current_state_amps(state: Any) -> tuple[float | None, str | None, float]:
    """Return a fresh current reading normalized to amps."""
    if state is None:
        return None, "entity is missing", math.inf
    raw_state = str(getattr(state, "state", "") or "").strip().lower()
    if raw_state in ("", "unknown", "unavailable", "none"):
        return None, f"state is {raw_state or 'empty'}", math.inf
    try:
        value = float(raw_state)
    except (TypeError, ValueError):
        return None, "state is not numeric", math.inf
    if not math.isfinite(value):
        return None, "state is not finite", math.inf

    attributes = getattr(state, "attributes", {}) or {}
    unit = str(attributes.get("unit_of_measurement") or "").strip().lower()
    if unit in ("a", "amp", "amps", "ampere", "amperes"):
        multiplier = 1.0
    elif unit in ("ma", "milliamp", "milliamps", "milliampere", "milliamperes"):
        multiplier = 0.001
    elif unit in ("ka", "kiloamp", "kiloamps", "kiloampere", "kiloamperes"):
        multiplier = 1000.0
    else:
        return None, f"unit {unit or 'is missing'} is not electric current", math.inf

    observed_at = (
        getattr(state, "last_reported", None)
        or getattr(state, "last_updated", None)
    )
    if observed_at is None:
        return None, "reading timestamp is missing", math.inf
    try:
        now = dt_util.utcnow()
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=now.tzinfo)
        age_seconds = max(0.0, (now - observed_at).total_seconds())
    except (AttributeError, TypeError, ValueError):
        return None, "reading timestamp is invalid", math.inf
    if age_seconds > PHASE_CURRENT_FRESHNESS_SECONDS:
        return None, f"reading is stale ({age_seconds:.0f}s)", age_seconds
    return abs(value * multiplier), None, age_seconds


def _phase_loadpoint_footprint(
    params: Mapping[str, Any],
    configured_phases: frozenset[str],
) -> frozenset[str]:
    """Return a safe phase footprint; unknown single-phase uses every phase."""
    if int(params.get("phases", 1) or 1) == 3:
        return configured_phases
    assignment = str(
        params.get("phase_assignment") or params.get("charging_phase") or ""
    ).strip().lower()
    if assignment in configured_phases:
        return frozenset((assignment,))
    return configured_phases


async def _observed_owned_charge_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Mapping[str, Any],
) -> float | None:
    """Return only a fresh, observed current attributable to one owned EV."""
    current_entity_keys = (
        "observed_charge_current_entity",
        "charger_current_entity",
        "ev_current_entity",
    )
    for key in current_entity_keys:
        entity_id = str(params.get(key) or "").strip()
        if not entity_id:
            continue
        amps, error, _age = _phase_current_state_amps(hass.states.get(entity_id))
        if error is None:
            return amps

    if params.get("charger_type", "tesla") == "tesla" and vehicle_id.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charge_current_state

        current = get_tesla_ble_charge_current_state(hass, vehicle_id[4:])
        amps, error, _age = _phase_current_state_amps(
            current
        )
        if error is None and is_current_ev_power_observation(
            getattr(current, "last_reported", None)
            or getattr(current, "last_updated", None)
        ):
            return amps

    power_entities = (
        "observed_charge_power_entity",
        "charger_power_entity",
        "ev_power_entity",
        "ev_power_sensor",
        "power_entity",
    )
    entity_id = next(
        (str(params.get(key) or "").strip() for key in power_entities if params.get(key)),
        "",
    )
    if not entity_id and params.get("charger_type", "tesla") == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID:
        try:
            entity_id = await _get_tesla_ev_entity(
                hass,
                r"sensor\..*(charger_power|charging_power|charge_power)(?:_\d+)?$",
                vehicle_id,
                warn_on_missing=False,
            ) or ""
        except Exception:
            entity_id = ""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    observed_at = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    if observed_at is None:
        return None
    now = dt_util.utcnow()
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=now.tzinfo)
    if (now - observed_at).total_seconds() > PHASE_CURRENT_FRESHNESS_SECONDS:
        return None
    power_kw, available = _power_state_kw_reading(state)
    if not available or power_kw < 0:
        return None
    try:
        voltage = max(1.0, float(params.get("voltage", 240) or 240))
        phases = 3 if int(params.get("phases", 1) or 1) == 3 else 1
    except (TypeError, ValueError):
        return None
    return max(0.0, power_kw * 1000.0 / (voltage * phases))


async def _phase_load_managed_target_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    requested_amps: int,
    params: Mapping[str, Any],
) -> int:
    """Return the final site-wide phase-safe target for one owned command."""
    settings = normalize_home_power_settings(
        _get_home_power_settings(hass, config_entry)
    )
    if not settings.get("phase_load_management_enabled"):
        return max(0, int(requested_amps))

    samples: dict[str, PhaseSample] = {}
    telemetry_error: str | None = None
    for phase in required_phases(settings):
        entity_id = settings[f"phase_current_entity_{phase}"]
        amps, error, age_seconds = _phase_current_state_amps(
            hass.states.get(entity_id)
        )
        if error:
            telemetry_error = f"{phase.upper()} {entity_id}: {error}"
            break
        samples[phase] = PhaseSample(
            phase=phase,
            amps=amps or 0.0,
            age_seconds=age_seconds,
            entity_id=entity_id,
        )

    configured_phases = frozenset(required_phases(settings))
    records: list[LoadpointRequest] = []
    active_states = _dynamic_ev_state.get(config_entry.entry_id, {})
    included_current = False
    for active_vehicle_id, state in active_states.items():
        if not state.get("active"):
            continue
        active_params = state.get("params") or {}
        if not _phase_load_management_applies(hass, config_entry, active_params):
            continue
        is_current = active_vehicle_id == vehicle_id
        target = requested_amps if is_current else int(
            state.get("target_amps", state.get("current_amps", 0)) or 0
        )
        observed_amps = await _observed_owned_charge_amps(
            hass, config_entry, active_vehicle_id, active_params
        )
        records.append(LoadpointRequest(
            loadpoint_id=active_vehicle_id,
            requested_amps=target,
            min_amps=_effective_min_charge_amps(active_params, hass),
            max_amps=_effective_max_charge_amps(active_params, hass),
            phases=_phase_loadpoint_footprint(active_params, configured_phases),
            current_amps=float(state.get("current_amps", 0) or 0),
            observed_amps=observed_amps,
            priority=int(state.get("priority", active_params.get("priority", 1)) or 1),
        ))
        included_current = included_current or is_current

    included_ids = {record.loadpoint_id for record in records}
    remembered_targets = _phase_load_management_targets.get(
        config_entry.entry_id, {}
    )
    for remembered_vehicle_id, remembered in remembered_targets.items():
        if remembered_vehicle_id in included_ids:
            continue
        remembered_params = remembered.get("params") or {}
        if not _phase_load_management_applies(
            hass, config_entry, remembered_params
        ):
            continue
        is_current = remembered_vehicle_id == vehicle_id
        remembered_amps = int(remembered.get("amps", 0) or 0)
        target = requested_amps if is_current else remembered_amps
        records.append(LoadpointRequest(
            loadpoint_id=remembered_vehicle_id,
            requested_amps=target,
            min_amps=_effective_min_charge_amps(remembered_params, hass),
            max_amps=_effective_max_charge_amps(remembered_params, hass),
            phases=_phase_loadpoint_footprint(
                remembered_params, configured_phases
            ),
            current_amps=remembered_amps,
            observed_amps=await _observed_owned_charge_amps(
                hass, config_entry, remembered_vehicle_id, remembered_params
            ),
            priority=int(remembered_params.get("priority", 1) or 1),
        ))
        included_current = included_current or is_current

    if not included_current:
        records.append(LoadpointRequest(
            loadpoint_id=vehicle_id,
            requested_amps=requested_amps,
            min_amps=_effective_min_charge_amps(dict(params), hass),
            max_amps=_effective_max_charge_amps(dict(params), hass),
            phases=_phase_loadpoint_footprint(params, configured_phases),
            current_amps=float(params.get("current_charge_amps", 0) or 0),
            observed_amps=await _observed_owned_charge_amps(
                hass, config_entry, vehicle_id, params
            ),
            priority=int(params.get("priority", 1) or 1),
        ))

    try:
        breaker_amps = float(settings.get("max_grid_import_amps") or 0)
        margin_amps = float(settings.get("phase_current_safety_margin_amps") or 0)
    except (TypeError, ValueError):
        breaker_amps = 0.0
        margin_amps = 0.0
        telemetry_error = telemetry_error or "breaker settings are invalid"
    if breaker_amps <= 0 or margin_amps < 0 or margin_amps >= breaker_amps:
        telemetry_error = telemetry_error or "breaker settings are invalid"

    allocation = allocate_phase_currents(
        samples=samples,
        breaker_amps=breaker_amps,
        safety_margin_amps=margin_amps,
        loadpoints=records,
        telemetry_reason=telemetry_error,
    )
    applied_amps = allocation.allocations.get(vehicle_id, 0)
    status = {
        "enabled": True,
        "available": allocation.telemetry_valid,
        "reason": allocation.reasons.get(vehicle_id),
        "telemetry_reason": allocation.telemetry_reason,
        "phase_readings_amps": allocation.phase_readings_amps,
        "phase_budgets_amps": allocation.phase_budgets_amps,
        "limiting_phase": allocation.limiting_phase,
        "requested_amps": max(0, int(requested_amps)),
        "allocated_amps": applied_amps,
        "freshness_seconds": PHASE_CURRENT_FRESHNESS_SECONDS,
    }
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if isinstance(entry_data, dict):
        entry_data["phase_load_management_status"] = status

    # Mirror the same decision onto every managed loadpoint so the normalized
    # endpoint can report per-loadpoint allocation without re-deriving it.
    for allocated_vehicle_id, allocated_amps in allocation.allocations.items():
        loadpoint_state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(
            allocated_vehicle_id
        )
        if not isinstance(loadpoint_state, dict):
            continue
        loadpoint_status = dict(status)
        loadpoint_status["reason"] = allocation.reasons.get(allocated_vehicle_id)
        loadpoint_status["allocated_amps"] = allocated_amps
        if allocated_vehicle_id != vehicle_id:
            loadpoint_status.pop("requested_amps", None)
        loadpoint_state["load_management"] = loadpoint_status

    if telemetry_error:
        _LOGGER.warning(
            "EV phase load management fail-closed for %s: %s",
            vehicle_id,
            telemetry_error,
        )
    elif applied_amps < max(0, int(requested_amps)):
        _LOGGER.info(
            "EV phase load management limited %s from %dA to %dA (%s)",
            vehicle_id,
            requested_amps,
            applied_amps,
            allocation.limiting_phase or "phase budget",
        )
    return applied_amps


def _phase_applied_amps(
    params: Mapping[str, Any], requested_amps: int, *, native_rate_accepted: bool = True
) -> int:
    """Return the rate after phase and provider limits for this request."""
    applied_amps = params.get("_tesla_native_submitted_amps") if native_rate_accepted else None
    if applied_amps is None:
        # A BLE write the car clamped: keep the rate it actually applied.
        applied_amps = params.get("_tesla_ble_applied_amps")
    if applied_amps is None:
        applied_amps = params.get(
            "_tesla_entity_range_fallback_amps",
            params.get("_phase_load_management_applied_amps", requested_amps),
        )
    try:
        return max(0, int(applied_amps))
    except (TypeError, ValueError):
        return max(0, int(requested_amps))


def _get_home_power_max_charge_amps(hass, config_entry) -> Optional[int]:
    """Return configured per-phase max charger speed from Home Power settings."""
    settings = _get_home_power_settings(hass, config_entry)
    if not settings.get("max_charge_speed_enabled"):
        return None
    return _coerce_positive_int(settings.get("max_amps_per_phase"))


def _get_home_power_max_grid_import_kw(hass, config_entry) -> Optional[float]:
    """Return configured site grid import capacity from Home Power settings."""
    settings = _get_home_power_settings(hass, config_entry)
    max_grid_import_amps = _coerce_positive_int(settings.get("max_grid_import_amps"))
    if max_grid_import_amps is None:
        return None

    phases = 3 if settings.get("phase_type") == "three" else 1
    voltage = _coerce_positive_int(settings.get("default_voltage"), 240) or 240
    return round((max_grid_import_amps * voltage * phases) / 1000.0, 3)


def _extract_tesla_site_max_meter_power_kw(data: Any) -> Optional[float]:
    """Return Tesla's max site import limit from site_info/config payloads."""
    if not isinstance(data, dict):
        return None

    for key in (
        "max_site_meter_power_ac",
        "max_site_meter_power",
        "maxSiteMeterPowerAc",
        "MaxSiteMeterPowerAc",
    ):
        value_kw = _coerce_positive_float(data.get(key))
        if value_kw is not None:
            # Tesla cloud site_info normally reports kW here; local config
            # variants may report watts, so normalize large values.
            return round(value_kw / 1000.0 if value_kw > 1000 else value_kw, 3)

    for nested_key in ("site_info", "components", "config"):
        nested_value = _extract_tesla_site_max_meter_power_kw(data.get(nested_key))
        if nested_value is not None:
            return nested_value

    return None


def _get_cached_tesla_max_site_meter_power_kw(hass, config_entry) -> Optional[float]:
    """Return Tesla's cached max site import limit when available."""
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    except Exception:
        return None

    for coord_key in ("tesla_coordinator", "coordinator"):
        coordinator = entry_data.get(coord_key)
        site_info = getattr(coordinator, "_site_info_cache", None) if coordinator else None
        value_kw = _extract_tesla_site_max_meter_power_kw(site_info)
        if value_kw is not None:
            return value_kw

    local_runtime = entry_data.get("powerwall_local") or {}
    local_coordinator = local_runtime.get("coordinator")
    local_snapshot = getattr(local_coordinator, "data", None) if local_coordinator else None
    raw_snapshot = getattr(local_snapshot, "raw", None) if local_snapshot else None
    value_kw = _extract_tesla_site_max_meter_power_kw(raw_snapshot)
    if value_kw is not None:
        return value_kw

    return _extract_tesla_site_max_meter_power_kw(entry_data.get("site_info"))


async def _get_tesla_max_site_meter_power_kw(hass, config_entry) -> Optional[float]:
    """Return Tesla's max site import limit, preferring cached data."""
    cached = _get_cached_tesla_max_site_meter_power_kw(hass, config_entry)
    if cached is not None:
        return cached

    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    except Exception:
        return None

    for coord_key in ("tesla_coordinator", "coordinator"):
        coordinator = entry_data.get(coord_key)
        if not coordinator or not hasattr(coordinator, "async_get_site_info"):
            continue
        try:
            site_info = await coordinator.async_get_site_info()
        except Exception as err:
            _LOGGER.debug("Could not fetch Tesla site_info for max site import: %s", err)
            continue
        value_kw = _extract_tesla_site_max_meter_power_kw(site_info)
        if value_kw is not None:
            return value_kw

    token_getter = entry_data.get("token_getter")
    site_id = entry_data.get("site_id")
    if not token_getter or not site_id:
        return None

    try:
        current_token, current_provider = token_getter()
        if not current_token:
            return None

        import aiohttp

        if current_provider == "teslemetry":
            url = f"https://api.teslemetry.com/api/energy_sites/{site_id}/site_info"
        else:
            url = f"https://fleet-api.prd.na.vn.cloud.tesla.com/api/1/energy_sites/{site_id}/site_info"

        headers = {"Authorization": f"Bearer {current_token}"}
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status != 200:
                    _LOGGER.debug("Failed to get Tesla site_info for max site import: %s", response.status)
                    return None
                data = await response.json()
                return _extract_tesla_site_max_meter_power_kw(data.get("response", {}))
    except Exception as err:
        _LOGGER.debug("Error getting Tesla max site import from site_info: %s", err)

    return None


async def _resolve_max_grid_import_kw(
    hass,
    config_entry,
    params: Optional[dict] = None,
) -> Optional[float]:
    """Resolve site import capacity without bypassing a lower safety limit."""
    if params is None:
        params = {}
    explicit = _coerce_positive_float(params.get("max_grid_import_kw"))
    tesla_limit = await _get_tesla_max_site_meter_power_kw(hass, config_entry)
    # Keep the provider ceiling when a later read is temporarily unavailable.
    if tesla_limit is not None:
        params["_last_tesla_site_import_kw"] = tesla_limit
    else:
        tesla_limit = params.get("_last_tesla_site_import_kw")

    runtime = getattr(hass, "data", {}).get("power_sync", {}).get(
        getattr(config_entry, "entry_id", None), {}
    )
    optimizer = runtime.get("optimization_coordinator")
    optimizer_limit_w = _coerce_positive_float(
        getattr(getattr(optimizer, "_config", None), "max_grid_import_w", None)
    )
    optimizer_limit = optimizer_limit_w / 1000 if optimizer_limit_w is not None else None
    home_power_limit = _get_home_power_max_grid_import_kw(hass, config_entry)

    # An explicit session target is another ceiling, not permission to exceed
    # the site's configured capacity (including when a planner pre-resolves it).
    limits = [
        limit for limit in (explicit, optimizer_limit, tesla_limit, home_power_limit)
        if limit is not None
    ]
    if recorded := runtime.get("native_site_limits_state"):
        from ..powerwall_local.native_site_limits import recorded_limits_w, identity_for_entry
        imported, _ = recorded_limits_w(recorded, identity_for_entry(config_entry))
        if imported is not None:
            limits.append(imported / 1000)
    return min(limits) if limits else None


def _resolve_dynamic_max_charge_amps(
    hass,
    config_entry,
    params: dict,
    default: int = 32,
) -> tuple[int, str]:
    """Resolve dynamic EV max amps, giving Home Power max-speed priority."""
    home_max = _get_home_power_max_charge_amps(hass, config_entry)
    if home_max is not None:
        return home_max, "home_power"

    source = params.get("max_charge_amps_source")
    configured = _coerce_positive_int(params.get("max_charge_amps"), default)
    if source:
        return configured or default, str(source)
    if "max_charge_amps" in params:
        return configured or default, "params"
    return default, "default"


def _tesla_connection_observation_timestamp(state: Any) -> Optional[float]:
    """Return a comparable HA observation timestamp when one is available."""
    observed_at = getattr(state, "last_updated", None) or getattr(
        state,
        "last_changed",
        None,
    )
    if observed_at is None:
        return None
    try:
        return float(observed_at.timestamp())
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _reconcile_tesla_connection_observations(
    observations: list[tuple[bool, Optional[float]]],
) -> tuple[Optional[bool], Optional[float]]:
    """Resolve plug-state conflicts only when one observation is clearly newer."""
    if not observations:
        return None, None

    values = {value for value, _observed_at in observations}
    timestamps = [
        observed_at
        for _value, observed_at in observations
        if observed_at is not None
    ]
    newest_timestamp = max(timestamps) if timestamps else None
    if len(values) == 1:
        return observations[0][0], newest_timestamp

    # Missing timestamps or near-simultaneous disagreement must remain
    # fail-closed. A clearly older provider state may be ignored during Tesla
    # integration plug/unplug propagation, which is not atomic across sources.
    if len(timestamps) != len(observations):
        return None, newest_timestamp
    newest_by_value = {
        value: max(
            observed_at
            for observed_value, observed_at in observations
            if observed_value == value and observed_at is not None
        )
        for value in values
    }
    newest_value = max(newest_by_value, key=newest_by_value.get)
    oldest_value = min(newest_by_value, key=newest_by_value.get)
    if (
        newest_by_value[newest_value] - newest_by_value[oldest_value]
        < TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
    ):
        return None, newest_timestamp
    return newest_value, newest_by_value[newest_value]


def _tesla_source_connection_observation(
    hass: HomeAssistant,
    entity_ids: list[str],
) -> tuple[Optional[bool], Optional[float]]:
    """Return a Tesla plug state and source timestamp for one integration."""
    observations: list[tuple[bool, Optional[float]]] = []
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", None):
            continue
        entity_id_lower = entity_id.lower()
        state_value = str(state.state).strip().lower()
        if entity_id.startswith("binary_sensor.") and (
            "charge_cable" in entity_id_lower
            or "charge_flap" in entity_id_lower
        ):
            if state_value in ("on", "off"):
                observations.append(
                    (
                        state_value == "on",
                        _tesla_connection_observation_timestamp(state),
                    )
                )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"[._](?:charging|charging_state|charge_state)(?:_\d+)?$",
            entity_id_lower,
        ):
            if state_value in ("charging", "complete", "stopped", "full_charge"):
                observations.append(
                    (True, _tesla_connection_observation_timestamp(state))
                )
            elif state_value in ("disconnected", "not_connected"):
                observations.append(
                    (False, _tesla_connection_observation_timestamp(state))
                )

    return _reconcile_tesla_connection_observations(observations)


def _tesla_source_connection_state(
    hass: HomeAssistant,
    entity_ids: list[str],
) -> Optional[bool]:
    """Return a definitive Tesla plug state for one telemetry source."""
    connection_state, _observed_at = _tesla_source_connection_observation(
        hass,
        entity_ids,
    )
    return connection_state


def _tesla_source_capability(
    hass: HomeAssistant,
    entity_ids: list[str],
) -> dict[str, Any]:
    """Read current, voltage, and phase capability from one Tesla source.

    Home Assistant can name a vehicle's entities without a device prefix
    (``number.charge_current``), so a field may follow the domain dot directly.
    """
    caps: list[int] = []
    voltages: list[int] = []
    phases: list[int] = []
    measured_current: Optional[float] = None
    measured_power_kw: Optional[float] = None
    capability_observed_at: Optional[float] = None
    measured_current_observed_at: Optional[float] = None
    measured_power_observed_at: Optional[float] = None

    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", None):
            continue
        entity_id_lower = entity_id.lower()
        if entity_id.startswith("number.") and re.search(
            r"[._](?:charging_amps|charge_current)(?:_\d+)?$",
            entity_id_lower,
        ):
            cap = _coerce_positive_int(state.attributes.get("max"))
            if cap is not None:
                caps.append(cap)
                observed_at = _tesla_connection_observation_timestamp(state)
                if observed_at is not None:
                    capability_observed_at = max(
                        capability_observed_at or observed_at,
                        observed_at,
                    )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"[._]charge_current_request_max(?:_\d+)?$",
            entity_id_lower,
        ):
            cap = _coerce_positive_int(state.state)
            if cap is not None:
                caps.append(cap)
                observed_at = _tesla_connection_observation_timestamp(state)
                if observed_at is not None:
                    capability_observed_at = max(
                        capability_observed_at or observed_at,
                        observed_at,
                    )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"[._](?:charger_voltage|charge_voltage)(?:_\d+)?$",
            entity_id_lower,
        ):
            voltage = _coerce_positive_int(state.state)
            if voltage is not None and 100 <= voltage <= 500:
                voltages.append(voltage)
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"[._](?:charger_phases|charge_phases)(?:_\d+)?$",
            entity_id_lower,
        ):
            phase_count = _coerce_positive_int(state.state)
            if phase_count in (1, 3):
                phases.append(phase_count)
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"[._](?:charger_current|charge_current)(?:_\d+)?$",
            entity_id_lower,
        ):
            measured_current = _coerce_positive_float(state.state)
            observed_at = _tesla_connection_observation_timestamp(state)
            if measured_current is not None and observed_at is not None:
                measured_current_observed_at = max(
                    measured_current_observed_at or observed_at,
                    observed_at,
                )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"[._](?:charger_power|charge_power|charging_power)(?:_\d+)?$",
            entity_id_lower,
        ):
            measured_power_kw = _coerce_positive_float(state.state)
            unit = str(state.attributes.get("unit_of_measurement") or "").lower()
            if measured_power_kw is not None and unit in ("w", "watts"):
                measured_power_kw /= 1000.0
            observed_at = _tesla_connection_observation_timestamp(state)
            if measured_power_kw is not None and observed_at is not None:
                measured_power_observed_at = max(
                    measured_power_observed_at or observed_at,
                    observed_at,
                )

    if not phases and measured_current and measured_power_kw and voltages:
        inferred = measured_power_kw * 1000.0 / (measured_current * voltages[0])
        if 0.6 <= inferred <= 1.4:
            phases.append(1)
        elif 2.2 <= inferred <= 3.8:
            phases.append(3)

    result = {
        "max_amps": min(caps) if caps else None,
        "voltage": min(voltages) if voltages else None,
        "phases": phases[0] if phases and len(set(phases)) == 1 else None,
        "capability_observed_at": capability_observed_at,
    }
    if measured_current is not None:
        result["measured_current"] = measured_current
        if measured_current_observed_at is not None:
            result["measured_current_observed_at"] = (
                measured_current_observed_at
            )
    if measured_power_kw is not None:
        result["measured_power_kw"] = measured_power_kw
        if measured_power_observed_at is not None:
            result["measured_power_observed_at"] = measured_power_observed_at
    return result


def _tesla_wall_connector_serial(device: Any) -> Optional[str]:
    """Return a normalized Wall Connector serial from an HA device."""
    serial = str(getattr(device, "serial_number", "") or "").strip().upper()
    return serial or None


def _tesla_wall_connector_identities_by_serial(
    sensor_states: Iterable[Any], entity_registry: Any, device_registry: Any
) -> tuple[dict[str, dict[str, datetime | None]], dict[str, list[str]]]:
    identified_vins: dict[str, dict[str, datetime | None]] = {}
    identity_entities: dict[str, list[str]] = {}
    for state in sensor_states:
        entity_id = str(getattr(state, "entity_id", "") or "").lower()
        if "wall_connector" not in entity_id or "vehicle" not in entity_id:
            continue
        registered = entity_registry.entities.get(state.entity_id)
        if (
            getattr(registered, "platform", None) not in TESLA_EV_INTEGRATIONS
            or getattr(registered, "disabled_by", None)
        ):
            continue
        device = device_registry.async_get(getattr(registered, "device_id", None))
        serial = _tesla_wall_connector_serial(device)
        if not serial:
            continue
        identity_entities.setdefault(serial, []).append(state.entity_id)
        candidate = str(getattr(state, "state", "") or "").strip().upper()
        if _is_explicit_tesla_vin(candidate):
            vins = identified_vins.setdefault(serial, {})
            changed_at = getattr(state, "last_changed", None)
            previous = vins.setdefault(candidate, None)
            if isinstance(changed_at, datetime) and (previous is None or changed_at > previous):
                vins[candidate] = changed_at
    return identified_vins, identity_entities


_WALL_CONNECTOR_RECENT_UNPLUG_AGE = timedelta(minutes=3)


@dataclass
class _TeslaWallConnectorSession:
    serial: str
    binding: tuple[str, str | None, str | None, str | None]
    connected_since: datetime
    unplugged_since: datetime | None = None
    unsubscribe: Callable[[], None] | None = None


def _forget_wall_connector_session(sessions: dict[str, _TeslaWallConnectorSession], vin: str) -> None:
    session = sessions.pop(vin, None)
    if session and session.unsubscribe:
        session.unsubscribe()


def _observe_wall_connector_session(
    hass: HomeAssistant,
    sessions: dict[str, _TeslaWallConnectorSession],
    vin: str,
    session: _TeslaWallConnectorSession,
    identity_entities: Iterable[str],
) -> None:
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_track_state_change_event

    @callback
    def session_state_changed(event):
        if sessions.get(vin) is not session:
            return
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if event.data["entity_id"] != session.binding[0]:
            candidate = str(new_state.state).strip().upper() if new_state is not None else ""
            if _is_explicit_tesla_vin(candidate) and candidate != vin:
                _forget_wall_connector_session(sessions, vin)
            return
        if (
            new_state and old_state and new_state.state == old_state.state
            and new_state.last_changed == old_state.last_changed
        ):
            return
        if (
            old_state and old_state.state == "on" and old_state.last_changed == session.connected_since
            and new_state and new_state.state == "off"
            and new_state.last_changed > session.connected_since
        ):
            session.unplugged_since = new_state.last_changed
        else:
            _forget_wall_connector_session(sessions, vin)

    session.unsubscribe = async_track_state_change_event(
        hass, (session.binding[0], *identity_entities), session_state_changed,
    )
    sessions[vin] = session


def _fresh_wall_connector_unplugged_at(
    hass: HomeAssistant, entry: ConfigEntry | None, vehicle_id: Any,
) -> datetime | None:
    """Return unplug proof only for an unambiguous VIN and physical connector."""
    if not _is_explicit_tesla_vin(vehicle_id):
        return None
    try:
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        sensor_states = hass.states.async_all("sensor")
        binary_states = hass.states.async_all("binary_sensor")
        identified_vins, identity_entities = _tesla_wall_connector_identities_by_serial(
            sensor_states, entity_registry, device_registry
        )
    except (AttributeError, TypeError):
        return None

    vin = str(vehicle_id).upper()
    matches = [serial for serial, vins in identified_vins.items() if vin in vins]
    runtime = hass.data.get(DOMAIN, {}).get(getattr(entry, "entry_id", None))
    session_key = "_tesla_wall_connector_recent_sessions"
    recent_sessions = runtime.get(session_key, {}) if runtime is not None else {}
    session = recent_sessions.get(vin)
    if (
        session and session.unplugged_since is not None
        and not is_current_ev_power_observation(
            session.unplugged_since, max_age=_WALL_CONNECTOR_RECENT_UNPLUG_AGE
        )
    ):
        _forget_wall_connector_session(recent_sessions, vin)
        session = None
    if len(matches) > 1 or (matches and len(identified_vins[matches[0]]) != 1):
        _forget_wall_connector_session(recent_sessions, vin)
        return None
    if matches and session and matches[0] != session.serial:
        _forget_wall_connector_session(recent_sessions, vin)
        session = None
    serial = session.serial if session else None
    if matches:
        serial = matches[0]
    if not serial:
        return None
    if not matches and identified_vins.get(serial):
        _forget_wall_connector_session(recent_sessions, vin)
        return None

    native_states = []
    for state in binary_states:
        if "wall_connector" not in state.entity_id or "vehicle_connected" not in state.entity_id:
            continue
        registered = entity_registry.entities.get(state.entity_id)
        if (
            getattr(registered, "platform", None) != "tesla_wall_connector"
            or getattr(registered, "disabled_by", None)
        ):
            continue
        device_id = getattr(registered, "device_id", None)
        device = device_registry.async_get(device_id)
        if _tesla_wall_connector_serial(device) != serial:
            continue
        native_states.append((state, (
            state.entity_id, device_id, getattr(registered, "config_entry_id", None),
            getattr(registered, "unique_id", None),
        )))

    if len(native_states) != 1:
        _forget_wall_connector_session(recent_sessions, vin)
        return None
    state, binding = native_states[0]
    if session and binding != session.binding:
        _forget_wall_connector_session(recent_sessions, vin)
        session = None
    changed_at = getattr(state, "last_changed", None)
    if state.state == "on":
        if session and changed_at != session.connected_since:
            _forget_wall_connector_session(recent_sessions, vin)
            session = None
        vin_acquired_at = identified_vins.get(serial, {}).get(vin)
        if (
            not session and runtime is not None and hasattr(entry, "async_on_unload")
            and isinstance(changed_at, datetime) and vin_acquired_at is not None
            and changed_at <= vin_acquired_at <= datetime.now(dt_timezone.utc)
        ):
            # Keep only a VIN acquired during this observed local plug episode.
            # Native binary sensors may stay available without republishing ON.
            if session_key not in runtime:
                runtime[session_key] = recent_sessions

                def clear_sessions():
                    for previous_vin in tuple(recent_sessions):
                        _forget_wall_connector_session(recent_sessions, previous_vin)

                entry.async_on_unload(clear_sessions)
            _observe_wall_connector_session(
                hass, recent_sessions, vin,
                _TeslaWallConnectorSession(serial, binding, changed_at),
                identity_entities[serial],
            )
        return None
    if state.state != "off":
        return None
    connector_reported_at = (
        getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    )
    observed_unplug = (
        session and session.unplugged_since is not None and changed_at == session.unplugged_since
        and is_current_ev_power_observation(
            connector_reported_at, max_age=_WALL_CONNECTOR_RECENT_UNPLUG_AGE
        )
    )
    if not observed_unplug and not (matches and is_current_ev_power_observation(connector_reported_at)):
        return None
    disconnected_since = (
        changed_at if isinstance(changed_at, datetime) and changed_at <= connector_reported_at
        else connector_reported_at
    )

    # The provider can retain the last VIN after this connector is unplugged.
    # A fresh vehicle reading following a later cable-on transition may come
    # from another EVSE. Repeated local off polls do not move the unplug event.
    for state in binary_states:
        if "charge_cable" not in state.entity_id or state.state != "on":
            continue
        changed_at = getattr(state, "last_changed", None)
        reported_at = (
            getattr(state, "last_reported", None)
            or getattr(state, "last_updated", None)
            or changed_at
        )
        if (
            not is_current_ev_power_observation(reported_at)
            or not isinstance(changed_at, datetime)
            or changed_at <= disconnected_since
            or changed_at > reported_at
        ):
            continue
        registered = entity_registry.entities.get(state.entity_id)
        if getattr(registered, "platform", None) not in TESLA_EV_INTEGRATIONS:
            continue
        device = device_registry.async_get(getattr(registered, "device_id", None))
        if any(
            len(identifier) >= 2
            and identifier[0] in TESLA_EV_INTEGRATIONS
            and str(identifier[1]).upper() == vin
            for identifier in (getattr(device, "identifiers", ()) or ())
        ):
            _forget_wall_connector_session(recent_sessions, vin)
            return None
    return connector_reported_at


def _exact_tesla_wall_connector_vehicle_associations(
    hass: HomeAssistant,
    entity_registry: Any,
    device_registry: Any,
) -> dict[str, dict[str, Any]]:
    """Return exact VIN-to-connected-Wall-Connector associations.

    Fleet/Teslemetry and the local Wall Connector integration create separate
    HA devices, but expose the same connector serial. Correlating on that
    physical identifier keeps multiple Wall Connectors independent while
    rejecting conflicting VIN observations for any individual connector.
    """
    try:
        sensor_states = hass.states.async_all("sensor")
        binary_states = hass.states.async_all("binary_sensor")
    except (AttributeError, TypeError):
        return {}

    connected_serials: dict[str, Optional[float]] = {}
    for state in binary_states:
        entity_id = str(getattr(state, "entity_id", "") or "").lower()
        if (
            "wall_connector" not in entity_id
            or "vehicle_connected" not in entity_id
            or str(getattr(state, "state", "") or "").strip().lower() != "on"
        ):
            continue
        registered = entity_registry.entities.get(state.entity_id)
        device = (
            device_registry.async_get(getattr(registered, "device_id", None))
            if registered is not None
            else None
        )
        identifiers = getattr(device, "identifiers", ()) or ()
        if not any(
            len(identifier) >= 1 and identifier[0] == "tesla_wall_connector"
            for identifier in identifiers
        ):
            continue
        serial = _tesla_wall_connector_serial(device)
        if serial:
            # ``last_updated`` can move when unrelated Wall Connector
            # attributes refresh.  The once-per-plug episode identifier must
            # be anchored to the connected boolean's actual state transition.
            changed_at = getattr(state, "last_changed", None)
            try:
                observed_at = (
                    float(changed_at.timestamp())
                    if changed_at is not None
                    else None
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                observed_at = None
            previous = connected_serials.get(serial)
            if previous is None or (
                observed_at is not None and observed_at > previous
            ):
                connected_serials[serial] = observed_at
    if not connected_serials:
        return {}

    identified_vins_by_serial, _ = _tesla_wall_connector_identities_by_serial(
        sensor_states, entity_registry, device_registry
    )

    serial_by_vin: dict[str, set[str]] = {}
    for serial, identified_vins in identified_vins_by_serial.items():
        if serial not in connected_serials or len(identified_vins) != 1:
            continue
        vin = next(iter(identified_vins))
        serial_by_vin.setdefault(vin, set()).add(serial)
    associations = {}
    for vin, serials in serial_by_vin.items():
        if len(serials) == 1:
            serial = next(iter(serials))
            associations[vin] = {
                "serial": serial,
                "connected_observed_at": connected_serials[serial],
                "vehicle_identified_at": identified_vins_by_serial[serial][vin],
            }
    return associations


def _exact_tesla_wall_connector_vehicle_vins(
    hass: HomeAssistant,
    entity_registry: Any,
    device_registry: Any,
) -> set[str]:
    """Return VINs uniquely paired to their own connected Wall Connector."""
    return set(
        _exact_tesla_wall_connector_vehicle_associations(
            hass,
            entity_registry,
            device_registry,
        )
    )


def _exact_wall_connector_confirms_standby(
    hass: HomeAssistant,
    entry: ConfigEntry,
    vin: str | None,
    params: dict,
    one_amp_kw: float,
) -> bool:
    """Use native electrical samples to verify an open contactor is still current."""
    if not _is_explicit_tesla_vin(vin):
        return False
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    association = _exact_tesla_wall_connector_vehicle_associations(
        hass, entity_registry, device_registry,
    ).get(vin.upper())
    if not association:
        return False
    connected_at = association["connected_observed_at"]
    identified_at = association["vehicle_identified_at"]
    if connected_at is None or identified_at is None or identified_at.timestamp() < connected_at:
        return False

    native_entities = [
        entity for entity in entity_registry.entities.values()
        if getattr(entity, "platform", None) == "tesla_wall_connector"
        and getattr(entity, "disabled_by", None) is None
        and _tesla_wall_connector_serial(device_registry.async_get(entity.device_id)) == association["serial"]
    ]

    def read_sensor(domain: str, key: str, suffix: str):
        matches = [
            entity for entity in native_entities
            if entity.entity_id.startswith(f"{domain}.")
            and (getattr(entity, "translation_key", None) == key
                 or re.search(rf"_{suffix}(?:_\d+)?$", entity.entity_id))
        ]
        if len(matches) != 1:
            return None, None
        return matches[0].device_id, hass.states.get(matches[0].entity_id)

    contactor_device, contactor = read_sensor("binary_sensor", "contactor_closed", "contactor_closed")
    edge = getattr(contactor, "last_changed", None)
    if contactor is None or contactor.state != "off" or not isinstance(edge, datetime):
        return False
    # Binary state may only publish on transitions. Require current meter
    # samples from the very same physical device, after that edge and plug.
    proof_after = max(connected_at, identified_at.timestamp(), edge.timestamp())
    watts_device, watts = read_sensor("sensor", "total_power_w", "total_power")
    amps_device, amps = read_sensor("sensor", "vehicle_current_a", "vehicle_current")
    if watts_device != contactor_device or amps_device != contactor_device:
        return False
    sample_times = []
    for sample in (watts, amps):
        reported_at = getattr(sample, "last_reported", None) or getattr(sample, "last_updated", None)
        if (
            not is_current_ev_power_observation(reported_at)
            or reported_at.timestamp() < proof_after
            or str(sample.state).lstrip().startswith("-")
        ):
            return False
        sample_times.append(reported_at.timestamp())
    power_kw, available = _power_state_kw_reading(watts)
    current, _, _ = _phase_current_state_amps(amps)
    if not available or power_kw >= one_amp_kw or current is None or current >= 1.0:
        return False

    # Another exact Tesla provider can have observed a charging transition
    # after the Wall Connector sample or while its fields were updating.
    oldest_sample = min(sample_times)
    for entity_id in _tesla_start_confirmation_entity_ids(hass, entry, vin, params):
        if not re.search(r"^sensor\..*_(?:charging|charging_state|charge_state)(?:_\d+)?$", entity_id):
            continue
        state = hass.states.get(entity_id)
        changed_at = getattr(state, "last_changed", None)
        if (
            state is not None and str(state.state).strip().lower() == "charging"
            and isinstance(changed_at, datetime) and changed_at.timestamp() >= oldest_sample
        ):
            return False
    return True


async def _resolve_tesla_active_charger_capability(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: Optional[str],
    *,
    configured_max_amps: Optional[int] = None,
    configured_voltage: int = 240,
    configured_phases: int = 1,
) -> dict[str, Any]:
    """Resolve the charger currently attached to one VIN without guessing.

    Tesla's VIN-scoped charge-current entity exposes the live EVSE pilot limit.
    An explicitly paired BLE bridge is the only anonymous source accepted. If
    connected Wall Connector sensors uniquely identify this vehicle, use the
    VIN-scoped capability instead of a paired bridge that can retain the prior
    EVSE's pilot after a charger swap. Unknown or conflicting associations keep
    the conservative path.
    """
    site_max = _get_home_power_max_charge_amps(hass, config_entry)
    fallback_max = TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    if site_max is not None:
        fallback_max = min(fallback_max, site_max)
    result = {
        "association_known": False,
        "capability_known": False,
        "max_charge_amps": fallback_max,
        "max_charge_amps_source": "safe_unknown_charger",
        "voltage": configured_voltage if configured_voltage > 0 else 240,
        "phases": configured_phases if configured_phases in (1, 3) else 1,
    }
    if not (
        vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
    ):
        return result

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    source_entity_ids: list[tuple[list[str], str]] = []
    normalized_vin = vehicle_vin.upper()
    for device in iter_device_entries(device_registry):
        matches_vin = any(
            len(identifier) >= 2
            and identifier[0] in TESLA_EV_INTEGRATIONS
            and str(identifier[1]).upper() == normalized_vin
            for identifier in device.identifiers
        )
        if not matches_vin:
            continue
        source_entity_ids.append(([
            entity.entity_id
            for entity in entity_registry.entities.values()
            if entity.device_id == device.id
        ], "vin"))

    paired_prefix = _resolve_ble_prefix_for_vehicle(
        hass,
        config_entry,
        vehicle_vin,
    )
    if paired_prefix:
        source_entity_ids.append(([
            f"binary_sensor.{paired_prefix}_charge_flap",
            f"sensor.{paired_prefix}_charging_state",
            f"number.{paired_prefix}_charging_amps",
            f"sensor.{paired_prefix}_charge_current_request_max",
            f"sensor.{paired_prefix}_charge_voltage",
            f"sensor.{paired_prefix}_charger_voltage",
            f"sensor.{paired_prefix}_charger_phases",
            f"sensor.{paired_prefix}_charge_current",
            f"sensor.{paired_prefix}_charge_power",
            f"sensor.{paired_prefix}_charger_power",
        ], "paired_ble"))

    wall_connector_associations = (
        _exact_tesla_wall_connector_vehicle_associations(
            hass, entity_registry, device_registry
        )
    )
    wall_connector_association = wall_connector_associations.get(normalized_vin)
    exact_wall_connector_vehicle = wall_connector_association is not None

    connection_observations: list[
        tuple[bool, Optional[float], dict[str, Any], str]
    ] = []
    for entity_ids, source_kind in source_entity_ids:
        connection_state, observed_at = _tesla_source_connection_observation(
            hass,
            entity_ids,
        )
        if connection_state is None:
            continue
        connection_observations.append(
            (
                connection_state,
                observed_at,
                _tesla_source_capability(hass, entity_ids),
                source_kind,
            )
        )

    connection_state, _observed_at = _reconcile_tesla_connection_observations(
        [
            (source_state, source_observed_at)
            for source_state, source_observed_at, _capability, _source_kind
            in connection_observations
        ]
    )
    if connection_state is None:
        if connection_observations:
            result["max_charge_amps_source"] = "safe_ambiguous_charger"
        return result
    if connection_state is False:
        result["max_charge_amps_source"] = "safe_unplugged"
        return result

    ignored_paired_ble_capability = exact_wall_connector_vehicle and any(
        source_state is True
        and source_kind == "paired_ble"
        and capability.get("max_amps") is not None
        for source_state, _source_observed_at, capability, source_kind
        in connection_observations
    )
    plugged_capabilities = [
        capability
        for source_state, _source_observed_at, capability, source_kind
        in connection_observations
        if source_state is True
        and not (
            exact_wall_connector_vehicle and source_kind == "paired_ble"
        )
    ]
    result["association_known"] = True
    live_caps = [
        capability["max_amps"]
        for capability in plugged_capabilities
        if capability.get("max_amps") is not None
    ]
    if not live_caps:
        result["max_charge_amps_source"] = "safe_unavailable_charger_capability"
        return result

    raw_effective_max = min(live_caps)
    physically_proven_max = None
    if wall_connector_association is not None:
        connected_observed_at = wall_connector_association.get(
            "connected_observed_at"
        )
        for capability in plugged_capabilities:
            measured_current = capability.get("measured_current")
            measured_power_kw = capability.get("measured_power_kw")
            current_observed_at = capability.get(
                "measured_current_observed_at"
            )
            power_observed_at = capability.get("measured_power_observed_at")
            voltage = capability.get("voltage")
            phases = capability.get("phases")
            if not all(
                value is not None
                for value in (
                    measured_current,
                    measured_power_kw,
                    current_observed_at,
                    power_observed_at,
                    voltage,
                    phases,
                    connected_observed_at,
                )
            ):
                continue
            expected_power_kw = (
                float(measured_current) * float(voltage) * int(phases) / 1000.0
            )
            if (
                float(current_observed_at) < float(connected_observed_at)
                or float(power_observed_at) < float(connected_observed_at)
                or abs(float(current_observed_at) - float(power_observed_at))
                > TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
                or float(measured_current) <= raw_effective_max
                or expected_power_kw <= 0
                or not 0.65
                <= float(measured_power_kw) / expected_power_kw
                <= 1.35
            ):
                continue
            proven = max(1, int(float(measured_current)))
            physically_proven_max = max(physically_proven_max or 0, proven)

    if physically_proven_max is not None:
        raw_effective_max = physically_proven_max
    effective_max = raw_effective_max
    if physically_proven_max is not None:
        source = "active_wall_connector_measured"
    else:
        source = (
            "active_wall_connector_vehicle"
            if ignored_paired_ble_capability
            else "active_charger"
        )
    configured_max = _coerce_positive_int(configured_max_amps)
    if configured_max is not None and configured_max < effective_max:
        effective_max = configured_max
        source += "_and_configured_limit"
    if site_max is not None and site_max < effective_max:
        effective_max = site_max
        source += "_and_site_limit"
    result.update({
        "capability_known": True,
        "max_charge_amps": effective_max,
        "max_charge_amps_source": source,
    })
    if ignored_paired_ble_capability or physically_proven_max is not None:
        result["allow_stale_entity_max_override"] = True
        result["prefer_vin_scoped_current_control"] = True

    if wall_connector_association is not None:
        provider_caps = sorted(set(live_caps))
        capability_timestamps = [
            capability.get("capability_observed_at")
            for capability in plugged_capabilities
            if capability.get("max_amps") is not None
            and capability.get("capability_observed_at") is not None
        ]
        capability_observed_at = (
            max(capability_timestamps) if capability_timestamps else None
        )
        connection_observed_at = wall_connector_association.get(
            "connected_observed_at"
        )
        capability_predates_connection = bool(
            physically_proven_max is None
            and connection_observed_at is not None
            and (
                capability_observed_at is None
                or capability_observed_at < connection_observed_at
            )
        )
        expected_ceiling_candidates = [
            value
            for value in (configured_max, site_max)
            if value is not None
        ]
        expected_ceiling = (
            min(expected_ceiling_candidates)
            if expected_ceiling_candidates
            else None
        )
        capability_below_expected_ceiling = bool(
            expected_ceiling is not None
            and expected_ceiling - raw_effective_max >= 2
        )
        result.update({
            "active_wall_connector_serial": wall_connector_association["serial"],
            "wall_connector_connected_observed_at": connection_observed_at,
            "capability_observed_at": capability_observed_at,
            "provider_max_charge_amps": provider_caps,
            "capability_refresh_required": (
                len(provider_caps) > 1
                or capability_predates_connection
                or capability_below_expected_ceiling
            ),
        })

    live_voltages = [
        capability["voltage"]
        for capability in plugged_capabilities
        if capability.get("voltage") is not None
    ]
    if live_voltages and max(live_voltages) - min(live_voltages) <= 10:
        result["voltage"] = min(live_voltages)
    live_phases = [
        capability["phases"]
        for capability in plugged_capabilities
        if capability.get("phases") is not None
    ]
    if live_phases and len(set(live_phases)) == 1:
        result["phases"] = live_phases[0]
    return result


def _get_phases_from_config(hass, config_entry, params):
    """Get charging phases: from params, or fall back to home_power_settings."""
    if "phases" in params and params["phases"] in (1, 3):
        return params["phases"]
    settings = _get_home_power_settings(hass, config_entry)
    if settings:
        phase_type = settings.get("phase_type", "single")
        return 3 if phase_type == "three" else 1
    return 1


async def _dynamic_ev_update_sigenergy_evdc_native_solar(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: dict,
    params: dict,
    live_status: dict,
) -> None:
    """Monitor EVDC solar handoff without sending dynamic rate commands."""
    if _sigenergy_native_control_active(config_entry):
        if not state.get("native_solar_mode_attempted"):
            _LOGGER.info(
                "Sigenergy EVDC solar surplus: native/VPP control active; "
                "leaving Remote EMS disabled"
            )
        state["native_solar_mode_attempted"] = True
        state["native_solar_mode_set"] = False
        state["native_solar_mode_skipped"] = "native_control"
        return

    if not state.get("native_solar_mode_attempted"):
        state["native_solar_mode_attempted"] = True
        controller = await _get_sigenergy_controller(config_entry)
        if controller:
            try:
                if await controller.set_self_consumption_mode():
                    state["native_solar_mode_set"] = True
                    _LOGGER.info(
                        "Sigenergy EVDC solar surplus: using native PV-surplus handoff in self-consumption mode"
                    )
                else:
                    state["native_solar_mode_set"] = False
                    _LOGGER.warning(
                        "Sigenergy EVDC solar surplus: failed to set self-consumption mode"
                    )
            except Exception as err:
                state["native_solar_mode_set"] = False
                _LOGGER.warning(
                    "Sigenergy EVDC solar surplus: self-consumption mode failed: %s",
                    err,
                )
            finally:
                await controller.disconnect()
        else:
            state["native_solar_mode_set"] = False
            _LOGGER.warning(
                "Sigenergy EVDC solar surplus: Sigenergy Modbus controller unavailable"
            )

    grid_power_kw = (live_status.get("grid_power", 0) or 0) / 1000
    current_ev_kw = await _get_observed_ev_power_kw(
        hass,
        vehicle_id,
        params,
        allow_wall_connector_fallback=False,
        charger_meter_power_kw=await _read_sigenergy_charger_power_kw(
            hass,
            config_entry,
            params,
        ),
    )
    tolerance_kw = params.get("grid_import_tolerance_kw", 0.1)
    state["current_amps"] = 0
    state["target_amps"] = 0
    state["charging_started"] = current_ev_kw > 0.05
    state["allocated_surplus_kw"] = max(0.0, current_ev_kw)
    state["reason"] = (
        "Sigenergy EVDC native solar handoff; PowerSync is monitoring "
        f"grid={grid_power_kw:.1f}kW, ev={current_ev_kw:.1f}kW"
    )

    if current_ev_kw > 0.05 and grid_power_kw > tolerance_kw:
        if not state.get("native_solar_grid_import_logged"):
            state["native_solar_grid_import_logged"] = True
            _LOGGER.warning(
                "Sigenergy EVDC native solar handoff is charging while importing %.1fkW from grid",
                grid_power_kw,
            )
    else:
        state["native_solar_grid_import_logged"] = False


def _tesla_rate_readback_amps(
    reading_state: Any, commanded_at: Optional[float]
) -> Optional[float]:
    """Return a charge-current reading usable for rate reconciliation.

    A fresh reading always counts.  Streaming integrations report only
    changes, so an older reading also counts when the car reported it after
    PowerSync's last rate command.  A pre-command value that was never
    re-reported proves nothing about that command.
    """
    amps, error, _age = _phase_current_state_amps(reading_state)
    if amps is not None:
        return amps
    if not str(error or "").startswith("reading is stale") or commanded_at is None:
        return None
    observed_at = (
        getattr(reading_state, "last_reported", None)
        or getattr(reading_state, "last_updated", None)
    )
    attributes = getattr(reading_state, "attributes", {}) or {}
    unit = str(attributes.get("unit_of_measurement") or "").strip().lower()
    try:
        if observed_at.timestamp() <= commanded_at or unit not in ("a", "amp", "amps"):
            return None
        return abs(float(str(reading_state.state).strip()))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


async def _reconcile_dynamic_tesla_rate_readback(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: Dict[str, Any],
    params: Mapping[str, Any],
    current_amps: int,
) -> int:
    """Return the car's reported rate when it persistently ignores ours.

    Tessie, Tesla Fleet and Teslemetry accept a charge-current write without
    confirming that the car applied it.  If the car keeps reporting another
    setting while it charges, the controller would otherwise trust its own
    rate for hours and never resend it (Discord #410).  The caller uses the
    returned rate for this cycle only, so the normal adjustment resends the
    target; a refused resend keeps the commanded rate and waits for the
    backed-off retry instead of repeating every cycle.
    """
    if (
        params.get("charger_type", "tesla") != "tesla"
        or vehicle_id == DEFAULT_VEHICLE_ID
        or vehicle_id.startswith("ble_")
        or current_amps <= 0
        or state.get("transport_recovery_pending")
        or state.get("physical_restart_required")
    ):
        state.pop("rate_readback_mismatch", None)
        return current_amps

    now = time.time()
    commanded_at = state.get("rate_command_at")
    if not isinstance(commanded_at, (int, float)):
        commanded_at = None
    references = [commanded_at]
    started_at = state.get("last_start_command_at")
    if isinstance(started_at, datetime):
        try:
            references.append(started_at.timestamp())
        except (OverflowError, OSError, ValueError):
            pass
    if any(
        reference is not None
        and now - reference < _TESLA_RATE_READBACK_SETTLE_SECONDS
        for reference in references
    ):
        state.pop("rate_readback_mismatch", None)
        return current_amps

    power_kw, power_available = await _get_observed_ev_power_reading_kw(
        hass, vehicle_id, dict(params)
    )
    if not power_available or power_kw <= _ACTIVE_EV_POWER_EPSILON_KW:
        # Not charging: the setting cannot be judged against the session.
        state.pop("rate_readback_mismatch", None)
        return current_amps
    entity_id = await _get_tesla_ev_number_entity(
        hass, vehicle_id, warn_on_missing=False, config_entry=config_entry
    )
    reading = _tesla_rate_readback_amps(
        hass.states.get(entity_id) if entity_id else None, commanded_at
    )
    if reading is None:
        # No usable reading this cycle; keep any pending observation.
        return current_amps

    reported_amps = int(round(reading))
    if reported_amps <= 0 or abs(reported_amps - current_amps) < 1:
        state.pop("rate_readback_mismatch", None)
        if reported_amps > 0:
            state.pop("rate_readback_corrections", None)
        return current_amps
    try:
        measured_amps = power_kw * 1000 / (
            max(1.0, float(params.get("voltage", 240) or 240))
            * (3 if int(params.get("phases", 1) or 1) == 3 else 1)
        )
    except (TypeError, ValueError):
        return current_amps
    if abs(measured_amps - reported_amps) >= abs(measured_amps - current_amps):
        # The measured draw fits the commanded rate better than the reading,
        # so the reading may predate the car applying the command.
        state.pop("rate_readback_mismatch", None)
        return current_amps

    mismatch = state.get("rate_readback_mismatch")
    if (
        not isinstance(mismatch, dict)
        or mismatch.get("commanded") != current_amps
        or mismatch.get("reported") != reported_amps
    ):
        state["rate_readback_mismatch"] = {
            "commanded": current_amps,
            "reported": reported_amps,
            "since": now,
        }
        return current_amps
    if now - mismatch.get("since", now) < _TESLA_RATE_READBACK_CONFIRM_SECONDS:
        return current_amps

    corrections = int(state.get("rate_readback_corrections", 0) or 0)
    corrected_at = state.get("rate_readback_corrected_at")
    retry_seconds = min(
        _TESLA_RATE_READBACK_MAX_RETRY_SECONDS,
        _TESLA_RATE_READBACK_RETRY_SECONDS * (2 ** max(0, corrections - 1)),
    )
    if (
        corrections
        and isinstance(corrected_at, (int, float))
        and now - corrected_at < retry_seconds
    ):
        return current_amps

    state.pop("rate_readback_mismatch", None)
    state["rate_readback_corrections"] = corrections + 1
    state["rate_readback_corrected_at"] = now
    _LOGGER.warning(
        "Dynamic EV: %s reports %sA on %s while charging, but PowerSync set "
        "%sA; the car did not apply it, resending the charge rate",
        vehicle_id,
        reported_amps,
        entity_id,
        current_amps,
    )
    return reported_amps


@guard_ev_control
async def _dynamic_ev_update(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str = DEFAULT_VEHICLE_ID,
) -> None:
    """Periodic update function for dynamic EV charging.

    Supports two modes:
    - battery_target: Maintains a target battery charge rate (e.g., 5kW into battery)
    - solar_surplus: Only charges EV when there's excess solar

    Battery power convention: Positive = discharging, Negative = charging
    Grid power convention: Positive = importing, Negative = exporting
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    state = vehicles.get(vehicle_id)
    if not state or not state.get("active"):
        return

    def _session_is_current() -> bool:
        """Return whether this callback still owns its entry/vehicle state."""
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        return current_state is state and bool(current_state and current_state.get("active"))

    params = state.get("params", {})
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    state["params"] = params

    async def _manual_restore_authority_current() -> bool:
        callback = params.get("_manual_restore_authority")
        if not callable(callback):
            return True
        try:
            result = callback()
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    if not await _manual_restore_authority_current():
        _LOGGER.debug(
            "Dynamic EV: restored finite session lost producer authority for %s",
            vehicle_id,
        )
        return

    if _tesla_plan_expired(params):
        await _action_stop_ev_charging_dynamic(hass, config_entry, {
            "vehicle_id": vehicle_id, "stop_charging": True, "_expected_state": state,
        })
        return

    # Check which mode we're in
    mode = params.get("dynamic_mode", "battery_target")
    if mode == "solar_surplus":
        # BLE Solar Surplus ticks run every 10 seconds, but a wake/readback can
        # take longer.  Keep one physical vehicle's decision-to-command path
        # single-flight so a later tick cannot duplicate a wake or current
        # attempt while the previous one is still awaiting confirmation.
        lock_key = f"{entry_id}:{vehicle_id}"
        update_lock = _dynamic_ev_solar_update_locks.setdefault(lock_key, asyncio.Lock())
        async with update_lock:
            if not _session_is_current():
                return
            try:
                await _dynamic_ev_update_surplus(hass, config_entry, entry_id, vehicle_id)
            finally:
                headroom = hass.data.get("power_sync", {}).get(entry_id, {}).get("solar_ev_headroom")
                lease = headroom.lease if headroom is not None else None
                if lease and lease["candidate"][0] == vehicle_id:
                    if not await headroom.eligible(lease["candidate"]):
                        await headroom.close()
        return

    if await _release_dynamic_tesla_if_away(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
        log_prefix="Dynamic EV",
    ):
        return

    if not _session_is_current():
        return

    if await _clear_ble_dynamic_session_if_unplugged(
        hass,
        config_entry,
        vehicle_id,
        params,
        expected_state=state,
    ):
        return

    # Unload can invalidate this callback while the asynchronous unplug probe
    # is in flight.  Never dispatch an outside-window stop for removed state.
    if not _session_is_current():
        return

    # Check time window if stop_outside_window is enabled
    stop_outside_window = params.get("stop_outside_window", False)
    if stop_outside_window:
        time_window_start = params.get("time_window_start")
        time_window_end = params.get("time_window_end")
        timezone = params.get("timezone", "UTC")

        if time_window_start and time_window_end:
            if not _is_inside_time_window(time_window_start, time_window_end, timezone):
                _LOGGER.info("⏰ Dynamic EV: Outside time window, stopping charging")
                if not _session_is_current():
                    return
                target_vehicle_id = (
                    params.get("vehicle_vin")
                    if vehicle_id == DEFAULT_VEHICLE_ID and params.get("vehicle_vin")
                    else vehicle_id
                )
                stop_success = await _action_stop_ev_charging_dynamic(
                    hass,
                    config_entry,
                    {
                        "vehicle_id": target_vehicle_id,
                        "vehicle_vin": target_vehicle_id,
                        "stop_charging": True,
                        "stop_reason": "time window ended",
                    },
                )
                if stop_success:
                    await _send_expo_push(
                        hass, "EV Charging", "Stopped - time window ended",
                        notification_type="ev_charge_stopped",
                    )
                return

    group_sessions = _smart_schedule_battery_target_states(entry_id)
    if len(group_sessions) > 1:
        group_leader = group_sessions[0][0]
        if vehicle_id != group_leader:
            return
        update_lock = _dynamic_ev_update_locks.setdefault(entry_id, asyncio.Lock())
        async with update_lock:
            group_sessions = _smart_schedule_battery_target_states(entry_id)
            if len(group_sessions) <= 1 or group_sessions[0][0] != vehicle_id:
                return
            await _update_smart_schedule_battery_target_group(
                hass,
                config_entry,
                entry_id,
                group_sessions,
            )
        return

    # Read live state before any single-vehicle rate write. Group sessions do
    # their own shared telemetry read and ownership validation above. This await
    # is a lifecycle boundary: cleanup or takeover makes the callback exit
    # without issuing a stale charger command.
    live_status = await _get_tesla_live_status(hass, config_entry)
    if not _session_is_current():
        _LOGGER.debug(
            "Dynamic EV: Session changed while reading live status for %s; "
            "skipping stale rate update",
            vehicle_id,
        )
        return

    if _hold_dynamic_tesla_at_charge_complete(
        hass, config_entry, vehicle_id, state, live_status
    ):
        return

    # Battery-target and Smart Schedule sessions need the same live EVSE cap
    # refresh as solar-surplus sessions.
    if not await _refresh_dynamic_tesla_charger_capability(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
    ):
        return
    params = state.get("params") or {}

    no_grid_import = params.get("no_grid_import", False)
    prioritise_ev = _prioritise_switch_only_price_level(hass, config_entry, params)
    # Smart Schedule planned this interval from the home battery, so charging
    # the battery is not reserved against the car.
    home_battery_window = bool(no_grid_import and params.get("home_battery_window"))
    # The current optimizer interval outranks the battery target at session start.
    target_battery_charge_kw = _resolve_battery_reservation_kw(
        session_target_kw=params.get("target_battery_charge_kw", 5.0),
        reserve_battery_charge=(
            not prioritise_ev
            and not home_battery_window
            and params.get("reserve_battery_charge", True)
        ),
        planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
        max_battery_charge_rate_kw=params.get("max_battery_charge_rate_kw"),
    )
    max_grid_import_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
    if max_grid_import_kw is None:
        max_grid_import_kw = 12.5

    grid_import_tolerance_kw = params.get("grid_import_tolerance_kw", 0.1)  # 100W buffer
    max_inverter_kw = params.get("max_inverter_kw", 10.0)  # PW3=10kW, PW2=5kW per unit

    min_amps = _effective_min_charge_amps(params, hass)
    max_amps = _effective_max_charge_amps(params, hass)
    voltage = params.get("voltage", 240)
    phases = params.get("phases", 1)
    fixed_charge_amps = _coerce_positive_int(params.get("fixed_charge_amps"))
    current_amps = state.get("current_amps", max_amps)
    owner_mode = str(
        params.get("owner_mode")
        or params.get("dynamic_mode")
        or ""
    ).lower()
    if await _reconcile_stopped_smart_schedule_tesla(
        hass,
        config_entry,
        vehicle_id,
        state,
    ):
        current_amps = 0
    physical_restart_required = bool(state.get("physical_restart_required"))
    recovering = bool(state.get("transport_recovery_pending"))
    expected_ownership = state.get("ownership")
    scheduled_floor_active = owner_mode == "scheduled" and not no_grid_import

    def _session_still_owns_vehicle() -> bool:
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if current_state is not state or not current_state.get("active"):
            return False
        current_params = current_state.get("params") or {}
        current_owner_mode = str(
            current_params.get("owner_mode")
            or current_params.get("dynamic_mode")
            or ""
        ).lower()
        if current_owner_mode != owner_mode:
            return False
        current_ownership = current_state.get("ownership")
        return (
            expected_ownership is None
            or current_ownership is expected_ownership
        )

    if (
        params.get("charger_type") == "sigenergy"
        and not params.get("supports_rate_control", True)
    ):
        state["target_amps"] = current_amps
        state["reason"] = (
            "Sigenergy EVDC one-shot charging active; dynamic rate control is unsupported"
        )
        _LOGGER.debug("Dynamic EV: %s", state["reason"])
        return

    # Hard inverter cap: even if reactive logic miscalculates, amps never exceed inverter capacity
    configured_max_amps = max_amps  # a switch-only charger always runs at this rate
    if no_grid_import:
        inverter_max_amps = int((max_inverter_kw * 1000) / (voltage * phases))
        if max_amps > inverter_max_amps:
            _LOGGER.debug(
                f"Dynamic EV: Capping max_amps {max_amps}A → {inverter_max_amps}A "
                f"(inverter={max_inverter_kw}kW, {phases}-phase)"
            )
            max_amps = inverter_max_amps

    if fixed_charge_amps:
        fixed_amps = max(min_amps, min(max_amps, fixed_charge_amps))
        state["target_amps"] = fixed_amps
        if abs(fixed_amps - current_amps) >= 1 or recovering:
            if (
                physical_restart_required
                and not _tesla_dynamic_restart_due(state)
            ):
                return
            if not _session_is_current():
                return
            if recovering:
                state["last_physical_restart_attempt_at"] = datetime.now().astimezone()
            _LOGGER.info(
                f"⚡ Dynamic EV: Holding fixed charge rate {fixed_amps}A "
                f"(current={current_amps}A)"
            )
            if not await _manual_restore_authority_current():
                return
            amps_set = await _set_vehicle_amps(
                hass,
                config_entry,
                vehicle_id,
                fixed_amps,
                params,
            )
            success = amps_set
            if amps_set is None or params.get("_tesla_transport_recovery_pending"):
                _mark_tesla_plan_pending(state, fixed_amps)
            if amps_set and physical_restart_required:
                state["last_physical_restart_attempt_at"] = (
                    datetime.now().astimezone()
                )
                success = await _restart_owned_tesla(hass, config_entry, vehicle_id, state, fixed_amps)
                if success:
                    state["last_start_command_at"] = datetime.now().astimezone()
                    state["charging_started"] = True
                    state.pop("physical_restart_required", None)
                else:
                    _LOGGER.warning(
                        "Dynamic EV: Failed to restart stopped Tesla charging "
                        "at fixed %sA",
                        fixed_amps,
                    )
            if success:
                applied_amps = _phase_applied_amps(params, fixed_amps)
                state["current_amps"] = applied_amps
                state["target_amps"] = applied_amps
            elif not amps_set:
                _LOGGER.warning(f"Dynamic EV: Failed to set fixed amps to {fixed_amps}A")
        return

    if not live_status:
        _LOGGER.debug("Dynamic EV: Could not get live status, keeping current amps")
        return

    if prioritise_ev:
        grid_power = live_status.get("grid_power")
        if (
            isinstance(grid_power, bool)
            or not isinstance(grid_power, (int, float))
            or not math.isfinite(grid_power)
        ):
            _LOGGER.debug("Dynamic EV: No valid grid power for switch-only Price Level adjustment")
            return

    reconciled_amps = await _reconcile_dynamic_tesla_rate_readback(
        hass, config_entry, vehicle_id, state, params, current_amps
    )
    if not _session_is_current():
        return
    readback_adopted = reconciled_amps != current_amps
    current_amps = reconciled_amps

    # Convert to kW for cleaner math (matching HA automation)
    # battery_power: Positive = discharging, Negative = charging
    battery_power_kw = (live_status.get("battery_power", 0) or 0) / 1000
    grid_power_kw = (live_status.get("grid_power", 0) or 0) / 1000
    observed_ev_power_kw = _live_status_power_kw(live_status, "ev_power")
    # A readback that moved the rate means the car, not this controller,
    # changed it last: the recorded cut no longer describes the reading.
    stale_cut_kw = 0.0 if readback_adopted else _ev_rate_cut_missing_from_site_sample_kw(
        live_status, state, voltage, phases, _measured_ev_kw(observed_ev_power_kw)
    )
    if stale_cut_kw > 0:
        _LOGGER.debug(
            "Dynamic EV: site reading predates the last cut; discounting %.2fkW "
            "already shed from grid %.2fkW",
            stale_cut_kw,
            grid_power_kw,
        )
        grid_power_kw -= stale_cut_kw
    current_ev_power_kw = (
        observed_ev_power_kw
        if observed_ev_power_kw > 0.05
        else (current_amps * voltage * phases) / 1000
    )
    solar_power_kw = _live_status_power_kw(live_status, "solar_power")
    home_load_kw = _non_ev_home_load_kw(live_status, current_ev_power_kw)
    battery_soc = live_status.get("battery_soc", 0) or 0

    # Target battery power in same convention (negative = charging)
    # If target_battery_charge_kw = 5, we want battery_power = -5 kW
    target_battery_power_kw = -target_battery_charge_kw

    # A battery near full, or one whose lower acceptance has been learned from
    # consistent live samples, can taper naturally. The EV uses only the
    # resulting site budget and sheds current if battery demand returns.
    battery_full = battery_soc >= _BATTERY_TAPER_BYPASS_SOC

    # Battery deficit: How much more the battery should be charging
    # Positive deficit = battery is charging MORE than target (surplus available for EV)
    # Negative deficit = battery isn't meeting charge target
    battery_deficit_kw = target_battery_power_kw - battery_power_kw

    # Grid headroom: How much more we could import before hitting limit
    grid_headroom_kw = max_grid_import_kw - grid_power_kw
    acceptance_learner = state.setdefault("_battery_acceptance_learner", {})
    effective_battery_target_kw, acceptance_learned = (
        _effective_battery_charge_reserve_kw(
            acceptance_learner,
            battery_power_kw=battery_power_kw,
            battery_soc=battery_soc,
            target_battery_charge_kw=target_battery_charge_kw,
            grid_headroom_kw=grid_headroom_kw,
        )
    )

    # Available power for EV adjustment:
    # - If battery has surplus (deficit > 0.1), use that surplus
    # - Otherwise, use grid headroom
    # - In no_grid_import mode the no-grid ceiling below caps whichever
    #   branch computed the budget
    battery_charging_kw = max(0.0, -battery_power_kw)  # positive when battery is charging
    ev_relevant_grid_kw = grid_power_kw - battery_charging_kw
    if prioritise_ev:
        # Leave battery taper to the inverter and budget only measured grid headroom.
        available_power_kw = grid_headroom_kw
    elif effective_battery_target_kw > 0:
        available_power_kw = _battery_target_available_kw(
            grid_headroom_kw,
            effective_battery_target_kw,
            battery_charging_kw,
            acceptance_learned=acceptance_learned,
        )
    elif no_grid_import:
        available_power_kw = grid_headroom_kw
    elif acceptance_learned:
        available_power_kw = grid_headroom_kw
        if scheduled_floor_active and current_amps > 0:
            min_power_delta_kw = (
                (min_amps - current_amps) * voltage * phases
            ) / 1000
            available_power_kw = max(
                available_power_kw,
                min_power_delta_kw,
            )
    elif battery_deficit_kw > 0.1:
        # Battery has surplus beyond target — available for EV
        available_power_kw = battery_deficit_kw
    elif battery_deficit_kw < -0.2:
        # Battery is NOT meeting its charge target — EV is consuming too much.
        # Reduce EV amps by accounting for both the battery shortfall and grid headroom.
        # deficit is negative (e.g. -1.4kW means battery needs 1.4kW more),
        # grid_headroom is positive (e.g. 0.2kW still available on grid).
        # Net: if deficit=-1.4 and headroom=0.2, available = -1.4 + 0.2 = -1.2kW → reduce EV
        available_power_kw = battery_deficit_kw + grid_headroom_kw
    else:
        available_power_kw = grid_headroom_kw

    # Hard ceiling for every branch above: never command EV load that pushes
    # site import past the meter limit. The battery-surplus branch spends the
    # battery's own grid-charging draw, which is not spare capacity. The
    # scheduled minimum-rate floor below still overrides this at amp level.
    available_power_kw = min(available_power_kw, grid_headroom_kw)
    if no_grid_import:
        # No grid for the car, whichever branch set the budget: it takes only
        # what solar and the home battery cover, within inverter capacity.
        # ev_relevant_grid_kw leaves out intentional battery grid-charging.
        # Flow within tolerance counts as balanced: a battery holds the meter
        # near zero, and trimming the buffer every tick would ratchet
        # battery-supplied charging down to zero.
        inverter_headroom_kw = max_inverter_kw - max(0, home_load_kw)
        grid_reactive_kw = (
            0.0
            if abs(ev_relevant_grid_kw) <= grid_import_tolerance_kw
            else -(ev_relevant_grid_kw + grid_import_tolerance_kw)
        )
        battery_floor = params.get("home_battery_floor")
        if home_battery_window and battery_floor is not None:
            # A home battery balances the meter at any car rate it can cover,
            # so a balanced meter shows no spare power and a reduced car would
            # never speed up again (ticket 231: 5 A through an 11 kW window).
            # While the battery is discharging for the car, step the rate up.
            # After any import, wait before trying again.
            ramp_now = datetime.now().astimezone()
            blocked_at = state.get("no_grid_battery_ramp_blocked_at")
            if ev_relevant_grid_kw > grid_import_tolerance_kw:
                state["no_grid_battery_ramp_blocked_at"] = ramp_now
            elif (
                current_amps > 0
                and battery_power_kw > 0.1
                and battery_soc > battery_floor + _NO_GRID_BATTERY_RETRY_MARGIN_PCT
                and (
                    blocked_at is None
                    or (ramp_now - blocked_at).total_seconds()
                    >= _NO_GRID_BATTERY_RETRY_SECONDS
                )
            ):
                grid_reactive_kw = max(
                    grid_reactive_kw, _NO_GRID_BATTERY_RAMP_STEP_KW
                )
        available_power_kw = min(
            available_power_kw,
            inverter_headroom_kw - current_ev_power_kw,
            grid_reactive_kw,
        )
    site_headroom_kw = grid_headroom_kw

    # When the optimizer has co-planned the car against prices and the import
    # limit, its figure for this interval is a ceiling. Deliberately a ceiling
    # and not a setpoint: reactive control may still cut below it for live
    # conditions, and a stale or absent plan can never strand a plugged-in car
    # at zero. Start/stop stays with the EV planner.
    planned_ev_charge_kw = _optimizer_planned_ev_charge_kw(
        hass, config_entry, vehicle_id
    )
    if (
        planned_ev_charge_kw == 0
        and params.get("owner_mode") == "smart_schedule"
        and _smart_schedule_has_fresh_free_grid_authorization(
            config_entry, vehicle_id
        )
    ):
        _LOGGER.debug(
            "Dynamic EV: ignoring conflicting optimizer zero for fresh "
            "free-grid Smart Schedule authorization on %s",
            vehicle_id,
        )
        planned_ev_charge_kw = None
    if planned_ev_charge_kw is not None:
        if params.get("charger_type", "tesla") == "tesla" and not no_grid_import:
            lendable_kw = managed_borrowable_w(hass, config_entry, vehicle_id, params)/1000
            if lendable_kw > 0:
                site_headroom_kw += lendable_kw
                available_power_kw = max(available_power_kw, min(
                    planned_ev_charge_kw - current_ev_power_kw, site_headroom_kw))
        available_power_kw = min(
            available_power_kw,
            planned_ev_charge_kw - current_ev_power_kw,
        )

    # Convert available power to amps (P = V × I × phases for AC charging)
    available_amps = (available_power_kw * 1000) / (voltage * phases)

    # Calculate new target amps
    raw_new_amps = current_amps + available_amps
    if scheduled_floor_active and current_amps > 0 and raw_new_amps + 1e-9 < min_amps:
        new_amps = min_amps
    elif raw_new_amps + 1e-9 < min_amps:
        new_amps = 0
    else:
        new_amps = int(round(max(min_amps, min(max_amps, raw_new_amps))))
        # Round a control target to the nearest amp only within the site limit.
        site_ceiling_amps = math.floor(
            current_amps + site_headroom_kw * 1000 / (voltage * phases) + 1e-9
        )
        new_amps = min(new_amps, max(0, site_ceiling_amps))

    switch_only_charger = (
        params.get("charger_type") == "generic"
        and not params.get("charger_amps_entity")
    )
    if no_grid_import:
        # A home battery only discharges to cover load it sees, so a car the
        # no-grid ceiling paused would never get battery power back. While
        # the battery may supply it (above its floor, not reserved for
        # charging, grid balanced), retry at the minimum rate every few
        # minutes. If the battery does not cover it, the car's grid import
        # shows next tick and the ceiling cuts it again. The optimizer's EV
        # ceiling below still applies.
        battery_floor = params.get("home_battery_floor")
        if (
            current_amps > 0
            or new_amps > 0
            or battery_floor is None
            or battery_soc <= battery_floor + _NO_GRID_BATTERY_RETRY_MARGIN_PCT
            or effective_battery_target_kw > 0
            or ev_relevant_grid_kw > grid_import_tolerance_kw
        ):
            state.pop("no_grid_battery_retry_at", None)
        else:
            retry_now = datetime.now().astimezone()
            last_retry = state.setdefault("no_grid_battery_retry_at", retry_now)
            if (
                retry_now - last_retry
            ).total_seconds() >= _NO_GRID_BATTERY_RETRY_SECONDS:
                new_amps = min_amps
                if switch_only_charger:
                    # A switch runs only at its full rate: restart it only
                    # when the inverter can carry that rate.
                    full_rate_kw = configured_max_amps * voltage * phases / 1000
                    new_amps = max_amps if full_rate_kw <= inverter_headroom_kw else 0
                state["no_grid_battery_retry_at"] = retry_now

    optimizer_ceiling_amps = _optimizer_ev_ceiling_amps(
        planned_ev_charge_kw,
        voltage=voltage,
        phases=phases,
        min_amps=min_amps,
        max_amps=max_amps,
    )
    if optimizer_ceiling_amps is not None:
        new_amps = min(new_amps, optimizer_ceiling_amps)

    if switch_only_charger:
        # A switch cannot enforce a reduced positive current. Pause when the
        # available budget cannot accommodate the configured full charge rate.
        full_rate_fits = new_amps >= max_amps
        if prioritise_ev:
            # A rounded current must not allow a full-rate switch command above the limit.
            full_rate_fits = full_rate_fits and raw_new_amps + 1e-9 >= max_amps
        new_amps = max_amps if full_rate_fits else 0

    if new_amps > current_amps and _site_sample_predates_ev_rate_change(live_status, state):
        _LOGGER.debug(
            "Dynamic EV: holding %sA (wanted %sA) until a site reading includes "
            "the last rate change",
            current_amps,
            new_amps,
        )
        new_amps = current_amps

    # In no_grid_import mode, respond immediately to grid imports (don't wait for 1A threshold)
    # Use ev_relevant_grid_kw (excludes battery charging) to avoid throttling due to
    # intentional home battery grid-charging by the LP optimizer
    ev_grid_check = ev_relevant_grid_kw if no_grid_import else grid_power_kw
    if no_grid_import and ev_grid_check > grid_import_tolerance_kw:
        # We're importing (beyond battery charging) - reduce aggressively
        if new_amps < current_amps:
            _LOGGER.info(
                f"⚡ No-grid-import: Grid importing {grid_power_kw:.2f}kW "
                f"(battery_charging={battery_charging_kw:.2f}kW, "
                f"ev_relevant={ev_grid_check:.2f}kW, inverter_max={max_inverter_kw}kW), "
                f"reducing to {new_amps}A"
            )
            if not await _manual_restore_authority_current():
                return
            success = await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, params)
            if success:
                state["_ev_rate_previous_amps"] = current_amps
                state["_ev_rate_previous_draw_kw"] = _measured_ev_kw(observed_ev_power_kw)
                state["current_amps"] = _phase_applied_amps(params, new_amps)
                state["_ev_rate_changed_at"] = datetime.now(dt_timezone.utc)
            return

    _LOGGER.debug(
        f"Dynamic EV: battery={battery_power_kw:.1f}kW (target={target_battery_power_kw:.1f}kW), "
        f"solar={solar_power_kw:.1f}kW, home_load={home_load_kw:.1f}kW, "
        f"deficit={battery_deficit_kw:.1f}kW, grid={grid_power_kw:.1f}kW (max={max_grid_import_kw:.1f}kW), "
        f"headroom={grid_headroom_kw:.1f}kW, available={available_power_kw:.1f}kW, "
        f"battery_reserve={effective_battery_target_kw:.1f}kW, "
        f"ev_plan={('%.1fkW' % planned_ev_charge_kw) if planned_ev_charge_kw is not None else 'none'}, "
        f"current={current_amps}A, target={new_amps}A, no_grid_import={no_grid_import}"
        f"{', battery_full=True' if battery_full else ''}"
        f"{', battery_acceptance_learned=True' if acceptance_learned else ''}"
        f"{', prioritise_switch_only_ev=True' if prioritise_ev else ''}"
    )

    # Only update if change is >= 1 amp (avoid constant micro-adjustments)
    if abs(new_amps - current_amps) >= 1 or (recovering and new_amps > 0):
        _LOGGER.info(
            f"⚡ Dynamic EV: Adjusting from {current_amps}A to {new_amps}A "
            f"(battery={battery_power_kw:.1f}kW, grid={grid_power_kw:.1f}kW, "
            f"solar={solar_power_kw:.1f}kW, home_load={home_load_kw:.1f}kW, "
            f"available={available_power_kw:.1f}kW)"
        )
        tesla_restart_required = (
            params.get("charger_type", "tesla") == "tesla"
            and (current_amps <= 0 or recovering)
            and new_amps > 0
        )
        if (
            tesla_restart_required
            and physical_restart_required
            and not _tesla_dynamic_restart_due(state)
        ):
            return
        if not _session_still_owns_vehicle():
            _LOGGER.debug(
                "Dynamic EV: Session changed before applying %sA to %s",
                new_amps,
                vehicle_id,
            )
            return
        if recovering:
            state["last_physical_restart_attempt_at"] = datetime.now().astimezone()
        if not await _manual_restore_authority_current():
            return
        amps_set = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            new_amps,
            params,
        )
        applied_amps = _phase_applied_amps(
            params, new_amps, native_rate_accepted=bool(amps_set)
        )
        success = amps_set
        if amps_set is None or params.get("_tesla_transport_recovery_pending"):
            _mark_tesla_plan_pending(state, new_amps)
        if amps_set and tesla_restart_required and applied_amps > 0:
            if not _session_still_owns_vehicle():
                _LOGGER.debug(
                    "Dynamic EV: Session changed while applying %sA to %s; "
                    "skipping stale restart",
                    new_amps,
                    vehicle_id,
                )
                return
            if physical_restart_required:
                state["last_physical_restart_attempt_at"] = (
                    datetime.now().astimezone()
                )
            success = await _restart_owned_tesla(hass, config_entry, vehicle_id, state, applied_amps)
            if not success:
                _LOGGER.warning(
                    "Dynamic EV: Failed to restart Tesla charging at %sA",
                    applied_amps,
                )
        if success:
            if applied_amps != current_amps:
                state["_ev_rate_previous_amps"] = current_amps
                state["_ev_rate_previous_draw_kw"] = _measured_ev_kw(observed_ev_power_kw)
                state["_ev_rate_changed_at"] = datetime.now(dt_timezone.utc)
            state["current_amps"] = applied_amps
            state["target_amps"] = applied_amps
            if tesla_restart_required:
                state["last_start_command_at"] = datetime.now().astimezone()
                state["charging_started"] = True
                state.pop("physical_restart_required", None)
        elif not amps_set:
            _LOGGER.warning(f"Dynamic EV: Failed to set amps to {new_amps}A")
    elif readback_adopted:
        # The car's own rate already matches the target; no command needed.
        state["current_amps"] = current_amps
        state["target_amps"] = current_amps

    # Update session tracking (battery target mode)
    try:
        from ..const import DOMAIN
        from .ev_charging_session import get_session_manager
        session_manager = get_session_manager()
        if (session_manager and not _session_energy_tracked_by_charger_poll(params)
                and not (params.get("owner_mode") == "scheduled" and state.get("transport_recovery_pending"))):
            if current_amps > 0 and new_amps > 0:
                # Session update - still charging
                is_solar = _is_ev_charging_from_solar(live_status, current_ev_power_kw)
                import_price, export_price = _get_current_ev_prices(hass, entry_id)

                await session_manager.update_session(
                    vehicle_id=vehicle_id,
                    power_kw=current_ev_power_kw,
                    amps=current_amps,
                    is_solar=is_solar,
                    import_price_cents=import_price,
                    export_price_cents=export_price,
                )
            elif current_amps > 0 and new_amps == 0 and state.get("current_amps") == 0:
                end_soc = await _ev_session_soc(hass, config_entry, vehicle_id, params)
                await session_manager.end_session(
                    vehicle_id=vehicle_id,
                    reason="battery_target_stop",
                    end_soc=end_soc,
                    expected_session_id=state.get("session_id"),
                )
                _LOGGER.debug(f"Dynamic EV: Ended session for {vehicle_id}")
    except Exception as e:
        _LOGGER.debug(f"Dynamic EV: Session tracking failed: {e}")


def _ev_starts_in_progress(hass: HomeAssistant, config_entry: ConfigEntry) -> dict:
    """Per-vehicle count of PowerSync dynamic starts currently running."""
    from .ev_ownership import EV_STARTS_IN_PROGRESS_KEY

    runtime = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    return runtime.setdefault(EV_STARTS_IN_PROGRESS_KEY, {})


@guard_ev_control
async def _action_start_ev_charging_dynamic(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Start dynamic EV charging that adjusts charge rate based on battery/grid or solar surplus.

    Supports two modes:
    - battery_target: Maintains target battery charge rate while EV charges
    - solar_surplus: Only charges EV when there's excess solar (battery priority)

    Parameters (battery_target mode):
        target_battery_charge_kw: Target battery charge rate in kW (default 5.0)
        max_grid_import_kw: Max grid import allowed (default 12.5)
        no_grid_import: If True, prevent ALL grid imports by dynamically adjusting
            EV charge rate. Useful for overnight Powerwall-to-EV charging. (default False)
        grid_import_tolerance_kw: Small buffer to prevent oscillation (default 0.1 = 100W)
        max_inverter_kw: Maximum inverter output capacity in kW (default 10.0 = single PW3).
            PW2: 5kW per unit, PW3: 10kW per unit. Used with no_grid_import to proactively
            limit EV charging based on available inverter headroom.

    Parameters (solar_surplus mode):
        household_buffer_kw: Buffer to keep from surplus (default 0.5)
        surplus_calculation: Method - "grid_based" or "direct" (default grid_based)
        min_battery_soc: Don't start/continue until home battery >= this % (default 80)
        pause_below_soc: Pause EV charging if home battery drops below this % (default 70)
        sustained_surplus_minutes: Wait time before starting (default 2)
        stop_delay_minutes: Wait time before stopping (default 5)
        dual_vehicle_strategy: "even", "priority_first", "priority_only" (default priority_first)
        allow_parallel_charging: Allow EV charging while battery is still charging if surplus
            exceeds max_battery_charge_rate_kw (default False)
        max_battery_charge_rate_kw: Maximum charge rate of your battery system in kW (default 5.0).
            Single PW2/PW3 = 5kW, dual = 10kW, triple = 15kW. When allow_parallel_charging is
            enabled, EV charging starts when solar exceeds this rate, even if battery isn't full.

    Common parameters:
        dynamic_mode: "battery_target" or "solar_surplus" (default battery_target)
        owner_mode: Business mode that owns the session, e.g. smart_schedule,
            price_level_recovery, scheduled, solar_surplus. Defaults to dynamic_mode.
        min_charge_amps: Minimum EV charge amps (default 5)
        max_charge_amps: Maximum EV charge amps (default 32)
        voltage: Assumed charging voltage (default 240)
        stop_outside_window: Stop when outside time window (default False)
        vehicle_vin: Optional VIN to filter by specific vehicle
        charger_type: "tesla", "ocpp", "generic", or "zaptec" (default tesla)
        priority: Vehicle priority for dual-vehicle setups (default 1)
    """
    from ..const import DOMAIN

    from .shared_generic_charger import shared_data, selected_profile, start_allowed
    if params.get("charger_type") == "generic":
        profile = selected_profile(shared_data(hass, config_entry))
        params = dict(params)
        params.setdefault("_shared_generic_profile_id", profile["id"] if profile else None)
    from .ev_ownership import ev_refusal_sequence, record_ev_refusal

    vehicle_id = params.get("vehicle_vin") or params.get("vehicle_id") or DEFAULT_VEHICLE_ID
    command = f"start_{params.get('owner_mode') or params.get('dynamic_mode', 'battery_target')}"
    async with _start_dynamic_lock:
        if not start_allowed(hass, config_entry, params):
            record_ev_refusal(
                hass, config_entry, vehicle_id, command=command,
                reason="shared charger profile does not allow this start",
            )
            return False
        if isinstance(params, dict):
            # Callers can reuse one params dict across retries; report only
            # this attempt's refusal.
            params.pop("_rate_refusal_reason", None)
        refusal_seq = ev_refusal_sequence(hass, config_entry)
        # While this start runs the car may begin charging before the session
        # claims its lease. Live 2026-12-03 the external-session latch read
        # that as the car ignoring the preceding hand-over stop, claimed the
        # car and revoked this start after the car had started.
        starting = _ev_starts_in_progress(hass, config_entry)
        starting[vehicle_id] = starting.get(vehicle_id, 0) + 1
        try:
            result = await _action_start_ev_charging_dynamic_locked(
                hass, config_entry, params, context
            )
        finally:
            if starting.get(vehicle_id, 0) <= 1:
                starting.pop(vehicle_id, None)
            else:
                starting[vehicle_id] -= 1
        if not result and ev_refusal_sequence(hass, config_entry) == refusal_seq:
            # Guard paths that only log still leave a queryable reason.
            record_ev_refusal(
                hass, config_entry, vehicle_id, command=command,
                reason=(
                    f"start guard refused: {params['_rate_refusal_reason']}"
                    if isinstance(params, dict) and params.get("_rate_refusal_reason")
                    else "start guard refused without a specific reason (see preceding Dynamic EV log line)"
                ),
            )
        return result


def _consume_recovered_solar_surplus_continuation_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: dict,
) -> Optional[int]:
    """Return live amps for one safely recoverable Solar Surplus session."""
    if (
        params.get("charger_type", "tesla") != "tesla"
        or len(str(vehicle_id)) != 17
        or not str(vehicle_id).isalnum()
    ):
        return None

    from .ev_ownership import consume_recovered_ev_ownership

    recovered = consume_recovered_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        expected_owner_family="solar_surplus",
    )
    if recovered is None:
        return None

    def reject(reason: str) -> None:
        _LOGGER.info(
            "Solar surplus EV: not resuming recovered session for %s because %s",
            vehicle_id,
            reason,
        )

    if recovered.get("charger_type") != "tesla":
        reject("the recovered charger type is not Tesla")
        return None
    if not recovered.get("session_id"):
        reject("the recovered session has no session identity")
        return None

    # A native HA Start keeps its exact producer route in the recovery journal.
    # Runtime restore creates a new ownership lease, so the old session scope
    # cannot authorize the next Solar rate until the route is explicitly
    # rebound.  Preserve the journal's entity identity for that handoff; never
    # rediscover a same-VIN entity from the current registry.  BLE recovery
    # routes carry a prefix and remain on their existing isolation path.
    try:
        from ..tesla_ev_recovery import get_vehicle_route

        route = get_vehicle_route(hass, config_entry, vehicle_id)
    except Exception:
        route = None
    if isinstance(route, Mapping):
        route_kind = route.get("kind")
        route_entity = str(route.get("entity_id") or "").strip()
        route_identity = route.get("entity_identity")
        native_route = (
            route_kind == "ha"
            or (
                route_kind == "blocked"
                and route.get("reason") == "route_identity_changed"
                and not route.get("prefix")
            )
        )
        if native_route:
            if not route_entity or not isinstance(route_identity, Mapping):
                reject("the persisted native producer identity is incomplete")
                params["_tesla_native_resume_rejected"] = True
                return None
            params["_tesla_native_resume_route"] = {
                "entity_id": route_entity,
                "entity_identity": dict(route_identity),
            }

    charging_state = _get_tesla_charging_state(
        hass,
        vehicle_id,
        params.get("tesla_charging_state_entity"),
    )
    if charging_state != "charging":
        reject(f"live charging state is {charging_state or 'unknown'}")
        return None

    current_entity = str(params.get("tesla_charge_current_entity") or "").strip()
    current_state = hass.states.get(current_entity) if current_entity else None
    live_amps = _coerce_positive_int(getattr(current_state, "state", None))
    if live_amps is None:
        reject("the live charge-current entity is unavailable or not positive")
        return None

    max_amps = _effective_max_charge_amps(params, hass)
    if live_amps > max_amps:
        reject(f"live current {live_amps}A exceeds the resolved {max_amps}A limit")
        return None

    if "last_commanded_amps" in recovered:
        recovered_amps = _coerce_positive_int(recovered.get("last_commanded_amps"))
        if recovered_amps is None:
            reject("the last PowerSync command was a stop")
            return None
        if live_amps != recovered_amps:
            reject(
                f"live current {live_amps}A differs from PowerSync's last "
                f"{recovered_amps}A command"
            )
            return None

    _LOGGER.info(
        "Solar surplus EV: resuming recovered PowerSync session for %s at %dA "
        "after Home Assistant restart",
        vehicle_id,
        live_amps,
    )
    return live_amps


def _record_dynamic_start_refusal(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: Any,
    params: Dict[str, Any],
    reason: str,
) -> None:
    from .ev_ownership import record_ev_refusal

    command = f"start_{params.get('owner_mode') or params.get('dynamic_mode', 'battery_target')}"
    record_ev_refusal(hass, config_entry, vehicle_id, command=command, reason=reason)


def _start_authority_lost_reason(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_id: Any, owner_mode: Any,
) -> str:
    """Name what replaced a start's command authority, for the refusal record."""
    from .ev_ownership import get_ev_ownership

    _, lease = get_ev_ownership(hass, config_entry, vehicle_id)
    if isinstance(lease, dict) and lease.get("owner_mode") != owner_mode:
        mode = lease.get("owner_mode") or lease.get("owner") or "another controller"
        detail = f": {lease['reason']}" if lease.get("reason") else ""
        return f"{mode} claimed the car during the start{detail}"
    return "Tesla command authority for this car changed during the start"


async def _action_start_ev_charging_dynamic_locked(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> bool:
    """Inner implementation of dynamic EV charging start (caller holds _start_dynamic_lock)."""
    from ..const import DOMAIN

    entry_id = config_entry.entry_id
    vehicle_id = params.get("vehicle_vin") or params.get("vehicle_id") or DEFAULT_VEHICLE_ID

    if params.get("charger_type", "tesla") == "tesla":
        canonical_vehicle_id = _canonical_dynamic_tesla_vehicle_id(
            hass,
            config_entry,
            vehicle_id,
        )
        if canonical_vehicle_id and canonical_vehicle_id != vehicle_id:
            _LOGGER.info(
                "Dynamic EV: paired BLE alias %s resolved to its physical VIN",
                vehicle_id,
            )
            params = {
                **params,
                "vehicle_id": canonical_vehicle_id,
                "vehicle_vin": canonical_vehicle_id,
            }
            vehicle_id = canonical_vehicle_id

    # Anonymous Tesla starts must resolve to exactly one physical loadpoint
    # before any ownership claim, timer, or dynamic-session state is created.
    # Keep the planner import local to avoid the actions ↔ planner import cycle.
    if params.get("charger_type", "tesla") == "tesla" and vehicle_id == DEFAULT_VEHICLE_ID:
        from .ev_charging_planner import _resolve_unspecified_tesla_start_vin

        resolved_vehicle_id = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            None,
        )
        if resolved_vehicle_id is None:
            _LOGGER.info(
                "Dynamic EV: anonymous Tesla start blocked because the loadpoint "
                "is not uniquely resolved"
            )
            _record_dynamic_start_refusal(
                hass, config_entry, vehicle_id, params,
                "no single plugged-in Tesla could be identified for this start",
            )
            return False
        params = {
            **params,
            "vehicle_id": resolved_vehicle_id,
            "vehicle_vin": resolved_vehicle_id,
        }
        vehicle_id = resolved_vehicle_id

    from .ev_ownership import owner_family as _owner_family

    requested_owner_mode = params.get("owner_mode") or params.get(
        "dynamic_mode",
        "battery_target",
    )
    if _owner_family(requested_owner_mode) != "manual":
        away_location = await _tesla_vehicle_away_location(
            hass,
            config_entry,
            vehicle_id,
            params,
        )
        if away_location:
            _LOGGER.info(
                "Dynamic EV start blocked for %s because the vehicle is away (%s)",
                vehicle_id,
                away_location,
            )
            _record_dynamic_start_refusal(
                hass, config_entry, vehicle_id, params,
                f"vehicle is away ({away_location})",
            )
            return False

    # Determine mode
    dynamic_mode = params.get("dynamic_mode", "battery_target")
    owner_mode = params.get("owner_mode", dynamic_mode)
    allow_takeover = bool(params.get("allow_ownership_takeover", False))
    entry_vehicles = _dynamic_ev_state.get(entry_id, {})
    prevalidated_generic_max: Optional[int] = None
    prevalidated_generic_max_source: Optional[str] = None
    if params.get("charger_type", "tesla") == "generic":
        prevalidated_generic_max, prevalidated_generic_max_source = (
            _resolve_dynamic_max_charge_amps(hass, config_entry, params)
        )
        _generic_min, _generic_max, generic_range_valid = (
            _generic_charger_effective_integer_bounds(
                hass,
                params,
                prevalidated_generic_max,
            )
        )
        if not generic_range_valid:
            _LOGGER.warning(
                "Dynamic EV: refusing generic charger start because no positive "
                "integer current is valid for the configured/entity bounds"
            )
            _record_dynamic_start_refusal(
                hass, config_entry, vehicle_id, params,
                "no valid charge current within the configured/entity bounds",
            )
            return False
    elif (
        params.get("charger_type", "tesla") == "tesla"
        and len(str(vehicle_id)) == 17
        and str(vehicle_id).isalnum()
    ):
        configured_max_charge_amps = _coerce_positive_int(
            params.get(
                "configured_max_charge_amps",
                params.get("max_charge_amps"),
            ),
            32,
        ) or 32
        active_charger = await _resolve_tesla_active_charger_capability(
            hass,
            config_entry,
            vehicle_id,
            configured_max_amps=configured_max_charge_amps,
            configured_voltage=_coerce_positive_int(
                params.get("voltage"),
                240,
            ) or 240,
            configured_phases=_get_phases_from_config(hass, config_entry, params),
        )
        params = {
            **params,
            "configured_max_charge_amps": configured_max_charge_amps,
            "max_charge_amps": active_charger["max_charge_amps"],
            "max_charge_amps_source": active_charger[
                "max_charge_amps_source"
            ],
            "voltage": active_charger["voltage"],
            "phases": active_charger["phases"],
            "active_charger_association_known": active_charger[
                "association_known"
            ],
            "active_charger_capability_known": active_charger[
                "capability_known"
            ],
            "allow_stale_entity_max_override": bool(
                active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger.get("prefer_vin_scoped_current_control")
            ),
        }
        ev_provider = _get_ev_config(config_entry)["ev_provider"]
        charge_current_entity = await _resolve_tesla_charge_current_entity(
            hass,
            config_entry,
            vehicle_id,
        )
        if charge_current_entity:
            params["tesla_charge_current_entity"] = charge_current_entity
        if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
            charging_state_entity = await _get_tesla_ev_entity(
                hass,
                r"sensor\..*(charging_state|charging)(?:_\d+)?$",
                vehicle_id,
                warn_on_missing=False,
            )
            if charging_state_entity:
                params["tesla_charging_state_entity"] = charging_state_entity

    def _same_loadpoint(candidate_id: str) -> bool:
        return (
            candidate_id == vehicle_id
            or candidate_id == DEFAULT_VEHICLE_ID
            or vehicle_id == DEFAULT_VEHICLE_ID
        )

    from .ev_ownership import (
        can_claim_ev_ownership,
        can_take_over_ev_ownership,
        claim_ev_ownership,
        get_ev_ownership,
        manual_stop_hold_reason,
        owner_family,
        record_ev_command,
        release_ev_ownership,
    )

    if owner_family(owner_mode) == "solar_surplus":
        entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
        automation_store = (
            entry_data.get("automation_store")
            if isinstance(entry_data, dict)
            else None
        )
        stored_data = getattr(automation_store, "_data", {}) or {}
        stored_solar_config = stored_data.get("solar_surplus_config")
        disabled_globally = (
            isinstance(stored_solar_config, dict)
            and not normalize_solar_surplus_config(
                stored_solar_config
            ).get("enabled", False)
        )
        if disabled_globally or _solar_surplus_vehicle_opted_out(
            hass, config_entry, vehicle_id
        ):
            reason = "Solar Surplus was disabled before the session started"
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            _LOGGER.info(
                "Solar surplus EV: stale start blocked for %s because "
                "Solar Surplus is disabled globally or for this vehicle",
                vehicle_id,
            )
            return False

    # A manual dashboard start is an explicit user request and must be able
    # to restart immediately after a user stop.  Keep the restart hold for
    # automated Solar Surplus owners only.
    if dynamic_mode == "solar_surplus" and owner_family(owner_mode) != "manual":
        hold_reason = manual_stop_hold_reason(
            hass,
            config_entry,
            vehicle_id,
        )
        if hold_reason:
            _LOGGER.info(
                "Solar surplus EV: start suppressed for %s - %s",
                vehicle_id,
                hold_reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=hold_reason,
            )
            return False

        # The app-level Solar Surplus toggle is evaluated independently of
        # EV triggers, so it can reach this shared start path while the
        # selected vehicle is explicitly unplugged. Reject that initial start
        # before ownership, timers, and session tracking are created. The
        # periodic two-sample unplug debounce remains for an active session,
        # where a momentary telemetry flap should not stop real charging.
        from .ev_charging_planner import is_ev_plugged_in

        active_session_exists = any(
            v_state.get("active") and _same_loadpoint(candidate_id)
            for candidate_id, v_state in entry_vehicles.items()
        )
        if not active_session_exists and not await is_ev_plugged_in(
            hass, config_entry, vehicle_vin=vehicle_id
        ):
            reason = "vehicle is not plugged in"
            _LOGGER.info(
                "Solar surplus EV: start blocked for %s because %s",
                vehicle_id,
                reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False

    allowed, _lease_id, _lease, block_reason = can_claim_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        owner_mode=owner_mode,
        allow_takeover=allow_takeover,
    )
    # Price Level offers its running charge to Solar Surplus instead of
    # stopping it when only the price ended the session. Nothing but that
    # exact lease may be taken this way.
    price_level_handover = (
        params.get("_price_level_handover") is True
        and owner_mode == "solar_surplus"
        and dynamic_mode == "solar_surplus"
        and params.get("charger_type", "tesla") == "tesla"
        and _lease_id == vehicle_id
        and (_lease or {}).get("owner") == "powersync"
        and owner_family((_lease or {}).get("owner_mode")) == "price_level"
    )
    if not allowed and not price_level_handover:
        reason = block_reason or "another EV mode owns this loadpoint"
        _LOGGER.info(
            "Dynamic EV: %s start blocked for %s because %s",
            owner_mode,
            vehicle_id,
            reason,
        )
        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command=f"start_{owner_mode}",
            success=False,
            reason=reason,
        )
        return False

    if dynamic_mode == "solar_surplus":
        full_soc_reason = await _dynamic_ev_full_soc_reason(
            hass,
            config_entry,
            vehicle_id,
            params,
        )
        if not full_soc_reason and params.get("charger_type", "tesla") == "tesla":
            # Tesla can report "Complete" a percent below its limit, which the
            # SOC check misses. Starting anyway only for the surplus loop to
            # stop it again repeats the stop and its notification every cycle.
            complete_vin = _dynamic_ev_soc_vehicle_vin(vehicle_id, params)
            if _is_explicit_tesla_vin(complete_vin) and await _is_vehicle_charge_complete(
                hass,
                complete_vin,
                params.get("tesla_charging_state_entity"),
            ):
                full_soc_reason = "Tesla reports charge complete"
        if full_soc_reason:
            _LOGGER.info(
                "Solar surplus EV: start blocked for %s because %s",
                vehicle_id,
                full_soc_reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=full_soc_reason,
            )
            return False

    # Legacy fallback for runtime state created before explicit ownership was
    # claimed. This keeps old dynamic sessions from being hijacked by another
    # automated mode during an in-place upgrade.
    for vid, v_state in entry_vehicles.items():
        if not v_state.get("active") or not _same_loadpoint(vid):
            continue
        existing_params = v_state.get("params") or {}
        existing_owner_mode = (
            existing_params.get("owner_mode")
            or existing_params.get("dynamic_mode")
            or "dynamic"
        )
        if not can_take_over_ev_ownership(
            existing_owner_mode,
            owner_mode,
            allow_takeover=allow_takeover,
        ) and not (
            price_level_handover
            and vid == vehicle_id
            and owner_family(existing_owner_mode) == "price_level"
        ):
            reason = f"{existing_owner_mode} already owns this loadpoint"
            _LOGGER.info(
                "Dynamic EV: %s start blocked for %s because legacy state says %s",
                owner_mode,
                vehicle_id,
                reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False

    # Prevent duplicate sessions for the same vehicle/mode
    # _default and a resolved VIN (e.g. 5YJTEST0000000001) refer to the same physical
    # vehicle in single-vehicle setups. Treat them as duplicates to prevent two update
    # loops fighting over the same car's charge current.
    for vid, v_state in entry_vehicles.items():
        if (
            v_state.get("active")
            and _same_loadpoint(vid)
            and v_state.get("params", {}).get("dynamic_mode") == dynamic_mode
        ):
            existing_params = v_state.setdefault("params", {})
            existing_owner_mode = (
                existing_params.get("owner_mode")
                or existing_params.get("dynamic_mode")
                or dynamic_mode
            )

            # A duplicate start from the same business owner is idempotent.
            # A different owner using the same dynamic control mode refreshes
            # the existing controller in place. Keep this command-neutral so a
            # policy handoff cannot interrupt an EV that is already charging.
            if owner_family(existing_owner_mode) != owner_family(owner_mode):
                if can_take_over_ev_ownership(
                    existing_owner_mode,
                    owner_mode,
                    allow_takeover=allow_takeover,
                ):
                    # Carry only explicitly supplied policy onto the live
                    # controller. Shared Solar Surplus controls that Smart
                    # Schedule does not provide must retain their current
                    # values until the normal persisted-config refresh.
                    existing_params.update(
                        {
                            key: value
                            for key, value in params.items()
                            if key != "allow_ownership_takeover"
                        }
                    )
                    if dynamic_mode == "solar_surplus":
                        previous_floor = get_solar_surplus_min_battery_soc(
                            existing_params
                        )
                        incoming_floor = get_solar_surplus_min_battery_soc(
                            params,
                            previous_floor,
                        )
                        existing_params["home_battery_minimum"] = incoming_floor
                        existing_params["min_battery_soc"] = incoming_floor
                        existing_params["pause_below_soc"] = params.get(
                            "pause_below_soc",
                            max(0, incoming_floor - 10),
                        )
                    existing_params["owner_mode"] = owner_mode
                    v_state["paused"] = False
                    v_state["paused_reason"] = None
                    v_state["parallel_charging_mode"] = False
                    v_state["reason"] = ""
                    v_state["ownership"] = claim_ev_ownership(
                        hass,
                        config_entry,
                        vid,
                        owner_mode=owner_mode,
                        session_id=v_state.get("session_id"),
                        reason=None,
                        command=f"update_{owner_mode}",
                        extra={
                            "charger_type": existing_params.get(
                                "charger_type", "tesla"
                            )
                        },
                    )
                    _LOGGER.info(
                        "Dynamic session (%s) for %s updated in place for owner %s "
                        "(previously %s)",
                        dynamic_mode,
                        vid,
                        owner_mode,
                        existing_owner_mode,
                    )
                return True

            if vid == vehicle_id:
                if can_take_over_ev_ownership(
                    existing_owner_mode,
                    owner_mode,
                    allow_takeover=allow_takeover,
                ):
                    existing_params["owner_mode"] = owner_mode
                    v_state["ownership"] = claim_ev_ownership(
                        hass,
                        config_entry,
                        vehicle_id,
                        owner_mode=owner_mode,
                        session_id=v_state.get("session_id"),
                        reason=v_state.get("reason") or None,
                        command=f"update_{owner_mode}",
                        extra={"charger_type": existing_params.get("charger_type", "tesla")},
                    )
                _LOGGER.debug(f"Dynamic session ({dynamic_mode}) already active for vehicle {vid}, skipping duplicate")
                return True
            # _default overlaps with any VIN (single-vehicle setup)
            if vid == DEFAULT_VEHICLE_ID or vehicle_id == DEFAULT_VEHICLE_ID:
                if can_take_over_ev_ownership(
                    existing_owner_mode,
                    owner_mode,
                    allow_takeover=allow_takeover,
                ):
                    existing_params["owner_mode"] = owner_mode
                    v_state["ownership"] = claim_ev_ownership(
                        hass,
                        config_entry,
                        vid,
                        owner_mode=owner_mode,
                        session_id=v_state.get("session_id"),
                        reason=v_state.get("reason") or None,
                        command=f"update_{owner_mode}",
                        extra={"charger_type": existing_params.get("charger_type", "tesla")},
                    )
                _LOGGER.info(
                    f"Dynamic session ({dynamic_mode}) already active for {vid}, "
                    f"skipping duplicate start for {vehicle_id}"
                )
                return True

    # Get common parameters with defaults
    min_charge_amps = _effective_min_charge_amps(params, hass)
    if prevalidated_generic_max is not None:
        max_charge_amps = prevalidated_generic_max
        max_charge_amps_source = prevalidated_generic_max_source or "params"
    else:
        max_charge_amps, max_charge_amps_source = _resolve_dynamic_max_charge_amps(
            hass,
            config_entry,
            params,
        )
    if params.get("charger_type", "tesla") == "generic":
        max_charge_amps = _effective_max_charge_amps(
            {
                **params,
                "max_charge_amps": max_charge_amps,
            },
            hass,
        )
    voltage = params.get("voltage", 240)
    stop_outside_window = params.get("stop_outside_window", False)
    charger_type = params.get("charger_type", "tesla")
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    priority = params.get("priority", 1)
    adaptive_smart_schedule_start = (
        dynamic_mode == "battery_target"
        and params.get("owner_mode") == "smart_schedule"
        and not params.get("no_grid_import", False)
        and not _coerce_positive_int(params.get("fixed_charge_amps"))
    )
    # A Scheduled Sigenergy EVAC start uses the same shared site envelope as
    # Smart Schedule, but it starts through the charger abstraction rather
    # than the Tesla branch below.  Do not let that routing difference bypass
    # the first-command headroom check.
    scheduled_sigenergy_headroom_start = (
        dynamic_mode == "battery_target"
        and params.get("owner_mode") == "scheduled"
        and params.get("charger_type") == "sigenergy"
        and not params.get("no_grid_import", False)
        and not _coerce_positive_int(params.get("fixed_charge_amps"))
    )
    initial_site_headroom_start = (
        adaptive_smart_schedule_start or scheduled_sigenergy_headroom_start
    )
    defer_battery_target_start = (
        adaptive_smart_schedule_start
        and charger_type == "tesla"
        and any(
            candidate_id != vehicle_id
            and candidate_state.get("active")
            and (
                candidate_params := candidate_state.get("params") or {}
            ).get("dynamic_mode", "battery_target") == "battery_target"
            and candidate_params.get("owner_mode") == "smart_schedule"
            and candidate_params.get("charger_type", "tesla") == "tesla"
            and not candidate_params.get("no_grid_import", False)
            and not _coerce_positive_int(candidate_params.get("fixed_charge_amps"))
            for candidate_id, candidate_state in entry_vehicles.items()
        )
    )
    allow_stale_entity_max_override = bool(
        params.get("allow_stale_entity_max_override")
    )
    if dynamic_mode == "solar_surplus" and max_charge_amps_source != "default":
        allow_stale_entity_max_override = True

    # Resolve phases early for logging and start_amps capping
    resolved_phases = _get_phases_from_config(hass, config_entry, params)

    # Mode-specific parameters
    if dynamic_mode == "solar_surplus":
        min_battery_soc = get_solar_surplus_min_battery_soc(params)
        mode_params = {
            "household_buffer_kw": params.get("household_buffer_kw", 0.5),
            "surplus_calculation": params.get("surplus_calculation", "grid_based"),
            "min_battery_soc": min_battery_soc,
            "pause_below_soc": params.get("pause_below_soc", max(0, min_battery_soc - 10)),
            "sustained_surplus_minutes": params.get("sustained_surplus_minutes", 2),
            "stop_delay_minutes": params.get("stop_delay_minutes", 5),
            "dual_vehicle_strategy": params.get("dual_vehicle_strategy", "priority_first"),
            "allow_parallel_charging": params.get("allow_parallel_charging", False),
            "max_battery_charge_rate_kw": params.get("max_battery_charge_rate_kw", 5.0),
        }
        start_amps = 0  # Don't start immediately in solar surplus mode
        parallel_info = ""
        if mode_params["allow_parallel_charging"]:
            parallel_info = f", parallel_charging=enabled (battery_max={mode_params['max_battery_charge_rate_kw']}kW)"
        _LOGGER.info(
            f"⚡ Starting solar surplus EV charging: buffer={mode_params['household_buffer_kw']}kW, "
            f"min_soc={mode_params['min_battery_soc']}%, amps={min_charge_amps}-{max_charge_amps}A, "
            f"phases={resolved_phases}{parallel_info}"
        )
    else:
        # Battery target mode (existing behavior)
        target_battery_charge_kw = params.get(
            "target_battery_charge_kw",
            params.get("max_battery_discharge_kw", 5.0)  # Fallback for old param name
        )
        no_grid_import = params.get("no_grid_import", False)
        resolved_import_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
        max_grid_import_kw = 12.5 if resolved_import_kw is None else resolved_import_kw
        mode_params = {
            "target_battery_charge_kw": target_battery_charge_kw,
            "reserve_battery_charge": params.get("reserve_battery_charge", True),
            "no_grid_import": no_grid_import,
            "grid_import_tolerance_kw": params.get("grid_import_tolerance_kw", 0.1),
            "max_inverter_kw": params.get("max_inverter_kw", 10.0),
            "fixed_charge_amps": (
                min(
                    max_charge_amps,
                    _coerce_positive_int(params.get("fixed_charge_amps"))
                    or max_charge_amps,
                )
                if params.get("fixed_charge_amps") is not None
                else None
            ),
            "requested_fixed_charge_amps": (
                _coerce_positive_int(params.get("fixed_charge_amps"))
                if params.get("fixed_charge_amps") is not None
                else None
            ),
        }
        start_amps = min(
            max_charge_amps,
            _coerce_positive_int(params.get("start_amps"), max_charge_amps)
            or max_charge_amps,
        )
        if no_grid_import:
            inverter_max_amps = int((mode_params["max_inverter_kw"] * 1000) / (voltage * resolved_phases))
            start_amps = min(start_amps, inverter_max_amps)
        if defer_battery_target_start:
            start_amps = 0
        no_grid_info = f", no_grid_import=enabled (inverter={mode_params['max_inverter_kw']}kW)" if no_grid_import else ""
        _LOGGER.info(
            f"⚡ Starting dynamic EV charging: target_battery_charge={target_battery_charge_kw}kW, "
            f"max_grid_import={max_grid_import_kw}kW, amps={min_charge_amps}-{max_charge_amps}A, "
            f"phases={resolved_phases}{no_grid_info}"
        )

        optimizer_start_ceiling_amps = None
        if owner_mode == "smart_schedule":
            optimizer_start_ceiling_amps = _optimizer_ev_ceiling_amps(
                _optimizer_planned_ev_charge_kw(
                    hass, config_entry, vehicle_id
                ),
                voltage=voltage,
                phases=resolved_phases,
                min_amps=min_charge_amps,
                max_amps=max_charge_amps,
            )
            if optimizer_start_ceiling_amps is not None:
                # A fresh LP directive supersedes the deadline-only fixed
                # rate: the LP already carries the deadline shortfall penalty.
                mode_params["fixed_charge_amps"] = None
                mode_params["requested_fixed_charge_amps"] = None
                start_amps = min(start_amps, optimizer_start_ceiling_amps)
                if optimizer_start_ceiling_amps <= 0:
                    defer_battery_target_start = True
                    start_amps = 0

    # Get time window from context (passed from automation trigger)
    time_window_start = context.get("time_window_start") if context else None
    time_window_end = context.get("time_window_end") if context else None
    timezone = context.get("timezone", "UTC") if context else "UTC"

    # Validate and clamp the initial owned command before any physical start.
    # The command wrapper repeats this calculation under the site lock so a
    # concurrent trigger cannot double-spend the same phase headroom.
    if dynamic_mode == "battery_target" and not defer_battery_target_start:
        phase_safe_start_amps = await _phase_load_managed_target_amps(
            hass,
            config_entry,
            vehicle_id,
            start_amps,
            params,
        ) if _phase_load_management_applies(hass, config_entry, params) else start_amps
        if start_amps > 0 and phase_safe_start_amps <= 0:
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason="per-phase mains headroom is unavailable",
            )
            return False
        start_amps = phase_safe_start_amps

    # A Price Level takeover can keep an already charging Tessie loadpoint
    # running when its measured draw fits the new plan's initial limit. Use
    # the current vehicle report, not Solar Surplus's requested current or
    # a switch state that can lag the physical charger.
    handoff_observation = None
    solar_state = entry_vehicles.get(vehicle_id)
    solar_update_lock = _dynamic_ev_solar_update_locks.setdefault(
        f"{entry_id}:{vehicle_id}", asyncio.Lock()
    ) if solar_state and solar_state.get("active") and (
        solar_state.get("params", {}).get("dynamic_mode") == "solar_surplus"
    ) else None
    if (
        charger_type == "tesla"
        and dynamic_mode == "battery_target"
        and owner_family(owner_mode) == "price_level"
        and allow_takeover
        and params.get("require_physical_start_confirmation")
        and not mode_params["no_grid_import"]
        and not params.get("quick_control")
        and solar_update_lock is not None
        and not solar_update_lock.locked()
        and _lease_id == vehicle_id
        and _lease.get("owner_mode") == "solar_surplus"
    ):
        from ..tesla_ev_recovery import get_vehicle_route
        from .ev_ownership import get_ev_quick_control_obligation

        headroom = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
        route = get_vehicle_route(hass, config_entry, vehicle_id)
        if (
            (headroom is None or not headroom.lease)
            and get_ev_quick_control_obligation(hass, config_entry, vehicle_id) is None
            and (
                route is None
                or (
                    route.get("kind") == "ha"
                    and route.get("entity_id")
                    and (route.get("entity_identity") or {}).get("platform") == "tessie"
                    and not route.get("session_scope")
                    and not route.get("cleanup_only")
                )
            )
            and _tesla_transport_authority(
                hass, config_entry, {**params, "vehicle_vin": vehicle_id},
                operation="start",
            )()
            and not manual_stop_hold_reason(hass, config_entry, vehicle_id)
        ):
            command_entity = route["entity_id"] if route else None
            handoff_observation = _tessie_handoff_observation(
                hass, vehicle_id, command_entity, start_amps,
            )

    # A user Boost over a PowerSync session that is already charging the car
    # keeps that charge running.  Stopping it first and starting again does
    # not work on a Tesla: the unconfirmed Stop holds the command route, the
    # Start is refused, and the car is left stopped with the Boost lost.
    #
    # Smart Schedule switching between its grid and solar controllers while
    # the car charges (for example when a free-grid window ends) hands the
    # running charge over the same way: only the controller changes.
    boost_adoption_state = None
    boost_adoption_evidence = None
    adoptable_state = entry_vehicles.get(vehicle_id)
    # Only grid -> solar: the solar controller registers without a
    # start-time headroom gate that could fail after the old controller is
    # released. A pinned native (Fleet/Teslemetry) route is scoped to the old
    # lease and would refuse the solar controller's rate commands, so only a
    # BLE or unpinned route is adopted; everything else keeps stop-then-start.
    smart_schedule_switch = (
        owner_mode == "smart_schedule_solar_surplus"
        and dynamic_mode == "solar_surplus"
        and isinstance(_lease, dict)
        and _lease.get("owner_mode") == "smart_schedule"
    )
    if smart_schedule_switch:
        from ..tesla_ev_recovery import get_vehicle_route as _adoption_route

        _switch_route = _adoption_route(hass, config_entry, vehicle_id)
        smart_schedule_switch = (
            _switch_route is None or _switch_route.get("kind") == "ble"
        )
    # Price Level and Solar Surplus pass a running charge to each other the same
    # way (ticket 410). A settled native pin carries onto the new lease at the
    # next rate command; an unresolved or cleanup-only route does not.
    price_level_takeover = (
        dynamic_mode == "battery_target"
        and owner_family(owner_mode) == "price_level"
        and allow_takeover
        and isinstance(_lease, dict)
        and _lease.get("owner_mode") == "solar_surplus"
    )
    price_level_switch = price_level_handover or price_level_takeover
    if price_level_switch:
        from ..tesla_ev_recovery import get_vehicle_route as _price_level_route

        _running_route = _price_level_route(hass, config_entry, vehicle_id)
        price_level_switch = _running_route is None or (
            _running_route.get("kind") in {"ble", "ha"}
            and not _running_route.get("cleanup_only")
        )
    if (
        charger_type == "tesla"
        and (
            (
                dynamic_mode == "battery_target"
                and owner_mode == "boost"
                and params.get("_user_initiated") is True
            )
            or smart_schedule_switch
            or price_level_switch
        )
        and not params.get("quick_control")
        and handoff_observation is None
        and _lease_id == vehicle_id
        and isinstance(_lease, dict)
        and _lease.get("owner") == "powersync"
        and owner_family(_lease.get("owner_mode")) in {
            "smart_schedule", "solar_surplus", "price_level", "scheduled",
        }
        and isinstance(adoptable_state, dict)
        and adoptable_state.get("active")
        and adoptable_state.get("charging_started") is True
        and (adoptable_state.get("current_amps") or 0) > 0
        and not adoptable_state.get("transport_recovery_pending")
        and not manual_stop_hold_reason(hass, config_entry, vehicle_id)
        and (solar_update_lock is None or not solar_update_lock.locked())
    ):
        from .ev_ownership import get_ev_quick_control_obligation

        adoption_snapshot = _tesla_physical_charging_snapshot(
            hass, config_entry, vehicle_id, params,
        )
        if (
            get_ev_quick_control_obligation(hass, config_entry, vehicle_id) is None
            and adoption_snapshot.get("charging")
            and adoption_snapshot.get("measurements")
        ):
            boost_adoption_state = adoptable_state
            boost_adoption_evidence = ", ".join(
                sorted(adoption_snapshot["measurements"])
            )

    if price_level_handover and boost_adoption_state is None:
        # Price Level still owns the charge and stops it on its next check.
        _LOGGER.info(
            "Dynamic EV: Solar Surplus could not take over the running Price "
            "Level charge for %s",
            vehicle_id,
        )
        return False
    adopted_at_running_rate = False
    adopted_price_level = price_level_takeover and boost_adoption_state is not None
    if adopted_price_level:
        # Continue at the running current; the controller adjusts from there.
        # A lower limit for this plan is still sent below.
        running_amps = max(1, int(round(float(boost_adoption_state["current_amps"]))))
        adopted_at_running_rate = start_amps >= running_amps
        start_amps = min(start_amps, running_amps)

    # Stop any existing dynamic charging for this vehicle.  Record whether that
    # teardown actually commanded the charger off: cloud EV telemetry lags the
    # command by a poll interval, so the not-yet-settled aftermath of our own
    # stop must never read back as evidence that the car is already charging.
    teardown_report: Dict[str, Any] = {}
    teardown_params = {
        "vehicle_id": vehicle_id,
        "_physical_stop_report": teardown_report,
        "_user_initiated": bool(params.get("_user_initiated")),
        # A replacement finite obligation is persisted only after this
        # matching teardown succeeds.
        "_preserve_quick_control_obligation": True,
    }
    waiting_solar_handoff = (
        owner_mode == "smart_schedule" and allow_takeover
        and params.get("require_physical_start_confirmation") and not params.get("quick_control")
    ) or (owner_mode == "boost" and params.get("_user_initiated") is True)
    if (
        charger_type == "tesla" and dynamic_mode == "battery_target"
        and waiting_solar_handoff
        and solar_update_lock is not None and not solar_update_lock.locked()
        and _lease_id == vehicle_id and (_lease or {}).get("owner_mode") == "solar_surplus"
        and solar_state.get("charging_started") is False
        and solar_state.get("current_amps") == solar_state.get("target_amps") == 0
    ):
        # Hold the waiting Solar timer across the stopped check and teardown.
        teardown_params.update(
            _waiting_solar_handoff=owner_mode,
            _expected_state=solar_state, _expected_lease=_lease,
        )
        async with solar_update_lock:
            teardown_success = await _action_stop_ev_charging_dynamic(
                hass, config_entry, teardown_params,
            )
        if (
            not teardown_success or solar_state.get("active")
            or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not None
        ):
            if owner_mode == "boost":
                reason = "Solar Surplus handoff did not complete before Start"
                if isinstance(result := params.get("_boost_start_result"), dict):
                    result["not_submitted"] = reason
                else:
                    record_ev_command(
                        hass, config_entry, vehicle_id, command="start_boost",
                        success=False, reason=reason,
                    )
            return False
    elif boost_adoption_state is not None:
        # End the old session's control only; the car keeps charging.
        teardown_params.update(
            stop_charging=False,
            _expected_state=boost_adoption_state, _expected_lease=_lease,
        )
        if solar_update_lock is not None:
            async with solar_update_lock:
                teardown_success = await _action_stop_ev_charging_dynamic(
                    hass, config_entry, teardown_params,
                )
        else:
            teardown_success = await _action_stop_ev_charging_dynamic(
                hass, config_entry, teardown_params,
            )
        if (
            not teardown_success
            or boost_adoption_state.get("active")
            or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not None
        ):
            reason = (
                "the running charging session could not be handed to Boost"
                if owner_mode == "boost"
                else f"the running charging session could not be handed to {owner_mode}"
            )
            if isinstance(result := params.get("_boost_start_result"), dict):
                result["not_submitted"] = reason
            else:
                record_ev_command(
                    hass, config_entry, vehicle_id, command=f"start_{owner_mode}",
                    success=False, reason=reason,
                )
            return False
        _LOGGER.info(
            "Dynamic EV: %s is taking over %s while it charges (%s); "
            "no Stop is sent",
            "Boost" if owner_mode == "boost" else owner_mode,
            vehicle_id,
            boost_adoption_evidence,
        )
    elif handoff_observation is None:
        teardown_success = await _action_stop_ev_charging_dynamic(
            hass, config_entry, teardown_params,
        )
    else:
        def revalidate_handoff():
            nonlocal handoff_observation
            current_observation = _tessie_handoff_observation(
                hass, vehicle_id, command_entity, start_amps,
            )
            headroom = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
            if (
                not solar_state.get("active")
                or (headroom is not None and headroom.lease)
                or get_ev_quick_control_obligation(hass, config_entry, vehicle_id) is not None
                or manual_stop_hold_reason(hass, config_entry, vehicle_id)
                or get_vehicle_route(hass, config_entry, vehicle_id) != route
                or current_observation is None
                or current_observation.producer_identity != handoff_observation.producer_identity
            ):
                return False
            handoff_observation = current_observation
            return True

        teardown_params.update(
            stop_charging=False, _expected_state=solar_state, _expected_lease=_lease,
            _revalidate_handoff=revalidate_handoff,
        )
        # Keep the Solar timer and lease until the handoff is revalidated
        # after session history is saved.
        async with solar_update_lock:
            teardown_success = await _action_stop_ev_charging_dynamic(
                hass, config_entry, teardown_params,
            )
        if (
            not teardown_success
            or solar_state.get("active")
            or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not None
        ):
            _record_dynamic_start_refusal(
                hass, config_entry, vehicle_id, params,
                "the running Solar session could not be handed over"
                if not teardown_success or solar_state.get("active")
                else _start_authority_lost_reason(hass, config_entry, vehicle_id, owner_mode),
            )
            return False

    quick_control_obligation = None
    if params.get("quick_control") and params.get("expires_at"):
        # Keep an already accepted finite obligation and its timer intact while
        # the previous session is being torn down.  Only replace it after the
        # matching old stop has returned successfully, immediately before the
        # first positive actuator await below.
        from .ev_ownership import (
            async_begin_ev_quick_control_obligation,
            get_ev_quick_control_obligation,
        )

        previous_obligation = get_ev_quick_control_obligation(
            hass, config_entry, vehicle_id
        )
        if previous_obligation is not None and not teardown_success:
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason="previous finite EV cleanup could not be confirmed",
            )
            return False
        if charger_type == "tesla":
            # A dead pin would make the binding below capture no producer.
            await _tesla_release_dead_route_before_finite_obligation(
                hass, config_entry, {**params, "vehicle_vin": vehicle_id})
            # The predispatch crash window has no transport journal yet. Pin
            # the configured pairing and every currently selected producer so
            # reload cleanup cannot silently follow a rebounded alias/entity.
            params["_quick_control_binding"] = await _tesla_quick_control_binding(
                hass,
                config_entry,
                params,
                vehicle_id,
            )
            # The binding helper may await native entity discovery. Recheck
            # immediately after that await so a registry/config rebound is a
            # known predispatch refusal rather than a stale cleanup pin.
            if not _tesla_quick_control_binding_current(
                hass, config_entry, params
            ):
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason=_tesla_quick_control_binding_refusal(hass, config_entry, params),
                )
                return False
        quick_control_obligation = await async_begin_ev_quick_control_obligation(
            hass,
            config_entry,
            vehicle_id,
            params,
            reason=params.get("reason") or "Manual EV charging",
        )
        if quick_control_obligation is None:
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason="finite EV cleanup obligation could not be persisted",
            )
            return False
        if charger_type == "tesla" and not _tesla_quick_control_binding_current(
            hass, config_entry, params
        ):
            from .ev_ownership import clear_ev_quick_control_obligation

            clear_ev_quick_control_obligation(
                hass,
                config_entry,
                vehicle_id,
                expected_token=quick_control_obligation.get("obligation_id"),
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=_tesla_quick_control_binding_refusal(hass, config_entry, params),
            )
            return False
    self_stopped_during_teardown = bool(
        teardown_report.get("physical_stop_vehicle_ids")
    )
    registration_authority = (
        _tesla_transport_authority(
            hass,
            config_entry,
            {**params, "vehicle_vin": vehicle_id},
            operation="start",
        )
        if charger_type == "tesla" else lambda: True
    )

    async def _compensate_late_positive_start() -> None:
        """Contain a Start that completed after its owner was revoked."""
        from .ev_ownership import (
            async_begin_ev_quick_control_obligation,
            clear_ev_quick_control_obligation,
            get_ev_quick_control_obligation,
        )

        obligation = get_ev_quick_control_obligation(
            hass, config_entry, vehicle_id
        )
        obligation_cancelled = False
        if params.get("quick_control") and params.get("expires_at") and obligation is None:
            # A synchronous priority Stop may have completed and cleared the
            # original finite obligation while this opaque Start was awaiting
            # its provider. Recreate the original deadline before compensating
            # so an accepted late Start cannot escape cleanup on reload.
            try:
                obligation = await async_begin_ev_quick_control_obligation(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                    reason=params.get("reason") or "Late EV start compensation",
                )
            except asyncio.CancelledError:
                # Persistence cancellation must not suppress the exact-owned
                # compensating Stop.  Finish that cleanup below and preserve
                # the original cancellation after the physical attempt.
                obligation_cancelled = True
            except Exception:
                # A failed save is a durable admission failure, but the
                # provider Start may already have been accepted.  Always run
                # the exact cleanup path before returning the failure.
                obligation = None
        cleanup_params = {
            **params,
            "vehicle_id": vehicle_id,
            "vehicle_vin": vehicle_id,
            "_force_tesla_stop_request": True,
            "_ev_cleanup_only": charger_type == "tesla",
            "stop_untracked": True,
            "manual_stop": True,
            "stop_reason": "Start completed after EV authority was revoked",
        }
        try:
            stop_coro = _action_stop_ev_charging(
                hass, config_entry, cleanup_params
            )
            # If obligation persistence was itself cancelled, shield the
            # compensating Stop so that cancellation cannot leave an accepted
            # late Start uncontained.
            stop_result = await (
                asyncio.shield(stop_coro) if obligation_cancelled else stop_coro
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            stop_result = False

        if obligation is None and params.get("quick_control") and params.get("expires_at"):
            # The priority Stop may have cleared the old obligation.  Retry
            # the original finite cleanup record after the physical
            # compensation, without ever replaying positive work.  Failure
            # leaves the command outcome unknown and is retried on reload by
            # the normal durable journal path when persistence is available.
            async def _retry_obligation() -> dict[str, Any] | None:
                try:
                    return await async_begin_ev_quick_control_obligation(
                        hass,
                        config_entry,
                        vehicle_id,
                        params,
                        reason=params.get("reason") or "Late EV start compensation",
                    )
                except BaseException:
                    return None

            obligation = await asyncio.shield(_retry_obligation())
        if stop_result is True and obligation is not None:
            clear_ev_quick_control_obligation(
                hass,
                config_entry,
                vehicle_id,
                expected_token=obligation.get("obligation_id"),
            )
        if obligation_cancelled:
            raise asyncio.CancelledError

    initial_battery_acceptance_learner: Dict[str, Any] = {}
    initial_amps_pre_set = adopted_at_running_rate
    deferred_observed_amps: Optional[int] = None
    transport_pending = False

    # The first physical command must respect the same measured site budget
    # as periodic dynamic updates.  Tesla needs a separate rate write before
    # its start command; Sigenergy's charger abstraction writes the safe rate
    # and starts atomically in the branch below.
    if initial_site_headroom_start and not defer_battery_target_start:
        live_status = await _get_initial_smart_schedule_live_status(
            hass,
            config_entry,
        )
        initial_amps = _initial_smart_schedule_battery_target_amps(
            live_status,
            max_grid_import_kw=max_grid_import_kw,
            target_battery_charge_kw=_resolve_battery_reservation_kw(
                session_target_kw=target_battery_charge_kw,
                reserve_battery_charge=(
                    params.get("reserve_battery_charge", True)
                    and not params.get("home_battery_window")
                ),
                planned_charge_kw=_optimizer_planned_battery_charge_kw(
                    hass,
                    config_entry,
                ),
                max_battery_charge_rate_kw=params.get(
                    "max_battery_charge_rate_kw"
                ),
            ),
            min_amps=min_charge_amps,
            max_amps=max_charge_amps,
            voltage=voltage,
            phases=resolved_phases,
            acceptance_learner=initial_battery_acceptance_learner,
        )
        if initial_amps is not None and optimizer_start_ceiling_amps is not None:
            initial_amps = min(initial_amps, optimizer_start_ceiling_amps)
        if initial_amps is None:
            reason = "live site power is unavailable or invalid"
            _LOGGER.info("Dynamic EV: start waiting for %s", reason)
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False
        if initial_amps <= 0:
            reason = (
                "site import headroom is below the configured "
                f"{min_charge_amps}A minimum"
            )
            _LOGGER.info("Dynamic EV: start waiting because %s", reason)
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False
        start_amps = initial_amps
        if charger_type == "tesla":
            initial_amps_pre_set = await _set_vehicle_amps(
                hass,
                config_entry,
                vehicle_id,
                start_amps,
                params,
            )
            if initial_amps_pre_set:
                start_amps = _phase_applied_amps(params, start_amps)
            elif params.get("_tesla_transport_recovery_pending"):
                transport_pending = True
            else:
                reason = f"could not pre-set the safe initial rate to {start_amps}A"
                if params.get("_rate_refusal_reason"):
                    reason = f"{reason}: {params['_rate_refusal_reason']}"
                elif initial_amps_pre_set is None:
                    reason = f"{reason}: the rate command's outcome is unconfirmed"
                else:
                    reason = f"{reason}: no reason was reported by the rate path"
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason=reason,
                )
                return False

    # For battery_target mode, start EV charging immediately
    # For solar_surplus mode, we wait for sufficient surplus before starting
    if dynamic_mode == "battery_target":
        if transport_pending:
            start_success = None
        elif defer_battery_target_start:
            start_success = True
            if not self_stopped_during_teardown:
                observed_amps = await _observed_owned_charge_amps(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )
                if observed_amps is not None and observed_amps > 0.5:
                    deferred_observed_amps = max(
                        1,
                        int(round(observed_amps)),
                    )
            if deferred_observed_amps is not None:
                _LOGGER.info(
                    "Dynamic EV: Deferring %s at the optimizer's 0A ceiling; "
                    "fresh physical telemetry shows %dA, so the managed "
                    "session will reconcile it on the next controller update",
                    vehicle_id,
                    deferred_observed_amps,
                )
            else:
                _LOGGER.info(
                    "Dynamic EV: Deferring %s until the active site controller "
                    "allocates shared grid headroom",
                    vehicle_id,
                )
        elif charger_type in ("ocpp", "generic", "zaptec", "sigenergy") or _is_ha_native_charger_type(charger_type):
            start_params = dict(params)
            if _prioritise_switch_only_price_level(hass, config_entry, params):
                start_amps = max_charge_amps
                start_params["max_charge_amps"] = max_charge_amps
            if charger_type == "sigenergy":
                start_params["_sigenergy_start_after_rate_limit"] = True
            pending_starts = None
            if charger_type == "generic" and start_params.get("require_physical_start_confirmation"):
                pending_starts = hass.data.setdefault(DOMAIN, {}).setdefault(
                    entry_id, {}
                ).setdefault("_pending_generic_ev_starts", {})
                pending_start_marker = {"cancelled": False}
                start_params["_generic_pending_start"] = pending_start_marker
                pending_starts[vehicle_id] = pending_start_marker
            try:
                start_success = await _set_vehicle_amps(
                    hass, config_entry, vehicle_id, start_amps, start_params
                )
                if start_success and start_params.get("_zaptec_pending_start"):
                    params["_zaptec_pending_start"] = True
            finally:
                if (
                    pending_starts is not None
                    and pending_starts.get(vehicle_id)
                    is start_params.get("_generic_pending_start")
                ):
                    pending_starts.pop(vehicle_id, None)
            if start_success:
                start_amps = _phase_applied_amps(start_params, start_amps)
            if not start_success:
                _LOGGER.info(
                    "Dynamic EV: Could not set charger to %sA and start %s charging",
                    start_amps,
                    charger_type,
                )
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason="current limit or physical start failed",
                )
                return False
        else:
            require_physical_confirmation = bool(
                params.get("require_physical_start_confirmation")
                and charger_type == "tesla"
            )
            confirmation_baseline = None
            already_physically_charging = False
            command_started_at = None
            if require_physical_confirmation and handoff_observation is None:
                confirmation_baseline = _tesla_physical_charging_snapshot(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )
                # Adopting a car that is genuinely already charging skips the
                # physical start *and* short-circuits this confirmation gate.
                # That is only safe when PowerSync did not just command this
                # charger off: after our own teardown stop the pre-stop
                # telemetry still reads "charging", so the recovery branch
                # would suppress the start command entirely and then confirm
                # it from stale evidence.  Fail closed to the normal
                # start-then-confirm path, which retries with bounded backoff.
                already_physically_charging = bool(
                    confirmation_baseline["charging"]
                    and confirmation_baseline["measurements"]
                    and not self_stopped_during_teardown
                )
                command_started_at = datetime.now().astimezone()

            start_params = dict(params)
            start_params["amps"] = start_amps
            if (
                handoff_observation is not None
                or already_physically_charging
                or boost_adoption_state is not None
            ):
                start_success = True
                _LOGGER.info(
                    "Dynamic EV: %s was already physically charging; "
                    "recovering it into the managed %s session",
                    vehicle_id,
                    owner_mode,
                )
            else:
                start_success = await _action_start_ev_charging(
                    hass,
                    config_entry,
                    start_params,
                    context,
                )
            if start_success is None and (start_params.get("_tesla_transport_recovery_pending")
                    or start_params.get("_tesla_physical_confirmation_pending")):
                transport_pending = True
            elif not start_success:
                _LOGGER.info("Dynamic EV: Could not start EV charging (vehicle may be disconnected)")
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason=start_params.get("_tesla_ble_car_refusal") or "physical start failed",
                )
                return False

            # The native producer is selected in a copied Start parameter set.
            # Carry its exact entity and registry binding into the cleanup
            # context even if the owner was revoked during the await.
            for key in (
                "_tesla_command_entity_id",
                "_tesla_native_command_identity",
            ):
                if start_params.get(key):
                    params[key] = start_params[key]

            # A priority Stop can revoke the captured owner while this Start
            # is awaiting a provider response. Do not apply a rate/limit or
            # register a new session after that late completion; contain the
            # exact vehicle first and leave any unknown outcome fail-closed.
            if not registration_authority():
                # An adopted charge sent no Start, so there is none to undo.
                if handoff_observation is None and boost_adoption_state is None:
                    await _compensate_late_positive_start()
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason="physical start completed after EV authority was revoked",
                )
                return False

            if quick_control_obligation:
                from .ev_ownership import update_ev_quick_control_obligation

                update_ev_quick_control_obligation(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )

            # Set initial amps through the charger abstraction so OCPP and generic
            # chargers do not fall back to the Tesla-only amperage path.
            if not initial_amps_pre_set and not transport_pending:
                amps_success = await _set_vehicle_amps(
                    hass, config_entry, vehicle_id, start_amps, params
                )
                applied_start_amps = _phase_applied_amps(
                    params, start_amps, native_rate_accepted=bool(amps_success)
                )
                if amps_success or applied_start_amps != start_amps:
                    start_amps = applied_start_amps
                elif handoff_observation is not None:
                    start_amps = max(1, round(handoff_observation.charger_actual_current))
                if not amps_success:
                    # This is expected - Tesla reports lower max amps until charging actually starts
                    _LOGGER.debug(f"Dynamic EV: Could not set initial amps to {start_amps}A (will adjust once charging starts)")

            if (require_physical_confirmation or start_params.get("_tesla_start_live_read_required")) and not transport_pending:
                if handoff_observation is not None:
                    confirmed = True
                    evidence = f"Tessie reported {handoff_observation.charger_actual_current:g}A"
                elif boost_adoption_state is not None:
                    confirmed = True
                    evidence = boost_adoption_evidence
                elif already_physically_charging:
                    confirmed = True
                    evidence = ", ".join(
                        sorted(confirmation_baseline["measurements"])
                    )
                else:
                    confirmed, evidence = await _wait_for_tesla_physical_start(
                        hass,
                        config_entry,
                        vehicle_id,
                        start_params,
                        confirmation_baseline or {},
                        command_started_at or datetime.now().astimezone(),
                    )
                if not confirmed and start_params.get("_tesla_allow_plan_recovery"):
                    transport_pending = True
                elif not confirmed:
                    stop_success = await _action_stop_ev_charging(
                        hass,
                        config_entry,
                        {
                            **params,
                            "vehicle_id": vehicle_id,
                            "vehicle_vin": vehicle_id,
                            # A normal automated Tesla stop deliberately skips
                            # vehicles reported stopped or away. This request
                            # reconciles an accepted start whose telemetry may
                            # be stale, so it must reach the exact-VIN command
                            # path instead of trusting those suppressors.
                            "_force_tesla_stop_request": True,
                        },
                    )
                    stop_outcome = (
                        "accepted"
                        if stop_success
                        else "failed or was not accepted"
                    )
                    reason = (
                        "start request accepted but physical charging was not "
                        f"confirmed: {evidence}; compensating stop request "
                        f"{stop_outcome}"
                    )
                    _LOGGER.warning(
                        "Dynamic EV: %s for %s; no timer, session, or ownership "
                        "was created",
                        reason,
                        vehicle_id,
                    )
                    record_ev_command(
                        hass,
                        config_entry,
                        vehicle_id,
                        command=f"start_{owner_mode}",
                        success=False,
                        reason=reason,
                    )
                    return False
                if confirmed:
                    _LOGGER.info(
                        "Dynamic EV: Confirmed physical Tesla charging for %s (%s)",
                        vehicle_id,
                        evidence,
                    )
                still_allowed, _lease_id, _lease, block_reason = (
                    can_claim_ev_ownership(
                        hass,
                        config_entry,
                        vehicle_id,
                        owner_mode=owner_mode,
                        allow_takeover=allow_takeover,
                    )
                )
                if not still_allowed:
                    reason = (
                        block_reason
                        or "another EV mode claimed the loadpoint during start confirmation"
                    )
                    _LOGGER.info(
                        "Dynamic EV: Physical charging confirmed for %s but %s; "
                        "leaving charging command-neutral",
                        vehicle_id,
                        reason,
                    )
                    record_ev_command(
                        hass,
                        config_entry,
                        vehicle_id,
                        command=f"start_{owner_mode}",
                        success=False,
                        reason=reason,
                    )
                    return False

    if charger_type == "generic":
        still_allowed, _lease_id, _lease, block_reason = can_claim_ev_ownership(
            hass, config_entry, vehicle_id,
            owner_mode=owner_mode, allow_takeover=allow_takeover,
        )
        if not still_allowed:
            # A different controller owns the loadpoint now. Do not overwrite
            # its lease or stop its charging after our readback wait.
            record_ev_command(
                hass, config_entry, vehicle_id,
                command=f"start_{owner_mode}", success=False,
                reason=block_reason or "ownership changed during Generic start confirmation",
            )
            return False

    if not registration_authority():
        _record_dynamic_start_refusal(
            hass, config_entry, vehicle_id, params,
            _start_authority_lost_reason(hass, config_entry, vehicle_id, owner_mode),
        )
        return False

    # Create the periodic update callback for this vehicle
    async def periodic_update(now) -> None:
        await _dynamic_ev_update(hass, config_entry, entry_id, vehicle_id)

    # Use faster update interval for BLE (no API rate limits) vs Fleet API
    ev_config = _get_ev_config(config_entry)
    ble_prefix = ev_config.get("ble_prefix", "")
    use_ble = _is_ble_available(hass, ble_prefix) if ble_prefix else False
    tbt_prefix = _resolve_teslemetry_bt_prefix(hass)
    use_tbt = _is_teslemetry_bt_available(hass, tbt_prefix)
    use_bt = use_ble or use_tbt
    update_interval = 10 if use_bt else 30
    _LOGGER.debug(f"Dynamic EV update interval: {update_interval}s (BLE={use_ble}, teslemetry_bt={use_tbt})")

    cancel_timer = async_track_time_interval(
        hass,
        periodic_update,
        timedelta(seconds=update_interval),
    )

    # Build full params dict
    full_params = {
        "dynamic_mode": dynamic_mode,
        "owner_mode": owner_mode,
        "vehicle_vin": params.get("vehicle_vin"),
        "vehicle_name": params.get("vehicle_name"),
        "min_charge_amps": min_charge_amps,
        "configured_max_charge_amps": params.get(
            "configured_max_charge_amps",
            params.get("max_charge_amps"),
        ),
        "max_charge_amps": max_charge_amps,
        "max_charge_amps_source": max_charge_amps_source,
        "allow_stale_entity_max_override": allow_stale_entity_max_override,
        "prefer_vin_scoped_current_control": bool(
            params.get("prefer_vin_scoped_current_control")
        ),
        "voltage": voltage,
        "phases": _get_phases_from_config(hass, config_entry, params),
        "stop_outside_window": stop_outside_window,
        "time_window_start": time_window_start,
        "time_window_end": time_window_end,
        "timezone": timezone,
        "charger_type": charger_type,
        "zaptec_pending_start": bool(params.get("_zaptec_pending_start")),
        **mode_params,
        # Resolve site settings again on each tick. Keep only the session's
        # explicit ceiling here so a live setting change can take effect.
        "max_grid_import_kw": params.get("max_grid_import_kw"),
        "_last_tesla_site_import_kw": params.get("_last_tesla_site_import_kw"),
        # Pass through generic charger entities if present
        "charger_switch_entity": params.get("charger_switch_entity"),
        "charger_amps_entity": params.get("charger_amps_entity"),
        "charger_status_entity": params.get("charger_status_entity"),
        "charger_power_entity": params.get("charger_power_entity"),
        "tesla_charge_current_entity": params.get(
            "tesla_charge_current_entity"
        ),
        "tesla_charging_state_entity": params.get(
            "tesla_charging_state_entity"
        ),
        "ocpp_charger_id": params.get("ocpp_charger_id"),
        "sigenergy_charger_host": params.get("sigenergy_charger_host"),
        "sigenergy_charger_port": params.get("sigenergy_charger_port"),
        "sigenergy_charger_slave_id": params.get("sigenergy_charger_slave_id"),
        "sigenergy_charger_type": params.get("sigenergy_charger_type"),
        "sigenergy_charger_charge_power_limit_entity": params.get(
            "sigenergy_charger_charge_power_limit_entity"
        ),
        "sigenergy_charger_discharge_power_limit_entity": params.get(
            "sigenergy_charger_discharge_power_limit_entity"
        ),
        # Manual and Boost sessions opt into the shared phase budget explicitly;
        # the periodic controller needs the flag on the stored params to keep
        # clamping their rate on every later tick.
        "phase_load_management_required": bool(
            params.get("phase_load_management_required")
        ),
        "phase_requested_amps": params.get("phase_requested_amps"),
        "require_physical_start_confirmation": params.get("require_physical_start_confirmation", False),
    }
    if "_boost_start_deadline" in params:
        full_params["_boost_start_deadline"] = params["_boost_start_deadline"]
    if "expires_at" in params:
        full_params["expires_at"] = params["expires_at"]
    if "quick_control" in params:
        full_params["quick_control"] = params["quick_control"]
    if "duration_minutes" in params:
        full_params["duration_minutes"] = params["duration_minutes"]
    full_params = _with_sigenergy_charger_capabilities(config_entry, full_params, hass)

    # Initialize entry-level state dict if needed
    if entry_id not in _dynamic_ev_state:
        _dynamic_ev_state[entry_id] = {}

    # Store vehicle-specific state
    # Read entity max for Tesla chargers to avoid over-reporting amps
    # Note: Tesla reports max=16A when car is idle; real max (e.g. 32A for wall connector)
    # only appears once charging starts. We apply a preliminary cap here and re-check later.
    if charger_type == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID:
        try:
            entity = await _get_tesla_ev_entity(
                hass,
                r"number\..*(charging_amps|charge_current)(?:_\d+)?$",
                vehicle_id,
            )
            if entity:
                entity_state = hass.states.get(entity)
                if entity_state:
                    entity_max = int(entity_state.attributes.get("max", max_charge_amps))
                    if (
                        entity_max < full_params.get("max_charge_amps", 32)
                        and full_params.get("allow_stale_entity_max_override")
                    ):
                        _LOGGER.debug(
                            "Skipping Tesla idle entity max cap %dA; "
                            "using configured max %dA from %s",
                            entity_max,
                            full_params.get("max_charge_amps", 32),
                            full_params.get("max_charge_amps_source", "params"),
                        )
                    elif entity_max < full_params.get("max_charge_amps", 32):
                        _LOGGER.info(
                            f"Preliminary cap: max_charge_amps to {entity_max}A "
                            f"(will re-check after charging starts)"
                        )
                        full_params["max_charge_amps"] = entity_max
        except Exception:
            pass

    recovered_continuation_amps = None
    if dynamic_mode == "solar_surplus" and boost_adoption_state is not None:
        # An adopted running charge continues at the previous controller's
        # current; the solar controller adjusts it from there.
        recovered_continuation_amps = max(
            1, int(round(float(boost_adoption_state.get("current_amps") or 0)))
        )
    elif dynamic_mode == "solar_surplus":
        recovered_continuation_amps = (
            _consume_recovered_solar_surplus_continuation_amps(
                hass,
                config_entry,
                vehicle_id,
                full_params,
            )
        )
        if full_params.pop("_tesla_native_resume_rejected", False):
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason="persisted native Solar producer identity is unavailable",
            )
            return False
    initial_current_amps = (
        recovered_continuation_amps
        if recovered_continuation_amps is not None
        else (
            deferred_observed_amps
            if deferred_observed_amps is not None
            else start_amps
        )
    )
    recovered_continuation = recovered_continuation_amps is not None

    _dynamic_ev_state[entry_id][vehicle_id] = {
        "active": True,
        "params": full_params,
        "current_amps": initial_current_amps,
        "target_amps": initial_current_amps,
        # The first loop tick must not re-spend headroom from a site
        # reading measured before this start rate (ticket 220).
        "_ev_rate_changed_at": (
            datetime.now(dt_timezone.utc) if initial_current_amps else None
        ),
        "cancel_timer": cancel_timer,
        "priority": priority,
        "paused": False,
        "paused_reason": None,
        "charging_started": (
            not transport_pending and (recovered_continuation
            or deferred_observed_amps is not None
            or (dynamic_mode == "battery_target" and not defer_battery_target_start))
        ),
        "external_start_detection_armed": (
            dynamic_mode == "solar_surplus" and not recovered_continuation
        ),
        "external_manual_override": False,
        "entity_max_rechecked": False,  # Re-check Tesla entity max after charging starts
        "allocated_surplus_kw": 0,
        "_battery_acceptance_learner": initial_battery_acceptance_learner,
        "reason": (
            "Continued the running charge on solar"
            if recovered_continuation and boost_adoption_state is not None
            else "Recovered Solar Surplus session after Home Assistant restart"
            if recovered_continuation
            else ""
        ),
        "vehicle_name": full_params.get("vehicle_name"),
        "session_id": None,  # Will be set when session tracking starts
        # Start-time rate writes are still settling at the first ticks.
        "rate_command_at": time.time(),
    }
    if transport_pending:
        _mark_tesla_plan_pending(_dynamic_ev_state[entry_id][vehicle_id], start_amps)
        _dynamic_ev_state[entry_id][vehicle_id]["last_physical_restart_attempt_at"] = datetime.now().astimezone()
    if quick_control_obligation:
        obligation_timer = hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
            "_ev_quick_control_timers", {}
        ).get(vehicle_id)
        if obligation_timer is not None:
            _dynamic_ev_state[entry_id][vehicle_id]["quick_stop_timer"] = obligation_timer
    registered_state = _dynamic_ev_state[entry_id][vehicle_id]
    if owner_mode == "scheduled" and charger_type == "tesla" and registered_state["charging_started"]:
        registered_state["last_start_command_at"] = datetime.now().astimezone()

    def registration_is_current():
        return (_dynamic_ev_state.get(entry_id, {}).get(vehicle_id) is registered_state
                and registered_state.get("active") and registration_authority())

    def registration_lost_reason() -> str:
        if _dynamic_ev_state.get(entry_id, {}).get(vehicle_id) is not registered_state:
            return "another start or stop replaced this session before it began"
        if not registered_state.get("active"):
            return "this session was stopped before it began"
        return "Tesla command authority for this vehicle changed before the start"

    def discard_registration(*, refused: bool = False):
        reason = registration_lost_reason() if refused else None
        if callable(cancel_timer):
            cancel_timer()
        if _dynamic_ev_state.get(entry_id, {}).get(vehicle_id) is registered_state:
            registered_state["active"] = False
            _dynamic_ev_state[entry_id].pop(vehicle_id, None)
        if reason:
            _record_dynamic_start_refusal(hass, config_entry, vehicle_id, params, reason)

    # Start charging session tracking
    session_manager = None
    try:
        from .ev_charging_session import get_session_manager
        session_manager = get_session_manager()
        if session_manager and not (owner_mode == "scheduled" and transport_pending):
            initial_soc = await _ev_session_soc(hass, config_entry, vehicle_id, params)
            if not registration_is_current():
                discard_registration(refused=True)
                return False

            session = await session_manager.start_session(
                vehicle_id=vehicle_id,
                mode=owner_mode,
                start_soc=initial_soc,
            )
            if not registration_is_current():
                discard_registration(refused=True)
                return False
            registered_state["session_id"] = session.id
            _LOGGER.info(f"📊 Started charging session {session.id}")
    except asyncio.CancelledError:
        discard_registration()
        raise
    except Exception as e:
        _LOGGER.debug(f"Could not start session tracking: {e}")

    async def _end_registered_session(reason: str) -> None:
        tracked_session_id = registered_state.get("session_id")
        if session_manager is None or not tracked_session_id:
            return
        try:
            await session_manager.end_session(
                vehicle_id=vehicle_id,
                reason=reason,
                expected_session_id=tracked_session_id,
            )
        except Exception as err:
            _LOGGER.debug(
                "Dynamic EV: could not end rejected session %s: %s",
                tracked_session_id,
                err,
            )

    if not registration_is_current():
        discard_registration(refused=True)
        return False
    session_id = registered_state.get("session_id")
    if transport_pending and owner_mode == "scheduled":
        # A native route is bound to the whole lease, including its session ID.
        # Reserve the ID now; open its history only when the vehicle confirms.
        session_id = str(uuid4())
    ownership = claim_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        owner_mode=owner_mode,
        session_id=session_id,
        reason=_dynamic_ev_state[entry_id][vehicle_id].get("reason") or None,
        command=(
            f"resume_{owner_mode}"
            if recovered_continuation
            else f"start_{owner_mode}"
        ),
        success=not transport_pending,
        extra={
            "charger_type": charger_type,
            # A fresh physical observation is runtime truth, not a command.
            # Keep the deferred LP directive as the last commanded value so
            # restart recovery cannot misrepresent an observed 32A draw as a
            # rate PowerSync issued.
            "last_commanded_amps": (
                start_amps
                if deferred_observed_amps is not None
                else initial_current_amps
            ),
            "quick_control": full_params.get("quick_control"),
            "duration_minutes": full_params.get("duration_minutes"),
            "expires_at": full_params.get("expires_at"),
        },
    )
    _dynamic_ev_state[entry_id][vehicle_id]["ownership"] = ownership

    async def _rollback_registered_session(reason: str) -> None:
        # End only the session created by this registration.  The active
        # session manager and ownership lease may have been replaced while the
        # native route handoff awaited provider I/O.
        await _end_registered_session(reason)
        _lease_id, current_ownership = get_ev_ownership(
            hass, config_entry, vehicle_id
        )
        if (
            _dynamic_ev_state.get(entry_id, {}).get(vehicle_id) is not registered_state
            or current_ownership is not ownership
        ):
            return
        discard_registration()
        release_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason=reason,
        )

    # A restored Solar session may have a valid physical charge but a native
    # route still pinned to the pre-reload ownership lease. Rebind that exact
    # producer before the periodic controller can issue a positive Rate. This
    # is deliberately separate from the normal post-Start bind: no new native
    # Start occurred in the recovered continuation path.
    native_resume_route = full_params.pop("_tesla_native_resume_route", None)
    if recovered_continuation and isinstance(native_resume_route, Mapping):
        from ..tesla_ev_recovery import async_rebind_native_session_route

        try:
            native_bound = await async_rebind_native_session_route(
                hass,
                config_entry,
                vehicle_id,
                entity_id=native_resume_route.get("entity_id"),
                expected_identity=native_resume_route.get("entity_identity"),
                mode="positive_resume",
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                _rollback_registered_session("Solar native route handoff cancelled")
            )
            raise
        except Exception:
            native_bound = False
        if not native_bound:
            await _rollback_registered_session("Solar native route handoff rejected")
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason="persisted native Solar producer could not be rebound",
            )
            return False

    # Ownership is intentionally claimed after the provider Start and initial
    # rate write. If Start used a native Fleet/Teslemetry entity, persist that
    # exact producer now that the session lease exists. A failed handoff keeps
    # the session on the recovery path instead of allowing a later tick to
    # select BLE as a competing writer.
    native_entity = params.get("_tesla_command_entity_id")
    if charger_type == "tesla" and native_entity:
        from ..tesla_ev_recovery import async_bind_native_session_route

        native_bound = await async_bind_native_session_route(
            hass,
            config_entry,
            vehicle_id,
            native_entity,
            expected_identity=params.get("_tesla_native_command_identity"),
        )
        if not native_bound:
            transport_pending = True
            _mark_tesla_plan_pending(
                _dynamic_ev_state[entry_id][vehicle_id],
                initial_current_amps,
            )

    # Also store in hass.data for access from other places (for API endpoints)
    if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
        hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = _dynamic_ev_state[entry_id]

    mode_label = "solar surplus" if dynamic_mode == "solar_surplus" else "battery target"
    zaptec_start_pending = full_params["zaptec_pending_start"]
    start_status = "started"
    if transport_pending:
        start_status = "waiting for Tesla command recovery"
    elif zaptec_start_pending:
        start_status = "armed; waiting for charger power"
    _LOGGER.info(
        "Dynamic EV charging %s (%s mode, vehicle=%s)",
        start_status,
        mode_label, vehicle_id,
    )

    # Send push notification if enabled
    # For solar_surplus mode, skip the immediate notification — a notification will be
    # sent when charging actually starts (after conditions are met) in _dynamic_ev_update
    notify_on_start = params.get("notify_on_start", True)
    if (
        notify_on_start
        and dynamic_mode != "solar_surplus"
        and not adopted_price_level
        and not (transport_pending or zaptec_start_pending)
    ):
        try:
            # Look up vehicle name from VIN, fallback to param or truncated VIN
            vehicle_name = params.get("vehicle_name")
            if not vehicle_name and vehicle_id:
                vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
            if not vehicle_name:
                vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
            await _send_expo_push(
                hass,
                "EV Charging",
                f"{vehicle_name} started",
                notification_type="ev_charge_started",
            )
        except Exception as e:
            _LOGGER.debug(f"Could not send start notification: {e}")

    return True


def _solar_controller_waited_without_start(state: dict) -> bool:
    """Distinguish a waiting session from a submitted or interrupted Start."""
    return (
        state.get("active") is True
        and state.get("charging_started") is False
        and state.get("current_amps") == state.get("target_amps") == 0
        and not any(state.get(key) for key in (
            "last_physical_restart_attempt_at", "last_start_command_at",
            "transport_recovery_pending", "stop_outcome", "external_manual_override",
        ))
    )


def _waiting_ble_tesla_is_stopped(hass, entry, vehicle_id, state) -> bool:
    """Prove that a waiting BLE-only solar controller needs no BLE Stop.

    Used by Solar Surplus and Smart Schedule's solar priority. The proof needs a
    fresh native power packet from the vehicle's own bridge pairing Stopped with
    0 kW, so a stale or unpaired "Stopped" still gets a real Stop.
    """
    from ..tesla_ble_recovery_status import ble_recovery_status
    from ..tesla_ev_recovery import (
        current_vehicle_generation, get_vehicle_route, recovery_control_allowed,
    )

    config = {**entry.data, **entry.options}
    if (
        config.get(CONF_EV_PROVIDER) != EV_PROVIDER_TESLA_BLE
        or not vehicle_id.startswith("ble_")
        or not _solar_controller_waited_without_start(state)
    ):
        return False
    prefix = vehicle_id[4:]
    if prefix not in resolve_ble_prefixes(hass, config) or not recovery_control_allowed(
        hass, entry, vehicle_id, current_vehicle_generation(hass, entry, vehicle_id), "start",
    ):
        return False
    route = get_vehicle_route(hass, entry, vehicle_id)
    if route is not None and (
        route.get("kind") != "ble" or route.get("prefix") != prefix or route.get("cleanup_only")
    ):
        return False
    history = ble_recovery_status(hass, entry)
    return (
        history.get("success") is True
        and history.get("recovery", {}).get("required") is False
        and _ble_bridge_proves_stopped(hass, prefix) is not None
    )


def _ble_bridge_proves_stopped(hass, prefix: str | None) -> datetime | None:
    """Return when the car's own bridge proved it Stopped at 0 kW, else None.

    One rule for every path that skips Stop for a waiting car:
    - Native bridge (power arrives in ``_sample`` packets): a fresh power
      packet at 0 kW, with the Stopped state fresh since the bridge connected.
      The state need not share the packet: an unchanged Stopped is not resent.
    - Stock bridge: Stopped and 0 kW reported together (within a second) by
      the same bridge since it connected, and 0 A if it has a current sensor.
    Either way the bridge must be up and bound to this car, and a fresh or
    newer positive current reading vetoes the proof.
    """
    from ..tesla_ble import (
        get_tesla_ble_charge_current_state, get_tesla_ble_charge_power_state,
        get_tesla_ble_charging_state, get_tesla_ble_companion_state,
        get_tesla_ble_connected_at, get_tesla_ble_connected_charge_sample_time,
        get_tesla_ble_observed_at, tesla_ble_states_share_bridge,
    )

    if not prefix or not _is_ble_available(hass, prefix):
        return None
    if not _tesla_ble_radio_matches_target(hass, prefix, TESLA_BLE_SWITCH_CHARGER.format(prefix=prefix)):
        return None
    charging = get_tesla_ble_charging_state(hass, prefix)
    power = get_tesla_ble_charge_power_state(hass, prefix)
    current = get_tesla_ble_charge_current_state(hass, prefix)
    if charging is None or power is None or str(charging.state).strip().lower() != "stopped":
        return None
    kw, available = _power_state_kw_reading(power)
    try:
        if not available or float(power.state) < 0 or kw > 0:
            return None
    except (TypeError, ValueError):
        return None

    if get_tesla_ble_companion_state(hass, power.entity_id, "_sample") is not None:
        connected_at = get_tesla_ble_connected_at(hass, prefix)
        if connected_at is None or not tesla_ble_states_share_bridge(hass, prefix, charging, power):
            return None
        power_at = get_tesla_ble_observed_at(hass, power)
        state_at = get_tesla_ble_observed_at(hass, charging)
        if any(
            stamp is None or stamp <= connected_at or not is_current_ev_power_observation(stamp)
            for stamp in (power_at, state_at)
        ):
            return None
        current_required = False
    else:
        power_at = get_tesla_ble_connected_charge_sample_time(
            hass, prefix, charging, power,
            require_paired_charge_state=False, require_paired_measurement=False,
        )
        if not is_current_ev_power_observation(power_at):
            return None
        current_required = current is not None

    if current is not None:
        current_at = get_tesla_ble_observed_at(hass, current)
        fresh_current = (
            is_current_ev_power_observation(current_at)
            and tesla_ble_states_share_bridge(hass, prefix, current)
        )
        try:
            amps = float(current.state) if fresh_current else None
        except (TypeError, ValueError):
            amps = None
        if amps is not None and (not math.isfinite(amps) or amps != 0):
            return None
        if current_required and (
            amps is None
            or get_tesla_ble_connected_charge_sample_time(
                hass, prefix, charging, current,
                require_paired_charge_state=False, require_paired_measurement=False,
            ) is None
        ):
            return None
    return power_at


def _waiting_solar_bridge_is_stopped(hass, entry, vehicle_id, params) -> bool:
    """Check whether the waiting Tesla's connected bridge proves it is idle.

    On a BLE + Fleet install, Fleet must also show nothing newer than the
    bridge's proof.
    """
    proved_at = _ble_bridge_proves_stopped(
        hass, _resolve_ble_prefix_for_vehicle(hass, entry, vehicle_id),
    )
    if proved_at is None:
        return False
    physical = _tesla_physical_charging_snapshot(
        hass, entry, vehicle_id, params, updated_after=proved_at,
    )
    return not physical["charging"] and not physical["fresh_measurements"]


async def _waiting_solar_tesla_is_stopped(
    hass, entry, vehicle_id, state, params, *, handoff=None, solar_ceiling=False,
):
    """Prove that a waiting Solar Surplus session has no Tesla charge to stop."""
    from ..tesla_ev_observation import MAX_SOURCE_AGE_SECONDS, get_tesla_vehicle_observation
    from ..tesla_ev_recovery import ev_recovery_status, get_vehicle_route

    if params.get("charger_type", "tesla") != "tesla" or not _solar_controller_waited_without_start(state):
        return False
    provider = _get_ev_config(entry)["ev_provider"]
    if provider == EV_PROVIDER_TESLA_BLE:
        # No Fleet observation exists; only the bridge's paired packet can prove it.
        return _waiting_ble_tesla_is_stopped(hass, entry, vehicle_id, state)
    route = get_vehicle_route(hass, entry, vehicle_id)
    unbound_both = route is None and handoff in ("smart_schedule", "boost") and provider == EV_PROVIDER_BOTH
    if route is not None and (route.get("kind") != "ha" or route.get("cleanup_only")):
        return False

    bridge_allowed = (
        provider == EV_PROVIDER_BOTH and (handoff == "boost" or solar_ceiling)
        and not params.get("_tesla_command_entity_id")
    )
    if bridge_allowed and route is not None:
        # Fleet may retain the command route while the matched bridge has the
        # newer reading. Require both routes to identify the same vehicle.
        entity = route.get("entity_id")
        binding = _tesla_native_binding(hass, entity, vehicle_id) if entity else None
        identity = _tesla_native_binding_identity(binding)
        bridge_allowed = (
            identity is not None and identity["platform"] == "tesla_fleet"
            and identity == route.get("entity_identity")
            and route.get("vehicle_id") == vehicle_id
        )
    if (
        bridge_allowed
        and ev_recovery_status(hass, entry, vehicle_id).get("recovery_required") is False
        and _waiting_solar_bridge_is_stopped(hass, entry, vehicle_id, params)
    ):
        return True
    if route is None and provider != EV_PROVIDER_FLEET_API and not unbound_both:
        return False

    entity = await _tesla_ha_command_entity(hass, entry, {**params, "vehicle_vin": vehicle_id}, "stop")
    if not entity or not _solar_controller_waited_without_start(state) or get_vehicle_route(hass, entry, vehicle_id) != route:
        return False
    if ev_recovery_status(hass, entry, vehicle_id).get("recovery_required") is not False:
        return False
    binding = _tesla_native_binding(hass, entity, vehicle_id)
    identity = _tesla_native_binding_identity(binding)
    if not identity or identity["platform"] != "tesla_fleet":
        return False
    if handoff and route is not None and route.get("entity_id") != entity:
        return False
    if unbound_both:
        # An exact native mutation anchor selects Fleet for Stop. Without one,
        # Both can select either writer, so require stopped proof on both.
        if params.get("_tesla_command_entity_id"):
            if _tesla_native_anchor_binding(hass, params) != binding:
                return False
        else:
            prefix = _resolve_ble_prefix_for_vehicle(hass, entry, vehicle_id)
            if _ble_bridge_proves_stopped(hass, prefix) is None:
                return False
    observed = get_tesla_vehicle_observation(hass, vehicle_id, preferred_entity_id=entity)
    if not (
        observed is not None
        and (observed.vin, observed.domain, observed.config_entry_id, observed.device_id)
        == (binding[1], identity["platform"], identity["config_entry_id"], identity["device_id"])
        and 0 <= time.time() - observed.source_charge_timestamp <= MAX_SOURCE_AGE_SECONDS
        and str(observed.charge_state).lower() in {"stopped", "complete", "disconnected", "nopower"}
        and all(type(value) in (int, float) and value == 0 for value in (
            observed.charger_actual_current, observed.charger_power,
        ))
    ):
        return False
    physical = _tesla_physical_charging_snapshot(
        hass, entry, vehicle_id, params,
        updated_after=datetime.fromtimestamp(observed.source_charge_timestamp, dt_timezone.utc),
    )
    return not physical["fresh_measurements"]


@guard_ev_control
async def _action_stop_ev_charging_dynamic(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Stop dynamic EV charging and cancel the adjustment timer.

    Parameters:
        vehicle_id: Specific vehicle to stop (default: stop all)
        stop_charging: If True (default), also stop the EV charging. If False, just stop adjustments.
    """
    from ..const import DOMAIN

    # A coordinated mode checked its ownership before waiting for the EV
    # control lock. Check again now that this stop holds it, so a Boost that
    # claimed the car in the meantime keeps it (live 2026-12-05).
    ownership_recheck = params.pop("_ownership_recheck", None)
    if callable(ownership_recheck) and not ownership_recheck():
        return False

    entry_id = config_entry.entry_id
    stop_charging = params.get("stop_charging", True)
    vehicle_id = params.get("vehicle_id") or params.get("vehicle_vin")
    if vehicle_id:
        canonical_vehicle_id = _canonical_dynamic_tesla_vehicle_id(
            hass,
            config_entry,
            vehicle_id,
        )
        if canonical_vehicle_id and canonical_vehicle_id != vehicle_id:
            params = {
                **params,
                "vehicle_id": canonical_vehicle_id,
                "vehicle_vin": canonical_vehicle_id,
            }
            vehicle_id = canonical_vehicle_id

    quick_obligation_token = params.get("_quick_control_obligation_id")
    if quick_obligation_token:
        from .ev_ownership import get_ev_quick_control_obligation

        current_obligation = get_ev_quick_control_obligation(
            hass,
            config_entry,
            vehicle_id,
        )
        if (
            current_obligation is None
            or current_obligation.get("obligation_id") != quick_obligation_token
        ):
            _LOGGER.info(
                "Skipping stale finite EV cleanup for %s; a newer obligation owns the vehicle",
                vehicle_id,
            )
            return True
        if str(params.get("charger_type") or "tesla").lower() == "tesla" and not _tesla_quick_control_binding_current(
            hass,
            config_entry,
            current_obligation.get("params") or params,
        ):
            _LOGGER.warning(
                "Blocking finite Tesla cleanup for %s because its original "
                "pairing/producer binding changed",
                vehicle_id,
            )
            return False

    if params.get("_expected_state") is None:
        pending_starts = hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
            "_pending_generic_ev_starts", {}
        )
        for pending_id, pending in pending_starts.items():
            if not vehicle_id or vehicle_id == DEFAULT_VEHICLE_ID or pending_id == vehicle_id:
                pending["cancelled"] = True
                if not stop_charging:
                    pending["superseded"] = True

    vehicles = _dynamic_ev_state.get(entry_id, {})

    if vehicle_id:
        # Stop specific vehicle — also match _default ↔ VIN overlap
        if vehicle_id in vehicles:
            vehicle_ids_to_stop = [vehicle_id]
        elif vehicle_id != DEFAULT_VEHICLE_ID and DEFAULT_VEHICLE_ID in vehicles:
            vehicle_ids_to_stop = [DEFAULT_VEHICLE_ID]
        elif vehicle_id == DEFAULT_VEHICLE_ID:
            vehicle_ids_to_stop = list(vehicles.keys())  # Stop all (single vehicle)
        else:
            # Caller asked to stop a specific vehicle that isn't tracked in
            # dynamic state. Treat that as a cleanup no-op unless the caller
            # explicitly owns the session and asks to stop an untracked vehicle.
            if params.get("stop_untracked"):
                vehicle_ids_to_stop = [vehicle_id]
            else:
                _LOGGER.debug(
                    "Dynamic EV: no tracked session for %s; skipping downstream stop",
                    vehicle_id,
                )
                vehicle_ids_to_stop = []
    else:
        # Stop all vehicles for this entry
        vehicle_ids_to_stop = list(vehicles.keys())

    expected_state = params.get("_expected_state")
    if expected_state is not None:
        vehicle_ids_to_stop = [
            candidate_id
            for candidate_id in vehicle_ids_to_stop
            if vehicles.get(candidate_id) is expected_state
        ]

    # Collect per-vehicle params before deleting state (needed for stop)
    vehicle_params: Dict[str, dict] = {}
    released_vehicle_ids: set[str] = set()
    passive_vehicle_ids: set[str] = set()
    replaced_vehicle_ids: set[str] = set()
    notify_after_physical_stop: Dict[str, dict] = {}

    from .ev_ownership import (
        get_ev_ownerships, get_ev_quick_control_obligation, owner_family,
    )

    expected_lease = params.get("_expected_lease")
    revalidate_handoff = params.get("_revalidate_handoff")

    def session_matches(vid, state, ble_waiting_lease):
        leases = get_ev_ownerships(hass, config_entry)
        if ble_waiting_lease is not None and (
            leases.get(vid) is not ble_waiting_lease
            or DEFAULT_VEHICLE_ID in leases
            or ble_waiting_lease.get("owner") != "powersync"
            or ble_waiting_lease.get("owner_mode") != "smart_schedule_solar_surplus"
        ):
            return False
        return vehicles.get(vid) is state and (
            expected_lease is None
            or leases.get(vid) is expected_lease
        )

    for vid in vehicle_ids_to_stop:
        state = vehicles.get(vid)
        if state:
            vehicle_params[vid] = state.get("params", {})
        elif params.get("stop_untracked") and vid == vehicle_id:
            vehicle_params[vid] = params

        state_params = vehicle_params.get(vid, {})
        state_owner = state_params.get("owner_mode") or state_params.get("dynamic_mode")
        ble_waiting_lease = None
        if (
            stop_charging
            and vid == vehicle_id
            and vid.startswith("ble_")
            and state_owner == "smart_schedule_solar_surplus"
            and params.get("charger_type", "tesla") == "tesla"
            and state_params.get("charger_type", "tesla") == "tesla"
            and params.get("owner_mode") == "smart_schedule"
            and not any(params.get(key) for key in (
                "stop_untracked", "manual_stop", "_user_initiated", "quick_control",
                "_force_tesla_stop_request", "_ev_cleanup_only", "_quick_control_obligation_id",
            ))
        ):
            leases = get_ev_ownerships(hass, config_entry)
            lease = leases.get(vid)
            if (
                lease is not None
                and lease.get("owner") == "powersync"
                and lease.get("owner_mode") == state_owner
                and DEFAULT_VEHICLE_ID not in leases
            ):
                ble_waiting_lease = lease
        if (
            stop_charging
            and state_owner
            and (state or params.get("stop_untracked"))
            and owner_family(state_owner) != "manual"
        ):
            away_location = await _tesla_vehicle_away_location(
                hass,
                config_entry,
                vid,
                state_params,
            )
            if away_location:
                passive_vehicle_ids.add(vid)
                _LOGGER.info(
                    "Dynamic EV leaving %s outside automation scope while away (%s); "
                    "releasing the PowerSync session without a charger command",
                    vid,
                    away_location,
                )

        if state is not None and not session_matches(vid, state, ble_waiting_lease):
            replaced_vehicle_ids.add(vid)
            continue

        if state:
            def cancel_session_timers():
                cancel_timer = state.get("cancel_timer")
                if cancel_timer:
                    cancel_timer()
                    _LOGGER.debug(f"Dynamic EV: Cancelled periodic timer for {vid}")
                quick_stop_timer = state.get("quick_stop_timer")
                if quick_stop_timer:
                    quick_stop_timer()
                    _LOGGER.debug(f"Dynamic EV: Cancelled quick-stop timer for {vid}")

            if revalidate_handoff is None:
                cancel_session_timers()

            # End charging session tracking
            try:
                from .ev_charging_session import get_session_manager
                session_manager = get_session_manager()
                if session_manager and state.get("session_id"):
                    await session_manager.end_session(
                        vehicle_id=vid,
                        reason="manual" if params.get("manual_stop") else "stopped",
                        end_soc=await _ev_session_soc(hass, config_entry, vid, state.get("params") or {}),
                        expected_session_id=state["session_id"],
                    )
                    _LOGGER.debug(f"Dynamic EV: Ended charging session for {vid}")
            except Exception as e:
                _LOGGER.warning(f"Dynamic EV: Failed to end session for {vid}: {e}")

            # A dynamic session is controller state, not physical stop
            # confirmation. Delay the user-facing stopped notification until
            # the downstream charger command has returned success.
            notify_after_physical_stop[vid] = state.get("params", {})

            if (
                stop_charging and vid not in passive_vehicle_ids and state_owner == "solar_surplus"
                and (params.get("_automatic_solar_disable") is True
                     or params.get("_waiting_solar_handoff") in ("smart_schedule", "boost")
                     or params.get("_solar_ceiling_stop") is True)
                and session_matches(vid, state, ble_waiting_lease)
            ):
                # Ending session history can await telemetry. Decide whether
                # to omit Stop only after that await, immediately before release.
                try:
                    handoff = params.get("_waiting_solar_handoff")
                    if await _waiting_solar_tesla_is_stopped(
                        hass, config_entry, vid, state, state_params,
                        handoff=handoff,
                        solar_ceiling=params.get("_solar_ceiling_stop") is True,
                    ) or (
                        # A Start follows a Smart Schedule/Boost handoff at
                        # once, so a Stop to a car this controller already
                        # stopped is redundant; to a sleeping Tesla it cannot
                        # be confirmed and its retained history blocks that
                        # Start. Requires our own confirmed Stop as the last
                        # command, unlike a session that never started.
                        handoff in ("smart_schedule", "boost")
                        and _solar_session_held_stopped_without_charge(
                            hass, config_entry, vid, state, state_params,
                            require_confirmed_stop=True,
                        )
                    ):
                        headroom = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
                        if (
                            params.get("_automatic_solar_disable") is True
                            or ((headroom is None or not headroom.lease)
                                and get_ev_quick_control_obligation(hass, config_entry, vid) is None)
                        ):
                            passive_vehicle_ids.add(vid)
                            _LOGGER.info(
                                "Releasing waiting Solar Surplus for %s without Stop: "
                                "the car reports a fresh, verified stop", vid,
                            )
                except Exception:
                    _LOGGER.debug("Could not verify the waiting Tesla is stopped", exc_info=True)

            if not session_matches(vid, state, ble_waiting_lease):
                replaced_vehicle_ids.add(vid)
                _LOGGER.debug(
                    "Dynamic EV: Session for %s was replaced during teardown; "
                    "leaving the replacement untouched",
                    vid,
                )
                continue

            if revalidate_handoff is not None:
                if not revalidate_handoff():
                    return False
                cancel_session_timers()

            if (
                ble_waiting_lease is not None
                and state.get("params") is state_params
                and state_params.get("owner_mode") == "smart_schedule_solar_surplus"
                and get_ev_quick_control_obligation(hass, config_entry, vid) is None
            ):
                try:
                    if _waiting_ble_tesla_is_stopped(hass, config_entry, vid, state):
                        passive_vehicle_ids.add(vid)
                        _LOGGER.info("Releasing waiting Smart Schedule for %s without a BLE Stop", vid)
                except Exception:
                    _LOGGER.debug("Could not verify the waiting BLE Tesla is stopped", exc_info=True)

            state["active"] = False
            from .ev_ownership import release_ev_ownership
            release_ev_ownership(
                hass,
                config_entry,
                vid,
                reason=params.get("stop_reason", "manual" if params.get("manual_stop") else "stopped"),
                command=(
                    "stop"
                    if stop_charging and vid not in passive_vehicle_ids
                    else "release"
                ),
                # The physical stop is attempted below.  Preserve that this
                # pre-command teardown is not a vehicle confirmation.
                success=not (stop_charging and vid not in passive_vehicle_ids),
            )
            released_vehicle_ids.add(vid)
            headroom_runtime = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
            if headroom_runtime is not None:
                headroom_runtime.session_ended(vid, state)
            del vehicles[vid]
            if (
                not stop_charging
                and params.get("_confirmed_evac_unplug")
                and state_params.get("charger_type") == "sigenergy"
                and owner_family(state_owner) == "price_level"
            ):
                from .ev_charging_planner import get_price_level_executor

                executor = get_price_level_executor()
                if executor and executor.hass is hass and executor.config_entry is config_entry:
                    executor.reconcile_evac_unplug(vid)
            _LOGGER.info(f"⚡ Dynamic EV charging stopped for {vid}")

    # Clean up entry if no vehicles remain
    if not vehicles and entry_id in _dynamic_ev_state:
        del _dynamic_ev_state[entry_id]

    # Update hass.data
    if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
        if _dynamic_ev_state.get(entry_id):
            hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = _dynamic_ev_state[entry_id]
        else:
            hass.data[DOMAIN][entry_id].pop("dynamic_ev_state", None)

    # Stop EV charging if requested
    headroom = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
    if headroom is not None and headroom.lease:
        if headroom.lease["candidate"][0] in vehicle_ids_to_stop:
            await headroom.close()
    if stop_charging and vehicle_ids_to_stop:
        physical_stop_failed = False
        for vid_to_stop in vehicle_ids_to_stop:
            if vid_to_stop in replaced_vehicle_ids:
                continue
            if vid_to_stop in passive_vehicle_ids:
                if params.get("stop_untracked") and vid_to_stop not in released_vehicle_ids:
                    from .ev_ownership import release_ev_ownership

                    release_ev_ownership(
                        hass,
                        config_entry,
                        vid_to_stop,
                        reason=params.get("stop_reason", "vehicle away"),
                        command="release",
                    )
                    released_vehicle_ids.add(vid_to_stop)
                continue
            v_params = vehicle_params.get(vid_to_stop, {})
            charger_type = v_params.get("charger_type", "tesla")
            if charger_type in ("generic", "ocpp", "zaptec", "sigenergy"):
                # Use _set_vehicle_amps which handles all charger types
                stop_success = await _set_vehicle_amps(hass, config_entry, vid_to_stop, 0, v_params)
            else:
                stop_params = {**v_params, **params}
                stop_params["vehicle_vin"] = vid_to_stop
                stop_success = await _action_stop_ev_charging(hass, config_entry, stop_params)
            # Report the commanded stop to the caller whether or not the
            # charger accepted it: either way the commanded state is off, so
            # telemetry captured immediately afterwards is not evidence of
            # charging.
            physical_stop_report = params.get("_physical_stop_report")
            if isinstance(physical_stop_report, dict):
                physical_stop_report.setdefault(
                    "physical_stop_vehicle_ids",
                    set(),
                ).add(vid_to_stop)
            if not stop_success:
                physical_stop_failed = True
                _LOGGER.warning(
                    "Dynamic EV charging stop for %s was not confirmed; "
                    "no stopped notification was sent",
                    vid_to_stop,
                )
            elif not params.get("_preserve_quick_control_obligation"):
                from .ev_ownership import clear_ev_quick_control_obligation

                clear_ev_quick_control_obligation(
                    hass,
                    config_entry,
                    vid_to_stop,
                    expected_token=quick_obligation_token,
                )
            if stop_success and (
                notify_after_physical_stop.get(vid_to_stop, {}).get(
                    "notify_on_complete", True
                )
            ):
                try:
                    # Look up vehicle name from VIN, fallback to param or truncated VIN
                    vehicle_name = notify_after_physical_stop[vid_to_stop].get(
                        "vehicle_name"
                    )
                    if not vehicle_name and vid_to_stop:
                        vehicle_name = _get_vehicle_name_from_vin(hass, vid_to_stop)
                    if not vehicle_name:
                        vehicle_name = (
                            vid_to_stop[:8]
                            if len(vid_to_stop) > 8
                            else vid_to_stop
                        )
                    reason = params.get("stop_reason", "stopped")
                    await _send_expo_push(
                        hass,
                        "EV Charging",
                        f"{vehicle_name} {reason}",
                        notification_type="ev_charge_stopped",
                    )
                except Exception as e:
                    _LOGGER.debug(f"Could not send stop notification: {e}")
            from .ev_ownership import record_ev_command
            record_ev_command(
                hass,
                config_entry,
                vid_to_stop,
                command="stop",
                success=bool(stop_success),
                reason=params.get("stop_reason", "stopped"),
            )
            if params.get("stop_untracked") and vid_to_stop not in released_vehicle_ids:
                from .ev_ownership import release_ev_ownership
                release_ev_ownership(
                    hass,
                    config_entry,
                    vid_to_stop,
                    reason=params.get("stop_reason", "stopped"),
                    command="stop",
                    success=stop_success,
                )
        return not physical_stop_failed

    return True
