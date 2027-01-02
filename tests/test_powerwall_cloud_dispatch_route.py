"""Battery dispatch through Tesla's cloud when firmware 27.2.0 refuses it locally.

Optimiser subscribers only. A local "operation 1770 not granted" refusal is
retried once through the Fleet ``device_command`` relay and later requests go
straight there. A cloud refusal (Remote Service Access off) pauses the route and
reports the refusal, so PowerSync uses Tariff as before.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import importlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
_PKG = "ps_cloud_dispatch_route"
pkg = types.ModuleType(_PKG)
pkg.__path__ = [str(ROOT)]
sys.modules.setdefault(_PKG, pkg)
local_pkg = types.ModuleType(f"{_PKG}.powerwall_local")
local_pkg.__path__ = [str(ROOT / "powerwall_local")]
sys.modules.setdefault(f"{_PKG}.powerwall_local", local_pkg)

transport_pb2 = importlib.import_module(f"{_PKG}.powerwall_local.energy_device").transport_pb2
transport_mod = importlib.import_module(f"{_PKG}.powerwall_local.transport")
cloud_mod = importlib.import_module(f"{_PKG}.powerwall_local.cloud_dispatch")
control_method = importlib.import_module(f"{_PKG}.powerwall_local.control_method")
battery_dispatch = importlib.import_module(f"{_PKG}.powerwall_local.battery_dispatch")

DIN = "DIN--1"


def async_test(function):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return wrapper


def _pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


_KEY = _pem()


def _refused_envelope() -> bytes:
    reply = transport_pb2.MessageEnvelope()
    reply.common.error_response.status.code = 7
    reply.common.error_response.status.message = "authorized client: operation 1770 not granted"
    return reply.SerializeToString()


def _accepted_envelope() -> bytes:
    reply = transport_pb2.MessageEnvelope()
    reply.teg.dispatch_battery_power_response.SetInParent()
    return reply.SerializeToString()


def _cloud_body(envelope: bytes) -> str:
    return json.dumps({"response": {"message_envelope_as_bytes": base64.b64encode(envelope).decode()}})


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _transport(*, entitled=True, cloud_replies=(), local_envelope=None):
    transport = transport_mod.TEDAPIv1rTransport("192.168.1.2", _KEY, din=DIN)
    transport.post_v1r = AsyncMock(return_value=transport_mod.TEDAPIResponse(
        True, local_envelope if local_envelope is not None else _refused_envelope()))
    sent = []
    replies = list(cloud_replies)

    async def send(signed, *, before_send=None):
        if before_send is not None:
            before_send()
        sent.append(signed)
        return replies.pop(0)

    clock = _Clock()
    # Remote Service Access already on (owner's window), unless a test says otherwise.
    relay = cloud_mod.CloudDispatchRelay(entitled=lambda: entitled, send=send, monotonic=clock,
                                         remote_service_state=lambda: (True, None))
    transport.cloud_relay = relay
    return transport, relay, sent, clock


def _refusal():
    return transport_mod._LAST_DISPATCH_REFUSAL.get()


@async_test
async def test_local_refusal_is_sent_through_the_cloud_and_later_requests_go_there():
    transport, relay, sent, _clock = _transport(
        cloud_replies=[(200, _cloud_body(_accepted_envelope()))] * 2)
    assert transport.dispatch_route == "local"

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert relay.local_refused is True
    assert len(sent) == 1
    assert transport.dispatch_route == "cloud"
    assert _refusal() is None

    assert await transport.resume_battery_operation(DIN) is True
    # Straight to the cloud: no second local attempt.
    assert transport.post_v1r.await_count == 1
    assert len(sent) == 2


@async_test
async def test_cloud_signature_carries_the_longer_expiry_and_fences_run():
    transport, _relay, sent, _clock = _transport(cloud_replies=[(200, _cloud_body(_accepted_envelope()))])
    stages, fences = [], []

    async def before_submit(expires_at):
        stages.append(expires_at)

    assert await transport.dispatch_battery_power(
        DIN, 1500, 30, before_submit=before_submit, before_write=lambda: fences.append(True)) is True
    signed = importlib.import_module(f"{_PKG}.powerwall_local.energy_device").signed_message_pb2 \
        .RoutableMessage.FromString(sent[0])
    expiry = signed.signature_data.rsa_data.expires_at
    assert stages[-1] == expiry
    import time
    assert expiry - time.time() > transport_mod._SIGNATURE_TTL_SECONDS
    assert fences  # the caller's final fence ran before the cloud send
    assert transport.dispatch_signature_ttl_seconds == cloud_mod.CLOUD_SIGNATURE_TTL_SECONDS


@async_test
async def test_cloud_refusal_means_remote_service_access_is_off():
    transport, relay, sent, clock = _transport(cloud_replies=[(200, _cloud_body(_refused_envelope()))])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert _refusal()["route"] == "cloud"
    assert _refusal()["code"] == 7
    assert relay.remote_access_refused is True
    assert relay.available() is False
    assert transport.dispatch_route == "local"
    assert transport.dispatch_signature_ttl_seconds == transport_mod._SIGNATURE_TTL_SECONDS

    # Tried again after the retry interval.
    clock.now += cloud_mod.CLOUD_REFUSED_RETRY_SECONDS + 1
    assert relay.available() is True
    assert transport.dispatch_route == "cloud"


@async_test
async def test_a_failed_relay_reports_the_local_refusal_without_blaming_remote_access():
    transport, relay, _sent, _clock = _transport(cloud_replies=[(400, '{"error":"routable_message is required"}')])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert _refusal()["code"] == 7
    assert _refusal()["route"] == "local"
    assert relay.remote_access_refused is False
    assert relay.available() is False


@async_test
async def test_a_provider_out_of_credits_falls_back_instead_of_staying_uncertain():
    transport, relay, _sent, _clock = _transport(cloud_replies=[(402, '{"error":"insufficient_credits"}')])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert _refusal()["route"] == "local"
    assert relay.available() is False


def _posted_body(monkeypatch, call):
    """The (url, JSON body) one PowerwallLocalClient cloud call posts."""
    import aiohttp

    posts = []

    class Reply:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def text(self):
            return '{"response": {}}'

        async def json(self):
            return {"response": {}}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def post(self, url, *, json, headers, timeout):
            posts.append((url, json))
            return Reply()

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    asyncio.run(call())
    assert len(posts) == 1
    return posts[0]


_WRAPPED_BASES = ("https://api.powersync.cc/api/proxy", "https://fleet-api.prd.eu.vn.cloud.tesla.com")
_TESLEMETRY = "https://api.teslemetry.com"


@pytest.mark.parametrize("base", (_TESLEMETRY, *_WRAPPED_BASES))
@pytest.mark.parametrize("command", ("dispatch", "off_grid", "bms"))
def test_each_provider_gets_the_device_command_body_it_reads(monkeypatch, base, command):
    """Teslemetry adds Tesla's ``data`` wrapper itself; Fleet and the proxy need it sent."""
    client_mod = importlib.import_module(f"{_PKG}.powerwall_local.client")
    client = client_mod.PowerwallLocalClient.__new__(client_mod.PowerwallLocalClient)
    client._din = DIN
    client._fleet_api_base, client._fleet_api_token, client._energy_site_id = base, "token", 123
    client._transport = SimpleNamespace(
        build_signed_island_mode=lambda *_a, **_k: b"signed",
        build_signed_bytes=lambda *_a, **_k: b"signed",
        check_signed_expiry=lambda _signed: None)
    calls = {
        "dispatch": lambda: client.post_cloud_routable_message(
            b"signed", fleet_base=base, fleet_token="token", site_id=123),
        "off_grid": lambda: client._send_signed_device_command(off_grid=True),
        "bms": client.fetch_device_controller_json,
    }
    url, body = _posted_body(monkeypatch, calls[command])

    assert url == f"{base}/api/1/energy_sites/123/device_command"
    fields = {"target_id": DIN, "routable_message": base64.b64encode(b"signed").decode(), "identifier_type": 1}
    if base == _TESLEMETRY:
        assert body == fields
    else:
        assert body == {"data": {**fields, "command_timeout_s": 10}}


def test_teslemetry_pairing_check_uses_its_decoded_client_list(monkeypatch):
    import aiohttp

    client_mod = importlib.import_module(f"{_PKG}.powerwall_local.client")
    client = client_mod.PowerwallLocalClient.__new__(client_mod.PowerwallLocalClient)
    client._fleet_api_base, client._fleet_api_token, client._energy_site_id = _TESLEMETRY, "token", 123
    ours = base64.b64encode(b"our-key").decode()
    urls = []

    class Reply:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def json(self):
            return {"response": {"clients": [
                {"public_key": base64.b64encode(b"other").decode(), "state": 2},
                {"public_key": ours, "state": 3}]}}

    class Session(Reply):
        def get(self, url, **_kwargs):
            urls.append(url)
            return Reply()

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    assert asyncio.run(client._verify_pairing_cloud(ours)) == 3
    assert urls == [f"{_TESLEMETRY}/api/1/energy_sites/123/command/authorized_clients"]


@async_test
async def test_an_unacknowledged_cloud_command_stays_uncertain():
    """A 5xx or empty reply may follow a command the gateway ran: no refusal is invented."""
    transport, relay, _sent, _clock = _transport(cloud_replies=[(502, "bad gateway"), (200, "{}")])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert _refusal() is None
    assert transport.dispatch_route == "cloud"  # resume still goes through the cloud
    assert await transport.resume_battery_operation(DIN) is False
    assert _refusal() is None
    assert relay.available() is True


@async_test
async def test_without_a_subscription_the_local_refusal_stands():
    transport, relay, sent, _clock = _transport(entitled=False)

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert sent == []
    assert relay.local_refused is False
    assert _refusal() == {"operation": "power", "code": 7,
                          "message": "authorized client: operation 1770 not granted"}


@async_test
async def test_a_working_local_gateway_never_uses_the_cloud():
    transport, relay, sent, _clock = _transport(local_envelope=_accepted_envelope())

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert sent == []
    assert transport.dispatch_route == "local"


def test_refusal_hold_is_ignored_while_the_cloud_route_is_available():
    clock = _Clock()
    relay = cloud_mod.CloudDispatchRelay(entitled=lambda: True, send=AsyncMock(), monotonic=clock)
    runtime = {}
    control_method.arm_local_refusal(runtime, None)
    assert control_method.local_refusal_active(runtime) is True

    runtime[cloud_mod.RUNTIME_KEY] = relay
    assert control_method.local_refusal_active(runtime) is False

    relay.note_cloud_refused(remote_access=True)
    assert control_method.local_refusal_active(runtime) is True


def test_unsubscribed_relay_keeps_the_hold():
    relay = cloud_mod.CloudDispatchRelay(entitled=lambda: False, send=AsyncMock())
    runtime = {cloud_mod.RUNTIME_KEY: relay}
    control_method.arm_local_refusal(runtime, None)
    assert control_method.local_refusal_active(runtime) is True


def test_entitlement_failure_is_not_a_subscription():
    def broken():
        raise RuntimeError("licensing unavailable")
    relay = cloud_mod.CloudDispatchRelay(entitled=broken, send=AsyncMock())
    assert relay.available() is False


def test_cloud_route_uses_longer_leases_and_renewals():
    dispatch = battery_dispatch.LocalBatteryDispatch.__new__(battery_dispatch.LocalBatteryDispatch)
    dispatch.client = SimpleNamespace(dispatch_route="local", dispatch_signature_ttl_seconds=12)
    assert dispatch._lease_seconds() == battery_dispatch.LEASE_SECONDS
    assert dispatch._renew_seconds() == battery_dispatch.RENEW_SECONDS
    assert dispatch._fixed_signature_budget() == battery_dispatch.FIXED_SIGNATURE_BUDGET_SECONDS

    dispatch.client = SimpleNamespace(dispatch_route="cloud",
                                      dispatch_signature_ttl_seconds=cloud_mod.CLOUD_SIGNATURE_TTL_SECONDS)
    assert dispatch._lease_seconds() == cloud_mod.CLOUD_LEASE_SECONDS
    # A short command near the deadline is checked on the LAN cadence so it
    # doesn't lapse.
    dispatch._accepted_lease_seconds = 30
    assert dispatch._renew_seconds() == battery_dispatch.RENEW_SECONDS
    dispatch._accepted_lease_seconds = cloud_mod.CLOUD_LEASE_SECONDS
    assert dispatch._renew_seconds() == cloud_mod.CLOUD_RENEW_SECONDS
    assert dispatch._fixed_signature_budget() == cloud_mod.CLOUD_SIGNATURE_TTL_SECONDS + 2
    assert cloud_mod.CLOUD_RENEW_SECONDS < cloud_mod.CLOUD_LEASE_SECONDS


def test_envelope_from_reply_rejects_errors_and_garbage():
    assert cloud_mod.envelope_from_reply(500, _cloud_body(b"x")) is None
    assert cloud_mod.envelope_from_reply(200, "not json") is None
    assert cloud_mod.envelope_from_reply(200, json.dumps({"response": {}})) is None
    assert cloud_mod.envelope_from_reply(200, _cloud_body(b"abc")) == b"abc"


def _attach_namespace(status, fleet=("token", "https://fleet.example", 123)):
    import ast
    tree = ast.parse((ROOT / "powerwall_local" / "views.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_attach_cloud_dispatch_relay"]
    licensing = types.ModuleType(f"{_PKG}.licensing.views")
    licensing.licensing_status = lambda hass, entry_id: dict(status)
    sys.modules[f"{_PKG}.licensing"] = types.ModuleType(f"{_PKG}.licensing")
    sys.modules[f"{_PKG}.licensing.views"] = licensing
    ns = {"__package__": f"{_PKG}.powerwall_local", "HomeAssistant": object, "ConfigEntry": object,
          "PowerwallLocalClient": object, "Any": object, "_get_fleet_api_context": lambda hass, entry: fleet,
          "PowerwallUnreachableError": RuntimeError}
    exec(compile(ast.Module(nodes, type_ignores=[]), "views.py", "exec"), ns)
    return ns["_attach_cloud_dispatch_relay"]


def test_only_a_valid_subscription_with_fleet_access_enables_the_cloud_route():
    entry = SimpleNamespace(entry_id="entry")
    for status, fleet, expected in (
        ({"would_allow": True, "can_optimize": True}, ("t", "https://f", 1), True),
        # Shadow enforcement lets everyone optimise; only a real subscription counts.
        ({"would_allow": False, "can_optimize": True}, ("t", "https://f", 1), False),
        ({"would_allow": True}, (None, "https://f", 1), False),
    ):
        attach = _attach_namespace(status, fleet)
        client = SimpleNamespace(_transport=SimpleNamespace())
        runtime = {}
        attach(object(), entry, client, runtime)
        relay = runtime[cloud_mod.RUNTIME_KEY]
        assert client._transport.cloud_relay is relay
        assert relay.available() is expected


def test_app_status_reports_the_route_and_remote_service_access():
    import ast
    tree = ast.parse((ROOT / "powerwall_local" / "views.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_cloud_dispatch_status"]
    ns = {"__package__": f"{_PKG}.powerwall_local", "Any": object}
    exec(compile(ast.Module(nodes, type_ignores=[]), "views.py", "exec"), ns)
    status = ns["_cloud_dispatch_status"]
    assert status({}) == {"battery_dispatch_route": "local", "remote_service_access_off": False}

    relay = cloud_mod.CloudDispatchRelay(entitled=lambda: True, send=AsyncMock())
    relay.local_refused = True
    runtime = {cloud_mod.RUNTIME_KEY: relay}
    assert status(runtime) == {"battery_dispatch_route": "cloud", "remote_service_access_off": False}

    relay.note_cloud_refused(remote_access=True)
    assert status(runtime) == {"battery_dispatch_route": "local", "remote_service_access_off": True}
    relay.note_cloud_accepted()
    assert status(runtime)["remote_service_access_off"] is False


# --- Remote Service Access opened and closed automatically ---------------------

def _rsa_accepted(expiry=0) -> bytes:
    reply = transport_pb2.MessageEnvelope()
    response = reply.authorization.configure_remote_service_response
    response.SetInParent()
    if expiry:
        response.expiry_time.seconds = expiry
    return reply.SerializeToString()


def _rsa_requests(transport, sent):
    """Durations of every configure_remote_service request, local and cloud."""
    signed_pb2 = importlib.import_module(f"{_PKG}.powerwall_local.energy_device").signed_message_pb2
    envelopes = [call.args[0] for call in transport.post_v1r.await_args_list]
    envelopes += [signed_pb2.RoutableMessage.FromString(raw).protobuf_message_as_bytes for raw in sent]
    out = []
    for raw in envelopes:
        env = transport_pb2.MessageEnvelope.FromString(raw)
        if env.HasField("authorization") and env.authorization.HasField("configure_remote_service_request"):
            out.append(env.authorization.configure_remote_service_request.duration_seconds)
    return out


def _routed_transport(local, cloud, *, state=None):
    """Local replies chosen per request kind; cloud replies popped in order."""
    transport, relay, sent, clock = _transport(cloud_replies=cloud)

    async def post_v1r(envelope, din, **kwargs):
        env = transport_pb2.MessageEnvelope.FromString(envelope)
        kind = "rsa" if env.HasField("authorization") else "dispatch"
        return transport_mod.TEDAPIResponse(True, local[kind])

    transport.post_v1r = AsyncMock(side_effect=post_v1r)
    relay._remote_service_state = state
    return transport, relay, sent, clock


@async_test
async def test_cloud_dispatch_opens_remote_service_access_locally_then_closes_it():
    import time
    expiry = int(time.time()) + 1800
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(expiry), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_accepted_envelope()))] * 3)

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]
    assert relay.remote_service_open_until == expiry
    # Renewals inside the window don't reopen it.
    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]

    assert await transport.resume_battery_operation(DIN) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS, 0]
    assert relay.remote_service_open_until is None


@async_test
async def test_remote_service_access_goes_through_the_cloud_when_the_lan_refuses_it():
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _refused_envelope(), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_rsa_accepted())), (200, _cloud_body(_accepted_envelope()))])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    # LAN refused, cloud accepted, then the dispatch went through the cloud.
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS] * 2
    assert len(sent) == 2
    assert relay.remote_service_opened_by_powersync is True


@async_test
async def test_an_owner_window_is_used_and_never_closed():
    import time
    owner = (True, time.time() + 7200)
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_accepted_envelope()))] * 2, state=lambda: owner)

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert await transport.resume_battery_operation(DIN) is True
    assert _rsa_requests(transport, sent) == []


@async_test
async def test_an_owner_window_about_to_expire_is_extended_by_powersync():
    import time
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_accepted_envelope()))], state=lambda: (True, time.time() + 60))

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]


@async_test
async def test_a_refused_toggle_still_tries_dispatch_and_reports_remote_access_off():
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _refused_envelope(), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_refused_envelope())), (200, _cloud_body(_refused_envelope()))])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert relay.remote_access_refused is True
    assert relay.remote_service_open_until is None
    assert _refusal()["route"] == "cloud"


@async_test
async def test_a_window_closed_in_the_tesla_app_is_reopened_next_time():
    import time
    transport, relay, sent, clock = _routed_transport(
        {"rsa": _rsa_accepted(int(time.time()) + 1800), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_refused_envelope())), (200, _cloud_body(_accepted_envelope()))])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is False
    assert relay.remote_service_open_until is None  # refusal: the window isn't open
    clock.now += cloud_mod.CLOUD_REFUSED_RETRY_SECONDS + 1
    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS] * 2


def test_remote_service_state_from_dcq():
    read = cloud_mod.remote_service_state_from_dcq
    assert read(None) is None
    assert read({"system": {}}) is None
    assert read({"system": {"supportMode": {"remoteService": {"isEnabled": False}}}}) == (False, None)
    enabled, expiry = read({"system": {"supportMode": {"remoteService": {
        "isEnabled": True, "expiryTime": "2026-12-14T12:00:00Z"}}}})
    assert enabled is True and expiry == 1797249600.0
    assert read({"system": {"supportMode": {"remoteService": {"isEnabled": True, "expiryTime": 1797249600}}}}) \
        == (True, 1797249600.0)


@async_test
async def test_a_stale_reading_of_our_closed_window_does_not_pass_as_the_owners():
    import time
    expiry = int(time.time()) + 1800
    reading = {"state": None}
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(expiry), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_accepted_envelope()))] * 3, state=lambda: reading["state"])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    reading["state"] = (True, float(expiry))  # the poll sees our window
    assert await transport.resume_battery_operation(DIN) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS, 0]
    # The next poll hasn't run: the reading still shows our (now closed) window.
    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS, 0,
                                              cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]


@async_test
async def test_a_window_the_owner_extended_during_dispatch_is_not_closed():
    import time
    expiry = int(time.time()) + 1800
    reading = {"state": None}
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(expiry), "dispatch": _refused_envelope()},
        [(200, _cloud_body(_accepted_envelope()))] * 2, state=lambda: reading["state"])

    assert await transport.dispatch_battery_power(DIN, -2000, 30) is True
    reading["state"] = (True, time.time() + 86400)  # owner extended it in the Tesla app
    assert await transport.resume_battery_operation(DIN) is True
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]
    assert relay.remote_service_opened_by_powersync is False


@async_test
async def test_prepare_opens_the_window_only_on_the_cloud_route():
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(), "dispatch": _refused_envelope()}, [])
    await transport.prepare_dispatch_route(DIN)
    assert _rsa_requests(transport, sent) == []  # still local
    relay.local_refused = True
    await transport.prepare_dispatch_route(DIN)
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]
    await transport.prepare_dispatch_route(DIN)
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]


def test_renewal_leaves_a_window_the_owner_extended():
    import time
    reading = {"state": None}
    relay = cloud_mod.CloudDispatchRelay(entitled=lambda: True, send=AsyncMock(),
                                         remote_service_state=lambda: reading["state"])
    relay.note_remote_service_opened(time.time() + 60)  # ours, nearly over
    assert relay.remote_service_needed() is True
    reading["state"] = (True, time.time() + 7200)  # owner extended it
    assert relay.remote_service_needed() is False
    assert relay.remote_service_opened_by_powersync is False


@async_test
async def test_a_window_opened_for_a_dispatch_that_never_started_is_closed():
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(), "dispatch": _refused_envelope()}, [])
    relay.local_refused = True
    await transport.prepare_dispatch_route(DIN)
    assert relay.remote_service_opened_by_powersync is True
    await transport.close_remote_service(DIN)
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS, 0]
    assert relay.remote_service_opened_by_powersync is False
    await transport.close_remote_service(DIN)  # nothing of ours left to close
    assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS, 0]


# --- First 0 W hold after a restart (ticket-276) ------------------------------

def _first_hold(monkeypatch, *, toggle_seconds, cloud):
    """A fresh controller whose first 0 W hold is refused locally.

    Opening Remote Service Access takes ``toggle_seconds`` of monotonic time.
    """
    import time as real_time
    offset = [0.0]
    monkeypatch.setattr(battery_dispatch, "time", SimpleNamespace(
        monotonic=lambda: real_time.monotonic() + offset[0], time=real_time.time))
    transport, relay, sent, _clock = _routed_transport(
        {"rsa": _rsa_accepted(), "dispatch": _refused_envelope()}, cloud)
    local = transport.post_v1r.side_effect

    async def slow_toggle(envelope, din, **kwargs):
        if transport_pb2.MessageEnvelope.FromString(envelope).HasField("authorization"):
            offset[0] += toggle_seconds
        return await local(envelope, din, **kwargs)

    transport.post_v1r = AsyncMock(side_effect=slow_toggle)

    class Client:
        snapshots = 0
        dispatch_route = property(lambda self: transport.dispatch_route)
        dispatch_signature_ttl_seconds = property(lambda self: transport.dispatch_signature_ttl_seconds)
        last_dispatch_refusal = property(lambda self: _refusal())

        async def get_snapshot(self):
            self.snapshots += 1
            return SimpleNamespace(
                soc=100, backup_reserve_percent=20, battery_w=0, grid_w=1000,
                load_w=1000, solar_w=0,
                grid_status="SystemGridConnected", raw={})

        async def prepare_dispatch_route(self):
            await transport.prepare_dispatch_route(DIN)

        async def close_remote_service(self):
            await transport.close_remote_service(DIN)

        async def dispatch_battery_power(self, watts, seconds, **kwargs):
            return await transport.dispatch_battery_power(DIN, watts, seconds, **kwargs)

        async def resume_battery_operation(self, **kwargs):
            raise AssertionError("the hold was released")

    client = Client()
    config = {"optimization_max_charge_w": 5000, "optimization_max_discharge_w": 5000,
              "optimization_max_grid_import_w": 15000, "optimization_max_grid_export_w": 5000}
    controller = battery_dispatch.LocalBatteryDispatch(
        client, lambda: config, lambda _mode: True, AsyncMock(), AsyncMock())
    return controller, client, transport, relay, sent


def _local_dispatches(transport):
    return sum(transport_pb2.MessageEnvelope.FromString(call.args[0]).HasField("teg")
               for call in transport.post_v1r.await_args_list)


@pytest.mark.parametrize("toggle_seconds, snapshots", [(0.5, 1), (6, 2)])
def test_first_hold_refused_locally_goes_through_the_cloud_in_the_same_attempt(
        monkeypatch, toggle_seconds, snapshots):
    async def run():
        controller, client, transport, relay, sent = _first_hold(
            monkeypatch, toggle_seconds=toggle_seconds,
            cloud=[(200, _cloud_body(_accepted_envelope()))])
        result = await controller.start("charge", 0, 600, target_basis="battery_output")
        controller._task.cancel()
        assert result["success"] is True and result["battery_power_w"] == 0
        assert relay.local_refused is True
        assert _local_dispatches(transport) == 1
        assert len(sent) == 1  # one cloud command, never an expired one
        assert client.snapshots == snapshots
        assert _rsa_requests(transport, sent) == [cloud_mod.REMOTE_SERVICE_WINDOW_SECONDS]
    asyncio.run(run())


def test_a_stale_sample_on_the_cloud_route_is_not_retried_again(monkeypatch):
    async def run():
        controller, client, _transport_, relay, sent = _first_hold(
            monkeypatch, toggle_seconds=6, cloud=[])
        relay.local_refused = True  # not the first command any more

        async def expired(*_args, **_kwargs):
            raise battery_dispatch.ControlTelemetryExpired("aged out")
        client.dispatch_battery_power = expired
        controller._release = AsyncMock()
        with pytest.raises(battery_dispatch.DispatchCommandFailed):
            await controller.start("charge", 0, 600, target_basis="battery_output")
        assert client.snapshots == 1 and sent == []
    asyncio.run(run())
