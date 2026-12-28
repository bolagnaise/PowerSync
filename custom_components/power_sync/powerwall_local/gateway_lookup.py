"""Find the Powerwall gateway's LAN address through Teslemetry.

Teslemetry reads the gateway's network status without any extra pairing. After
a successful pairing with no gateway address set, PowerSync uses it to fill the
address in, so the owner does not have to look it up in their router. Best
effort: any doubt leaves the address unset, as before.
"""

from __future__ import annotations

import asyncio
import logging
from ipaddress import IPv4Address, IPv4Network
from typing import Any, Awaitable, Callable

import aiohttp

_LOGGER = logging.getLogger(__name__)

# The Powerwall's own hotspot and inter-unit network. Tesla sometimes reports
# it on ``eth`` although nothing on the home LAN can reach it.
_POWERWALL_INTERNAL = IPv4Network("192.168.90.0/24")
_LOOKUP_TIMEOUT_SECONDS = 15
_PROBE_TIMEOUT_SECONDS = 3


def gateway_lan_addresses(payload: Any) -> list[str]:
    """Usable LAN addresses from a ``networking_status`` reply, wired first."""
    body = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        return []
    found: list[str] = []
    for name in ("eth", "wifi"):  # never gsm: cellular is not the home LAN
        interface = body.get(name)
        ipv4 = interface.get("ipv4_config") if isinstance(interface, dict) else None
        raw = ipv4.get("address") if isinstance(ipv4, dict) else None
        if not isinstance(raw, str):
            continue
        try:
            address = IPv4Address(raw)
        except ValueError:
            continue
        if (address.is_private and not address.is_loopback and not address.is_unspecified
                and not address.is_link_local and address not in _POWERWALL_INTERNAL
                and str(address) not in found):
            found.append(str(address))
    return found


async def _answers_https(address: str) -> bool:
    """True when Home Assistant can open the gateway's HTTPS port."""
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT_SECONDS):
            _reader, writer = await asyncio.open_connection(address, 443)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


async def find_gateway_address(
    session: Any, *, api_base: str, token: str, site_id: int,
    reachable: Callable[[str], Awaitable[bool]] = _answers_https,
) -> str | None:
    """The gateway's LAN address, if Teslemetry knows one this host can reach."""
    url = f"{api_base}/api/1/energy_sites/{site_id}/command/networking_status"
    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
            async with session.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Gateway address lookup failed: HTTP %s", resp.status)
                    return None
                payload = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("Gateway address lookup failed: %s", err)
        return None
    for address in gateway_lan_addresses(payload):
        if await reachable(address):
            return address
    return None
