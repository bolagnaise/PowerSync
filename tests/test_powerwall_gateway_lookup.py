"""Finding the gateway's LAN address through Teslemetry after pairing."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import aiohttp
import pytest

SOURCE = Path(__file__).parents[1] / "custom_components/power_sync/powerwall_local/gateway_lookup.py"
_spec = importlib.util.spec_from_file_location("ps_gateway_lookup", SOURCE)
lookup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lookup)


def _status(**interfaces):
    return {"response": {name: {"ipv4_config": {"address": address}} for name, address in interfaces.items()}}


@pytest.mark.parametrize("payload, expected", [
    (_status(wifi="192.168.1.60", eth="192.168.1.50"), ["192.168.1.50", "192.168.1.60"]),
    (_status(eth="192.168.90.2", wifi="10.0.0.8"), ["10.0.0.8"]),
    (_status(gsm="10.1.1.1"), []),
    (_status(eth="0.0.0.0", wifi="8.8.8.8"), []),
    (_status(eth="169.254.3.4", wifi="127.0.0.1"), []),
    (_status(eth=3232235826, wifi="not-an-ip"), []),
    ({"response": None}, []),
    ({"response": {"eth": None, "wifi": {"ipv4_config": []}}}, []),
    (None, []),
])
def test_only_home_network_addresses_are_offered(payload, expected):
    assert lookup.gateway_lan_addresses(payload) == expected


class _Session:
    def __init__(self, *, status=200, payload=None, error=None):
        self.status, self.payload, self.error, self.urls = status, payload, error, []

    def get(self, url, *, headers):
        assert headers == {"Authorization": "Bearer token"}
        self.urls.append(url)
        return self

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *_exc):
        return False

    async def json(self):
        return self.payload


def _find(session, reachable):
    async def probe(address):
        return address in reachable

    return asyncio.run(lookup.find_gateway_address(
        session, api_base="https://api.teslemetry.com", token="token", site_id=123, reachable=probe))


def test_the_first_address_home_assistant_can_reach_wins():
    session = _Session(payload=_status(eth="192.168.1.50", wifi="192.168.1.60"))
    assert _find(session, {"192.168.1.60"}) == "192.168.1.60"
    assert session.urls == [
        "https://api.teslemetry.com/api/1/energy_sites/123/command/networking_status"]


@pytest.mark.parametrize("session", [
    _Session(payload=_status(eth="192.168.1.50")),  # nothing answers
    _Session(status=402, payload={}),
    _Session(error=aiohttp.ClientError("down")),
    _Session(error=TimeoutError()),
])
def test_any_doubt_leaves_the_address_unset(session):
    assert _find(session, set()) is None
