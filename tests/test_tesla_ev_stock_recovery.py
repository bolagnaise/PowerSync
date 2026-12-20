"""Adapter-level regressions for qualified stock Tesla BLE recovery."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import importlib
import sys
import time
import types

import pytest


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"
package = sys.modules.setdefault("power_sync", types.ModuleType("power_sync"))
package.__path__ = [str(ROOT)]

from power_sync import tesla_ev_recovery as recovery  # noqa: E402
from power_sync import tesla_ev_stock_recovery as stock  # noqa: E402
from power_sync.tesla_ev_observation import TeslaVehicleObservation  # noqa: E402


VIN_A = "5YJ3E1EA7NF0000A1"
VIN_B = "5YJ3E1EA7NF0000B2"
PROJECT = "PedroKTFC.esphome-tesla-ble"


class _Entity:
    def __init__(self, entity_id, *, device, config="ble-config", unique_id=None):
        self.entity_id = entity_id
        self.platform = "esphome"
        self.config_entry_id = config
        self.device_id = device
        self.unique_id = unique_id or entity_id
        self.disabled_by = None


class _State:
    def __init__(self, entity_id, value, stamp):
        self.entity_id = entity_id
        self.state = str(value)
        self.last_reported = stamp
        self.last_updated = stamp


class _Registry:
    def __init__(self, entities):
        self.entities = entities

    def async_get(self, entity_id):
        return self.entities.get(entity_id)


class _States:
    def __init__(self, states):
        self.states = states

    def get(self, entity_id):
        return self.states.get(entity_id)

    def async_all(self):
        return list(self.states.values())


class _RuntimeData:
    def __init__(self, device):
        self.device_info = types.SimpleNamespace(
            project_name=PROJECT, project_version="2026.8.0",
            esphome_version="2026.6.5",
        )
        self.client = object()
        self.available = True
        self.device = device


class _ConfigEntry:
    def __init__(self, device):
        self.runtime_data = _RuntimeData(device)


class _ConfigEntries:
    def __init__(self, entries):
        self.entries = entries

    def async_get_entry(self, entry_id):
        return self.entries[entry_id]


class _Services:
    def __init__(self):
        self.calls = []

    async def async_call(self, domain, service, data, *, blocking):
        self.calls.append((domain, service, data, blocking))


class _Store:
    def __init__(self):
        self.value = None

    async def async_save(self, value):
        self.value = deepcopy(value)
        return None


class _Entry:
    entry_id = "power-entry"

    def __init__(self):
        self.data = {
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_a,bridge_b",
            "tesla_ble_vehicle_mapping": f"{VIN_A}=bridge_a,{VIN_B}=bridge_b",
        }
        self.options = {}


class _Hass:
    def __init__(self):
        self.data = {"power_sync": {"power-entry": {}}}
        self.executor_calls = []
        self.entities = {}
        self.states_by_id = {}
        for prefix, device in (("bridge_a", "device-a"), ("bridge_b", "device-b")):
            for kind, suffix in (
                ("charger", "charger"), ("restart", "restart"),
                ("uptime", "uptime"), ("radio", "ble_connection"),
            ):
                domain = "button" if kind == "restart" else "switch" if kind in {"charger", "radio"} else "sensor"
                entity_id = f"{domain}.{prefix}_{suffix}"
                self.entities[entity_id] = _Entity(
                    entity_id, device=device, unique_id=f"{prefix}_{suffix}_uid"
                )
            status_id = f"binary_sensor.{prefix}_ble_status"
            self.entities[status_id] = _Entity(status_id, device=device,
                                                unique_id=f"{prefix}_status_uid")
            now = datetime.now(timezone.utc)
            self.states_by_id[status_id] = _State(status_id, "on", now)
            radio_id = f"switch.{prefix}_ble_connection"
            self.states_by_id[radio_id] = _State(radio_id, "on", now)
            self.states_by_id[f"sensor.{prefix}_uptime"] = _State(
                f"sensor.{prefix}_uptime", 100, now
            )
        self.entity_registry = _Registry(self.entities)
        self.states = _States(self.states_by_id)
        self.services = _Services()
        self.config_entries = _ConfigEntries({
            "ble-config": _ConfigEntry("shared-device-config"),
        })
        runtime = self.data["power_sync"]["power-entry"]
        runtime["_tesla_ev_recovery_sidecar"] = recovery._new_sidecar()
        runtime[recovery.RECOVERY_KEY] = deepcopy(
            runtime["_tesla_ev_recovery_sidecar"]["recovery"]
        )
        runtime["_tesla_ev_recovery_sidecar_loaded"] = True
        runtime["_tesla_ev_recovery_sidecar_store"] = _Store()
        self.data[stock.HOST_CONTRACT_CACHE_KEY] = {
            "state": "ready",
            "homeassistant": "2026.10.4",
            "aioesphomeapi": "46.6.0",
        }

    async def async_add_executor_job(self, func, *args):
        self.executor_calls.append(func)
        return func(*args)


@pytest.fixture
def harness(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    # Other collected HA-style tests install module-level helper stubs.  The
    # production resolver imports this registry lazily, so an earlier stub can
    # otherwise return a detached registry and make every exact bridge look
    # missing.  Bind the complete lazy import path to this harness.
    ha = types.ModuleType("homeassistant")
    helpers = types.ModuleType("homeassistant.helpers")
    entity_registry = types.ModuleType("homeassistant.helpers.entity_registry")
    entity_registry.async_get = lambda value: value.entity_registry
    helpers.entity_registry = entity_registry
    ha.helpers = helpers
    monkeypatch.setitem(sys.modules, "homeassistant", ha)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", helpers)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.entity_registry", entity_registry)
    const = types.ModuleType("homeassistant.const")
    const.__version__ = "2026.10.4"
    monkeypatch.setitem(sys.modules, "homeassistant.const", const)
    metadata = importlib.import_module("importlib.metadata")
    monkeypatch.setattr(metadata, "version", lambda name: "46.6.0")
    return hass, entry


def _bridge(hass, entry, vin):
    bridge = stock.resolve_stock_bridge(hass, entry, vin)
    assert bridge is not None
    return bridge


def _observation(vin, *, domain="teslemetry", stamp=100.0, config="ble-config",
                 device="native-device", producer="native:producer", requested=10):
    return TeslaVehicleObservation(
        vin=vin, domain=domain, config_entry_id=config, device_id=device,
        producer_identity=producer, source_charge_timestamp=stamp,
        charge_state="Charging", charger_actual_current=9.5,
        charger_power=2.1, charge_limit_soc=80, requested_current=requested,
        origin="native_cloud", field_provenance={
            "requested_current": "charge_state", "charge_limit_soc": "charge_state",
            "charge_state": "charge_state", "charger_actual_current": "charge_state",
            "charger_power": "charge_state",
        },
    )


def test_resolve_stock_bridge_requires_exact_current_profile_metadata(harness):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    assert bridge.metadata == (PROJECT, "2026.8.0", "2026.6.5")
    assert bridge.profile["queue_persistence"] == "ram_only"
    assert bridge.profile["host_replay"] == "none"
    assert bridge.profile["source"] == stock.STOCK_PROFILES[bridge.metadata]
    hass.entities["switch.bridge_a_charger"].platform = "mqtt"
    assert stock.resolve_stock_bridge(hass, entry, VIN_A) is None


def test_sync_resolver_is_cache_only_when_host_contract_is_unprimed(harness, monkeypatch):
    hass, entry = harness
    hass.data.pop(stock.HOST_CONTRACT_CACHE_KEY)
    metadata = importlib.import_module("importlib.metadata")
    calls = []

    def unexpected(name):
        calls.append(name)
        raise AssertionError("package metadata must not run in sync resolver")

    monkeypatch.setattr(metadata, "version", unexpected)
    assert stock.resolve_stock_bridge(hass, entry, VIN_A) is None
    assert calls == []
    assert hass.executor_calls == []


@pytest.mark.asyncio
async def test_host_contract_prime_uses_executor_once_and_current_is_io_free(
    harness, monkeypatch,
):
    hass, entry = harness
    hass.data.pop(stock.HOST_CONTRACT_CACHE_KEY)
    metadata = importlib.import_module("importlib.metadata")
    calls = []

    def version(name):
        calls.append(name)
        return "46.6.0"

    monkeypatch.setattr(metadata, "version", version)
    assert await stock.async_prepare_stock_host_contract(hass)
    assert calls == ["aioesphomeapi"]
    assert len(hass.executor_calls) == 1
    bridge = _bridge(hass, entry, VIN_A)
    transaction = stock.StockBridgeTransaction(hass, entry, bridge)
    assert transaction.current()
    assert transaction.current()
    assert calls == ["aioesphomeapi"]
    assert len(hass.executor_calls) == 1
    assert await stock.async_prepare_stock_host_contract(hass)
    assert len(hass.executor_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("core_version", "api_version", "qualified"),
    (
        ("2026.11.2", "46.25.0", True),
        ("2026.11.3", "46.25.0", True),
        ("2026.11.3", "46.6.0", False),
        ("2026.11.2", "46.6.0", False),
        ("2026.10.4", "46.25.0", False),
    ),
)
async def test_stock_recovery_qualifies_reviewed_host_pairs_for_first_bridge_profile(
    harness, monkeypatch, core_version, api_version, qualified,
):
    hass, entry = harness
    hass.data.pop(stock.HOST_CONTRACT_CACHE_KEY)
    info = hass.config_entries.async_get_entry("ble-config").runtime_data.device_info
    info.project_version = "2026.2.0"
    info.esphome_version = "2026.1.5"
    monkeypatch.setattr(sys.modules["homeassistant.const"], "__version__", core_version)
    package_metadata = importlib.import_module("importlib.metadata")
    monkeypatch.setattr(package_metadata, "version", lambda name: api_version)

    assert await stock.async_prepare_stock_host_contract(hass) is qualified
    bridge = stock.resolve_stock_bridge(hass, entry, VIN_A)
    if qualified:
        assert bridge is not None
        assert bridge.profile["host_source"] == (
            f"homeassistant/core@{core_version};aioesphomeapi@{api_version}"
        )
        assert bridge.profile["host_replay"] == "none"
        assert stock.StockBridgeTransaction(hass, entry, bridge).current()
    else:
        assert bridge is None
    assert hass.services.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unsupported", "exception"])
async def test_failed_or_unsupported_host_contract_stays_fail_closed(
    harness, monkeypatch, failure,
):
    hass, entry = harness
    hass.data.pop(stock.HOST_CONTRACT_CACHE_KEY)
    metadata = importlib.import_module("importlib.metadata")
    calls = []

    def version(name):
        calls.append(name)
        if failure == "exception":
            raise RuntimeError("metadata unavailable")
        return "46.6.1"

    monkeypatch.setattr(metadata, "version", version)
    assert not await stock.async_prepare_stock_host_contract(hass)
    assert stock.resolve_stock_bridge(hass, entry, VIN_A) is None
    with pytest.raises(ValueError, match="evidence_loss_host_contract_unavailable"):
        await stock.async_register_evidence_loss(
            hass, entry, vins=[VIN_A], operator_confirmation=False,
            provenance=["test"], surviving_facts=[],
        )
    assert not await stock.async_prepare_stock_host_contract(hass)
    assert calls == ["aioesphomeapi"]
    assert hass.services.calls == []


@pytest.mark.asyncio
async def test_disconnect_with_missing_uptime_keeps_identity_fence_distinct(harness, monkeypatch):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    transaction = stock.StockBridgeTransaction(hass, entry, bridge)
    transaction.reset_at = stock.time.time()
    transaction.deadline = stock.time.monotonic() + 0.01
    hass.states_by_id.pop("sensor.bridge_a_uptime")
    monkeypatch.setattr(stock, "POLL_SECONDS", 0.001)
    assert transaction.current()
    with pytest.raises(TimeoutError, match="observation"):
        await transaction.uptime()


@pytest.mark.asyncio
async def test_pre_reset_uptime_waits_for_fresh_sample_before_continuing(harness, monkeypatch):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    transaction = stock.StockBridgeTransaction(hass, entry, bridge)
    monkeypatch.setattr(stock, "POLL_SECONDS", 0.001)
    uptime_id = "sensor.bridge_a_uptime"
    hass.states_by_id[uptime_id] = _State(
        uptime_id, 0.562, datetime.fromtimestamp(time.time() - 10, timezone.utc)
    )

    pending = asyncio.create_task(transaction.uptime())
    await asyncio.sleep(0)
    fresh_stamp = datetime.now(timezone.utc)
    hass.states_by_id[uptime_id] = _State(uptime_id, 62.815, fresh_stamp)

    result = await asyncio.wait_for(pending, 1)
    assert result["uptime"] == pytest.approx(62.815)
    assert result["observed_at"] == pytest.approx(fresh_stamp.timestamp())
    assert transaction.last_uptime == result


@pytest.mark.asyncio
async def test_uptime_requires_fresh_low_sample_then_advancing_sample(harness):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    transaction = stock.StockBridgeTransaction(hass, entry, bridge)
    transaction.last_uptime = {"uptime": 100, "observed_at": 10}
    transaction.reset_at = 20
    hass.states_by_id["sensor.bridge_a_uptime"] = _State(
        "sensor.bridge_a_uptime", 2, datetime.fromtimestamp(21, timezone.utc)
    )
    assert (await transaction.uptime())["uptime"] == 2
    hass.states_by_id["sensor.bridge_a_uptime"] = _State(
        "sensor.bridge_a_uptime", 3, datetime.fromtimestamp(22, timezone.utc)
    )
    assert (await transaction.uptime())["uptime"] == 3


def test_generation_or_registry_rebind_invalidates_transaction(harness):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    transaction = stock.StockBridgeTransaction(hass, entry, bridge)
    transaction.generation = 1
    hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]["generations"] = {VIN_A: 1}
    assert transaction.current()
    hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]["generations"][VIN_A] = 2
    assert not transaction.current()
    hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]["generations"][VIN_A] = 1
    hass.entities["switch.bridge_a_charger"].device_id = "rebound-device"
    assert not transaction.current()


@pytest.mark.asyncio
async def test_stock_failure_leaves_operator_radio_and_held_incident(harness, monkeypatch):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    runtime = hass.data["power_sync"][entry.entry_id]
    incident = {"incident_id": "held", "phase": "held",
                "current_candidate_vehicles": [VIN_A],
                "current_candidate_producers": [bridge.identity]}
    runtime["_tesla_ev_recovery_sidecar"]["incidents"]["held"] = incident
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding", lambda *_: {
        "vin": VIN_A, "domain": "teslemetry", "config_entry_id": "native-config",
        "device_id": "native-device", "producer_identity": "native:producer"})
    async def failed(*_args, **_kwargs):
        return False

    monkeypatch.setattr(recovery, "async_recover_stock", failed)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert incident["phase"] == "held"
    assert hass.states.get("switch.bridge_a_ble_connection").state == "on"
    assert hass.services.calls == []


@pytest.mark.asyncio
async def test_two_independent_native_observations_converge_requested_state(harness, monkeypatch):
    hass, entry = harness
    bridges = {vin: _bridge(hass, entry, vin) for vin in (VIN_A, VIN_B)}
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {
        f"incident-{vin}": {
            "incident_id": f"incident-{vin}",
            "phase": "held", "current_candidate_vehicles": [vin],
            "current_candidate_producers": [bridges[vin].identity],
        } for vin in (VIN_A, VIN_B)
    }
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    reads = {VIN_A: 0, VIN_B: 0}
    bindings = {
        VIN_A: {"vin": VIN_A, "domain": "tesla_fleet", "config_entry_id": "ble-config",
                "device_id": "native-a", "producer_identity": "native:a"},
        VIN_B: {"vin": VIN_B, "domain": "teslemetry", "config_entry_id": "ble-config",
                "device_id": "native-b", "producer_identity": "native:b"},
    }

    async def read(_hass, vin, *, updated_after=None, **_kwargs):
        reads[vin] += 1
        return _observation(
            vin, domain="tesla_fleet" if vin == VIN_A else "teslemetry",
            stamp=time.time() + reads[vin], producer=bindings[vin]["producer_identity"],
            device=bindings[vin]["device_id"],
        )

    # The adapter's callback closes over VIN through the actual recovery call;
    # use one fake per call so both exact VINs are exercised independently.
    async def run(vin):
        async def recover(_hass, _entry, *, observe, reconcile, **_kwargs):
            first = await observe(vin)
            return first is not None and await reconcile({vin: first})
        monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
        monkeypatch.setattr(
            observation_module, "independent_tesla_source_binding",
            lambda _hass, selected_vin: bindings[selected_vin],
        )
        monkeypatch.setattr(recovery, "async_recover_stock", recover)
        monkeypatch.setattr(stock.asyncio, "sleep", _no_sleep)
        return await stock.async_recover_vehicle_transport(hass, entry, vin)

    assert await run(VIN_A)
    assert await run(VIN_B)
    assert reads[VIN_A] >= 2 and reads[VIN_B] >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("missing_reads", "halt"), [
    (1, None), (2, None), (3, None), (1, "source_rebind"), (1, "deadline"),
])
async def test_recovery_waits_boundedly_for_advancing_second_cloud_read(
    harness, monkeypatch, missing_reads, halt,
):
    """A cached second response cannot turn a completed reboot into a hold."""
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_B)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {
        "incident": {"incident_id": "incident", "phase": "held",
                     "current_candidate_vehicles": [VIN_B],
                     "current_candidate_producers": [bridge.identity]},
    }
    binding = {"vin": VIN_B, "domain": "teslemetry", "config_entry_id": "ble-config",
               "device_id": "native-b", "producer_identity": "native:b"}
    active_binding = dict(binding)
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    reads = []
    pauses = []
    first_stamp = time.time()
    clock = [time.monotonic()]
    monkeypatch.setattr(stock, "time", types.SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0],
    ))

    async def read(_hass, vin, *, updated_after=None, **_kwargs):
        reads.append(updated_after)
        if updated_after is not None and len(reads) <= missing_reads + 1:
            return None
        return _observation(vin, domain="teslemetry", stamp=first_stamp + len(reads),
                            producer="native:b", device="native-b")

    async def recover(_hass, _entry, *, observe, reconcile, **_kwargs):
        first = await observe(VIN_B)
        return first is not None and await reconcile({VIN_B: first})

    async def pause(delay):
        nonlocal active_binding
        pauses.append(delay)
        clock[0] += delay
        if len(reads) >= 2:
            if halt == "source_rebind":
                active_binding = {**binding, "config_entry_id": "replacement-entry"}
            elif halt == "deadline":
                clock[0] += 100

    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding", lambda *_: active_binding)
    monkeypatch.setattr(recovery, "async_recover_stock", recover)
    monkeypatch.setattr(stock.asyncio, "sleep", pause)
    assert await stock.async_recover_vehicle_transport(hass, entry, VIN_B) is (missing_reads < 3 and halt is None)
    assert len(reads) == (2 if halt else min(missing_reads + 2, 4))
    assert all(stamp == first_stamp + 1 for stamp in reads[1:])
    assert all(delay > 0 for delay in pauses)
    assert not any(call[1] in {"turn_on", "set_value"} for call in hass.services.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "paid_expected"),
    [("both", True), ("tesla_ble", False)],
)
async def test_recovery_reader_paid_refresh_follows_provider_policy(
    harness, monkeypatch, provider, paid_expected,
):
    hass, entry = harness
    entry.data["ev_provider"] = provider
    if provider == "tesla_ble":
        entry.data["tesla_ble_entity_prefix"] = "bridge_a"
        entry.data["tesla_ble_vehicle_mapping"] = f"{VIN_A}=bridge_a"
    bridge = _bridge(hass, entry, VIN_A)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {"incident": {
        "incident_id": "incident", "phase": "held",
        "current_candidate_vehicles": [VIN_A],
        "current_candidate_producers": [bridge.identity],
    }}
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    actions_module = types.ModuleType("power_sync.automations.actions")
    binding = {"vin": VIN_A, "domain": "teslemetry",
               "config_entry_id": "native-entry", "device_id": "native-device",
               "producer_identity": "native:producer"}
    read_requests = []

    async def read(*_args, **kwargs):
        read_requests.append(kwargs)
        assert kwargs["authorize"]() is True
        return None

    async def ble_wake(*_args, **_kwargs):
        return False

    async def cloud_wake(*_args, **_kwargs):
        return False

    actions_module._wake_tesla_ble = ble_wake
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions_module)
    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation_module, "async_wake_independent_tesla_vehicle", cloud_wake)
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda _hass, _vin: binding)

    async def fake_recover(_hass, _entry, *, observe, **_kwargs):
        return await observe(VIN_A) is not None

    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert read_requests
    assert all(request["allow_paid_refresh"] is paid_expected
               for request in read_requests)


@pytest.mark.asyncio
async def test_recovery_reader_paid_authorize_rejects_policy_revocation(
    harness, monkeypatch,
):
    hass, entry = harness
    entry.data["ev_provider"] = "both"
    bridge = _bridge(hass, entry, VIN_A)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {"incident": {
        "incident_id": "incident", "phase": "held",
        "current_candidate_vehicles": [VIN_A],
        "current_candidate_producers": [bridge.identity],
    }}
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    actions_module = types.ModuleType("power_sync.automations.actions")
    binding = {"vin": VIN_A, "domain": "teslemetry",
               "config_entry_id": "native-entry", "device_id": "native-device",
               "producer_identity": "native:producer"}
    seen = []

    async def read(*_args, **kwargs):
        seen.append(kwargs)
        entry.data["ev_provider"] = "tesla_ble"
        assert kwargs["allow_paid_refresh"] is True
        assert kwargs["authorize"]() is False
        return None

    async def ble_wake(*_args, **_kwargs):
        return False

    async def cloud_wake(*_args, **kwargs):
        assert kwargs["authorize"]() is False
        return False

    actions_module._wake_tesla_ble = ble_wake
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions_module)
    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation_module, "async_wake_independent_tesla_vehicle", cloud_wake)
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda _hass, _vin: binding)

    async def fake_recover(_hass, _entry, *, observe, **_kwargs):
        return await observe(VIN_A) is not None

    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert seen


@pytest.mark.asyncio
async def test_recovery_uses_ble_wake_before_one_exact_native_cloud_wake(
    harness, monkeypatch,
):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {"incident": {
        "incident_id": "incident", "phase": "held",
        "current_candidate_vehicles": [VIN_A],
        "current_candidate_producers": [bridge.identity],
    }}
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    actions_module = types.ModuleType("power_sync.automations.actions")
    calls = []
    binding = {"vin": VIN_A, "domain": "teslemetry",
               "config_entry_id": "native-entry", "device_id": "native-device",
               "producer_identity": "native:producer"}
    reads = iter((None, None, _observation(
        VIN_A, stamp=time.time(), config="native-entry", device="native-device",
    )))

    async def read(*_args, **_kwargs):
        calls.append("read")
        return next(reads)

    async def ble_wake(*_args, **kwargs):
        calls.append("ble")
        assert kwargs["wait_timeout"] == 120
        assert kwargs["authorize"]()
        return False

    async def cloud_wake(*_args, **kwargs):
        calls.append("cloud")
        assert kwargs["expected_binding"] == binding
        assert kwargs["timeout"] == 60
        assert kwargs["authorize"]()
        return True

    actions_module._wake_tesla_ble = ble_wake
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions_module)
    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation_module, "async_wake_independent_tesla_vehicle", cloud_wake)
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda _hass, _vin: binding)

    async def fake_recover(_hass, _entry, *, observe, **_kwargs):
        return await observe(VIN_A) is not None

    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert calls == ["read", "ble", "read", "cloud", "read"]


@pytest.mark.asyncio
async def test_native_cloud_wake_rechecks_paid_fallback_policy_after_wait(
    harness, monkeypatch,
):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {"incident": {
        "incident_id": "incident", "phase": "held",
        "current_candidate_vehicles": [VIN_A],
        "current_candidate_producers": [bridge.identity],
    }}
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    actions_module = types.ModuleType("power_sync.automations.actions")
    calls = []
    binding = {"vin": VIN_A, "domain": "teslemetry",
               "config_entry_id": "native-entry", "device_id": "native-device",
               "producer_identity": "native:producer"}

    async def read(*_args, **_kwargs):
        calls.append("read")
        return None

    async def ble_wake(*_args, **_kwargs):
        calls.append("ble")
        return False

    async def cloud_wake(*_args, **kwargs):
        calls.append("cloud")
        entry.data["ev_provider"] = "tesla_ble"
        assert kwargs["authorize"]() is False
        return False

    actions_module._wake_tesla_ble = ble_wake
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions_module)
    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation_module, "async_wake_independent_tesla_vehicle", cloud_wake)
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda _hass, _vin: binding)

    async def fake_recover(_hass, _entry, *, observe, **_kwargs):
        return await observe(VIN_A) is not None

    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert calls == ["read", "ble", "read", "cloud"]
    assert snapshot["incidents"]["incident"]["phase"] == "held"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "cloud_wake_expected"),
    [("both", True), ("tesla_ble", False)],
)
async def test_failed_or_disallowed_native_cloud_wake_keeps_recovery_incident_held(
    harness, monkeypatch, provider, cloud_wake_expected,
):
    hass, entry = harness
    entry.data["ev_provider"] = provider
    if provider == "tesla_ble":
        entry.data["tesla_ble_entity_prefix"] = "bridge_a"
        entry.data["tesla_ble_vehicle_mapping"] = f"{VIN_A}=bridge_a"
    bridge = _bridge(hass, entry, VIN_A)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {"incident": {
        "incident_id": "incident", "phase": "held",
        "current_candidate_vehicles": [VIN_A],
        "current_candidate_producers": [bridge.identity],
    }}
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    actions_module = types.ModuleType("power_sync.automations.actions")
    cloud_wake_calls = []
    binding = {"vin": VIN_A, "domain": "teslemetry",
               "config_entry_id": "native-entry", "device_id": "native-device",
               "producer_identity": "native:producer"}

    async def read(*_args, **_kwargs):
        return None

    async def ble_wake(*_args, **_kwargs):
        return False

    async def cloud_wake(*_args, **_kwargs):
        cloud_wake_calls.append(True)
        return False

    actions_module._wake_tesla_ble = ble_wake
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions_module)
    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation_module, "async_wake_independent_tesla_vehicle", cloud_wake)
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda _hass, _vin: binding)

    async def fake_recover(_hass, _entry, *, observe, **_kwargs):
        return await observe(VIN_A) is not None

    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert snapshot["incidents"]["incident"]["phase"] == "held"
    assert bool(cloud_wake_calls) is cloud_wake_expected


async def _no_sleep(_delay):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["vin", "domain", "config_entry_id", "device_id"])
async def test_native_source_identity_mismatch_refuses_reconciliation(harness, monkeypatch, field):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    snapshot = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    snapshot["incidents"] = {"incident": {
        "incident_id": "incident",
        "phase": "held", "current_candidate_vehicles": [VIN_A],
        "current_candidate_producers": [bridge.identity],
    }}
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    source_binding = {"vin": VIN_A, "domain": "teslemetry", "config_entry_id": "ble-config",
                      "device_id": "native-device", "producer_identity": "native:producer"}
    monkeypatch.setattr(
        observation_module, "independent_tesla_source_binding",
        lambda _hass, _vin: source_binding,
    )
    value = _observation(VIN_A, config="ble-config", device="native-device",
                         producer="native:producer")
    if field == "vin":
        value = _observation(VIN_B, config="ble-config", device="native-device",
                              producer="native:producer")
    elif field == "domain":
        value = _observation(VIN_A, domain="tesla_cloud", config="ble-config",
                              device="native-device", producer="native:producer")
    elif field == "config_entry_id":
        value = _observation(VIN_A, config="other-config", device="native-device",
                              producer="native:producer")
    else:
        value = _observation(VIN_A, config="ble-config", device="other-device",
                              producer="native:producer")

    async def read(*_args, **_kwargs):
        return value

    async def fake_recover(_hass, _entry, *, observe, **_kwargs):
        return await observe(VIN_A) is not None

    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)


@pytest.mark.asyncio
async def test_known_command_uncertainty_selects_real_refs_and_uses_automatic_scope(harness, monkeypatch):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    state = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    state["recovery"]["vehicles"] = {VIN_A: {
        "route": None,
        "attempts": {"attempt-1": {
            "outcome": "sent_unknown", "route": {
                "kind": "ble", "prefix": bridge.prefix,
                "entity_identity": bridge.identities["charger"],
            },
        }},
        "hazards": {},
    }}
    hass.data["power_sync"][entry.entry_id][recovery.RECOVERY_KEY] = deepcopy(
        state["recovery"]
    )
    calls = {}
    original_recover = recovery.async_recover_stock

    async def fake_recover(*args, **kwargs):
        calls["recover"] = kwargs
        return True

    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    monkeypatch.setattr(
        observation_module, "independent_tesla_source_binding",
        lambda _hass, _vin: {"vin": VIN_A, "domain": "teslemetry",
                             "config_entry_id": "native-config", "device_id": "native-device",
                             "producer_identity": "native:producer"},
    )
    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    assert await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    incident = next(iter(state["incidents"].values()))
    assert incident["kind"] == "command_uncertainty"
    assert incident["covered_attempts"] == [{"vehicle_id": VIN_A, "attempt_id": "attempt-1", "outcome": "sent_unknown", "operation": None, "route": {
        "kind": "ble", "prefix": bridge.prefix, "entity_identity": bridge.identities["charger"]
    }}]
    assert incident["scope_basis"] == "known_journal_and_registry"
    assert incident["operator_scope_confirmation"]["confirmed_by"] == "recorded_binding"
    assert calls["recover"]["incident_id"] == incident["incident_id"]
    assert original_recover is not recovery.async_recover_stock


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    "idle", "charging", "monitoring", "owned", "read_unavailable", "idle_proof_lost", "before_command",
])
async def test_worker_recovers_exact_stock_hold_without_a_charge_request(harness, monkeypatch, state):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    runtime = hass.data["power_sync"][entry.entry_id]
    sidecar = runtime["_tesla_ev_recovery_sidecar"]
    submitted_at = time.time() - 15
    sidecar["recovery"]["vehicles"] = {VIN_A: {"attempts": {"stop-1": {
        "operation": "stop", "outcome": "sent_unknown", "submitted_epoch": submitted_at, "route": {
            "kind": "ble", "prefix": bridge.prefix, "entity_identity": bridge.identities["charger"],
        },
    }}, "hazards": {}, "route": None}}
    runtime[recovery.RECOVERY_KEY] = deepcopy(sidecar["recovery"])
    if state == "monitoring":
        entry.options["monitoring_mode"] = True

    observation = importlib.import_module("power_sync.tesla_ev_observation")
    binding = {"vin": VIN_A, "domain": "teslemetry", "config_entry_id": "ble-config",
               "device_id": "native-device", "producer_identity": "native:producer"}
    resets, reads = [], []
    cached_reads = 0

    def cached(_hass, vin, *, updated_after=None):
        nonlocal cached_reads
        cached_reads += 1
        assert vin == VIN_A
        stamp = submitted_at - 1 if state == "before_command" else time.time()
        if ((updated_after is not None and stamp <= updated_after)
                or (state == "idle_proof_lost" and cached_reads > 2)):
            return None
        sample = _observation(vin, stamp=stamp)
        if state == "charging":
            return sample
        return replace(sample, charge_state="Stopped", charger_actual_current=0, charger_power=0)

    async def restart(transaction):
        resets.append(transaction.bridge.vin)
        return True

    async def reset(**kwargs):
        if not await kwargs["restart"]():
            from power_sync.tesla_ble_reset import StockResetError
            raise StockResetError("restart request was refused")
        return {"qualified_at": time.time(), "profile": {"queue_persistence": "ram_only"}}

    async def read(_hass, vin, **kwargs):
        reads.append(kwargs["allow_paid_refresh"])
        assert vin == VIN_A and kwargs["authorize"]()
        if state == "read_unavailable":
            return None
        sample = _observation(vin, stamp=time.time() + len(reads) * 0.1)
        return replace(sample, charge_state="Stopped", charger_actual_current=0, charger_power=0)

    async def forbidden(*_args, **_kwargs):
        pytest.fail("Background recovery tried to wake the car")

    monkeypatch.setattr(observation, "independent_tesla_source_binding", lambda *_args: binding)
    monkeypatch.setattr(observation, "get_tesla_vehicle_observation", cached)
    monkeypatch.setattr(observation, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(observation, "async_wake_independent_tesla_vehicle", forbidden)
    monkeypatch.setattr(stock.StockBridgeTransaction, "restart", restart)
    ownership = types.ModuleType("power_sync.automations.ev_ownership")
    ownership.get_ev_ownership = lambda *_args: (VIN_A, {"owner": "external"}) if state == "owned" else (None, None)
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_ownership", ownership)
    reset_module = importlib.import_module("power_sync.tesla_ble_reset")
    monkeypatch.setattr(reset_module, "async_execute_stock_reset", reset)
    automatic = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    worker = automatic.NativeRecoveryWorker(hass, entry, runtime)
    runtime[automatic.WORKER_KEY] = worker
    await worker.async_tick()

    store = runtime["_tesla_ev_recovery_sidecar_store"]
    assert hass.services.calls == []
    if state == "idle":
        assert resets == [VIN_A] and reads == [False, False]
        assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
        saved = store.value["recovery"]["vehicles"][VIN_A]["attempts"]["stop-1"]
        assert saved["outcome"] == "sent_unknown" and saved["recovery_retired"]
    else:
        assert recovery.get_vehicle_route(hass, entry, VIN_A)["reason"] == "ble_recovery"
        expected = [VIN_A] if state == "read_unavailable" else []
        assert resets == expected
        await worker.async_tick()
        assert resets == expected


@pytest.mark.asyncio
async def test_existing_unconfirmed_command_uncertainty_retries_exact_scope_after_cas_race(
    harness, monkeypatch,
):
    """A transient first confirmation race must not strand an exact incident."""
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    state = hass.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar"]
    state["recovery"]["vehicles"] = {VIN_A: {
        "route": None,
        "attempts": {"attempt-1": {
            "outcome": "sent_unknown", "route": {
                "kind": "ble", "prefix": bridge.prefix,
                "entity_identity": bridge.identities["charger"],
            },
        }},
        "hazards": {},
    }}
    hass.data["power_sync"][entry.entry_id][recovery.RECOVERY_KEY] = deepcopy(
        state["recovery"]
    )
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    monkeypatch.setattr(
        observation_module,
        "independent_tesla_source_binding",
        lambda _hass, _vin: {"vin": VIN_A, "domain": "teslemetry",
                             "config_entry_id": "native-config", "device_id": "native-device",
                             "producer_identity": "native:producer"},
    )
    calls = {}

    async def fake_recover(*args, **kwargs):
        calls["recover"] = kwargs
        return True

    monkeypatch.setattr(recovery, "async_recover_stock", fake_recover)
    real_confirm = recovery.async_confirm_recovery_scope
    first = True

    async def fail_initial_cas(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            kwargs["expected_revision"] += 1
        return await real_confirm(*args, **kwargs)

    monkeypatch.setattr(recovery, "async_confirm_recovery_scope", fail_initial_cas)
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    incident = next(iter(state["incidents"].values()))
    assert incident["kind"] == "command_uncertainty"
    assert incident["scope_closed"] is False
    assert "recover" not in calls

    assert await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    assert incident["scope_closed"] is True
    assert incident["operator_scope_confirmation"]["confirmed_by"] == "recorded_binding"
    assert calls["recover"]["incident_id"] == incident["incident_id"]


def test_rate_entity_unique_id_can_differ_from_charger_on_same_physical_node(harness):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    rate_identity = {
        "platform": bridge.identities["charger"]["platform"],
        "config_entry_id": bridge.identities["charger"]["config_entry_id"],
        "device_id": bridge.identities["charger"]["device_id"],
        "unique_id": "number.bridge_a_charge_current_uid",
    }
    ref = {"vehicle_id": VIN_A, "route": {
        "kind": "ble", "prefix": bridge.prefix, "entity_identity": rate_identity,
    }}
    assert recovery._liability_matches_stock_scope(ref, bridge.identity)


@pytest.mark.asyncio
async def test_scope_confirmation_cannot_drop_recorded_candidate_producers_or_vins(harness):
    hass, entry = harness
    bridges = [_bridge(hass, entry, VIN_A), _bridge(hass, entry, VIN_B)]
    incident = await recovery.async_record_evidence_loss(
        hass, entry, candidate_producers=[bridge.identity for bridge in bridges],
        candidate_vehicles=[VIN_A, VIN_B], provenance=["operator_inventory"],
    )
    assert incident is not None
    state = recovery.recovery_sidecar_snapshot(hass, entry)
    assert not await recovery.async_confirm_recovery_scope(
        hass, entry, incident["incident_id"], expected_revision=state["revision"],
        candidate_producers=[bridges[0].identity], candidate_vehicles=[VIN_A],
        operator_confirmation=True,
    )
    selected = recovery.recovery_sidecar_snapshot(hass, entry)["incidents"][incident["incident_id"]]
    assert selected["scope_closed"] is False
    assert selected["current_candidate_vehicles"] == [VIN_A, VIN_B]


def test_stale_observation_cannot_be_accepted_by_fresh_flag():
    now = time.time()
    observation = {
        "requested_current": 10, "charge_limit": 80, "charging": True, "power": 2,
        "fresh": True, "observed_at": now - 60,
        "provenance": {"requested_current": "native", "charge_limit": "native",
                        "charging": "vehicle", "power": "vehicle"},
    }
    assert not recovery._valid_reconciliation_observation(observation, observed_after=now - 1)


@pytest.mark.asyncio
async def test_final_release_save_failure_keeps_unknown_hazard_and_positive_hold(harness, monkeypatch):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    runtime = hass.data["power_sync"][entry.entry_id]
    state = runtime["_tesla_ev_recovery_sidecar"]
    route = {
        "kind": "ble", "prefix": bridge.prefix,
        "entity_id": bridge.identities["charger"]["entity_id"],
        "entity_identity": bridge.identities["charger"],
        "producer_identity": bridge.producer,
    }
    state["recovery"]["vehicles"] = {VIN_A: {
        "route": route,
        "attempts": {"attempt-1": {
            "attempt_id": "attempt-1", "vehicle_id": VIN_A,
            "operation": "rate", "entity_id": route["entity_id"],
            "route": route, "outcome": "sent_unknown",
        }},
        "hazards": {},
    }}
    runtime[recovery.RECOVERY_KEY] = deepcopy(state["recovery"])
    incident = await recovery.async_record_evidence_loss(
        hass, entry, kind="command_uncertainty",
        covered_attempts=[{"vehicle_id": VIN_A, "attempt_id": "attempt-1"}],
        candidate_producers=[bridge.identity], candidate_vehicles=[VIN_A],
    )
    assert incident is not None
    snapshot = recovery.recovery_sidecar_snapshot(hass, entry)
    assert await recovery.async_confirm_recovery_scope(
        hass, entry, incident["incident_id"], expected_revision=snapshot["revision"],
        automatic=True,
    )
    original_save = recovery._save_sidecar
    failed_release_save = []

    async def fail_released_save(_hass, _entry, _runtime, candidate):
        if candidate["incidents"][incident["incident_id"]]["phase"] == "released":
            failed_release_save.append(True)
            return False
        return await original_save(_hass, _entry, _runtime, candidate)

    monkeypatch.setattr(recovery, "_save_sidecar", fail_released_save)
    uptimes = iter((100.0, 1.0, 2.0))
    identity = bridge.identity

    async def read_uptime():
        value = next(uptimes)
        return {"uptime": value, "observed_at": time.time() + value, "fresh": True}

    async def observe(_vin):
        return {
            "requested_current": 10, "charge_limit": 80, "charging": True,
            "power": 2.0, "fresh": True, "observed_at": time.time() + 5,
            "provenance": {"requested_current": "native", "charge_limit": "native",
                           "charging": "vehicle", "power": "vehicle"},
        }

    assert not await recovery.async_recover_stock(
        hass, entry, incident_id=incident["incident_id"],
        profile={"queue_persistence": "ram_only", "host_replay": "none", "exercised": True},
        identity=identity, restart=lambda: True,
        wait_disconnected=lambda: True, wait_connected=lambda: True,
        read_identity=lambda: identity, read_uptime=read_uptime, observe=observe,
    )
    assert failed_release_save
    current = runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"]["attempt-1"]
    assert current["outcome"] == "sent_unknown"
    assert "recovery_retired" not in current
    released = runtime["_tesla_ev_recovery_sidecar"]["incidents"][incident["incident_id"]]
    assert released["phase"] != "released"
    assert not recovery.recovery_control_allowed(
        hass, entry, VIN_A, recovery.current_vehicle_generation(hass, entry, VIN_A), "rate"
    )


@pytest.mark.asyncio
async def test_evidence_loss_two_incidents_preserves_inventory_and_cleanup_obligation(harness):
    hass, entry = harness
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime["_tesla_ev_recovery_sidecar"]["obligations"] = {
        "cleanup": {"kind": "ev_quick_control", "expires_at": 123.0}
    }
    bridges = [_bridge(hass, entry, VIN_A), _bridge(hass, entry, VIN_B)]
    ids = await stock.async_register_evidence_loss(
        hass, entry, vins=[VIN_A, VIN_B], operator_confirmation=True,
        provenance=["operator_inventory"], surviving_facts=[{"charging": True}],
    )
    assert len(ids) == 2
    incidents = runtime["_tesla_ev_recovery_sidecar"]["incidents"]
    for incident_id in ids:
        incident = incidents[incident_id]
        assert incident["phase"] == "held"
        assert "historical_attempt_id" in incident["missing_fields"]
        assert incident["scope_basis"]["historical_identity_reconstructed"] is False
        assert incident["operator_scope_confirmation"]["confirmed"] is True
        assert incident["operator_scope_confirmation"]["automatic"] is False
    assert runtime["_tesla_ev_recovery_sidecar"]["obligations"]["cleanup"]["expires_at"] == 123.0
    assert {bridge.producer for bridge in bridges} == {
        item["producers"][0]["producer_identity"]
        for item in (incidents[ids[0]]["operator_scope_confirmation"],
                     incidents[ids[1]]["operator_scope_confirmation"])
    }


@pytest.mark.asyncio
async def test_stock_scope_rechecks_new_same_prefix_hazard_under_journal_lock(harness):
    """A hazard created after the adapter snapshot is still covered exactly."""
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    runtime = hass.data["power_sync"][entry.entry_id]
    route = {
        "kind": "ble", "prefix": bridge.prefix,
        "entity_id": bridge.identities["charger"]["entity_id"],
        "entity_identity": bridge.identities["charger"],
        "producer_identity": bridge.producer,
    }
    recovery_state = runtime[recovery.RECOVERY_KEY]
    recovery_state["vehicles"] = {VIN_A: {
        "route": None,
        "attempts": {"attempt-current": {
            "attempt_id": "attempt-current", "vehicle_id": VIN_A,
            "operation": "rate", "route": route, "outcome": "sent_unknown",
        }},
        "hazards": {"ble:bridge-a": {
            "kind": "ble_quarantine", "state": "pending", "prefix": bridge.prefix,
            "attempt_id": "hazard-current", "binding": {
                "entities": {"charger": bridge.identities["charger"]},
            }, "producer_identity": bridge.producer,
        }},
    }}
    runtime["_tesla_ev_recovery_sidecar"]["recovery"] = deepcopy(recovery_state)
    incident = await recovery.async_record_evidence_loss(
        hass, entry, kind="command_uncertainty",
        # The pre-lock snapshot saw only the attempt.  The stock scope forces
        # the durable call to reselect the live attempt and hazard atomically.
        covered_attempts=[{"vehicle_id": VIN_A, "attempt_id": "attempt-current"}],
        candidate_producers=[bridge.identity], candidate_vehicles=[VIN_A],
        stock_scope={"vehicle_id": VIN_A, "producer": bridge.identity},
    )
    assert incident is not None
    refs = incident["liability_refs"]
    assert {ref.get("attempt_id") for ref in refs if ref.get("operation")} == {"attempt-current"}
    assert {ref.get("attempt_id") for ref in refs if ref.get("hazard_id")} == {"hazard-current"}
    assert {ref.get("hazard_id") for ref in refs if ref.get("hazard_id")} == {"ble:bridge-a"}


@pytest.mark.asyncio
async def test_adapter_recovery_retires_current_hazard_preserves_other_vin_after_reload(
    harness, monkeypatch,
):
    """The real adapter path must settle the current prefix generation only."""
    hass, entry = harness
    bridge_a = _bridge(hass, entry, VIN_A)
    bridge_b = _bridge(hass, entry, VIN_B)
    runtime = hass.data["power_sync"][entry.entry_id]
    charger_a = bridge_a.identities["charger"]
    charger_b = bridge_b.identities["charger"]

    def route(bridge):
        return {"kind": "ble", "prefix": bridge.prefix,
                "entity_id": bridge.identities["charger"]["entity_id"],
                "entity_identity": bridge.identities["charger"],
                "producer_identity": bridge.producer}

    old_hazard = {
        "kind": "ble_quarantine", "state": "retired", "prefix": bridge_a.prefix,
        "attempt_id": "old-hazard", "binding": {"entities": {"charger": charger_a}},
        "producer_identity": bridge_a.producer,
        "recovery_retired": {"incident_id": "old-incident"},
    }
    current_hazard = {
        "kind": "ble_quarantine", "state": "pending", "prefix": bridge_a.prefix,
        "attempt_id": "current-hazard", "binding": {"entities": {"charger": charger_a}},
        "producer_identity": bridge_a.producer,
    }
    other_hazard = {
        "kind": "ble_quarantine", "state": "pending", "prefix": bridge_b.prefix,
        "attempt_id": "other-hazard", "binding": {"entities": {"charger": charger_b}},
        "producer_identity": bridge_b.producer,
    }
    current_attempt = {
        "attempt_id": "current-attempt", "vehicle_id": VIN_A,
        "operation": "rate", "route": route(bridge_a), "outcome": "sent_unknown",
    }
    state = runtime["_tesla_ev_recovery_sidecar"]
    # The adapter must discover and scope the incident itself.  The durable
    # sidecar has the current unresolved attempt and the retired predecessor;
    # the live projection has the newer same-prefix hazard.
    state["incidents"] = {}
    state["generations"] = {}
    state["recovery"] = {"vehicles": {
        VIN_A: {"route": None, "attempts": {"current-attempt": current_attempt},
                "hazards": {"ble:bridge_a": old_hazard}},
        VIN_B: {"route": None, "attempts": {}, "hazards": {"ble:bridge_b": other_hazard}},
    }}
    runtime[recovery.RECOVERY_KEY] = {"vehicles": {
        VIN_A: {"route": None, "attempts": {"current-attempt": current_attempt},
                "hazards": {"ble:bridge_a": current_hazard}},
        VIN_B: {"route": None, "attempts": {}, "hazards": {"ble:bridge_b": other_hazard}},
    }}
    store = runtime["_tesla_ev_recovery_sidecar_store"]

    class _Transaction:
        def __init__(self, _hass, _entry, bridge):
            self.bridge = bridge
            self.generation = None

        def current(self):
            return True

        def identity(self):
            return self.bridge.identity

        async def restart(self):
            return True

        async def disconnected(self):
            return True

        async def connected(self):
            return True

        async def uptime(self):
            return {"uptime": 1, "observed_at": time.time(), "fresh": True}

        async def contain(self):
            return None

    monkeypatch.setattr(stock, "StockBridgeTransaction", _Transaction)
    reset_module = importlib.import_module("power_sync.tesla_ble_reset")

    async def reset(**_kwargs):
        return {"qualified_at": time.time(), "profile": {"queue_persistence": "ram_only"}}

    monkeypatch.setattr(reset_module, "async_execute_stock_reset", reset)
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    source_binding = {"vin": VIN_A, "domain": "teslemetry",
                      "config_entry_id": "native-entry", "device_id": "native-device",
                      "producer_identity": "native:producer"}
    reads = 0

    async def read(_hass, vin, **_kwargs):
        nonlocal reads
        reads += 1
        return _observation(vin, stamp=time.time() + reads,
                            config="native-entry", device="native-device",
                            producer="native:producer")

    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda _hass, vin: source_binding if vin == VIN_A else None)
    monkeypatch.setattr(observation_module, "async_read_independent_tesla_vehicle", read)
    monkeypatch.setattr(stock.asyncio, "sleep", _no_sleep)
    assert await stock.async_recover_vehicle_transport(hass, entry, VIN_A)
    incident = next(iter(state["incidents"].values()))
    assert {
        ref.get("attempt_id") for ref in incident["liability_refs"]
        if ref.get("hazard_id")
    } == {"current-hazard"}
    assert recovery.get_vehicle_route(hass, entry, VIN_A) is None
    assert not recovery.ble_quarantined(hass, bridge_a.prefix)
    assert recovery.ble_quarantined(hass, bridge_b.prefix)

    async def load():
        return deepcopy(store.value)

    store.async_load = load
    restored = _Hass()
    restored.data["power_sync"][entry.entry_id]["_tesla_ev_recovery_sidecar_store"] = store
    assert await recovery.async_load_recovery_state(restored, entry)
    assert recovery.get_vehicle_route(restored, entry, VIN_A) is None
    assert not recovery.ble_quarantined(restored, bridge_a.prefix)
    assert recovery.ble_quarantined(restored, bridge_b.prefix)


@pytest.mark.asyncio
async def test_operator_recovery_reports_the_refusing_check(harness, monkeypatch):
    """#480: a held recovery must name the check that stopped it."""
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    binding = {"vin": VIN_A, "domain": "teslemetry", "config_entry_id": "native-config",
               "device_id": "native-device", "producer_identity": "native:producer"}
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda *_: binding)

    # Nothing unresolved on this bridge (for example rows bound to another device).
    reasons: list[str] = []
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A, reasons=reasons)
    assert reasons == ["no_unresolved_commands_on_this_bridge"]

    # The radio switch is off.
    hass.states_by_id["switch.bridge_a_ble_connection"].state = "off"
    reasons = []
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A, reasons=reasons)
    assert reasons == ["ble_connection_switch_not_on:switch.bridge_a_ble_connection"]
    hass.states_by_id["switch.bridge_a_ble_connection"].state = "on"

    # No independent Fleet/Teslemetry source for the VIN.
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda *_: None)
    reasons = []
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A, reasons=reasons)
    assert reasons == ["independent_tesla_source_unavailable"]
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding",
                        lambda *_: binding)

    # A bridge without the restart button is named, not silently refused.
    restart = hass.entities.pop("button.bridge_a_restart")
    reasons = []
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A, reasons=reasons)
    assert reasons == ["stock_bridge_entity_missing:button.bridge_a_restart"]
    hass.entities["button.bridge_a_restart"] = restart

    # Unsupported bridge firmware names the reported version.
    bridge_reasons: list[str] = []
    monkeypatch.setattr(stock, "STOCK_PROFILES", {})
    assert stock.resolve_stock_bridge(hass, entry, VIN_A, reasons=bridge_reasons) is None
    assert bridge_reasons == [
        f"stock_bridge_firmware_unsupported:{PROJECT}/2026.8.0/2026.6.5"]
    assert bridge.prefix == "bridge_a"


@pytest.mark.asyncio
async def test_operator_recovery_reports_recorded_cycle_error(harness, monkeypatch):
    hass, entry = harness
    bridge = _bridge(hass, entry, VIN_A)
    runtime = hass.data["power_sync"][entry.entry_id]
    incident = {"incident_id": "held", "phase": "held",
                "current_candidate_vehicles": [VIN_A],
                "current_candidate_producers": [bridge.identity]}
    runtime["_tesla_ev_recovery_sidecar"]["incidents"]["held"] = incident
    observation_module = importlib.import_module("power_sync.tesla_ev_observation")
    monkeypatch.setattr(observation_module, "independent_tesla_source_binding", lambda *_: {
        "vin": VIN_A, "domain": "teslemetry", "config_entry_id": "native-config",
        "device_id": "native-device", "producer_identity": "native:producer"})

    async def failed(*_args, **_kwargs):
        incident["last_error"] = "uptime_not_reset"
        return False

    monkeypatch.setattr(recovery, "async_recover_stock", failed)
    reasons: list[str] = []
    assert not await stock.async_recover_vehicle_transport(hass, entry, VIN_A, reasons=reasons)
    assert reasons == ["recovery_cycle_failed:uptime_not_reset"]
