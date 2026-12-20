"""Unattended reconciliation of retained native EV commands after restart."""
import asyncio
from copy import deepcopy
import importlib
import time
from types import SimpleNamespace

import pytest

from test_tesla_native_recovery import case, harness, recovery, VIN_A, VIN_B


@pytest.fixture(autouse=True)
def existing_telemetry(case, monkeypatch):
    from power_sync import tesla_native_recovery as native
    from power_sync import tesla_ev_observation as observation
    c = case
    c.live_read = observation.async_read_tesla_vehicle
    c.live_independent = observation.async_read_independent_tesla_vehicle

    async def cached(_hass, _vin, _preferred):
        c.calls.append(("existing", {}))
        sample = SimpleNamespace(**c.binding, source_charge_timestamp=time.time(),
            charge_state="Stopped", charger_actual_current=0, charger_power=0,
            requested_current=6, charge_limit_soc=80)
        if c.hook["read"]:
            await c.hook["read"](sample, len(c.calls))
        return sample

    async def forbidden(*args, **kwargs):
        raise AssertionError("Automatic recovery must not call a live provider reader")

    monkeypatch.setattr(native, "_cached_vehicle_report", cached)
    monkeypatch.setattr(observation, "async_read_tesla_vehicle", forbidden)
    monkeypatch.setattr(observation, "async_read_independent_tesla_vehicle", forbidden)


def worker(c):
    module = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    instance = module.NativeRecoveryWorker(c.hass, c.entry, c.runtime)
    c.runtime[module.WORKER_KEY] = instance
    return instance


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    {"platform": platform, "operation": "start", "only_start": True}
    for platform in ("teslemetry", "tessie")
], indirect=True)
async def test_worker_recovers_first_native_start_without_dynamic_session(case):
    c = case
    instance = worker(c)
    assert "dynamic_ev_state" not in c.runtime
    await instance.async_tick()
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "ha"
    assert [name for name, _ in c.calls] == ["existing", "existing"]
    assert not c.hass.services.calls
    assert c.runtime[recovery._SIDECAR_STATE_KEY]["automatic_native_recovery"][VIN_A]["state"] == "reconciled"
    count = len(c.calls)
    await instance.async_tick()
    assert len(c.calls) == count
    assert all(row["outcome"] == "sent_unknown" and row["recovery_retired"]
        for row in c.store.value["recovery"]["vehicles"][VIN_A]["attempts"].values())


@pytest.mark.asyncio
async def test_worker_backoff_is_finite_and_survives_restart(case, monkeypatch):
    c = case
    instance = worker(c)
    module = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    now = module.time.time()
    budget = {"attempts": 20, "last_attempt_at": now,
        "next_attempt_at": now + 3600, "state": "waiting_for_vehicle_data"}
    c.runtime[recovery._SIDECAR_STATE_KEY]["automatic_native_recovery"] = {VIN_A: budget}
    assert await recovery.async_persist_recovery_state(c.hass, c.entry)
    await instance.async_tick()
    assert c.calls == []
    # A restart must not shorten the backoff.
    c.runtime.pop(recovery._SIDECAR_LOADED_KEY)
    assert await recovery.async_load_recovery_state(c.hass, c.entry)
    await worker(c).async_tick()
    assert c.calls == []
    # After the finite delay another cache-only attempt is permitted.
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now + 3601))
    await worker(c).async_tick()
    assert c.calls
    saved = c.store.value["automatic_native_recovery"][VIN_A]
    assert saved["attempts"] == 21
    assert saved["next_attempt_at"] - saved["last_attempt_at"] == module.MAX_RETRY_SECONDS


@pytest.mark.asyncio
async def test_worker_refuses_changed_runtime_before_any_provider_read(case):
    c = case
    instance = worker(c)
    replacement = {}
    c.hass.data["power_sync"][c.entry.entry_id] = replacement
    await instance.async_tick()
    assert not c.calls and replacement == {}


@pytest.mark.asyncio
async def test_worker_does_not_refresh_when_producer_is_rebound(case):
    c = case
    instance = worker(c)
    c.registry["number.fallback_current"].unique_id = "replacement-producer"
    await instance.async_tick()
    assert not c.calls
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "blocked"


@pytest.mark.asyncio
async def test_worker_retains_malformed_budget_without_provider_io(case):
    c = case
    instance = worker(c)
    c.runtime[recovery._SIDECAR_STATE_KEY]["automatic_native_recovery"] = {VIN_A: "invalid-history"}
    await instance.async_tick()
    assert not c.calls
    assert c.runtime[recovery._SIDECAR_STATE_KEY]["automatic_native_recovery"][VIN_A] == "invalid-history"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["unchanged", "charging", "wrong_identity", "save_failed"])
async def test_worker_failure_keeps_hold_and_persists_read_budget(case, variant, monkeypatch):
    c = case
    instance = worker(c)
    before = deepcopy(c.runtime[recovery.RECOVERY_KEY])
    stamp = None
    if variant == "unchanged":
        from power_sync import tesla_native_recovery
        monkeypatch.setattr(tesla_native_recovery, "CACHED_TIMEOUT_SECONDS", 0.08)
        monkeypatch.setattr(tesla_native_recovery, "SAMPLE_SECONDS", 0.03)

    async def alter(sample, index):
        nonlocal stamp
        if variant == "unchanged":
            stamp = stamp or sample.source_charge_timestamp
            sample.source_charge_timestamp = stamp
        elif variant == "charging":
            sample.charge_state = "Charging"
            sample.charger_actual_current = 6
            sample.charger_power = 1
        elif variant == "wrong_identity":
            sample.device_id = "replacement-device"

    c.hook["read"] = alter
    if variant == "save_failed":
        c.store.fail = True
    await instance.async_tick()
    assert c.runtime[recovery.RECOVERY_KEY] == before
    assert not c.hass.services.calls
    count = len(c.calls)
    if variant == "save_failed":
        assert count == 0  # No provider I/O until the budget is durable.
        return
    state = c.store.value["automatic_native_recovery"][VIN_A]
    assert state["attempts"] == 1
    assert state["next_attempt_at"] > state["last_attempt_at"]
    await instance.async_tick()
    assert len(c.calls) == count
    # Reload cannot reset automatic retries or the provider-call budget.
    c.runtime.pop(recovery._SIDECAR_LOADED_KEY)
    assert await recovery.async_load_recovery_state(c.hass, c.entry)
    await worker(c).async_tick()
    assert len(c.calls) == count


@pytest.mark.asyncio
async def test_worker_cancellation_retains_history_and_stops_before_replacement(case):
    c = case
    instance = worker(c)
    started = asyncio.Event()

    async def hang(sample, index):
        started.set()
        await asyncio.Event().wait()

    c.hook["read"] = hang
    task = asyncio.create_task(instance.async_tick())
    await started.wait()
    await instance.async_stop()
    assert task.done()
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "native_recovery"
    assert c.store.value["automatic_native_recovery"][VIN_A]["attempts"] == 1
    assert not c.hass.services.calls


@pytest.mark.asyncio
async def test_worker_does_not_overlap_or_consume_another_vins_history(case):
    c = case
    instance = worker(c)
    started, release = asyncio.Event(), asyncio.Event()

    async def pause(sample, index):
        if index == 1:
            started.set()
            await release.wait()

    c.hook["read"] = pause
    c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_B] = {"route": None, "attempts": {}, "hazards": {}}
    other = deepcopy(c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_B])
    task = asyncio.create_task(instance.async_tick())
    await started.wait()
    await instance.async_tick()
    assert len(c.calls) == 1
    release.set()
    await task
    assert c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_B] == other
    assert not c.hass.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_phase", [0, 7, 17, 29])
async def test_cache_recovery_waits_for_real_provider_poll_phases(case, monkeypatch, poll_phase):
    """Ordinary 30s polling, not manufactured timestamps per cache read, supplies proof."""
    from power_sync import tesla_native_recovery as native
    c = case
    clock = {"now": time.time()}
    base = clock["now"] - poll_phase

    async def cached(*_args):
        acquired = base + int((clock["now"] - base) // 30) * 30
        c.calls.append(("existing", {"timestamp": acquired}))
        return SimpleNamespace(**c.binding, source_charge_timestamp=acquired,
            charge_state="Stopped", charger_actual_current=0, charger_power=0,
            requested_current=6, charge_limit_soc=80)

    async def wait(awaitable, timeout):
        awaitable.close()
        clock["now"] += timeout
        raise TimeoutError

    monkeypatch.setattr(native, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(native, "asyncio", SimpleNamespace(**{**vars(asyncio), "wait_for": wait}))
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 3)
    monkeypatch.setattr(native, "CACHED_TIMEOUT_SECONDS", 75)
    monkeypatch.setattr(native, "_cached_vehicle_report", cached)
    await worker(c).async_tick()
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "ha"
    stamps = [kw["timestamp"] for _, kw in c.calls]
    assert stamps[-1] - stamps[0] == 30
    assert len(stamps) >= 2 and not c.hass.services.calls


@pytest.mark.asyncio
async def test_lifecycle_timer_is_unique_and_stopped_before_late_callback(case, monkeypatch):
    import sys
    import types
    module = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    timers, stopped = [], []
    event = types.ModuleType("homeassistant.helpers.event")

    def track(_hass, callback, interval):
        timers.append((callback, interval.total_seconds()))
        return lambda: stopped.append(True)

    event.async_track_time_interval = track
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.event", event)
    module.start(case.hass, case.entry)
    module.start(case.hass, case.entry)
    assert len(timers) == 1 and timers[0][1] == 60
    assert not case.calls
    await timers[0][0]()
    count = len(case.calls)
    await module.async_stop(case.hass, case.entry)
    assert stopped == [True]
    await timers[0][0]()
    assert len(case.calls) == count and not case.hass.services.calls


@pytest.mark.asyncio
async def test_contradictory_passive_sample_discards_the_pair(case, monkeypatch):
    from power_sync import tesla_native_recovery as native
    c = case
    before = deepcopy(c.runtime[recovery.RECOVERY_KEY])
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 0.03)

    async def contradict(sample, index):
        if index == 2:
            sample.charge_state = "Charging"
            sample.charger_actual_current = 6
            sample.charger_power = 1

    c.hook["read"] = contradict
    await worker(c).async_tick()
    assert len(c.calls) == 2
    assert c.runtime[recovery.RECOVERY_KEY] == before


@pytest.mark.asyncio
async def test_foreground_live_recovery_preempts_passive_wait_without_transferring_permission(case, monkeypatch):
    from power_sync import tesla_native_recovery as native
    from power_sync import tesla_ev_observation as observation
    c = case
    first = asyncio.Event()
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 10)
    monkeypatch.setattr(native, "CACHED_TIMEOUT_SECONDS", 30)

    async def accepted(sample, index):
        first.set()

    c.hook["read"] = accepted
    task = asyncio.create_task(worker(c).async_tick())
    await first.wait()
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 0.001)
    monkeypatch.setattr(observation, "async_read_tesla_vehicle", c.live_read)
    monkeypatch.setattr(observation, "async_read_independent_tesla_vehicle", c.live_independent)
    assert await native.async_reconcile_native_history(c.hass, c.entry, VIN_A, authorize=lambda: True)
    assert task.done()
    assert [name for name, _ in c.calls] == ["existing", "cache", "independent", "cache", "independent"]
    assert c.runtime[recovery._SIDECAR_STATE_KEY]["automatic_native_recovery"][VIN_A]["allow_paid_refresh"] is False
    assert not c.hass.services.calls


@pytest.mark.asyncio
async def test_advancing_data_can_shorten_backoff_only_after_core_minimum(case, monkeypatch):
    c = case
    instance = worker(c)
    module = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    now = time.time()
    state = c.runtime[recovery._SIDECAR_STATE_KEY]
    state["automatic_native_recovery"] = {VIN_A: {"attempts": 4,
        "last_attempt_at": now - 10, "last_source_timestamp": now - 20,
        "next_attempt_at": now + 3600, "state": "waiting_for_vehicle_data"}}
    state["native_reconciliation"] = {VIN_A: {"success": False, "retry_after": now + 60}}
    assert await instance._reserve(VIN_A, now) is None
    assert state["automatic_native_recovery"][VIN_A]["attempts"] == 4
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now + 65))
    record = await instance._reserve(VIN_A, now)
    assert record["attempts"] == 5 and not c.calls


@pytest.mark.asyncio
async def test_retired_runtime_cannot_save_late_passive_evidence(case, monkeypatch):
    from power_sync import tesla_native_recovery as native
    c = case
    instance = worker(c)
    first = asyncio.Event()
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 10)
    monkeypatch.setattr(native, "CACHED_TIMEOUT_SECONDS", 30)

    async def sampled(sample, index):
        first.set()

    c.hook["read"] = sampled
    task = asyncio.create_task(instance.async_tick())
    await first.wait()
    before = deepcopy(c.store.value)
    replacement = {}
    c.hass.data["power_sync"][c.entry.entry_id] = replacement
    await instance.async_stop()
    assert task.done()
    assert c.store.value == before and replacement == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["new_session", "producer_changed", "no_owner", "foreign_owner", "cleanup_only", "revoked", "save_failed", "finite_cleanup", "owner_changed_during_save", "producer_changed_during_save"])
async def test_new_plan_reclaims_only_completed_same_producer_session_route(case, monkeypatch, variant):
    """Completed history must not strand a fresh plan on its old lease."""
    import ast
    from collections.abc import Mapping
    from pathlib import Path
    from conftest import load_source_node
    c = case
    await worker(c).async_tick()
    c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "solar_surplus", "session_id": "old-session"}
    ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
        {"kind": "ha"}, "start", "switch.fallback")
    assert ticket and await recovery.async_finish_attempt(ticket, "accepted_unconfirmed")
    history = deepcopy(c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"])
    c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "solar_surplus", "session_id": "new-session"}
    if variant == "producer_changed":
        c.registry["switch.fallback"].unique_id = "replacement"
    elif variant == "no_owner":
        c.owners.pop(VIN_A)
    elif variant == "foreign_owner":
        c.owners[VIN_A]["owner"] = "external"
    elif variant == "cleanup_only":
        c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"]["cleanup_only"] = True
    elif variant == "save_failed":
        c.store.fail = True
    elif variant == "finite_cleanup":
        c.runtime[recovery._SIDECAR_STATE_KEY]["obligations"]["ev_quick_control_obligations"] = {VIN_A: {"status": "pending_cleanup"}}
    elif variant in {"owner_changed_during_save", "producer_changed_during_save"}:
        save = c.store.async_save

        async def changed(value):
            if variant == "owner_changed_during_save":
                c.owners[VIN_A]["session_id"] = "intervening-session"
            else:
                c.registry["switch.fallback"].unique_id = "intervening-producer"
            return await save(value)

        monkeypatch.setattr(c.store, "async_save", changed)
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "route_identity_changed"
    diagnostics = recovery.ev_recovery_status(c.hass, c.entry, VIN_A)["native_route_diagnostics"]
    assert diagnostics["producer_binding_matches"] is (variant != "producer_changed")
    assert diagnostics["session_scope_matches"] is False
    source = Path(__file__).parents[1] / "custom_components/power_sync/automations/actions.py"
    node = load_source_node(source, "_tesla_transport_route")
    scope = {"__name__": "power_sync.automations._route_probe", "__package__": "power_sync.automations",
        "DOMAIN": "power_sync", "Mapping": Mapping,
        "_tesla_transport_authority": lambda *a, **k: lambda: variant != "revoked"}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(source), "exec"), scope)
    route = await scope["_tesla_transport_route"](c.hass, c.entry, {"vehicle_vin": VIN_A}, "start")
    if variant == "no_owner":
        # Nobody owns the car any more and nothing is unresolved: the ended
        # session's pin is released so the next command routes normally.
        assert route is None
        assert c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"] is None
    else:
        assert route["kind"] == ("ha" if variant == "new_session" else "blocked")
    if variant == "new_session":
        assert route["session_scope"]["session_id"] == "new-session"
    assert c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"] == history
    assert not c.hass.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["rate", "limit"])
@pytest.mark.parametrize("variant", ["owner_mode_updated", "new_session", "producer_changed", "foreign_owner", "unresolved", "revoked", "stale_scheduled_retry"])
async def test_owned_dynamic_rate_rebinds_unchanged_producer_after_lease_change(case, variant, operation):
    """Ticket 207: Solar Surplus Rate must not stay refused for a live owned session.

    The native route is pinned to the lease snapshot that issued Start. An
    in-place owner-mode update or a new session for the same PowerSync owner
    changes that snapshot while the session still runs, so every later Rate
    reported ``route_identity_changed`` and was never sent.
    """
    import ast
    from collections.abc import Mapping
    from pathlib import Path
    from conftest import load_source_node
    c = case
    await worker(c).async_tick()
    c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "price_level", "session_id": "s1"}
    ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
        {"kind": "ha"}, "start", "switch.fallback")
    assert ticket and await recovery.async_finish_attempt(ticket, "accepted_unconfirmed")
    history = deepcopy(c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"])
    if variant == "new_session":
        c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "solar_surplus", "session_id": "s2"}
    else:
        c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "solar_surplus", "session_id": "s1"}
    if variant == "producer_changed":
        c.registry["switch.fallback"].unique_id = "replacement"
    elif variant == "foreign_owner":
        c.owners[VIN_A]["owner"] = "external"
    elif variant == "unresolved":
        c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"]["u"] = {
            "attempt_id": "u", "route": {"kind": "ha"}, "outcome": "sent_unknown"}
        history = deepcopy(c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"])
    blocked = recovery.get_vehicle_route(c.hass, c.entry, VIN_A)
    assert blocked["kind"] == "blocked"
    source = Path(__file__).parents[1] / "custom_components/power_sync/automations/actions.py"
    node = load_source_node(source, "_tesla_transport_route")
    scope = {"__name__": "power_sync.automations._route_probe", "__package__": "power_sync.automations",
        "DOMAIN": "power_sync", "Mapping": Mapping,
        "_tesla_transport_authority": lambda *a, **k: lambda: variant != "revoked"}

    async def reconcile(*_args, **_kwargs):
        return None

    scope["_tesla_reconcile_native_history"] = reconcile
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(source), "exec"), scope)
    params = {"vehicle_vin": VIN_A, "owner_mode": "solar_surplus"}
    if variant == "stale_scheduled_retry":
        # A Scheduled retry that no longer owns its retry must not resume.
        params["_tesla_scheduled_rate_recovery_current"] = lambda: False
    route = await scope["_tesla_transport_route"](c.hass, c.entry, params, operation)
    if variant in {"owner_mode_updated", "new_session"} or (
            variant == "stale_scheduled_retry" and operation == "limit"):
        assert route["kind"] == "ha"
        assert route["entity_id"] == "switch.fallback"
        assert route["session_scope"]["owner_mode"] == "solar_surplus"
        assert route["session_scope"]["session_id"] == c.owners[VIN_A]["session_id"]
    else:
        assert route["kind"] == "blocked"
    assert c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"] == history
    assert not c.hass.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["none", "foreign_owner", "unresolved", "denied"])
async def test_ended_native_session_pin_is_released_only_when_nothing_holds_it(case, blocker):
    """A restart that clears ownership must not leave the native pin blocking forever."""
    c = case
    await worker(c).async_tick()
    c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "smart_schedule", "session_id": "old"}
    ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
        {"kind": "ha"}, "start", "switch.fallback")
    assert ticket and await recovery.async_finish_attempt(ticket, "accepted_unconfirmed")
    c.owners.pop(VIN_A)
    if blocker == "foreign_owner":
        c.owners[VIN_A] = {"owner": "external", "owner_mode": "tesla_app", "session_id": "x"}
    elif blocker == "unresolved":
        c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["attempts"]["u"] = {
            "attempt_id": "u", "route": {"kind": "ha"}, "outcome": "sent_unknown"}
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "blocked"
    released = await recovery.async_release_ended_native_route(
        c.hass, c.entry, VIN_A, authorize=lambda: blocker != "denied")
    assert released is (blocker == "none")
    if blocker == "none":
        assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A) is None
        assert c.store.value is not None
    else:
        assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "blocked"
    assert not c.hass.services.calls


def _transport_route_probe(authorized):
    """Source-extract the production route resolver with a fake authority."""
    import ast
    from collections.abc import Mapping
    from pathlib import Path
    from conftest import load_source_node
    source = Path(__file__).parents[1] / "custom_components/power_sync/automations/actions.py"
    node = load_source_node(source, "_tesla_transport_route")
    scope = {"__name__": "power_sync.automations._route_probe", "__package__": "power_sync.automations",
        "DOMAIN": "power_sync", "Mapping": Mapping,
        "_tesla_transport_authority": lambda *a, **k: lambda: authorized}

    async def reconcile(*_args, **_kwargs):
        return None

    scope["_tesla_reconcile_native_history"] = reconcile
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(source), "exec"), scope)
    return scope["_tesla_transport_route"]


async def _pin_native_session_in_both_mode(c):
    """Pin a settled Fleet Start while the Tesla control method is Both."""
    await worker(c).async_tick()
    c.entry.data.update(ev_provider="both", tesla_ble_entity_prefix="tesla_ble")
    c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "solar_surplus", "session_id": "s1"}
    ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
        {"kind": "ha"}, "start", "switch.fallback")
    assert ticket and await recovery.async_finish_attempt(ticket, "accepted_unconfirmed")
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "ha"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["start", "rate", "limit", "stop"])
@pytest.mark.parametrize("blocker", [
    "none", "no_owner", "unchanged_pairing", "unresolved", "hazard", "obligation",
    "producer_changed", "anchor_changed", "denied",
])
async def test_settled_native_pin_released_after_control_method_change(case, blocker, operation):
    """Ticket 207: switching Both back to Fleet API left every command refused.

    A settled Fleet Start pinned while the control method was Both kept that
    pairing. After switching back to Fleet API only, the pin reported
    ``route_identity_changed``: Solar Surplus Start waited for "fresh
    charging-state confirmation", every Rate was refused and the Stop's
    journal admission refused the same producer. Only BLE pins and ownerless
    native pins with an unchanged pairing could be released.
    """
    c = case
    await _pin_native_session_in_both_mode(c)
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    if blocker != "unchanged_pairing":
        c.entry.data.update(ev_provider="fleet_api")
    if blocker == "unchanged_pairing":
        # The control method is unchanged; a foreign owner keeps the lease fence.
        c.owners[VIN_A] = {"owner": "external", "owner_mode": "tesla_app", "session_id": "x"}
    elif blocker == "no_owner":
        # Dynamic teardown releases the lease before its physical Stop.
        c.owners.pop(VIN_A)
    else:
        # The Solar Surplus session restarted after the reload as a new lease.
        c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "solar_surplus", "session_id": "s2"}
    if blocker == "unresolved":
        ledger["attempts"]["u"] = {"attempt_id": "u", "route": {"kind": "ha"}, "outcome": "sent_unknown"}
    elif blocker == "hazard":
        ledger["hazards"]["native:u"] = {"kind": "native_unknown", "state": "pending"}
    elif blocker == "obligation":
        c.runtime[recovery._SIDECAR_STATE_KEY].setdefault("obligations", {}).setdefault(
            "ev_quick_control_obligations", {})[VIN_A] = {"phase": "held"}
    elif blocker == "producer_changed":
        c.registry["switch.fallback"].unique_id = "replacement"
    elif blocker == "anchor_changed":
        ledger["route"]["session_anchor"]["entity_identity"] = {
            **ledger["route"]["session_anchor"]["entity_identity"], "unique_id": "older"}
    before = recovery.get_vehicle_route(c.hass, c.entry, VIN_A)
    assert before["kind"] == "blocked"
    if blocker not in {"unresolved", "producer_changed"}:
        assert before["reason"] == "route_identity_changed"
    history = deepcopy((ledger["attempts"], ledger["hazards"]))
    pinned = deepcopy(ledger["route"])

    params = {"vehicle_vin": VIN_A, "owner_mode": "solar_surplus"}
    route = await _transport_route_probe(blocker != "denied")(c.hass, c.entry, params, operation)
    if blocker in {"none", "no_owner"}:
        # Nothing was unresolved: the stale pin is released and the command
        # follows the current Fleet API configuration.
        assert route is None
        assert ledger["route"] is None
        assert c.store.value["recovery"]["vehicles"][VIN_A]["route"] is None
        # The Stop journal now admits the exact Fleet producer again.
        stop = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
            {"kind": "ha", "entity_id": "switch.fallback"}, "stop", "switch.fallback")
        assert stop is not None
        await recovery.async_finish_attempt(stop, "not_sent")
    else:
        assert route["kind"] == ("ha" if operation == "stop" else "blocked")
        assert "entity_id" not in route or operation != "stop"
        assert ledger["route"] == pinned
    assert (ledger["attempts"], ledger["hazards"]) == history
    assert not c.hass.services.calls


@pytest.mark.asyncio
async def test_stale_native_pin_refuses_stop_admission_before_release(case):
    """The reported Stop refusal: the journal would not admit the same producer."""
    c = case
    await _pin_native_session_in_both_mode(c)
    c.entry.data.update(ev_provider="fleet_api")
    c.owners.pop(VIN_A)
    pinned = deepcopy(c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"])
    assert await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
        {"kind": "ha", "entity_id": "switch.fallback"}, "stop", "switch.fallback") is None
    assert c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"] == pinned


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", [
    "cleanup_only", "ble_route", "writer", "persist_failed", "unresolved", "hazard",
    "boost_obligation", "quick_obligation", "anchor_malformed",
])
async def test_stale_native_pin_release_keeps_in_lock_guards(case, blocker, monkeypatch):
    """The release itself refuses pins it must not clear."""
    c = case
    await _pin_native_session_in_both_mode(c)
    c.entry.data.update(ev_provider="fleet_api")
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    if blocker == "cleanup_only":
        ledger["route"]["cleanup_only"] = True
    elif blocker == "ble_route":
        ledger["route"]["kind"] = "ble"
    elif blocker == "writer":
        from power_sync import tesla_native_recovery
        monkeypatch.setattr(tesla_native_recovery, "_no_writers", lambda *a, **k: False)
    elif blocker == "persist_failed":
        c.store.fail = True
    elif blocker == "unresolved":
        ledger["attempts"]["u"] = {"attempt_id": "u", "route": {"kind": "ha"}, "outcome": "sent_unknown"}
    elif blocker == "hazard":
        ledger["hazards"]["native:u"] = {"kind": "native_unknown", "state": "pending"}
    elif blocker in {"boost_obligation", "quick_obligation"}:
        family = "ev_boost_sessions" if blocker == "boost_obligation" else "ev_quick_control_obligations"
        c.runtime[recovery._SIDECAR_STATE_KEY].setdefault("obligations", {}).setdefault(
            family, {})[VIN_A] = {"phase": "held"}
    elif blocker == "anchor_malformed":
        ledger["route"]["session_anchor"] = {"entity_id": "switch.fallback"}
    pinned = deepcopy(ledger["route"])
    released = await recovery.async_release_stale_native_route(
        c.hass, c.entry, VIN_A, authorize=lambda: True)
    assert released is False
    assert c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]["route"] == pinned
    assert not c.hass.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["start", "rate", "stop"])
async def test_unscoped_native_pin_after_control_method_change(case, operation):
    """A native Start without an ownership lease pins no session scope.

    Start and Rate are still refused after the control method changes, so the
    pin is released. Stop admission already accepts that exact producer, so a
    Stop keeps the pin and goes to the pinned Fleet entity as before.
    """
    c = case
    await worker(c).async_tick()
    c.entry.data.update(ev_provider="both", tesla_ble_entity_prefix="tesla_ble")
    c.owners.pop(VIN_A)
    ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
        {"kind": "ha"}, "start", "switch.fallback")
    assert ticket and await recovery.async_finish_attempt(ticket, "accepted_unconfirmed")
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    assert ledger["route"].get("session_scope") is None
    c.entry.data.update(ev_provider="fleet_api")
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "route_identity_changed"
    pinned = deepcopy(ledger["route"])
    route = await _transport_route_probe(True)(
        c.hass, c.entry, {"vehicle_vin": VIN_A}, operation)
    if operation == "stop":
        assert route == {"kind": "ha"}
        assert ledger["route"] == pinned
        stop = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
            {"kind": "ha", "entity_id": "switch.fallback"}, "stop", "switch.fallback")
        assert stop is not None
        await recovery.async_finish_attempt(stop, "not_sent")
    else:
        assert route is None
        assert ledger["route"] is None
    assert not c.hass.services.calls


@pytest.mark.asyncio
async def test_legacy_native_pin_without_digest_or_anchor_is_released(case):
    """An older native pin with no pairing digest or anchor can never match again."""
    c = case
    await _pin_native_session_in_both_mode(c)
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    ledger["route"].pop("pairing_digest")
    ledger["route"].pop("session_anchor")
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "route_identity_changed"
    assert await recovery.async_release_stale_native_route(
        c.hass, c.entry, VIN_A, authorize=lambda: True) is True
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A) is None
    assert not c.hass.services.calls


def _rename(c, monkeypatch, old, new):
    """Rename one HA entity, keeping its unique ID, as the entity registry does."""
    entity = c.registry.pop(old)
    entity.entity_id = new
    c.registry[new] = entity

    def lookup(domain, platform, unique_id):
        return next((eid for eid, item in c.registry.items()
            if eid.split(".")[0] == domain and item.platform == platform
            and item.unique_id == unique_id), None)

    monkeypatch.setattr(c.hass.entity_registry, "async_get_entity_id", lookup, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["start", "rate", "limit", "stop"])
@pytest.mark.parametrize("variant", [
    "renamed", "old_id_reused", "no_owner", "unscoped", "other_device", "other_unique_id",
    "disabled", "unresolved", "obligation", "denied",
])
async def test_settled_native_pin_released_after_entity_rename(
        case, variant, operation, monkeypatch):
    """Ticket 231: renaming a car's HA entities refused every later command."""
    c = case
    if variant == "unscoped":
        await worker(c).async_tick()
        c.owners.pop(VIN_A, None)
        ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
            {"kind": "ha"}, "start", "switch.fallback")
        assert ticket and await recovery.async_finish_attempt(ticket, "accepted_unconfirmed")
    else:
        await _pin_native_session_in_both_mode(c)
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    original = c.registry["switch.fallback"]
    _rename(c, monkeypatch, "switch.fallback", "switch.ghaleth_charge")
    if variant == "old_id_reused":
        # The other car's switch takes over the old name.
        other = deepcopy(original)
        other.entity_id, other.device_id, other.unique_id = "switch.fallback", "car-b", "car-b-charge"
        c.registry["switch.fallback"] = other
    elif variant == "no_owner":
        c.owners.pop(VIN_A)
    elif variant == "other_device":
        original.device_id = "car-b"
    elif variant == "other_unique_id":
        original.unique_id = "replacement"
    elif variant == "disabled":
        original.disabled_by = "user"
    elif variant == "unresolved":
        ledger["attempts"]["u"] = {"attempt_id": "u", "route": {"kind": "ha"}, "outcome": "sent_unknown"}
    elif variant == "obligation":
        c.runtime[recovery._SIDECAR_STATE_KEY].setdefault("obligations", {}).setdefault(
            "ev_quick_control_obligations", {})[VIN_A] = {"phase": "held"}
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "blocked"
    pinned = deepcopy(ledger["route"])
    history = deepcopy((ledger["attempts"], ledger["hazards"]))
    route = await _transport_route_probe(variant != "denied")(
        c.hass, c.entry, {"vehicle_vin": VIN_A, "owner_mode": "solar_surplus"}, operation)
    if variant in {"renamed", "old_id_reused", "no_owner"} or (
            variant == "unscoped" and operation != "stop"):
        assert route is None and ledger["route"] is None
        assert c.store.value["recovery"]["vehicles"][VIN_A]["route"] is None
    else:
        assert route["kind"] == ("ha" if operation == "stop" else "blocked")
        assert ledger["route"] == pinned
    assert (ledger["attempts"], ledger["hazards"]) == history
    if variant in {"renamed", "old_id_reused", "no_owner", "unscoped"}:
        # The same car's renamed entity is admitted again.
        ticket = await recovery.async_begin_attempt(c.hass, c.entry, VIN_A,
            {"kind": "ha"}, operation, "switch.ghaleth_charge")
        assert ticket is not None
        await recovery.async_finish_attempt(ticket, "not_sent")
    assert not c.hass.services.calls


def _finite_release_probe(authorized):
    """Source-extract the pre-journal release with a fake authority."""
    import ast
    from collections.abc import Mapping
    from pathlib import Path
    from typing import Any
    from conftest import load_source_node
    source = Path(__file__).parents[1] / "custom_components/power_sync/automations/actions.py"
    node = load_source_node(source, "_tesla_release_dead_route_before_finite_obligation")
    scope = {"__name__": "power_sync.automations._finite_probe", "__package__": "power_sync.automations",
        "Mapping": Mapping, "Any": Any, "HomeAssistant": object, "ConfigEntry": object,
        "_tesla_transport_authority": lambda *a, **k: lambda: authorized}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(source), "exec"), scope)
    return scope["_tesla_release_dead_route_before_finite_obligation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["ev_boost_sessions", "ev_quick_control_obligations"])
@pytest.mark.parametrize("order", ["release_first", "journal_first"])
async def test_finite_start_obligation_no_longer_fences_its_own_release(case, family, order):
    """Ticket 207 follow-up: Boost and Start stayed withheld on Fleet API.

    The release keeps refusing while a Boost or finite obligation exists, so
    an obligation journaled before the Start's route resolution fenced the
    very release that Start needed (``journal_first``, the old order). With
    the release run before the journal, the Start follows the current Fleet
    API configuration.
    """
    c = case
    await _pin_native_session_in_both_mode(c)
    c.entry.data.update(ev_provider="fleet_api")
    c.owners[VIN_A] = {"owner": "powersync", "owner_mode": "boost", "session_id": "b1"}
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    pinned = deepcopy(ledger["route"])
    history = deepcopy((ledger["attempts"], ledger["hazards"]))

    def journal():
        c.runtime[recovery._SIDECAR_STATE_KEY].setdefault("obligations", {}).setdefault(
            family, {})[VIN_A] = {"phase": "pending_start"}

    params = {"vehicle_vin": VIN_A, "owner_mode": "boost"}
    if order == "journal_first":
        journal()
        assert await _finite_release_probe(True)(c.hass, c.entry, params) is False
    else:
        assert await _finite_release_probe(True)(c.hass, c.entry, params) is True
        journal()
    route = await _transport_route_probe(True)(c.hass, c.entry, dict(params), "start")
    if order == "journal_first":
        assert route["kind"] == "blocked" and route["reason"] == "route_identity_changed"
        assert ledger["route"] == pinned
    else:
        assert route is None and ledger["route"] is None
        assert c.store.value["recovery"]["vehicles"][VIN_A]["route"] is None
    assert (ledger["attempts"], ledger["hazards"]) == history
    assert not c.hass.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", [
    "clean", "ended_no_owner", "foreign_owner", "denied", "unresolved", "hazard",
])
async def test_finite_pre_journal_release_keeps_release_guards(case, blocker):
    """The pre-journal release only runs the existing guarded releases."""
    c = case
    await _pin_native_session_in_both_mode(c)
    ledger = c.runtime[recovery.RECOVERY_KEY]["vehicles"][VIN_A]
    if blocker == "ended_no_owner":
        # Same pairing; the pinned session ended and nobody owns the car.
        c.owners.pop(VIN_A)
    elif blocker == "foreign_owner":
        # Same pairing; another owner keeps the lease fence.
        c.owners[VIN_A] = {"owner": "external", "owner_mode": "tesla_app", "session_id": "x"}
    else:
        c.entry.data.update(ev_provider="fleet_api")
    if blocker == "unresolved":
        # An unknown write reports native_recovery, so no dead pin is seen.
        ledger["attempts"]["u"] = {"attempt_id": "u", "route": {"kind": "ha"}, "outcome": "sent_unknown"}
    elif blocker == "hazard":
        ledger["hazards"]["native:u"] = {"kind": "native_unknown", "state": "pending"}
    pinned = deepcopy(ledger["route"])
    released = await _finite_release_probe(blocker != "denied")(
        c.hass, c.entry, {"vehicle_vin": VIN_A, "owner_mode": "manual"})
    assert released is (blocker in {"clean", "ended_no_owner"})
    assert ledger["route"] == (None if released else pinned)
    assert not c.hass.services.calls


def _slow_poll_reports(c, monkeypatch):
    """Fleet's ten-minute poll: one stopped report that does not advance."""
    from power_sync import tesla_native_recovery as native
    stamp = time.time() - 30

    async def cached(*_args):
        c.calls.append(("existing", {}))
        return SimpleNamespace(**c.binding, source_charge_timestamp=stamp,
            charge_state="Stopped", charger_actual_current=0, charger_power=0,
            requested_current=6, charge_limit_soc=80)

    monkeypatch.setattr(native, "_cached_vehicle_report", cached)
    monkeypatch.setattr(native, "CACHED_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 0.03)


def _allow_live_reads(c, monkeypatch):
    from power_sync import tesla_ev_observation as observation
    monkeypatch.setattr(observation, "async_read_tesla_vehicle", c.live_read)
    monkeypatch.setattr(observation, "async_read_independent_tesla_vehicle", c.live_independent)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    {"platform": "tesla_fleet", "operation": "start", "only_start": True}], indirect=True)
async def test_fleet_start_hold_clears_without_a_user_action(case, monkeypatch):
    """Ticket 231: solar surplus gave the held car 0 kW, so nothing ever read it."""
    c = case
    _slow_poll_reports(c, monkeypatch)
    _allow_live_reads(c, monkeypatch)
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "native_recovery"
    await worker(c).async_tick()
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "ha"
    independent = [kw for name, kw in c.calls if name == "independent"]
    assert len(independent) == 2 and not any(kw["allow_paid_refresh"] for kw in independent)
    assert not c.hass.services.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    {"platform": "tesla_fleet", "operation": "start", "only_start": True}], indirect=True)
async def test_fleet_live_read_keeps_hold_on_a_charging_car_and_backs_off(case, monkeypatch):
    c = case
    _allow_live_reads(c, monkeypatch)
    before = deepcopy(c.runtime[recovery.RECOVERY_KEY])

    async def charging(sample, index):
        sample.charge_state = "Charging"
        sample.charger_actual_current = 6
        sample.charger_power = 1

    c.hook["read"] = charging
    instance = worker(c)
    await instance.async_tick()
    assert [name for name, _ in c.calls] == ["cache", "independent"]
    assert c.runtime[recovery.RECOVERY_KEY] == before
    # Polls may shorten the cached retry, never the live one.
    producer = ("tesla_fleet", "native-entry", "native-device")
    module = importlib.import_module("power_sync.tesla_ev_auto_recovery")
    clock = {"now": time.time()}
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock["now"]))
    assert not instance._take_live_read(VIN_A, producer)
    granted = 0
    for _ in range(24 * 60):
        clock["now"] += 60
        granted += instance._take_live_read(VIN_A, producer)
    assert 20 <= granted <= 30


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    {"platform": platform, "operation": "start", "only_start": True}
    for platform in ("teslemetry", "tessie")], indirect=True)
async def test_other_native_providers_still_use_existing_reports_only(case, monkeypatch):
    c = case
    _slow_poll_reports(c, monkeypatch)
    await worker(c).async_tick()
    assert {name for name, _ in c.calls} == {"existing"}
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "native_recovery"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    {"platform": "tesla_fleet", "operation": "start", "only_start": True}], indirect=True)
async def test_foreground_request_preempts_background_live_read(case, monkeypatch):
    from power_sync import tesla_native_recovery as native
    c = case
    _allow_live_reads(c, monkeypatch)
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 10)
    first = asyncio.Event()

    async def accepted(sample, index):
        first.set()

    c.hook["read"] = accepted
    task = asyncio.create_task(worker(c).async_tick())
    await first.wait()
    monkeypatch.setattr(native, "SAMPLE_SECONDS", 0.001)
    assert await native.async_reconcile_native_history(c.hass, c.entry, VIN_A, authorize=lambda: True)
    assert task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("report_age", [10, 3600])
@pytest.mark.parametrize("case", [
    {"platform": "tesla_fleet", "operation": "start", "only_start": True}], indirect=True)
async def test_fresh_fleet_report_reads_car_after_backoff_slot_spent_asleep(case, monkeypatch, report_age):
    """Ticket #480: the hourly attempt spent the live-read slot on a sleeping
    car, so the attempt triggered by the car's next awake report was
    cache-only and could never see two advancing Fleet reports."""
    from power_sync import tesla_ev_observation as observation
    c = case
    _slow_poll_reports(c, monkeypatch)
    _allow_live_reads(c, monkeypatch)
    reported = time.time() - report_age
    monkeypatch.setattr(observation, "get_tesla_vehicle_observation",
        lambda *_a, **_k: SimpleNamespace(source_charge_timestamp=reported))
    instance = worker(c)
    # The previous (asleep) attempt took the live slot five minutes ago.
    instance.live_reads[VIN_A] = (2, time.time() + 300)
    await instance.async_tick()
    independent = [kw for name, kw in c.calls if name == "independent"]
    if report_age > 90:
        # No fresh report: the car may be asleep, so the backoff still holds.
        assert not independent
        assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["reason"] == "native_recovery"
        return
    assert len(independent) == 2 and not any(kw["allow_paid_refresh"] for kw in independent)
    assert recovery.get_vehicle_route(c.hass, c.entry, VIN_A)["kind"] == "ha"
    assert not c.hass.services.calls
    # The awake exception is itself bounded to one read per interval.
    producer = ("tesla_fleet", "native-entry", "native-device")
    instance.live_reads[VIN_A] = (3, time.time() + 600)
    instance.awake_reads.clear()
    assert instance._take_live_read(VIN_A, producer, time.time())
    assert not instance._take_live_read(VIN_A, producer, time.time())
