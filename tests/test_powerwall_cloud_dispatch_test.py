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


class _Resp:
    def __init__(self, body, status=200):
        self.status, self._text = status, json.dumps(body)

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, bodies, posted):
        self._bodies, self._posted = bodies, posted

    def post(self, url, json, headers, timeout):
        self._posted.append((url, json))
        return _Resp(self._bodies.pop(0))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _run(bodies, readings, power_w=-2000.0):
    posted = []
    readings = list(readings)

    async def sign(envelope):
        return b"signed:" + envelope

    async def read():
        return readings.pop(0) if readings else None

    async def no_sleep(_s):
        return None

    report = asyncio.run(mod.run_cloud_dispatch_test(
        din="1232100-00-E--TG000000000000", fleet_base="https://fleet.example", fleet_token="t",
        site_id=42, sign=sign, read_battery_w=read, power_watts=power_w, duration_seconds=60,
        session_factory=lambda: _Session(bodies, posted), sleep=no_sleep))
    return report, posted


def _sent_request(posted, index):
    raw = base64.b64decode(posted[index][1]["data"]["routable_message"])
    env = pb.MessageEnvelope()
    env.ParseFromString(raw[len(b"signed:"):])
    return env.teg.dispatch_battery_power_request


def test_obeyed_dispatch_is_reported_and_control_is_handed_back():
    report, posted = _run([_accepted_body(), _accepted_body()], [300.0] + [-1900.0] * 10)
    assert report["result"] == "obeyed"
    assert posted[0][0] == "https://fleet.example/api/1/energy_sites/42/device_command"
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
    assert report["result"] in {"obeyed", "unknown"}
    assert mod.judge(-2000.0, -2100.0, [-2900.0]) == "unknown"
