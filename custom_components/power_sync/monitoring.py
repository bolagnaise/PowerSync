"""Monitoring-mode transition helpers."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import const as _const
from .const import DOMAIN, SERVICE_RESTORE_NORMAL

CONF_MONITORING_MODE = getattr(_const, "CONF_MONITORING_MODE", "monitoring_mode")

_HANDOFF_ACTIVE = "_monitoring_handoff_active"
_RESTORE_PENDING = "monitoring_restore_pending"
_RESTORE_RETRY_TASK = "_monitoring_restore_retry_task"
_RETRY_DELAYS_S = (60, 120, 300, 600, 900)
_LOGGER = logging.getLogger(__name__)


async def async_prepare_monitoring_handoff(hass: Any, entry: Any) -> None:
    """Release PowerSync control before persisting monitoring mode.

    Call this only for a verified disabled-to-enabled transition. Ordinary
    saves and lifecycle reloads while monitoring is already active must remain
    write-free.

    Monitoring mode is the user's way to take control back, so a cleanup step
    that cannot be confirmed never refuses it. Every available restore path is
    tried; anything still unconfirmed is recorded and retried in the background
    (through the monitoring-permitted restore routes) after monitoring mode is
    persisted, until it verifies or monitoring mode is turned off again.
    """
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    entry_data[_HANDOFF_ACTIVE] = True
    pending: list[str] = []
    if entry_data.get("solar_production_runtime"):
        pending.extend(await _async_release_production(entry_data))
    solaredge = entry_data.get("solaredge_coordinator")
    if solaredge is not None and solaredge.control_health != "ready":
        # Monitoring must remain available when device writes are unsafe.
        # Keep the existing state for supervised recovery.
        if pending:
            _record_pending(hass, entry, entry_data, pending, initial=True)
        return
    pending.extend(
        await _async_release_control(hass, entry, entry_data, production=False)
    )
    _record_pending(hass, entry, entry_data, pending, initial=True)


async def _async_release_production(entry_data: dict) -> list[str]:
    production = entry_data.get("solar_production_runtime")
    if not production:
        return []
    try:
        if not await production.shutdown():
            return ["PV production restore is pending"]
    except Exception as err:  # noqa: BLE001 - keep trying other paths
        return [f"PV production restore failed: {err}"]
    return []


async def _async_release_control(
    hass: Any, entry: Any, entry_data: dict, *, production: bool = True
) -> list[str]:
    """Try every cleanup step; return the reasons that remain unconfirmed."""
    pending: list[str] = await _async_release_production(entry_data) if production else []

    if restore_meter := entry_data.get("restore_solplanet_curtailment"):
        try:
            if not await restore_meter():
                pending.append("Solplanet meter restore is pending")
        except Exception as err:  # noqa: BLE001 - keep trying other paths
            pending.append(f"Solplanet meter restore failed: {err}")

    coordinator = entry_data.get("optimization_coordinator")
    execute_lock = getattr(coordinator, "_execute_lock", None)
    lock_acquired = False
    if execute_lock is not None:
        await execute_lock.acquire()
        lock_acquired = True

    active_state_keys = ("force_charge_state", "force_discharge_state")
    active_before = {
        key
        for key in active_state_keys
        if isinstance(entry_data.get(key), dict)
        and entry_data[key].get("active", False)
    }

    def reserve_restore_pending() -> bool:
        return bool(
            coordinator
            and getattr(coordinator, "_pre_idle_backup_reserve", None) is not None
            and getattr(coordinator, "battery_controller", None)
        )

    try:
        solar_export_hold = getattr(coordinator, "_solar_export_hold", None)
        if solar_export_hold and solar_export_hold.active:
            try:
                if not await solar_export_hold.clear("monitoring_handoff"):
                    pending.append("solar-export hold cleanup failed")
            except Exception as err:  # noqa: BLE001
                pending.append(f"solar-export hold cleanup failed: {err}")

        has_service = getattr(hass.services, "has_service", None)
        if callable(has_service) and not has_service(DOMAIN, SERVICE_RESTORE_NORMAL):
            if active_before or reserve_restore_pending():
                pending.append(
                    "restore normal service unavailable while PowerSync control "
                    "state still requires cleanup"
                )
            else:
                _LOGGER.warning(
                    "Restore normal service is unavailable; continuing the "
                    "connection handoff because the failed/unloaded entry has no "
                    "active PowerSync control state"
                )
            return pending

        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_RESTORE_NORMAL,
                {
                    "source": "manual",
                    "_force_restore": True,
                    "_allow_monitoring_restore": True,
                },
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 - fall through to other paths
            pending.append(f"restore normal failed: {err}")

        still_active = {
            key
            for key in active_before
            if isinstance(entry_data.get(key), dict)
            and entry_data[key].get("active", False)
        }
        if still_active:
            pending.append(
                "restore normal left active control state: "
                + ", ".join(sorted(still_active))
            )

        if reserve_restore_pending():
            try:
                restored = await coordinator._restore_pre_idle_backup_reserve(
                    coordinator.battery_controller,
                    "monitoring enabled",
                    bypass_monitoring=True,
                )
            except Exception as err:  # noqa: BLE001
                restored = False
                _LOGGER.debug("pre-IDLE reserve restore raised: %s", err)
            if not restored:
                pending.append("pre-IDLE backup reserve restore failed")
    finally:
        if lock_acquired:
            execute_lock.release()
    return pending


def _monitoring_enabled(entry: Any) -> bool:
    options = getattr(entry, "options", None) or {}
    data = getattr(entry, "data", None) or {}
    return bool(options.get(CONF_MONITORING_MODE, data.get(CONF_MONITORING_MODE, False)))


def _record_pending(
    hass: Any, entry: Any, entry_data: dict, pending: list[str], *, initial: bool
) -> None:
    if not pending:
        if entry_data.pop(_RESTORE_PENDING, None) is not None and not initial:
            _LOGGER.info(
                "Monitoring mode: PowerSync restore completed; the battery is back "
                "to its normal settings"
            )
        return
    entry_data[_RESTORE_PENDING] = list(pending)
    if initial:
        _LOGGER.warning(
            "Monitoring mode enabled; PowerSync control has stopped but restore "
            "is not yet confirmed (%s). Retrying in the background.",
            "; ".join(pending),
        )
        entry_data["_monitoring_restore_retry_wanted"] = True


def finish_monitoring_handoff(hass: Any, entry: Any) -> None:
    """Clear the temporary write-block after monitoring persistence.

    Start the background restore retry when the handoff left cleanup pending
    and monitoring mode was persisted.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if not isinstance(entry_data, dict):
        return
    entry_data.pop(_HANDOFF_ACTIVE, None)
    if not entry_data.pop("_monitoring_restore_retry_wanted", False):
        return
    if not entry_data.get(_RESTORE_PENDING) or not _monitoring_enabled(entry):
        return
    _start_restore_retry(hass, entry, entry_data)


def _start_restore_retry(hass: Any, entry: Any, entry_data: dict) -> None:
    previous = entry_data.get(_RESTORE_RETRY_TASK)
    if previous is not None and not previous.done():
        return
    coro = _async_restore_retry_loop(hass, entry, entry_data)
    create = getattr(hass, "async_create_background_task", None)
    try:
        if callable(create):
            task = create(coro, f"{DOMAIN} monitoring restore retry")
        else:
            task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        _LOGGER.warning(
            "Monitoring mode: could not schedule the restore retry; it will be "
            "completed at the next PowerSync start"
        )
        return
    entry_data[_RESTORE_RETRY_TASK] = task


async def _async_restore_retry_loop(hass: Any, entry: Any, entry_data: dict) -> None:
    """Keep restoring until confirmed, monitoring is disabled, or the entry unloads."""
    attempt = 0
    while True:
        delay = _RETRY_DELAYS_S[min(attempt, len(_RETRY_DELAYS_S) - 1)]
        await asyncio.sleep(delay)
        attempt += 1
        if hass.data.get(DOMAIN, {}).get(entry.entry_id) is not entry_data:
            return  # Entry reloaded/unloaded; startup recovery owns cleanup.
        if not _monitoring_enabled(entry):
            # Normal control resumed and owns any remaining cleanup.
            entry_data.pop(_RESTORE_PENDING, None)
            return
        if entry_data.get(_HANDOFF_ACTIVE):
            continue
        try:
            solaredge = entry_data.get("solaredge_coordinator")
            if solaredge is not None and solaredge.control_health != "ready":
                # Device writes are unsafe; only the production path may retry.
                pending = await _async_release_production(entry_data)
            else:
                pending = await _async_release_control(hass, entry, entry_data)
        except Exception as err:  # noqa: BLE001 - keep retrying
            pending = [f"restore retry failed: {err}"]
        _record_pending(hass, entry, entry_data, pending, initial=False)
        if not pending:
            return
        _LOGGER.warning(
            "Monitoring mode: restore still not confirmed after retry %d (%s)",
            attempt,
            "; ".join(pending),
        )
