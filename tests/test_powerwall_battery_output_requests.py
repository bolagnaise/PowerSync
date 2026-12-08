"""Fixed-output request lifecycle never aliases Force or replays power."""
from copy import deepcopy
import asyncio

import pytest
from conftest import load_power_sync_submodule

m = load_power_sync_submodule("powerwall_local.battery_output", "output_requests_test")


def fixture():
    stored, calls = {}, []
    current = {"active": False, "any_active": False, "release_pending": False}
    policy = {"revision": "a" * 64, "allowed": True, "save_fail": False, "start_fail": False, "stop_fail": False}
    now = [1000]

    async def load():
        return deepcopy(stored)

    async def save(value):
        nonlocal stored
        if policy["save_fail"]:
            raise RuntimeError("storage")
        stored = deepcopy(value)

    async def start(operation, context):
        assert stored["operation"]["phase"] == "prepared"
        assert operation["expires_at"] == 1030
        calls.append(("start", deepcopy(operation)))
        if policy["start_fail"]:
            current["release_pending"] = True
            raise RuntimeError("unknown")
        current.update(active=True, any_active=True, operation_id=operation["operation_id"], commanded_w=operation["power_w"])
        policy["revision"] = "b" * 64
        return {"success": True}

    async def stop(operation, context):
        calls.append(("stop", operation["operation_id"]))
        if policy["stop_fail"]:
            current.update(active=False, release_pending=True)
            raise RuntimeError("resume unconfirmed")
        current.update(active=False, any_active=False, release_pending=False)
        policy["revision"] = "c" * 64

    def controller():
        return m.BatteryOutputControl(load=load, save=save, revision=lambda: policy["revision"],
            status=lambda: dict(current), start=start, stop=stop, allowed=lambda: policy["allowed"], clock=lambda: now[0])

    request = {"power_w": 1800, "duration_seconds": 30, "request_id": "output-one", "expected_control_revision": policy["revision"]}
    return controller, request, current, policy, calls, load, now


@pytest.mark.asyncio
async def test_saved_intent_exact_deadline_and_duplicate_do_not_extend_or_resubmit():
    factory, request, current, policy, calls, load, now = fixture()
    c = factory()
    result = await c.dispatch(request)
    assert result["operation"]["commanded_w"] == 1800
    assert result["operation"]["tracking"] == "unknown"
    now[0] += 20
    replay = await c.dispatch(request)
    assert replay["replayed"] and replay["operation"]["expires_at"] == 1030
    assert len(calls) == 1
    # Reconstructing the request layer reads receipts and never starts power.
    restarted = factory()
    assert (await restarted.read())["operation"]["operation_id"] == result["operation"]["operation_id"]
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [
    ({"power_w": 1900}, "request_id_conflict"),
    ({"duration_seconds": 60}, "request_id_conflict"),
])
async def test_same_identity_cannot_change_payload(change, expected):
    factory, request, *rest = fixture()
    c = factory()
    await c.dispatch(request)
    with pytest.raises(m.BatteryOutputError, match=expected.replace("_", " ")):
        await c.dispatch({**request, **change})


@pytest.mark.asyncio
async def test_unavailable_conflicting_or_recovery_requests_do_not_call_hardware():
    factory, request, current, policy, calls, *_ = fixture()
    c = factory()
    for update, policy_update in [
        ({}, {"allowed": False}),
        ({"any_active": True}, {"allowed": True}),
        ({"release_pending": True}, {}),
    ]:
        current.update(update); policy.update(policy_update)
        with pytest.raises(m.BatteryOutputError):
            await c.dispatch(request)
    assert calls == []


@pytest.mark.asyncio
async def test_storage_failure_prevents_submission_and_unknown_start_remains_fenced():
    factory, request, current, policy, calls, load, _ = fixture()
    policy["save_fail"] = True
    with pytest.raises(RuntimeError, match="storage"):
        await factory().dispatch(request)
    assert calls == []
    policy.update(save_fail=False, start_fail=True)
    with pytest.raises(RuntimeError, match="unknown"):
        await factory().dispatch(request)
    assert (await load())["operation"]["phase"] == "recovery_required"
    replay = await factory().dispatch(request)
    assert replay["replayed"] and not replay["success"]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_stop_is_owned_idempotent_and_cannot_stop_successor():
    factory, request, current, policy, calls, *_ = fixture()
    c = factory()
    result = await c.dispatch(request)
    stop = {"operation_id": result["operation"]["operation_id"], "request_id": "stop-one", "expected_control_revision": policy["revision"]}
    current["operation_id"] = "successor"
    with pytest.raises(m.BatteryOutputError, match="ownership changed"):
        await c.end(stop)
    assert len(calls) == 1
    current["operation_id"] = stop["operation_id"]
    assert (await c.end(stop))["success"]
    assert (await c.end(stop))["replayed"]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_unconfirmed_stop_retains_recovery_state():
    factory, request, current, policy, calls, load, _ = fixture()
    c = factory()
    result = await c.dispatch(request)
    policy["stop_fail"] = True
    with pytest.raises(RuntimeError, match="resume unconfirmed"):
        await c.end({"operation_id": result["operation"]["operation_id"], "request_id": "stop", "expected_control_revision": policy["revision"]})
    assert (await load())["operation"]["phase"] == "recovery_required"
    assert (await c.read())["operation"]["phase"] == "recovery_required"


@pytest.mark.asyncio
async def test_concurrent_duplicate_is_one_submission():
    factory, request, current, policy, calls, *_ = fixture()
    c = factory()
    results = await asyncio.gather(c.dispatch(request), c.dispatch(request))
    assert len(calls) == 1 and sum(bool(r.get("replayed")) for r in results) == 1


@pytest.mark.asyncio
async def test_superseded_history_is_bounded_and_does_not_block_after_33_takeovers():
    factory, request, current, policy, calls, load, _ = fixture()
    c = factory()
    for i in range(35):
        if i:
            current.update(operation_id="legacy-successor", active=True, any_active=True)
        await c.dispatch({**request, "request_id": f"request-{i}", "takeover": True,
                          "expected_control_revision": policy["revision"]})
    assert len(calls) == 35
    assert len((await load())["requests"]) <= 32
    assert sum(r["phase"] == "active" for r in (await load())["requests"].values()) == 1


@pytest.mark.asyncio
async def test_policy_revision_change_does_not_prevent_an_owned_stop():
    factory, request, current, policy, calls, *_ = fixture()
    c = factory()
    result = await c.dispatch(request)
    old_revision = policy["revision"]
    policy["revision"] = "d" * 64
    result = await c.end({"operation_id": result["operation"]["operation_id"], "request_id": "stop-after-policy", "expected_control_revision": old_revision})
    assert result["success"] and not result["operation"]["active"]


@pytest.mark.parametrize("field,value", [
    ("power_w", True), ("power_w", "1800"), ("power_w", 1.8),
    ("power_w", -10001), ("duration_seconds", False), ("duration_seconds", 1.5),
    ("duration_seconds", 86401), ("takeover", "yes"), ("request_id", ""),
])
def test_strict_contract_rejects_lossy_values(field, value):
    _, request, *_ = fixture()
    with pytest.raises(m.BatteryOutputError):
        m.validate_output_request({**request, field: value})


@pytest.mark.parametrize("power,mode", [(1800, "maximum"), (-1800, "up_to"), (0, "up_to"), (1800, None)])
def test_output_mode_accepts_only_positive_up_to_or_fixed(power, mode):
    _, request, *_ = fixture()
    with pytest.raises(m.BatteryOutputError, match="output mode"):
        m.validate_output_request({**request, "power_w": power, "output_mode": mode})


@pytest.mark.asyncio
async def test_up_to_request_is_journaled_and_capability_is_advertised():
    controller, request, *_rest = fixture()
    calls = _rest[2]
    c = controller()
    assert (await c.read())["capabilities"]["battery_output"]["up_to_supported"] is True
    assert m.validate_output_request({**request, "output_mode": "fixed"})["output_mode"] == "fixed"
    result = await c.dispatch({**request, "output_mode": "up_to", "target_soc": 40})
    assert result["operation"]["output_mode"] == "up_to"
    assert calls[0][1]["output_mode"] == "up_to" and calls[0][1]["power_w"] == 1800
    # Absent mode keeps legacy fixed requests byte-identical.
    assert "output_mode" not in m.validate_output_request(request)


# Ticket-172: Home Assistant scripts start and stop a target without reading the status API first.
@pytest.mark.asyncio
async def test_service_dispatch_fills_request_id_and_current_revision():
    controller, request, current, policy, calls, load, now = fixture()
    c = controller()
    result = await c.dispatch_from_service({"power_w": 2500, "duration_seconds": 30, "output_mode": "up_to"})
    assert result["success"] and calls[0][1]["output_mode"] == "up_to"
    assert calls[0][1]["request_id"].startswith("svc:")
    # A second script call is a new request: it needs takeover like any other.
    with pytest.raises(m.BatteryOutputError, match="takeover"):
        await c.dispatch_from_service({"power_w": 1800, "duration_seconds": 30})
    assert len(calls) == 1
    # An explicit stale revision is still refused.
    with pytest.raises(m.BatteryOutputError, match="control revision conflict"):
        await c.dispatch_from_service({"power_w": 1800, "duration_seconds": 30, "takeover": True,
                                       "expected_control_revision": "f" * 64})


@pytest.mark.asyncio
async def test_service_stop_without_operation_id_stops_the_active_target():
    controller, request, current, policy, calls, load, now = fixture()
    c = controller()
    with pytest.raises(m.BatteryOutputError, match="no active battery target"):
        await c.end_from_service({})
    started = await c.dispatch_from_service({"power_w": 1800, "duration_seconds": 30})
    result = await c.end_from_service({})
    assert result["success"] and calls[-1] == ("stop", started["operation"]["operation_id"])
    with pytest.raises(m.BatteryOutputError, match="no active battery target"):
        await c.end_from_service({})


def _queued_controller():
    stored, starts, now = {}, [], [1000]
    current = {"active": False, "any_active": False, "release_pending": False}

    async def load():
        return deepcopy(stored)

    async def save(value):
        stored.clear(); stored.update(deepcopy(value))

    async def start(operation, context):
        starts.append(deepcopy(operation))
        current.update(active=True, any_active=True, operation_id=operation["operation_id"])
        return {"success": True}

    async def stop(operation, context):
        current.update(active=False, any_active=False)

    c = m.BatteryOutputControl(load=load, save=save, revision=lambda: "a" * 64, status=lambda: dict(current),
                               start=start, stop=stop, allowed=lambda: True, clock=lambda: now[0])
    request = {"power_w": 1000, "duration_seconds": 16, "target_soc": 41, "takeover": False,
               "request_id": "queued-one", "expected_control_revision": "a" * 64}
    return c, request, starts, now, load


@pytest.mark.asyncio
async def test_time_queued_behind_the_lock_is_spent_from_the_requested_window():
    # Reported reproducer: the request waits 12 s for the fixed-output lock.
    c, request, starts, now, _ = _queued_controller()
    await c.lock.acquire()
    task = asyncio.create_task(c.dispatch(request))
    await asyncio.sleep(0)
    assert starts == []  # Queued; nothing has been sent.
    now[0] += 12
    c.lock.release()
    result = await task
    assert starts[0]["received_at"] == 1000 and starts[0]["started_at"] == 1012
    # The deadline stays where the caller put it, 16 s after submission.
    assert starts[0]["expires_at"] == 1016
    assert result["operation"]["expires_at"] == 1016


@pytest.mark.asyncio
async def test_request_whose_window_elapses_in_the_queue_is_refused_and_replays_refused():
    c, request, starts, now, load = _queued_controller()
    await c.lock.acquire()
    task = asyncio.create_task(c.dispatch(request))
    await asyncio.sleep(0)
    now[0] += 16
    c.lock.release()
    with pytest.raises(m.BatteryOutputError, match="expired while queued"):
        await task
    assert starts == []
    saved = await load()
    assert saved["requests"]["queued-one"]["phase"] == "rejected"
    assert saved["operation"] is None
    replay = await c.dispatch(request)
    assert replay["replayed"] and not replay["success"]
    assert starts == []
