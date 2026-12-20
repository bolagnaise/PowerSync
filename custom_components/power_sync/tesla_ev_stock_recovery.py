"""Home Assistant bindings for stock Tesla BLE restart and reconciliation.

Restart retires an old RAM queue.  It never proves the outcome of a vehicle
command.  The durable recovery manager grants new authority only after the
separate, exact native-cloud observation has converged.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import logging
import math
import time
from typing import Any, Callable, Mapping

DOMAIN = "power_sync"
_LOGGER = logging.getLogger(__name__)
RESET_TIMEOUT = 180.0
POLL_SECONDS = 0.1
RECONCILE_READ_TIMEOUT = 40.0
RECONCILE_RETRY_SECONDS = 5.0
AUTOMATIC_RECOVERY_RETRY_SECONDS = 300.0

# Supported source profiles, rather than an arbitrary project-name heuristic.
# These profiles use ordinary supported stock-device trust, not binary
# attestation. The transaction must additionally exercise and verify reboot.
STOCK_PROFILES = {
    ("PedroKTFC.esphome-tesla-ble", "2026.2.0", "2026.1.5"):
        "PedroKTFC/esphome-tesla-ble@3906351db4bba7e533ee7c7af13b460306ad5d65",
    ("PedroKTFC.esphome-tesla-ble", "2026.8.0", "2026.6.5"):
        "PedroKTFC/esphome-tesla-ble@00ff23e74da1ec6beebca486898d48745862cd07",
}

# Host package metadata is resolved in an executor before a recovery or
# enrollment entrypoint reaches the synchronous bridge resolver.  The
# resolver and transaction fence are deliberately cache-only: repeated
# identity checks run on the event loop without touching package metadata.
HOST_CONTRACT_CACHE_KEY = "_tesla_stock_host_contract"
_HOST_CONTRACT_LOCK_KEY = "_tesla_stock_host_contract_lock"
STOCK_HOST_PROFILES = {
    ("2026.10.4", "46.6.0"): "homeassistant/core@2026.10.4;aioesphomeapi@46.6.0",
    ("2026.11.2", "46.25.0"): "homeassistant/core@2026.11.2;aioesphomeapi@46.25.0",
    ("2026.11.3", "46.25.0"): "homeassistant/core@2026.11.3;aioesphomeapi@46.25.0",
}


def _host_contract_cache(hass: Any) -> dict[str, Any] | None:
    data = getattr(hass, "data", None)
    value = data.get(HOST_CONTRACT_CACHE_KEY) if isinstance(data, Mapping) else None
    return value if isinstance(value, dict) else None


def _stock_host_source(hass: Any) -> str | None:
    value = _host_contract_cache(hass)
    if value is None or value.get("state") != "ready":
        return None
    core_version = value.get("homeassistant")
    api_version = value.get("aioesphomeapi")
    if not isinstance(core_version, str) or not isinstance(api_version, str):
        return None
    return STOCK_HOST_PROFILES.get((core_version, api_version))


def _read_host_contract_versions() -> tuple[str, str]:
    """Read package versions; called only by an executor-backed prime."""
    from homeassistant.const import __version__
    from importlib.metadata import version

    return str(__version__), str(version("aioesphomeapi"))


async def async_prepare_stock_host_contract(hass: Any) -> bool:
    """Prime the exact host contract without metadata I/O on the event loop."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return False
    cached = _host_contract_cache(hass)
    if isinstance(cached, dict) and cached.get("state") in {"ready", "failed"}:
        return _stock_host_source(hass) is not None
    lock = data.get(_HOST_CONTRACT_LOCK_KEY)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        data[_HOST_CONTRACT_LOCK_KEY] = lock
    async with lock:
        cached = _host_contract_cache(hass)
        if isinstance(cached, dict) and cached.get("state") in {"ready", "failed"}:
            return _stock_host_source(hass) is not None
        try:
            executor = getattr(hass, "async_add_executor_job", None)
            if callable(executor):
                homeassistant_version, aioesphomeapi_version = await executor(
                    _read_host_contract_versions
                )
            else:
                loop = asyncio.get_running_loop()
                homeassistant_version, aioesphomeapi_version = await loop.run_in_executor(
                    None, _read_host_contract_versions
                )
            data[HOST_CONTRACT_CACHE_KEY] = {
                "state": "ready",
                "homeassistant": homeassistant_version,
                "aioesphomeapi": aioesphomeapi_version,
            }
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _LOGGER.warning(
                "Tesla stock recovery host contract unavailable: %s",
                type(error).__name__,
            )
            data[HOST_CONTRACT_CACHE_KEY] = {"state": "failed"}
            return False
    return _stock_host_source(hass) is not None


def _identity(hass: Any, entity_id: str) -> dict[str, str] | None:
    try:
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(hass)
    except (ImportError, AttributeError, TypeError):
        registry = getattr(hass, "entity_registry", None)
    getter = getattr(registry, "async_get", None)
    entity = getter(entity_id) if callable(getter) else None
    if entity is None or getattr(entity, "disabled_by", None) is not None:
        return None
    identity = {key: getattr(entity, key, None) for key in (
        "platform", "config_entry_id", "device_id", "unique_id")}
    if any(not isinstance(value, str) or not value for value in identity.values()):
        return None
    return {**identity, "entity_id": entity_id}


def _stamp(state: Any) -> float | None:
    stamp = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    try:
        value = stamp.timestamp() if hasattr(stamp, "timestamp") else float(stamp)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _uptime(hass: Any, entity_id: str) -> dict[str, Any] | None:
    state = hass.states.get(entity_id)
    try:
        value = float(state.state)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    stamp = _stamp(state)
    if not math.isfinite(value) or value < 0 or stamp is None:
        return None
    # The source entity is pinned separately. A reconnect must publish a new
    # sample; restoring an old HA state does not set fresh=True here.
    return {"uptime": value, "observed_at": stamp}


@dataclass(frozen=True)
class StockBridge:
    vin: str
    prefix: str
    identities: Mapping[str, Mapping[str, str]]
    runtime_data: Any
    runtime_ref: Any
    metadata: tuple[str, str, str]
    host_source: str

    @property
    def producer(self) -> str:
        identity = self.identities["charger"]
        return f"esphome:{identity['config_entry_id']}:{identity['device_id']}:{identity['unique_id']}"

    @property
    def identity(self) -> dict[str, Any]:
        return {**self.identities["charger"], "vin": self.vin,
                "prefix": self.prefix,
                "entities": {key: dict(value) for key, value in self.identities.items()},
                "metadata": list(self.metadata), "producer_identity": self.producer}

    @property
    def profile(self) -> dict[str, Any]:
        return {"profile_id": "esphome_tesla_ble_volatile_v1",
                "queue_persistence": "ram_only", "host_replay": "none",
                "qualification": "source_and_runtime_exercise",
                "source": STOCK_PROFILES[self.metadata],
                "host_source": self.host_source,
                "max_uptime_after_reset": 120.0, "advance_wait": 0.0}


def resolve_stock_bridge(
    hass: Any, entry: Any, vin: str, *, require_uptime: bool = True,
    reasons: list[str] | None = None,
) -> StockBridge | None:
    """Resolve only the configured VIN's enabled exact ESPHome producer.

    ``reasons`` optionally receives the failed check so an operator-run
    recovery can report why the bridge was not accepted.
    """
    def refuse(reason: str) -> None:
        if reasons is not None:
            reasons.append(reason)
        return None

    # This synchronous function is called repeatedly from await-boundary
    # fences.  It must never perform package metadata I/O on the event loop.
    host_source = _stock_host_source(hass)
    if host_source is None:
        return refuse("stock_host_contract_unavailable")
    from .tesla_ble_mapping import resolve_ble_prefixes, vehicle_ble_prefix
    config = {**entry.data, **entry.options}
    prefix = vehicle_ble_prefix(config, vin, resolved_prefixes=resolve_ble_prefixes(hass, config))
    if not prefix:
        return refuse("ble_prefix_not_mapped")
    entities = {"charger": f"switch.{prefix}_charger",
                "restart": f"button.{prefix}_restart",
                "uptime": f"sensor.{prefix}_uptime",
                "radio": f"switch.{prefix}_ble_connection"}
    identities = {key: _identity(hass, entity_id) for key, entity_id in entities.items()}
    missing = [entities[key] for key, identity in identities.items() if identity is None]
    if missing:
        return refuse("stock_bridge_entity_missing:" + ",".join(missing))
    charger = identities["charger"]
    if any(identity["platform"] != "esphome" or any(
        identity[key] != charger[key] for key in ("config_entry_id", "device_id")
    ) for identity in identities.values()):
        return refuse("stock_bridge_entities_not_one_esphome_device")
    config_entry = hass.config_entries.async_get_entry(charger["config_entry_id"])
    runtime_data = getattr(config_entry, "runtime_data", None)
    info = getattr(runtime_data, "device_info", None)
    metadata = tuple(str(getattr(info, key, "")) for key in (
        "project_name", "project_version", "esphome_version"))
    if metadata not in STOCK_PROFILES:
        return refuse("stock_bridge_firmware_unsupported:" + "/".join(metadata))
    if getattr(runtime_data, "client", None) is None:
        return refuse("stock_bridge_not_connected")
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not isinstance(runtime, dict):
        return refuse("entry_unavailable")
    if require_uptime and _uptime(hass, entities["uptime"]) is None:
        return refuse("stock_bridge_uptime_unavailable")
    return StockBridge(
        str(vin), prefix, identities, runtime_data, runtime, metadata, host_source
    )


class StockBridgeTransaction:
    """Bind every await to the same registry, API runtime and recovery scope."""

    def __init__(self, hass: Any, entry: Any, bridge: StockBridge):
        self.hass, self.entry, self.bridge = hass, entry, bridge
        self.deadline = time.monotonic() + RESET_TIMEOUT
        self.reset_at: float | None = None
        self.last_uptime: dict[str, Any] | None = None
        self.saw_disconnect = False
        self.generation: int | None = None

    def current(self) -> bool:
        from .tesla_ev_recovery import current_vehicle_generation
        current = resolve_stock_bridge(
            self.hass, self.entry, self.bridge.vin, require_uptime=False,
        )
        return bool(current is not None and current.identity == self.bridge.identity
                    and current.host_source == self.bridge.host_source
                    and current.runtime_data is self.bridge.runtime_data
                    and current.runtime_ref is self.bridge.runtime_ref
                    and (self.generation is None or self.generation == current_vehicle_generation(
                        self.hass, self.entry, self.bridge.vin))
                    and self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id) is current.runtime_ref)

    async def wait(self, predicate: Any) -> None:
        while time.monotonic() < self.deadline:
            if not self.current():
                raise RuntimeError("stock_bridge_identity_changed")
            if predicate():
                return
            await asyncio.sleep(POLL_SECONDS)
        raise TimeoutError("stock_bridge_observation_timeout")

    async def restart(self) -> bool:
        radio = self.hass.states.get(self.bridge.identities["radio"]["entity_id"])
        if (not self.current() or getattr(self.bridge.runtime_data, "available", None) is not True
                or getattr(radio, "state", None) != "on"):
            return False
        # Observe availability concurrently with the blocking service; a fast
        # disconnect must not be missed while awaiting its normal return.
        self.reset_at = time.time()
        async def watch() -> None:
            await self.wait(lambda: getattr(self.bridge.runtime_data, "available", None) is False)
            self.saw_disconnect = True
        observer = asyncio.create_task(watch())
        try:
            await asyncio.wait_for(
                self.hass.services.async_call("button", "press", {
                    "entity_id": self.bridge.identities["restart"]["entity_id"]}, blocking=True),
                timeout=max(0.001, self.deadline - time.monotonic()),
            )
            await observer
        finally:
            if not observer.done():
                observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)
        return self.current() and self.saw_disconnect

    async def disconnected(self) -> bool:
        return self.current() and self.saw_disconnect

    async def connected(self) -> bool:
        await self.wait(lambda: getattr(self.bridge.runtime_data, "available", None) is True)
        return True

    def identity(self) -> dict[str, Any]:
        return self.bridge.identity if self.current() else {}

    async def uptime(self) -> dict[str, Any]:
        entity = self.bridge.identities["uptime"]["entity_id"]
        if self.reset_at is None:
            requested_at = time.time()

            def fresh() -> bool:
                value = _uptime(self.hass, entity)
                if (value is None or value["observed_at"] <= requested_at
                        or not self.current()):
                    return False
                self.last_uptime = value
                return True

            await self.wait(fresh)
            if self.last_uptime is None:
                raise RuntimeError("stock_bridge_uptime_unavailable")
            return dict(self.last_uptime)
        before = self.last_uptime
        def changed() -> bool:
            value = _uptime(self.hass, entity)
            if value is None or value["observed_at"] <= self.reset_at:
                return False
            if before is not None and value["observed_at"] <= before["observed_at"]:
                return False
            self.last_uptime = value
            return True
        await self.wait(changed)
        return dict(self.last_uptime)


def reconciliation_evidence(observation: Any) -> dict[str, Any] | None:
    """Keep native requested settings distinct from actual charging current."""
    if observation is None or getattr(observation, "origin", None) != "native_cloud":
        return None
    paths = getattr(observation, "field_provenance", {})
    return {"vin": observation.vin, "requested_current": observation.requested_current,
            "charge_limit": observation.charge_limit_soc,
            "charging_state": observation.charge_state,
            "charger_actual_current": observation.charger_actual_current,
            "power": observation.charger_power,
            "observed_at": observation.source_charge_timestamp,
            "source_charge_timestamp": observation.source_charge_timestamp,
            "independent": True, "origin": observation.origin,
            "producer_identity": observation.producer_identity,
            "config_entry_id": observation.config_entry_id, "device_id": observation.device_id,
            "domain": observation.domain,
            "provenance": {
                "requested_current": paths.get("requested_current"),
                "charge_limit": paths.get("charge_limit_soc"),
                "charging": paths.get("charge_state"),
                "power": paths.get("charger_power"),
            }}


def _same_producer(identity: Any, bridge: StockBridge) -> bool:
    wanted = bridge.identities["charger"]
    return isinstance(identity, Mapping) and all(
        identity.get(key) == wanted.get(key)
        for key in ("platform", "config_entry_id", "device_id")
    )


def _covered_records(snapshot: Mapping[str, Any], bridge: StockBridge) -> list[dict[str, str]]:
    """Select actual surviving records on the pinned physical producer."""
    covered = []
    vehicles = snapshot.get("recovery", {}).get("vehicles", {})
    for vin, ledger in vehicles.items():
        if not isinstance(ledger, Mapping):
            continue
        for attempt_id, record in ledger.get("attempts", {}).items():
            route = record.get("route", {})
            if (record.get("outcome", "pending") in {"pending", "sent_unknown"}
                    and not record.get("recovery_retired") and route.get("kind") == "ble"
                    and route.get("prefix") == bridge.prefix
                    and _same_producer(route.get("entity_identity"), bridge)):
                covered.append({"vehicle_id": str(vin), "attempt_id": str(attempt_id)})
        for hazard_id, hazard in ledger.get("hazards", {}).items():
            binding = hazard.get("binding", {}).get("entities", {})
            if (hazard.get("kind") == "ble_quarantine"
                    and hazard.get("state") in {"pending", "isolated"}
                    and not hazard.get("recovery_retired")
                    and hazard.get("prefix") == bridge.prefix
                    and _same_producer(binding.get("charger"), bridge)):
                covered.append({
                    "vehicle_id": str(vin), "hazard_id": str(hazard_id),
                    "attempt_id": str(hazard.get("attempt_id"))
                    if hazard.get("attempt_id") is not None else None,
                })
    return covered


def _background_proof_cutoff(snapshot: Mapping[str, Any], bridge: StockBridge) -> float | None:
    """Require idle evidence newer than every unresolved command on this bridge."""
    refs = _covered_records(snapshot, bridge)
    if not refs or any(ref["vehicle_id"] != bridge.vin for ref in refs):
        return None
    ledger = snapshot["recovery"]["vehicles"][bridge.vin]
    timestamps = []
    for ref in refs:
        if "hazard_id" in ref:
            stamp = ledger["hazards"][ref["hazard_id"]].get("requested_epoch")
        else:
            stamp = ledger["attempts"][ref["attempt_id"]].get("submitted_epoch")
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
            return None
        timestamps.append(stamp)
    return max(timestamps)


async def async_register_evidence_loss(
    hass: Any, entry: Any, *, vins: list[str], operator_confirmation: bool,
    provenance: Any, surviving_facts: Any,
) -> list[str]:
    """Preserve a real loss incident without manufacturing a historical command.

    Every current bridge is recorded before any scope is confirmed. A partial
    save therefore leaves held incidents, never a partially recovered site.
    The caller supplies the operator's actual producer-inventory confirmation.
    """
    from .tesla_ev_recovery import (
        async_confirm_recovery_scope, async_record_evidence_loss,
        recovery_sidecar_snapshot,
    )
    from .tesla_ble_mapping import parse_tesla_ble_vehicle_mapping
    if not await async_prepare_stock_host_contract(hass):
        raise ValueError("evidence_loss_host_contract_unavailable")
    config = {**entry.data, **entry.options}
    configured = parse_tesla_ble_vehicle_mapping(config.get("tesla_ble_vehicle_mapping"))
    if not configured or set(configured) != {str(vin) for vin in vins}:
        raise ValueError("evidence_loss_vehicle_inventory_incomplete")
    bridges = [resolve_stock_bridge(hass, entry, str(vin)) for vin in vins]
    if not bridges or any(bridge is None for bridge in bridges):
        raise ValueError("evidence_loss_producer_scope_incomplete")
    inventory = [bridge.identity for bridge in bridges]
    if len({bridge.producer for bridge in bridges}) != len(bridges):
        raise ValueError("evidence_loss_producer_scope_ambiguous")
    ids = []
    for bridge in bridges:
        incident = await async_record_evidence_loss(
            hass, entry, surviving_facts=surviving_facts, provenance=provenance,
            missing_fields=["historical_attempt_id", "historical_numeric_target",
                            "complete_historical_producer_binding"],
            candidate_producers=[bridge.identity], candidate_vehicles=[bridge.vin],
            covered_attempts=[],
            scope_basis={"kind": "operator_inventory_and_current_registry",
                         "complete_current_inventory": inventory,
                         "historical_identity_reconstructed": False},
        )
        if incident is None:
            raise RuntimeError("evidence_loss_incident_not_persisted")
        ids.append(incident["incident_id"])
    if operator_confirmation is True:
        for incident_id in ids:
            snapshot = recovery_sidecar_snapshot(hass, entry)
            result = await async_confirm_recovery_scope(
                hass, entry, incident_id, expected_revision=snapshot["revision"],
                operator_confirmation=True,
            )
            if not result:
                raise RuntimeError("evidence_loss_scope_not_persisted")
    return ids


async def async_recover_vehicle_transport(
    hass: Any, entry: Any, vin: str, *, incident_id: str | None = None,
    automatic: bool = False,
    background_authorize: Callable[[], bool] | None = None,
    reasons: list[str] | None = None,
) -> bool:
    """Recover one exact stock producer without changing charging settings.

    ``reasons`` optionally receives the check that stopped this recovery
    before the incident machinery recorded its own ``last_error``.
    """
    from .const import CONF_EV_PROVIDER, EV_PROVIDER_BOTH, EV_PROVIDER_FLEET_API
    from .tesla_ev_observation import (
        async_read_independent_tesla_vehicle,
        async_wake_independent_tesla_vehicle,
        get_tesla_vehicle_observation,
        independent_tesla_source_binding,
    )
    from .tesla_ev_recovery import (
        async_confirm_recovery_scope, async_record_evidence_loss, async_recover_stock,
        current_vehicle_generation, recovery_sidecar_snapshot,
    )
    background = background_authorize is not None

    def fail(reason: str) -> bool:
        if reasons is not None:
            reasons.append(reason)
        return False

    def permitted():
        return background_authorize is None or background_authorize()

    if not permitted():
        return fail("not_permitted")
    if not await async_prepare_stock_host_contract(hass):
        return fail("stock_host_contract_unavailable")
    if not permitted():
        return fail("not_permitted")
    bridge_reasons: list[str] = []
    bridge = resolve_stock_bridge(hass, entry, str(vin), reasons=bridge_reasons)
    if bridge is None:
        return fail(bridge_reasons[-1] if bridge_reasons else "stock_bridge_unresolved")
    source_binding = independent_tesla_source_binding(hass, str(vin))
    radio_entity = bridge.identities["radio"]["entity_id"]
    radio = hass.states.get(radio_entity)
    if source_binding is None:
        return fail("independent_tesla_source_unavailable")
    if getattr(radio, "state", None) != "on":
        return fail(f"ble_connection_switch_not_on:{radio_entity}")

    def observation_matches(observation):
        return observation is not None and all(
            getattr(observation, key, None) == source_binding.get(key)
            for key in ("vin", "domain", "config_entry_id", "device_id", "producer_identity")
        )

    def observed_idle(sample):
        return (observation_matches(sample)
                and sample.charge_state.lower() in {"stopped", "complete", "disconnected", "nopower"}
                and sample.charger_actual_current == 0 and sample.charger_power == 0)

    def idle_observed(after=None):
        return observed_idle(get_tesla_vehicle_observation(hass, str(vin), updated_after=after))

    if background and not idle_observed():
        return False
    runtime = bridge.runtime_ref
    # Recovery work has its own lane; it never holds the car's Stop lane or
    # the site admission lock while rebooting/observing a provider.
    locks = runtime.setdefault("_tesla_stock_recovery_locks", {})
    lock = locks.setdefault(bridge.producer, asyncio.Lock())
    if lock.locked():
        return fail("recovery_already_running")
    async with lock:
        if not permitted():
            return fail("not_permitted")
        snapshot = recovery_sidecar_snapshot(hass, entry)
        if snapshot is None:
            return fail("recovery_journal_unavailable")
        idle_after = _background_proof_cutoff(snapshot, bridge) if background else None
        if background and (idle_after is None or not idle_observed(idle_after)):
            return False
        incidents = snapshot.get("incidents", {})
        if incident_id is not None:
            incident = incidents.get(incident_id)
        else:
            incident = next((value for value in incidents.values()
                             if str(vin) in value.get("current_candidate_vehicles", [])
                             and value.get("phase") != "released"), None)
        if incident is None:
            covered = _covered_records(snapshot, bridge)
            if not covered:
                return fail("no_unresolved_commands_on_this_bridge")
            affected = list(dict.fromkeys(item["vehicle_id"] for item in covered))
            # A physical bridge can retire all its old VIN authority, but the
            # currently supported explicit mapping is one VIN per bridge.
            if affected != [str(vin)]:
                return fail("bridge_commands_cover_other_vehicles")
            incident = await async_record_evidence_loss(
                hass, entry, kind="command_uncertainty", covered_attempts=covered,
                candidate_producers=[bridge.identity], candidate_vehicles=affected,
                stock_scope={"vehicle_id": str(vin), "producer": bridge.identity},
                scope_basis={"kind": "recorded_binding_and_current_registry"},
            )
            if incident is None:
                return fail("incident_not_recorded")
            snapshot = recovery_sidecar_snapshot(hass, entry)
            confirmed = await async_confirm_recovery_scope(
                hass, entry, incident["incident_id"], expected_revision=snapshot["revision"],
                automatic=True,
            )
            if not confirmed:
                return fail("recovery_scope_not_confirmed")
            incident = confirmed
        elif (isinstance(incident, Mapping)
              and incident.get("kind") == "command_uncertainty"
              and incident.get("scope_closed") is not True):
            # A prior exact-scope confirmation may have lost a sidecar CAS
            # race after recording the incident.  Retry only that narrow,
            # journal-backed command uncertainty: evidence-loss incidents
            # still require the operator, and a changed bridge/VIN is rejected
            # by the confirmation inventory checks below.
            retry_snapshot = recovery_sidecar_snapshot(hass, entry)
            confirmed = await async_confirm_recovery_scope(
                hass, entry, incident["incident_id"],
                expected_revision=retry_snapshot["revision"],
                candidate_producers=[bridge.identity],
                candidate_vehicles=[str(vin)],
                scope_basis=incident.get("scope_basis"),
                automatic=True,
            )
            if not confirmed:
                return fail("recovery_scope_not_confirmed")
            incident = confirmed
        if (not isinstance(incident, Mapping)
                or incident.get("current_candidate_vehicles") != [str(vin)]
                or incident.get("current_candidate_producers") != [bridge.identity]):
            return fail("incident_scope_mismatch")
        if incident.get("phase") == "released":
            return True
        last_error_at = incident.get("last_error_at")
        if ((automatic or background) and type(last_error_at) in (int, float)
                and time.time() - last_error_at < AUTOMATIC_RECOVERY_RETRY_SECONDS):
            return fail("automatic_retry_backoff")
        prior_reset_at = incident.get("reset_started_at")
        if background and prior_reset_at is not None:
            if (type(prior_reset_at) not in (int, float) or not math.isfinite(prior_reset_at)
                    or time.time() - prior_reset_at < AUTOMATIC_RECOVERY_RETRY_SECONDS):
                return False
            idle_after = max(idle_after, prior_reset_at)
        transaction = StockBridgeTransaction(hass, entry, bridge)
        first_observations: dict[str, Any] = {}

        def source_current() -> bool:
            return (permitted() and transaction.current()
                    and getattr(hass.states.get(radio_entity), "state", None) == "on"
                    and independent_tesla_source_binding(hass, str(vin)) == source_binding)

        def quiesce(*_args: Any) -> bool:
            transaction.generation = current_vehicle_generation(hass, entry, str(vin))
            return source_current()

        async def restart():
            # The bridge must still belong to an idle vehicle at the actual reset boundary.
            if background and (not source_current() or not idle_observed(idle_after)):
                return False
            return await transaction.restart()

        def cloud_wake_allowed() -> bool:
            if background:
                return False
            config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
            return config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API) in (
                EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH,
            )

        async def read_observation(
            vehicle: str, *, updated_after: Any | None = None,
            allow_paid_refresh: bool | None = None,
            deadline: float | None = None,
        ) -> Any:
            """Read only while the exact recovery binding and policy remain current."""
            if (vehicle != str(vin) or not source_current()
                    or deadline is not None and time.monotonic() >= deadline):
                return None
            paid = cloud_wake_allowed() if allow_paid_refresh is None else bool(
                allow_paid_refresh
            )
            if paid and not cloud_wake_allowed():
                return None
            return await async_read_independent_tesla_vehicle(
                hass, vehicle,
                timeout=min(20, max(0.001, deadline - time.monotonic())) if deadline is not None else 20,
                updated_after=updated_after,
                allow_paid_refresh=paid,
                authorize=lambda: source_current() and (
                    not paid or cloud_wake_allowed()
                ) and (deadline is None or time.monotonic() < deadline),
            )

        async def observe(vehicle: str) -> dict[str, Any] | None:
            if vehicle != str(vin) or not source_current():
                return None
            observation = await read_observation(vehicle)
            if observation is None and source_current() and not background:
                # Wake is a separate non-charging operation. The old producer
                # has already been retired; retain the recovery generation
                # while allowing the ordinary bounded BLE wake/readiness wait.
                from .automations.actions import _wake_tesla_ble
                await _wake_tesla_ble(
                    hass, bridge.prefix, wait_timeout=120, allow_backoff=False,
                    authorize=source_current,
                )
                if not source_current():
                    return None
                observation = await read_observation(vehicle)
            if observation is None and source_current() and cloud_wake_allowed():
                # BLE remains the primary recovery path. Only after its
                # bounded wake/read attempt has produced no exact cloud
                # charge-state response may the independent native cloud
                # client request one wake. A wake acknowledgement is not
                # reconciliation evidence; the following fresh read is.
                cloud_wake = await async_wake_independent_tesla_vehicle(
                    hass, vehicle, expected_binding=source_binding,
                    authorize=lambda: source_current() and cloud_wake_allowed(),
                    timeout=60,
                )
                if not source_current():
                    return None
                if cloud_wake:
                    observation = await read_observation(
                        vehicle, allow_paid_refresh=True,
                    )
            if (not source_current() or not observation_matches(observation)
                    or (background and not observed_idle(observation))):
                return None
            evidence = reconciliation_evidence(observation)
            if evidence is not None:
                first_observations[vehicle] = observation
            return evidence

        async def reconcile(_observations: Any) -> bool:
            # Use the native requested-setting endpoint contract and two new
            # measurements. This is operational convergence, not a claim that
            # higher counters or a Stop cancelled an old signed message.
            for vehicle, first in first_observations.items():
                deadline = time.monotonic() + RECONCILE_READ_TIMEOUT
                await asyncio.sleep(1)
                if not source_current():
                    return False
                second = None
                for attempt in range(3):
                    if not source_current() or time.monotonic() >= deadline:
                        return False
                    second = await read_observation(
                        vehicle, updated_after=first.source_charge_timestamp,
                        deadline=deadline,
                    )
                    if (
                        second is not None
                        and second.source_charge_timestamp > first.source_charge_timestamp
                    ):
                        break
                    second = None
                    # Native providers may return the same charge document
                    # briefly after an independent read. Wait for acquisition
                    # to advance; neither an equal timestamp nor a cached HA
                    # delivery can certify the second observation.
                    if attempt < 2:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return False
                        await asyncio.sleep(min(RECONCILE_RETRY_SECONDS, remaining))
                if (not source_current() or not observation_matches(second)
                        or (background and not observed_idle(second))
                        or second.origin != "native_cloud" or second.vin != vehicle
                        or second.producer_identity != first.producer_identity
                        or second.domain != first.domain
                        or second.config_entry_id != first.config_entry_id
                        or second.device_id != first.device_id
                        or second.requested_current != first.requested_current
                        or second.charge_limit_soc != first.charge_limit_soc
                        or second.charge_state != first.charge_state
                        or second.charge_state.lower() in {"starting", "unknown"}):
                    differences = [
                        field for field in (
                            "origin", "vin", "producer_identity", "domain",
                            "config_entry_id", "device_id", "requested_current",
                            "charge_limit_soc", "charge_state",
                        ) if getattr(second, field, None) != getattr(first, field, None)
                    ]
                    _LOGGER.warning(
                        "Tesla transport recovery for %s did not converge: "
                        "second independent observation present=%s; differing fields=%s",
                        bridge.prefix, second is not None, differences,
                    )
                    return False
                _observations[vehicle]["converged_observation"] = reconciliation_evidence(second)
            return bool(first_observations)

        recovered = await async_recover_stock(
            hass, entry, incident_id=incident["incident_id"],
            profile=bridge.profile, identity=bridge.identity,
            restart=restart, wait_disconnected=transaction.disconnected,
            wait_connected=transaction.connected, read_identity=transaction.identity,
            read_uptime=transaction.uptime, quiesce=quiesce,
            observe=observe, reconcile=reconcile,
        )
        if recovered is not True:
            after = recovery_sidecar_snapshot(hass, entry) or {}
            last_error = (after.get("incidents", {}).get(incident["incident_id"]) or {}).get(
                "last_error")
            return fail(f"recovery_cycle_failed:{last_error}" if last_error
                        else "recovery_cycle_failed")
        return True
