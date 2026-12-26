"""Tesla capabilities come from site_info before any GET probe (Discord #480)."""
from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import load_source_node

ROOT = Path(__file__).parents[1] / "custom_components/power_sync"
RESERVE = "off_grid_vehicle_charging_reserve"


def probe(site_info, status=404):
    """Run the real probe; every GET answers ``status``."""
    nodes = [
        load_source_node(ROOT / "coordinator.py", name, parent="TeslaEnergyCoordinator")
        for name in ("_site_info_capabilities", "_async_probe_tesla_capabilities")
    ]
    cls = ast.ClassDef(name="Probe", bases=[], keywords=[], body=nodes, decorator_list=[])
    if "type_params" in ast.ClassDef._fields:
        cls.type_params = []
    namespace = {
        "Any": Any, "DOMAIN": "power_sync", "_LOGGER": logging.getLogger(__name__),
        "SensitiveDataFilter": NS(obfuscate=lambda value: value),
    }
    module = ast.fix_missing_locations(ast.Module([cls], type_ignores=[]))
    exec(compile(module, "capability-probe", "exec"), namespace)
    obj = namespace["Probe"]()
    obj.site_id, obj._entry_id, obj._site_country = "site", "entry", "AU"
    obj.hass, obj.tesla_capabilities, obj._vpp_programs_cache = NS(data={}), {}, None
    obj._cleanup_unsupported_tesla_entities = lambda: None
    calls = []

    async def api_call(method, path, **_kwargs):
        calls.append(path.rsplit("/", 1)[-1])
        return status, None

    obj._tesla_api_call = api_call
    asyncio.run(obj._async_probe_tesla_capabilities(site_info))
    assert obj.hass.data["power_sync"]["entry"]["tesla_capabilities"] == obj.tesla_capabilities
    return obj.tesla_capabilities, calls


def test_supported_site_is_not_hidden_by_a_404_on_a_post_only_endpoint():
    caps, calls = probe({"components": {
        "storm_mode_capable": True, f"{RESERVE}_supported": True}})
    assert caps == {"storm_mode": True, RESERVE: True, "vpp_programs": False}
    assert calls == ["programs"]


@pytest.mark.parametrize("site_info", [
    {f"{RESERVE}_percent": 0},
    {"components": {f"{RESERVE}_percent": 40}},
    {f"{RESERVE}_percent": 40, "components": {f"{RESERVE}_supported": False}},
])
def test_a_reported_reserve_level_means_supported(site_info):
    assert probe(site_info)[0][RESERVE] is True


def test_tesla_saying_unsupported_is_kept_even_if_the_probe_is_inconclusive():
    caps, _ = probe({"components": {
        "storm_mode_capable": False, f"{RESERVE}_supported": False}}, status=403)
    assert caps["storm_mode"] is False
    assert caps[RESERVE] is False


@pytest.mark.parametrize("site_info", [
    None, {}, {"components": None},
    {f"{RESERVE}_percent": None, "components": {f"{RESERVE}_supported": None}},
])
@pytest.mark.parametrize("status,expected", [(404, False), (200, True), (403, True)])
def test_probe_still_decides_when_site_info_is_silent(site_info, status, expected):
    caps, calls = probe(site_info, status)
    assert calls == ["storm_mode", RESERVE, "programs"]
    assert caps["storm_mode"] is caps[RESERVE] is expected


def test_first_site_info_read_hands_its_payload_to_the_probe():
    source = (ROOT / "coordinator.py").read_text()
    assert "self._async_probe_tesla_capabilities(site_info)," in source
