"""
Battery controller wrappers for optimization executor.

Provides unified interface for controlling different battery systems:
- Tesla: Uses TOU tariff trick (upload fake rates to incentivize charge/discharge)
- Sigenergy: Uses Modbus commands
- Sungrow: Uses Modbus commands
"""
from __future__ import annotations

from ..licensing.guard import optimizer_command, optimizer_service_data

import collections
import enum
import logging
import secrets
import time
from typing import Any

from homeassistant.core import HomeAssistant

from ..const import TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS
from ..powerwall_local.native_max_charge import NativeMaxRestorePending

_LOGGER = logging.getLogger(__name__)

TESLA_SITE_INFO_MAX_AGE_SECONDS = 900
# Compared by identity, so a copy read from the event bus is not accepted. It
# must be a string: Home Assistant serializes the data of every service call.
_TESLA_IDLE_RESERVE_TOKEN = secrets.token_hex(16)


COMMAND_FAILURE_MAX_AGE_SECONDS = 900


def classify_command_failure(message: str | None) -> str:
    """Map a failed optimiser command to a stable, user-facing reason code."""
    text = (message or "").lower()
    if "powerwall gateway" in text or "powerwall unreachable" in text:
        return "gateway_unreachable"
    if "ev headroom" in text:
        return "ev_headroom_reserved"
    if "managed_ev_ownership_present" in text:
        return "managed_ev_charging"
    if "monitoring mode" in text:
        return "monitoring_mode"
    return "command_failed"


class ReserveTrust(enum.Enum):
    """Provenance tag for a backup-reserve reading."""

    LIVE = "live"
    CLOUD_FRESH = "cloud_fresh"
    CLOUD_STALE = "cloud_stale"
    ENTITY = "entity"
    NONE = "none"


ReserveReading = collections.namedtuple("ReserveReading", "percent trust source")

TRUSTED_FOR_PERSIST = frozenset({ReserveTrust.LIVE, ReserveTrust.CLOUD_FRESH})


# Reserve values PowerSync wrote itself (temporary pulses, discharge zero,
# restores). Tesla's cloud site_info can keep returning an earlier value, and
# the cached reading stays "fresh" for TESLA_SITE_INFO_MAX_AGE_SECONDS, so a
# readback that matches one of our own recent writes is not evidence of a
# change made by the user. Window = cache max age plus a 5 minute margin.
RECENT_RESERVE_WRITE_WINDOW_SECONDS = TESLA_SITE_INFO_MAX_AGE_SECONDS + 300
_RECENT_RESERVE_WRITES_KEY = "power_sync_recent_reserve_writes"


def record_reserve_write(hass: Any, percent: int) -> None:
    """Remember a reserve value PowerSync is about to write to the hardware."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return
    now = time.monotonic()
    writes = [
        (stamp, value)
        for stamp, value in data.get(_RECENT_RESERVE_WRITES_KEY, [])
        if now - stamp <= RECENT_RESERVE_WRITE_WINDOW_SECONDS
    ]
    writes.append((now, int(percent)))
    data[_RECENT_RESERVE_WRITES_KEY] = writes


def was_reserve_recently_written(hass: Any, percent: int | None) -> bool:
    """True if PowerSync wrote this reserve value within the recent window."""
    data = getattr(hass, "data", None)
    if percent is None or not isinstance(data, dict):
        return False
    now = time.monotonic()
    return any(
        value == int(percent) and 0 <= now - stamp <= RECENT_RESERVE_WRITE_WINDOW_SECONDS
        for stamp, value in data.get(_RECENT_RESERVE_WRITES_KEY, [])
    )


_RESERVE_PULSE_ECHO_KEY = "power_sync_reserve_pulse_echo"


def record_reserve_pulse(
    hass: Any, entry_id: str, pulse_percent: int, target_percent: int
) -> None:
    """Remember a temporary reserve pulse that PowerSync restored to a target.

    Tesla's cloud site_info can keep returning the pulse value (target+1) for
    hours after the exact restore, while the Tesla app shows the target. Unlike
    the timed write window, this marker lasts until a different reading is seen.
    A 100% pulse is never recorded: a reserve stuck at 100% must still be
    reapplied, because it blocks discharge.
    """
    data = getattr(hass, "data", None)
    if not isinstance(data, dict) or int(pulse_percent) >= 100:
        return
    data.setdefault(_RESERVE_PULSE_ECHO_KEY, {})[entry_id] = (
        int(pulse_percent),
        int(target_percent),
    )


def is_reserve_pulse_echo(
    hass: Any, entry_id: str | None, percent: int | None, target_percent: int | None
) -> bool:
    """True if ``percent`` is the unchanged echo of this entry's own pulse.

    A reading that differs from the pulse clears the marker, so a later change
    made in the Tesla app to the same value is adopted normally.
    """
    data = getattr(hass, "data", None)
    if percent is None or target_percent is None or not isinstance(data, dict):
        return False
    markers = data.get(_RESERVE_PULSE_ECHO_KEY)
    if not isinstance(markers, dict) or entry_id not in markers:
        return False
    pulse, target = markers[entry_id]
    if int(percent) != pulse or pulse >= 100:
        markers.pop(entry_id, None)
        return False
    return int(target_percent) == target


_RESERVE_HOLD_VALUES_KEY = "power_sync_reserve_hold_values"


def record_reserve_hold(hass: Any, entry_id: str | None, percent: int) -> None:
    """Remember a reserve the optimizer raised only to hold the battery.

    A hold can last for hours, so the timed write window may already be over
    when it ends. The value is kept until a different reading is seen.
    """
    data = getattr(hass, "data", None)
    if isinstance(data, dict):
        data.setdefault(_RESERVE_HOLD_VALUES_KEY, {}).setdefault(entry_id, set()).add(
            int(percent)
        )


def is_reserve_hold_leftover(
    hass: Any, entry_id: str | None, percent: int | None
) -> bool:
    """True if ``percent`` is still the reserve of one of this entry's own holds.

    Call only after the hold has ended. Any other reading forgets the holds, so
    a later change made in the Tesla app to the same value is adopted normally.
    """
    data = getattr(hass, "data", None)
    if percent is None or not isinstance(data, dict):
        return False
    holds = data.get(_RESERVE_HOLD_VALUES_KEY, {})
    if int(percent) in holds.get(entry_id, ()):
        return True
    holds.pop(entry_id, None)
    return False


def _coerce_reserve_percent(value: Any) -> int | None:
    try:
        reserve = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, reserve))


def _fresh_powerwall_local_snapshot(
    entry_data: dict[str, Any],
) -> Any | None:
    """Return fresh local Powerwall data when available, otherwise None."""
    coordinator = (
        (entry_data.get("powerwall_local") or {}).get("coordinator")
        if isinstance(entry_data, dict)
        else None
    )
    data = getattr(coordinator, "data", None)
    last_success_monotonic = getattr(coordinator, "last_success_monotonic", None)
    if data is None or last_success_monotonic is None:
        return None
    if time.monotonic() - last_success_monotonic > TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS:
        return None
    return data


class BatteryControllerWrapper:
    """
    Wrapper that provides force_charge/force_discharge/restore_normal interface.

    Delegates to the existing PowerSync service handlers via hass.services.async_call,
    which is the stable HA service API across all versions.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        battery_system: str,  # "tesla", "sigenergy", "sungrow", "foxess"
    ):
        """
        Initialize the battery controller wrapper.

        Args:
            hass: Home Assistant instance
            battery_system: Type of battery system
        """
        self.hass = hass
        self.battery_system = battery_system
        self.restore_pending = False
        self.last_command_failure: dict[str, Any] | None = None
        self._last_command_failure_monotonic: float | None = None

    def _record_command_result(self, command: str, error: str | None) -> None:
        """Remember why the latest force command was refused, or clear it."""
        if error is None:
            if self.last_command_failure and self.last_command_failure.get("command") == command:
                self.last_command_failure = None
                self._last_command_failure_monotonic = None
            return
        message = str(error).strip() or "Command was not confirmed"
        self.last_command_failure = {
            "command": command,
            "reason": classify_command_failure(message),
            "message": message[:300],
            "at": time.time(),
        }
        self._last_command_failure_monotonic = time.monotonic()

    def recent_command_failure(self) -> dict[str, Any] | None:
        """Return the latest command refusal while it still explains the current state."""
        at = self._last_command_failure_monotonic
        if self.last_command_failure is None or at is None:
            return None
        if not 0 <= time.monotonic() - at <= COMMAND_FAILURE_MAX_AGE_SECONDS:
            return None
        return dict(self.last_command_failure)

    @optimizer_command
    async def force_charge(self, duration_minutes: int = 60, power_w: float = 5000, _extend_hardware: bool = False, grid_import_target_w: float | None = None) -> bool:
        """
        Command battery to charge.

        For Tesla: Uploads TOU tariff with $0/kWh buy rate to incentivize charging
        For Sigenergy/Sungrow: Uses Modbus to set charge mode

        Args:
            duration_minutes: How long to charge
            power_w: Target charge power (may not be controllable on all systems)

        Returns:
            True if command was sent successfully
        """
        try:
            _LOGGER.info(f"🔋 Optimizer: Force charge {duration_minutes}min at {power_w}W")

            service_data = {"duration": duration_minutes, "power_w": power_w, "source": "optimizer"}
            if grid_import_target_w is not None:
                service_data["grid_import_target_w"] = grid_import_target_w
            if _extend_hardware:
                service_data["_extend_hardware"] = True
            if self.battery_system == "tesla":
                response = await self.hass.services.async_call(
                    "power_sync",
                    "force_charge",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                    return_response=True,
                )
                if not isinstance(response, dict) or response.get("success") is not True:
                    error = response.get("error") if isinstance(response, dict) else None
                    _LOGGER.warning(
                        "Optimizer: Tesla force charge was not confirmed%s",
                        f": {error}" if error else "",
                    )
                    if (record := getattr(self, "_record_command_result", None)) is not None:
                        record("force_charge", error or "Command was not confirmed")
                    return False
            else:
                await self.hass.services.async_call(
                    "power_sync",
                    "force_charge",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                )
            if (record := getattr(self, "_record_command_result", None)) is not None:
                record("force_charge", None)
            return True

        except NativeMaxRestorePending as e:
            # The service re-plans as soon as the previous session settles.
            _LOGGER.info("Optimizer: charge waits for the previous session to settle")
            if (record := getattr(self, "_record_command_result", None)) is not None:
                record("force_charge", str(e))
            return False
        except Exception as e:
            _LOGGER.error(f"Force charge failed: {e}", exc_info=True)
            if (record := getattr(self, "_record_command_result", None)) is not None:
                record("force_charge", str(e) or type(e).__name__)
            return False

    @optimizer_command
    async def force_discharge(
        self,
        duration_minutes: int = 60,
        power_w: float = 5000,
        _extend_hardware: bool = False,
        _tariff_duration: int | None = None,
        battery_discharge_w: float | None = None,
    ) -> bool:
        """
        Command battery to discharge.

        For Tesla: Uploads a TOU tariff with configured temporary buy/sell rates
        For Sigenergy/Sungrow: Uses Modbus to set discharge mode

        Args:
            duration_minutes: How long to discharge
            power_w: Target discharge power (may not be controllable on all systems)

        Returns:
            True if command was sent successfully
        """
        try:
            _LOGGER.info(f"🔋 Optimizer: Force discharge {duration_minutes}min at {power_w}W")

            service_data = {"duration": duration_minutes, "power_w": power_w, "source": "optimizer"}
            if self.battery_system == "solax" and battery_discharge_w is not None:
                service_data["battery_discharge_w"] = battery_discharge_w
            if self.battery_system == "sigenergy":
                if battery_discharge_w is not None:
                    service_data["battery_discharge_w"] = battery_discharge_w
            if _extend_hardware:
                service_data["_extend_hardware"] = True
            if _tariff_duration is not None:
                service_data["_tariff_duration"] = _tariff_duration
            if self.battery_system == "tesla":
                response = await self.hass.services.async_call(
                    "power_sync",
                    "force_discharge",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                    return_response=True,
                )
                if not isinstance(response, dict) or response.get("success") is not True:
                    error = response.get("error") if isinstance(response, dict) else None
                    _LOGGER.warning(
                        "Optimizer: Tesla force discharge was not confirmed%s",
                        f": {error}" if error else "",
                    )
                    if (record := getattr(self, "_record_command_result", None)) is not None:
                        record("force_discharge", error or "Command was not confirmed")
                    return False
            else:
                await self.hass.services.async_call(
                    "power_sync",
                    "force_discharge",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                    return_response=False,
                )
            if (record := getattr(self, "_record_command_result", None)) is not None:
                record("force_discharge", None)
            return True

        except NativeMaxRestorePending as e:
            # The service re-plans as soon as the previous session settles.
            _LOGGER.info("Optimizer: export waits for the previous session to settle")
            if (record := getattr(self, "_record_command_result", None)) is not None:
                record("force_discharge", str(e))
            return False
        except Exception as e:
            _LOGGER.error(f"Force discharge failed: {e}", exc_info=True)
            if (record := getattr(self, "_record_command_result", None)) is not None:
                record("force_discharge", str(e) or type(e).__name__)
            return False

    async def restore_normal(
        self, *, force_restore: bool = False, keep_reserve: bool = False
    ) -> bool:
        """
        Restore battery to normal autonomous operation.

        For Tesla: Uploads original TOU tariff and sets self-consumption mode
        For Sigenergy/Sungrow: Restores normal operating mode via Modbus

        ``keep_reserve`` leaves the Tesla backup reserve as it is, for a hold
        that was written before this release.

        Returns:
            True if command was sent successfully
        """
        self.restore_pending = False
        try:
            _LOGGER.info("🔋 Optimizer: Restoring normal operation")

            service_data = {
                "source": "optimizer",
                "_allow_monitoring_restore": True,
            }
            if keep_reserve:
                service_data["_skip_backup_reserve_restore"] = True
            if force_restore:
                # A retained Tesla dispatch can outlive its force-state
                # metadata.  Ask the handler to run the no-state cleanup path
                # and require its confirmed result rather than treating a
                # no-op service return as a successful recovery.
                service_data["_force_restore"] = True
                service_data["_confirm_restore"] = True
                response = await self.hass.services.async_call(
                    "power_sync",
                    "restore_normal",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                    return_response=True,
                )
                if not isinstance(response, dict) or response.get("success") is not True:
                    error = response.get("error") if isinstance(response, dict) else None
                    _LOGGER.warning(
                        "Optimizer: Tesla forced restore was not confirmed%s",
                        f": {error}" if error else "",
                    )
                    return False
            else:
                await self.hass.services.async_call(
                    "power_sync",
                    "restore_normal",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                )
            return True

        except NativeMaxRestorePending:
            self.restore_pending = True
            _LOGGER.info(
                "Native Max settings restored; awaiting physical settling. "
                "Restore remains pending and ownership is retained for retry"
            )
            return False
        except Exception as e:
            _LOGGER.error(f"Restore normal failed: {e}", exc_info=True)
            return False

    @optimizer_command
    async def set_self_consumption_mode(self) -> bool:
        """
        Set battery to pure self-consumption mode (no TOU optimization).

        This is used for CONSUME action (battery→home) where we want the
        battery to naturally offset home load WITHOUT making autonomous
        charge/discharge decisions based on TOU rates.

        Unlike restore_normal, this:
        - Sets mode to self_consumption (not autonomous)
        - Does NOT restore TOU tariff
        - Does NOT send push notifications

        Returns:
            True if command was sent successfully
        """
        try:
            _LOGGER.info("🔋 Optimizer: Setting pure self-consumption mode (battery→home, no TOU)")

            await self.hass.services.async_call(
                "power_sync", "set_self_consumption",
                optimizer_service_data(self, {"source": "optimizer"}),
                blocking=True,
            )
            return True

        except Exception as e:
            _LOGGER.error(f"Set self-consumption mode failed: {e}", exc_info=True)
            return False

    @optimizer_command
    async def set_tesla_idle_hold(self, reserve: int) -> bool:
        """Enter self-consumption without releasing the optimizer hold reserve."""
        try:
            await self.hass.services.async_call(
                "power_sync",
                "set_self_consumption",
                optimizer_service_data(self, {
                    "source": "optimizer",
                    "_tesla_idle_reserve": reserve,
                    "_tesla_idle_reserve_token": _TESLA_IDLE_RESERVE_TOKEN,
                }),
                blocking=True,
            )
        except Exception:
            _LOGGER.exception("Tesla optimizer IDLE reserve transition failed")
            return False
        return True

    @optimizer_command
    async def set_autonomous_mode(self) -> bool:
        """
        Set battery to autonomous (TOU) mode.

        In autonomous mode, Tesla respects backup_reserve as a hard floor and
        makes charge/discharge decisions based on TOU rates. This is required
        for IDLE to work correctly — backup_reserve alone is not enough in
        self_consumption mode.

        Returns:
            True if command was sent successfully
        """
        try:
            _LOGGER.info("🔋 Optimizer: Setting autonomous (TOU) mode")

            await self.hass.services.async_call(
                "power_sync", "set_autonomous",
                optimizer_service_data(self, {"source": "optimizer"}),
                blocking=True,
            )
            return True

        except Exception as e:
            _LOGGER.error(f"Set autonomous mode failed: {e}", exc_info=True)
            return False

    async def read_backup_reserve(self) -> ReserveReading:
        """
        Read current battery backup reserve percentage, tagged with provenance.

        Reads from the energy coordinator's underlying controller (Modbus/API),
        current Tesla HA entities, or the Tesla coordinator's cached site_info.
        Returns ReserveReading(None, ReserveTrust.NONE, ...) if not available.
        """
        try:
            from ..const import DOMAIN
            for entry_id, entry_data in self.hass.data.get(DOMAIN, {}).items():
                if not isinstance(entry_data, dict):
                    continue
                # Local reserve conversion and pending targets are not readback
                # evidence. Use the cloud's user-facing value with its true age.
                tesla_coord = entry_data.get("tesla_coordinator") or entry_data.get("coordinator")
                if tesla_coord and hasattr(tesla_coord, "_site_info_cache") and tesla_coord._site_info_cache:
                    reserve = tesla_coord._site_info_cache.get("backup_reserve_percent")
                    if reserve is not None:
                        last_fetch = getattr(tesla_coord, "_site_info_last_fetch", 0) or 0
                        age = time.monotonic() - last_fetch
                        trust = (
                            ReserveTrust.CLOUD_FRESH
                            if last_fetch > 0 and 0 <= age <= TESLA_SITE_INFO_MAX_AGE_SECONDS
                            else ReserveTrust.CLOUD_STALE
                        )
                        return ReserveReading(int(reserve), trust, "site_info_cache")
                # Prefer the coordinator's latest data when available. This
                # also covers wrappers like DualSungrowCoordinator and entity-
                # based bridges whose underlying controller may not expose a
                # direct get_backup_reserve method.
                for coord_key in (
                    "sigenergy_coordinator",
                    "sungrow_coordinator",
                    "foxess_coordinator",
                    "goodwe_coordinator",
                    "esy_sunhome_coordinator",
                    "solax_coordinator",
                    "saj_h2_coordinator",
                    "fronius_reserva_coordinator",
                    "neovolt_coordinator",
                    "solplanet_coordinator",
                    "solaredge_coordinator",
                    "anker_solix_coordinator",
                ):
                    coord = entry_data.get(coord_key)
                    data = getattr(coord, "data", None) or {}
                    for data_key in ("backup_reserve", "min_soc"):
                        reserve = data.get(data_key)
                        if reserve is not None:
                            return ReserveReading(int(float(reserve)), ReserveTrust.LIVE, coord_key)

                # Modbus-based batteries: read from controller
                for coord_key in ("sigenergy_coordinator", "sungrow_coordinator", "foxess_coordinator", "goodwe_coordinator", "esy_sunhome_coordinator", "solax_coordinator", "saj_h2_coordinator", "fronius_reserva_coordinator", "neovolt_coordinator", "solplanet_coordinator", "solaredge_coordinator", "anker_solix_coordinator"):
                    coord = entry_data.get(coord_key)
                    if coord and hasattr(coord, "_controller") and hasattr(coord._controller, "get_backup_reserve"):
                        reserve = await coord._controller.get_backup_reserve()
                        return ReserveReading(reserve, ReserveTrust.LIVE, coord_key)
            if self.battery_system == "tesla" and hasattr(self.hass, "states"):
                state = self.hass.states.get("number.power_sync_tesla_backup_reserve")
                if state and state.state not in (None, "unknown", "unavailable"):
                    return ReserveReading(int(float(state.state)), ReserveTrust.ENTITY, "ha_entity")
            return ReserveReading(None, ReserveTrust.NONE, "unavailable")
        except Exception as e:
            _LOGGER.debug(f"get_backup_reserve failed: {e}")
            return ReserveReading(None, ReserveTrust.NONE, "error")

    async def get_backup_reserve(self) -> int | None:
        """
        Read current battery backup reserve percentage.

        Thin wrapper over read_backup_reserve() for callers that only need
        the value, not its provenance.
        """
        return (await self.read_backup_reserve()).percent

    async def get_tesla_operation_mode(self) -> str | None:
        """
        Read the actual Tesla operation mode from HA state or site_info cache.

        Returns the live hardware mode string (e.g. "self_consumption",
        "autonomous") or None if not a Tesla / cache not populated.
        """
        try:
            from ..const import DOMAIN
            if self.battery_system == "tesla" and hasattr(self.hass, "states"):
                state = self.hass.states.get("select.power_sync_tesla_operation_mode")
                if state and state.state not in (None, "unknown", "unavailable"):
                    return str(state.state)
            for entry_id, entry_data in self.hass.data.get(DOMAIN, {}).items():
                if not isinstance(entry_data, dict):
                    continue
                tesla_coord = entry_data.get("tesla_coordinator") or entry_data.get("coordinator")
                if tesla_coord and hasattr(tesla_coord, "_site_info_cache") and tesla_coord._site_info_cache:
                    return tesla_coord._site_info_cache.get("default_real_mode")
            return None
        except Exception as e:
            _LOGGER.debug(f"get_tesla_operation_mode failed: {e}")
            return None

    async def restore_backup_reserve_for_monitoring(self, percent: int) -> bool:
        """Carry the explicit handoff restore through the service monitoring gate."""
        return await self.set_backup_reserve(percent, _monitoring_restore=True)

    @optimizer_command
    async def set_backup_reserve(
        self, percent: int, *, _monitoring_restore: bool = False
    ) -> bool:
        """
        Set battery backup reserve percentage.

        Used by the optimizer's IDLE action to hold SOC by setting backup
        reserve to the current SOC%. This prevents the battery from
        discharging while the home draws from the grid.

        Args:
            percent: Backup reserve percentage (0-100)

        Returns:
            True if command was sent successfully
        """
        try:
            service_data = {"percent": percent, "source": "optimizer"}
            if _monitoring_restore:
                service_data["_monitoring_reserve_restore"] = True
            if self.battery_system == "tesla":
                response = await self.hass.services.async_call(
                    "power_sync",
                    "set_backup_reserve",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                    return_response=True,
                )
                if not isinstance(response, dict) or response.get("success") is not True:
                    error = response.get("error") if isinstance(response, dict) else None
                    _LOGGER.warning(
                        "Optimizer: Tesla backup reserve was not confirmed%s",
                        f": {error}" if error else "",
                    )
                    return False
            else:
                await self.hass.services.async_call(
                    "power_sync",
                    "set_backup_reserve",
                    optimizer_service_data(self, service_data),
                    blocking=True,
                )
            return True

        except Exception as e:
            _LOGGER.error(f"Set backup reserve failed: {e}", exc_info=True)
            return False
