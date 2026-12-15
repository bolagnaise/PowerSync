"""Durable, gateway-locked ownership of Solplanet meter export settings."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any, Protocol


class Store(Protocol):
    async def async_load(self) -> Any: ...

    async def async_save(self, data: Any) -> None: ...


class MeterBackend(Protocol):
    async def read(self) -> dict[str, int]: ...

    async def compare_and_write(
        self, expected: dict[str, int], desired: dict[str, int],
        *, authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> None: ...


class VerifiedStore:
    """Confirm journal saves through a fresh reader, including during shutdown."""

    def __init__(self, store: Store, reader: Callable[[], Store]) -> None:
        self._store = store
        self._reader = reader

    async def async_load(self) -> Any:
        return await self._store.async_load()

    async def async_save(self, data: Any) -> None:
        async def save_and_verify() -> None:
            await self._store.async_save(data)
            if await self._reader().async_load() != data:
                raise ValueError("Solplanet meter journal save was not confirmed")

        task = asyncio.create_task(save_and_verify())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise


class GuardedJournal:
    """Distinguish first use from a subsequently lost recovery journal."""

    _locks: dict[str, asyncio.Lock] = {}
    _marker = {"initialized": True}

    def __init__(self, key: str, journal: Store, marker: Store) -> None:
        self._journal = journal
        self._marker_store = marker
        self._lock = self._locks.setdefault(key, asyncio.Lock())

    async def _load_locked(self) -> Any:
        marker = await self._marker_store.async_load()
        data = await self._journal.async_load()
        if marker is None:
            if data is None:
                data = {}
                await self._journal.async_save(data)
            await self._marker_store.async_save(self._marker)
        elif marker != self._marker:
            raise ValueError("Solplanet meter journal marker is invalid")
        elif data is None:
            raise ValueError("Solplanet meter recovery journal is missing or corrupt")
        return data

    async def async_load(self) -> Any:
        async with self._lock:
            return await self._load_locked()

    async def async_save(self, data: Any) -> None:
        async with self._lock:
            await self._load_locked()
            await self._journal.async_save(data)


def validate_meter_config(value: Any) -> dict[str, int]:
    """Reject incomplete or unsupported settings rather than guessing a restore."""
    if not isinstance(value, dict) or not value:
        raise ValueError("Solplanet meter settings are unavailable")
    if any(not isinstance(key, str) or isinstance(item, bool) or not isinstance(item, int)
           for key, item in value.items()):
        raise ValueError("Solplanet meter settings contain unsupported values")
    config = dict(value)
    if config.get("regulate") == 5:
        return config
    if config.get("regulate") != 10:
        raise ValueError("Unsupported Solplanet meter regulate mode")
    ctrl_type = config.get("ctrlType")
    if ctrl_type == 0:
        required = {"abs", "limitType", "powerDiff", "lostTime", "lostPowerMax"}
        if config.get("limitType") == 0:
            required.add("target")
        elif config.get("limitType") == 1:
            required.add("targetPer")
        else:
            raise ValueError("Unsupported Solplanet meter power limit type")
    elif ctrl_type == 1:
        required = {
            "failSafe", "usageType", "maxOutCurr", "maxInCurr",
            "currDiff", "lostTime", "lostCurrMax",
        }
        if "maxOutCurr" in config and "lostCurrMax" in config and config["lostCurrMax"] > config["maxOutCurr"]:
            raise ValueError("Solplanet meter current fail-safe exceeds its output limit")
    elif ctrl_type == 2:
        required = {"lostTime"}
    else:
        raise ValueError("Unsupported Solplanet meter control type")
    if not required.issubset(config):
        raise ValueError("Solplanet meter settings are incomplete")
    return config


_OWNED_EXPORT_KEYS = (
    "regulate", "ctrlType", "abs", "limitType", "target",
    "powerDiff", "lostTime", "lostPowerMax",
)


def _export_control_settings(config: dict[str, int]) -> dict[str, int]:
    """Return only the meter fields owned by PowerSync curtailment."""
    return {key: config[key] for key in _OWNED_EXPORT_KEYS if key in config}


def _is_zero_export_config(config: dict[str, int]) -> bool:
    """Return whether the live control mode represents a zero power target."""
    return (
        config.get("regulate") == 10
        and config.get("ctrlType") == 0
        and config.get("limitType") == 0
        and config.get("target") == 0
    )


def _matches_control_mode(config: dict[str, int], expected: dict[str, int]) -> bool:
    """Compare the effective mode while ignoring firmware-normalized auxiliaries."""
    if config.get("regulate") != expected.get("regulate"):
        return False
    if expected.get("regulate") != 10:
        return True
    if config.get("ctrlType") != expected.get("ctrlType"):
        return False
    if expected.get("ctrlType") != 0:
        return True
    if config.get("limitType") != expected.get("limitType"):
        return False
    target_key = "target" if expected.get("limitType") == 0 else "targetPer"
    return config.get(target_key) == expected.get(target_key)


def _restore_export_controls(current: dict[str, int], baseline: dict[str, int]) -> dict[str, int]:
    """Restore owned export fields while preserving unrelated live meter data."""
    restored = deepcopy(current)
    for key in _OWNED_EXPORT_KEYS:
        if key in baseline:
            restored[key] = baseline[key]
        else:
            restored.pop(key, None)
    return validate_meter_config(restored)


def zero_export_config(baseline: dict[str, int]) -> dict[str, int]:
    """Preserve unrelated settings, replacing only the power-mode export controls."""
    target = validate_meter_config(baseline)
    target.update(regulate=10, ctrlType=0, abs=0, limitType=0, target=0,
                  powerDiff=0, lostTime=30, lostPowerMax=0)
    return validate_meter_config(target)


class SolplanetMeterOwnership:
    """Save meter settings before curtailment and retain them until confirmed restored."""

    _locks: dict[str, asyncio.Lock] = {}

    def __init__(
        self, store: Store, backend: MeterBackend, *,
        owner_entry_id: str, upstream_entry_id: str, meter_serial: str,
    ) -> None:
        if not owner_entry_id or not upstream_entry_id or not meter_serial:
            raise ValueError("Solplanet meter ownership requires exact entry and meter identities")
        self._store = store
        self._backend = backend
        self._identity = (owner_entry_id, upstream_entry_id, meter_serial)
        self._lock = self._locks.setdefault(upstream_entry_id, asyncio.Lock())

    async def _load(self) -> dict[str, Any] | None:
        saved = await self._store.async_load()
        if saved is None or saved == {}:
            return None
        if (
            not isinstance(saved, dict)
            or saved.get("version") != 1
            or (saved.get("owner"), saved.get("upstream"), saved.get("meter")) != self._identity
            or saved.get("phase") not in ("applying", "active", "restoring")
        ):
            raise ValueError("Solplanet meter ownership journal does not match the selected device")
        saved["baseline"] = validate_meter_config(saved.get("baseline"))
        saved["target"] = validate_meter_config(saved.get("target"))
        return saved

    async def curtail(self, authorize: Callable[[], Awaitable[None]]) -> None:
        async with self._lock:
            saved = await self._load()
            current = validate_meter_config(await self._backend.read())
            if saved is None:
                baseline = current
                target = zero_export_config(current)
            else:
                baseline, target = saved["baseline"], saved["target"]
                if saved["phase"] == "restoring":
                    raise ValueError("Solplanet meter restore is incomplete")
                matches_baseline = _matches_control_mode(current, baseline)
                matches_target = _is_zero_export_config(current)
                if not (matches_baseline or matches_target):
                    raise ValueError("Solplanet meter settings changed externally")
                if matches_baseline and not matches_target:
                    # The meter is back on its baseline mode (an interrupted
                    # apply, or a firmware/reboot reset); its live fields are
                    # the truth to restore later. A zero-export reading may be
                    # our own target, so it never replaces the saved snapshot.
                    baseline = current
                # Build the target from live settings so re-applying never
                # writes back stale unrelated fields from the original snapshot.
                target = zero_export_config(current)
            journal = {
                "version": 1, "owner": self._identity[0], "upstream": self._identity[1],
                "meter": self._identity[2], "baseline": deepcopy(baseline),
                "target": deepcopy(target), "phase": "applying",
            }
            await self._store.async_save(journal)
            if _export_control_settings(current) != _export_control_settings(target):
                await self._backend.compare_and_write(current, target, authorize=authorize)
            journal["phase"] = "active"
            await self._store.async_save(journal)

    async def restore(
        self, authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        async with self._lock:
            saved = await self._load()
            if saved is None:
                return True
            current = validate_meter_config(await self._backend.read())
            baseline, target = saved["baseline"], saved["target"]
            matches_baseline = _matches_control_mode(current, baseline)
            matches_target = _is_zero_export_config(current)
            if not (matches_baseline or matches_target):
                raise ValueError("Solplanet meter settings changed externally; restore deferred")
            if _export_control_settings(current) != _export_control_settings(baseline):
                # Restore every owned field, including auxiliaries a zero-target
                # baseline shares its control mode with.
                desired = _restore_export_controls(current, baseline)
                saved["phase"] = "restoring"
                await self._store.async_save(saved)
                await self._backend.compare_and_write(
                    current, desired, authorize=authorize,
                )
            await self._store.async_save({})
            return True


class SolplanetGatewayMeterBackend:
    """Read, compare and write meter settings in one upstream gateway turn."""

    def __init__(self, coordinator: Any, check_target: Callable[[], None]) -> None:
        self._coordinator = coordinator
        self._check_target = check_target

    async def _read_locked(self) -> dict[str, int]:
        self._check_target()
        response = await self._coordinator.api.client.post("getting.cgi", {"cmd": "get_meter_req"})
        self._check_target()
        if not isinstance(response, dict) or response.get("status") != 200:
            raise ValueError("Solplanet meter settings read failed")
        return validate_meter_config(response.get("payload"))

    async def read(self) -> dict[str, int]:
        async with self._coordinator.runtime.coordinator_lock:
            return await self._read_locked()

    async def compare_and_write(
        self, expected: dict[str, int], desired: dict[str, int],
        *, authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        expected, desired = validate_meter_config(expected), validate_meter_config(desired)
        async with self._coordinator.runtime.coordinator_lock:
            if await self._read_locked() != expected:
                raise ValueError("Solplanet meter settings changed before write")
            if authorize is not None:
                await authorize()
                if await self._read_locked() != expected:
                    raise ValueError("Solplanet meter settings changed during authorization")
                await authorize()
            self._check_target()
            response = await self._coordinator.api.client.post(
                "setting.cgi", {"cmd": "set_meter_req", "payload": desired}
            )
            self._check_target()
            if not isinstance(response, dict) or response.get("status") != 200:
                raise ValueError("Solplanet meter settings write failed")
            if await self._read_locked() != desired:
                raise ValueError("Solplanet meter settings write was not confirmed")


def select_solplanet_main_meter(runtime: Any, selected_serial: str = "") -> str:
    """Resolve a currently listed main meter without selecting a submeter."""
    data = getattr(runtime, "data", None)
    if not isinstance(data, dict) or not isinstance(data.get("meter"), dict):
        raise ValueError("Solplanet meter inventory is unavailable")
    is_listed = getattr(runtime, "is_listed", None)
    if not callable(is_listed):
        raise ValueError("Solplanet meter inventory is unavailable")
    main_id = getattr(runtime, "app_main_meter_id", None)
    candidates = [
        serial for serial, item in data["meter"].items()
        if isinstance(serial, str) and serial and isinstance(item, dict)
        and is_listed("meter", serial) and not item.get("is_submeter")
        and ("app_info" not in item or serial == main_id)
    ]
    if selected_serial:
        if selected_serial not in candidates:
            raise ValueError("Selected Solplanet main meter is unavailable")
        return selected_serial
    if len(candidates) != 1:
        raise ValueError("Select exactly one available Solplanet main meter")
    return candidates[0]


def create_solplanet_meter_ownership(
    hass: Any, owner_entry_id: str, upstream_entry_id: str, meter_serial: str,
    store: Store | None = None,
) -> SolplanetMeterOwnership:
    """Bind the meter journal to the active entries and the selected main meter."""
    from custom_components.solplanet.coordinator import validate_meter_write_target

    if not meter_serial:
        raise ValueError("A Solplanet main meter must be selected for control")
    entry = hass.config_entries.async_get_entry(upstream_entry_id)
    if entry is None or entry.domain != "solplanet":
        raise ValueError("Selected Solplanet integration is unavailable")
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        raise ValueError("Selected Solplanet integration is not loaded")
    coordinator = runtime.coordinator
    if coordinator.api.version != "v2":
        raise ValueError("Solplanet meter control requires the V2 protocol")
    owner_runtime = hass.data.get("power_sync", {}).get(owner_entry_id)
    if owner_runtime is None:
        raise ValueError("PowerSync entry is not loaded")
    generation = owner_runtime.get("aemo_dispatch_generation")

    def check_target() -> None:
        current_owner = hass.data.get("power_sync", {}).get(owner_entry_id)
        entry_state = getattr(entry, "state", None)
        state = getattr(entry_state, "value", entry_state)
        if (
            hass.config_entries.async_get_entry(upstream_entry_id) is not entry
            or getattr(entry, "runtime_data", None) is not runtime
            or state != "loaded"
            or current_owner is not owner_runtime
            or current_owner.get("aemo_dispatch_generation") is not generation
            or current_owner.get("aemo_dispatch_stopping")
        ):
            raise ValueError("Solplanet or PowerSync control entry is no longer active")
        validate_meter_write_target(runtime, meter_serial)

    check_target()
    if store is None:
        key = f"power_sync.solplanet_meter.{upstream_entry_id}"
        store = create_solplanet_journal(hass, key)
    return SolplanetMeterOwnership(
        store,
        SolplanetGatewayMeterBackend(coordinator, check_target),
        owner_entry_id=owner_entry_id,
        upstream_entry_id=upstream_entry_id,
        meter_serial=meter_serial,
    )


def create_solplanet_journal(hass: Any, key: str) -> GuardedJournal:
    """Build a verified, loss-detecting journal for one upstream gateway."""
    from homeassistant.helpers.storage import Store

    def verified(store_key: str) -> VerifiedStore:
        return VerifiedStore(
            Store(hass, 1, store_key, atomic_writes=True),
            lambda: Store(hass, 1, store_key, atomic_writes=True),
        )

    return GuardedJournal(key, verified(key), verified(f"{key}.initialized"))
