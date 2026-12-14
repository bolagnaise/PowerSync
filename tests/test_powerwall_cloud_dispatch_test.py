"""Cloud-relayed battery dispatch diagnostic (firmware 27.2.0 investigation)."""
from __future__ import annotations

import asyncio
import base64
import json

from conftest import load_power_sync_submodule

mod = load_power_sync_submodule("powerwall_local.cloud_dispatch_test")
pb = mod.transport_pb2


def _accepted_body():
    env = pb.MessageEnvelope()
    env.teg.dispatch_battery_power_response.SetInParent()
    return {"response": {"message_envelope_as_bytes": base64.b64encode(env.SerializeToString()).decode()}}


def _refused_body():
    env = pb.MessageEnvelope()
    env.common.error_response.status.code = 7
    env.common.error_response.status.message = "operation 1770 not granted"
    return {"response": {"message_envelope_as_bytes": base64.b64encode(env.SerializeToString()).decode()}}


def _run(bodies, readings, power_w=-2000.0, read_cost=0.0):
    posted = []
    readings = list(readings)
    clock = [0.0]

    async def sign(envelope):
        return b"signed:" + envelope

    async def send(signed):
        posted.append(signed)
        return 200, json.dumps(bodies.pop(0))

    async def read():
        clock[0] += read_cost
        return readings.pop(0) if readings else None

    async def fake_sleep(seconds):
        clock[0] += seconds

    report = asyncio.run(mod.run_cloud_dispatch_test(
        din="1232100-00-E--TG000000000000", sign=sign, send=send, read_battery_w=read,
        power_watts=power_w, duration_seconds=60, sleep=fake_sleep, monotonic=lambda: clock[0]))
    return report, posted


def _sent_request(posted, index):
    raw = posted[index]
    env = pb.MessageEnvelope()
    env.ParseFromString(raw[len(b"signed:"):])
    return env.teg.dispatch_battery_power_request


def test_obeyed_dispatch_is_reported_and_control_is_handed_back():
    report, posted = _run([_accepted_body(), _accepted_body()], [300.0] + [-1900.0] * 10)
    assert report["result"] == "obeyed"
    first = _sent_request(posted, 0)
    assert first.real_power.power_watts == -2000.0 and first.real_power.duration_seconds == 60
    assert _sent_request(posted, 1).HasField("resume_device_mode")
    assert report["resume"]["accepted"] is True


def test_accepted_but_ignored_dispatch_is_not_obeyed():
    report, _ = _run([_accepted_body(), _accepted_body()], [300.0] + [350.0] * 10)
    assert report["result"] == "not_obeyed"


def test_gateway_refusal_is_reported_and_still_resumes():
    report, posted = _run([_refused_body(), _refused_body()], [300.0])
    assert report["result"] == "refused"
    assert report["dispatch"]["gateway_error"] == "operation 1770 not granted"
    assert len(posted) == 2 and _sent_request(posted, 1).HasField("resume_device_mode")


def test_baseline_already_at_target_is_unknown():
    report, _ = _run([_accepted_body(), _accepted_body()], [-2100.0] + [-2000.0] * 10)
    assert report["result"] == "unknown"
    assert mod.judge(-2000.0, -2100.0, [-2000.0]) == "unknown"


def test_slow_reads_never_sample_after_the_request_expires():
    report, _ = _run([_accepted_body(), _accepted_body()], [300.0] + [-1900.0] * 20, read_cost=10.0)
    # Baseline read takes 10 s, settle 15 s, then each sample 10 s + 5 s sleep;
    # sampling must stop before submission + 55 s.
    assert 1 <= len(report["battery_w_during"]) <= 2
    assert report["result"] == "obeyed"


def test_cancellation_still_sends_resume():
    posted = []

    async def sign(envelope):
        return envelope

    async def send(signed):
        posted.append(signed)
        return 200, json.dumps(_accepted_body())

    async def read():
        return 0.0

    async def scenario():
        task = asyncio.create_task(mod.run_cloud_dispatch_test(
            din="1232100-00-E--TG000000000000", sign=sign, send=send, read_battery_w=read,
            power_watts=-2000.0, duration_seconds=60))
        for _ in range(20):
            await asyncio.sleep(0)
            if posted:
                break
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert len(posted) == 2
    resume = pb.MessageEnvelope()
    resume.ParseFromString(posted[1])
    assert resume.teg.dispatch_battery_power_request.HasField("resume_device_mode")


def test_inconclusive_reply_is_unknown_not_refused():
    report, posted = _run([{"response": {}}, _accepted_body()], [300.0] + [-1900.0] * 10)
    assert report["result"] == "unknown"
    assert report["measured"] == "obeyed"
    assert _sent_request(posted, 1).HasField("resume_device_mode")


def test_default_envelope_leaves_delivery_channel_unset():
    _report, posted = _run([_accepted_body(), _accepted_body()], [300.0] + [-1900.0] * 10)
    env = pb.MessageEnvelope()
    env.ParseFromString(posted[0][len(b"signed:"):])
    assert not env.delivery_channel
    hermes = pb.MessageEnvelope()
    hermes.ParseFromString(mod.build_dispatch_envelope("D", -1.0, 30, hermes_channel=True))
    assert hermes.delivery_channel == pb.DELIVERY_CHANNEL_HERMES_COMMAND
