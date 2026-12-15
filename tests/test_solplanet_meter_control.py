"""Tests for durable Solplanet meter-setting ownership."""

import asyncio
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

_PATH = Path(__file__).resolve().parents[1] / "custom_components/power_sync/inverters/solplanet_meter_control.py"
_SPEC = importlib.util.spec_from_file_location("_solplanet_meter_tests", _PATH)
meter = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = meter
_SPEC.loader.exec_module(meter)

BASELINE = {
    "regulate": 10, "ctrlType": 1, "failSafe": 1, "usageType": 0,
    "lostTime": 60, "lostCurrMax": 12, "maxOutCurr": 16,
    "maxInCurr": 20, "currDiff": 2,
}
REAL_METER_SAMPLE = {
    "regulate": 10, "ctrlType": 1, "lostTime": 30, "abs": 0,
    "target": 5100, "targetPer": 0, "lostPowerMax": 5000,
    "lostCurrMax": 5, "maxInCurr": 62, "maxOutCurr": 63,
    "currDiff": 1, "powerDiff": 0, "limitType": 0,
    "failSafe": 1, "usageType": 0, "g100State": 1,
    "slop": 0, "ac_in_en": 0, "ac_in_p": 10000,
}


class Store:
    def __init__(self):
        self.data = None

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data):
        self.data = deepcopy(data)


class Client:
    def __init__(self):
        self.current = deepcopy(BASELINE)
        self.requests = []
        self.failure_after_write = False

    async def post(self, endpoint, data):
        self.requests.append((endpoint, deepcopy(data)))
        if data["cmd"] == "get_meter_req":
            return {"status": 200, "payload": deepcopy(self.current)}
        self.current = deepcopy(data["payload"])
        if self.failure_after_write:
            self.failure_after_write = False
            raise OSError("connection lost after write")
        return {"status": 200}


def build(store=None, client=None, identity="meter"):
    store = store or Store()
    client = client or Client()
    runtime = SimpleNamespace(coordinator_lock=asyncio.Lock())
    coordinator = SimpleNamespace(runtime=runtime, api=SimpleNamespace(client=client))
    backend = meter.SolplanetGatewayMeterBackend(coordinator, lambda: None)
    owner = meter.SolplanetMeterOwnership(store, backend, owner_entry_id="ps",
                                          upstream_entry_id="solplanet", meter_serial=identity)
    return owner, store, client


async def allow():
    pass


@pytest.mark.asyncio
async def test_curtail_and_restore_complete_original_settings():
    owner, store, client = build()
    await owner.curtail(allow)
    assert store.data["phase"] == "active"
    assert client.current["target"] == 0
    assert client.current["lostPowerMax"] == 0
    assert client.current["lostCurrMax"] == 12
    assert await owner.restore()
    assert client.current == BASELINE
    assert store.data == {}


@pytest.mark.asyncio
async def test_real_meter_payload_is_preserved_and_restored():
    owner, store, client = build()
    client.current = deepcopy(REAL_METER_SAMPLE)
    await owner.curtail(allow)
    assert client.current == {
        **REAL_METER_SAMPLE, "ctrlType": 0, "target": 0,
        "lostPowerMax": 0,
    }
    assert await owner.restore()
    assert client.current == REAL_METER_SAMPLE
    assert store.data == {}


@pytest.mark.asyncio
async def test_unconfirmed_journal_save_prevents_meter_write():
    owner, store, client = build()
    volatile = Store()
    owner._store = meter.VerifiedStore(volatile, lambda: store)
    with pytest.raises(ValueError, match="journal save was not confirmed"):
        await owner.curtail(allow)
    assert all(item[1]["cmd"] != "set_meter_req" for item in client.requests)


@pytest.mark.asyncio
async def test_guarded_journal_blocks_missing_after_initialization():
    journal, marker = Store(), Store()
    guarded = meter.GuardedJournal("test-missing", journal, marker)
    assert await guarded.async_load() == {}
    assert marker.data == {"initialized": True}
    await guarded.async_save({"phase": "active"})
    journal.data = None
    with pytest.raises(ValueError, match="missing or corrupt"):
        await guarded.async_load()


@pytest.mark.asyncio
async def test_guarded_journal_recovers_initialization_interruption():
    journal, marker = Store(), Store()
    journal.data = {"phase": "applying"}
    guarded = meter.GuardedJournal("test-marker", journal, marker)
    assert await guarded.async_load() == {"phase": "applying"}
    assert marker.data == {"initialized": True}


@pytest.mark.asyncio
async def test_cancelled_journal_save_is_drained_before_return():
    started = asyncio.Event()
    release = asyncio.Event()
    persistent = Store()

    class SlowStore:
        async def async_save(self, data):
            started.set()
            await release.wait()
            await persistent.async_save(data)

    verified = meter.VerifiedStore(SlowStore(), lambda: persistent)
    task = asyncio.create_task(verified.async_save({"phase": "applying"}))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert persistent.data == {"phase": "applying"}


@pytest.mark.asyncio
async def test_restore_clears_active_journal_if_original_settings_already_returned():
    owner, store, client = build()
    await owner.curtail(allow)
    client.current = deepcopy(BASELINE)
    assert await owner.restore()
    assert store.data == {}


@pytest.mark.asyncio
async def test_restart_recovers_write_succeeded_before_connection_failure():
    owner, store, client = build()
    client.failure_after_write = True
    with pytest.raises(OSError):
        await owner.curtail(allow)
    assert store.data["phase"] == "applying"
    restarted, _, _ = build(store, client)
    assert await restarted.restore()
    assert client.current == BASELINE


@pytest.mark.asyncio
async def test_unrelated_live_meter_changes_are_preserved_during_restore():
    owner, store, client = build()
    await owner.curtail(allow)
    client.current.update(g100State=0, slop=12, maxOutCurr=18)

    assert await owner.restore()
    assert client.current == {
        **BASELINE, "g100State": 0, "slop": 12, "maxOutCurr": 18,
    }
    assert store.data == {}


@pytest.mark.asyncio
async def test_firmware_normalization_of_zero_export_auxiliaries_is_recoverable():
    owner, store, client = build()
    await owner.curtail(allow)
    client.current.update(abs=1, powerDiff=9, lostTime=60, lostPowerMax=7)

    assert await owner.restore()
    assert client.current == BASELINE
    assert store.data == {}


@pytest.mark.asyncio
async def test_reapply_after_meter_reset_keeps_live_unrelated_fields():
    owner, store, client = build()
    await owner.curtail(allow)
    client.current = {**BASELINE, "slop": 12}

    await owner.curtail(allow)
    assert client.current == {**meter.zero_export_config(BASELINE), "slop": 12}
    assert store.data["baseline"] == {**BASELINE, "slop": 12}

    assert await owner.restore()
    assert client.current == {**BASELINE, "slop": 12}
    assert store.data == {}


@pytest.mark.asyncio
async def test_zero_target_baseline_auxiliaries_are_restored():
    zero_baseline = {
        "regulate": 10, "ctrlType": 0, "abs": 0, "limitType": 0, "target": 0,
        "powerDiff": 20, "lostTime": 90, "lostPowerMax": 1000, "slop": 3,
    }
    owner, store, client = build()
    client.current = dict(zero_baseline)

    await owner.curtail(allow)
    assert client.current["lostTime"] == 30
    await owner.curtail(allow)
    assert store.data["baseline"] == zero_baseline

    assert await owner.restore()
    assert client.current == zero_baseline
    assert store.data == {}


@pytest.mark.asyncio
async def test_external_change_blocks_restore_and_keeps_journal():
    owner, store, client = build()
    await owner.curtail(allow)
    client.current["target"] = 100
    with pytest.raises(ValueError, match="changed externally"):
        await owner.restore()
    assert store.data["phase"] == "active"
    assert client.current["target"] == 100


@pytest.mark.asyncio
async def test_different_selected_meter_cannot_claim_journal():
    owner, store, client = build()
    await owner.curtail(allow)
    other, _, _ = build(store, client, "different")
    with pytest.raises(ValueError, match="does not match"):
        await other.restore()
    assert store.data["meter"] == "meter"


@pytest.mark.asyncio
async def test_authorization_and_compare_failure_do_not_write():
    owner, store, client = build()

    async def external_change():
        client.current["currDiff"] = 3

    with pytest.raises(ValueError, match="during authorization"):
        await owner.curtail(external_change)
    assert all(item[1]["cmd"] != "set_meter_req" for item in client.requests)
    assert store.data["phase"] == "applying"


@pytest.mark.asyncio
async def test_authorization_is_rechecked_immediately_before_write():
    owner, store, client = build()
    checks = 0

    async def revoke_after_read():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise ValueError("permission revoked")

    with pytest.raises(ValueError, match="permission revoked"):
        await owner.curtail(revoke_after_read)
    assert checks == 2
    assert all(item[1]["cmd"] != "set_meter_req" for item in client.requests)
    assert store.data["phase"] == "applying"


@pytest.mark.asyncio
async def test_restore_authorization_is_rechecked_before_write():
    owner, store, client = build()
    await owner.curtail(allow)
    requests_before_restore = len(client.requests)
    checks = 0

    async def revoke():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise ValueError("price changed")

    with pytest.raises(ValueError, match="price changed"):
        await owner.restore(authorize=revoke)
    assert store.data["phase"] == "restoring"
    assert all(
        item[1]["cmd"] != "set_meter_req"
        for item in client.requests[requests_before_restore:]
    )
    assert await owner.restore()
    assert client.current == BASELINE


@pytest.mark.parametrize("config", [
    {}, {"regulate": 10, "ctrlType": 1},
    {**BASELINE, "lostCurrMax": 17},
    {**BASELINE, "lostTime": "60"},
    {**BASELINE, "regulate": 99},
    {key: value for key, value in BASELINE.items() if key != "failSafe"},
    {key: value for key, value in BASELINE.items() if key != "usageType"},
])
def test_unrestorable_meter_settings_are_rejected(config):
    with pytest.raises(ValueError):
        meter.validate_meter_config(config)


def test_select_only_listed_main_meter():
    runtime = SimpleNamespace(
        data={"meter": {"main": {"app_info": {}}, "sub": {"is_submeter": True}}},
        app_main_meter_id="main",
        is_listed=lambda kind, serial: kind == "meter" and serial in {"main", "sub"},
    )
    assert meter.select_solplanet_main_meter(runtime) == "main"
    with pytest.raises(ValueError, match="unavailable"):
        meter.select_solplanet_main_meter(runtime, "sub")
    runtime.app_main_meter_id = None
    with pytest.raises(ValueError, match="exactly one"):
        meter.select_solplanet_main_meter(runtime)


def test_multiple_legacy_meters_require_selection():
    runtime = SimpleNamespace(
        data={"meter": {"a": {}, "b": {}}},
        app_main_meter_id=None,
        is_listed=lambda kind, serial: True,
    )
    with pytest.raises(ValueError, match="exactly one"):
        meter.select_solplanet_main_meter(runtime)
    assert meter.select_solplanet_main_meter(runtime, "a") == "a"
