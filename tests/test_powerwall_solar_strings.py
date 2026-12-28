"""Powerwall solar string telemetry normalisation tests."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
INIT_PATH = ROOT / "__init__.py"


def _fleet_api_bms_module():
    spec = importlib.util.spec_from_file_location(
        "fleet_api_bms_under_test",
        ROOT / "powerwall_local" / "fleet_api_bms.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_solar_string_v1r_path_uses_local_ttl_and_skips_loopback():
    source = INIT_PATH.read_text()
    method_source = source[
        source.index("    async def _try_fleet_api_solar_strings_fetch"):
        source.index(
            "    async def get(self, request: web.Request)",
            source.index("    async def _try_fleet_api_solar_strings_fetch"),
        )
    ]

    assert "_sign_in_thread, 12" in method_source
    assert "data=signed_local" in method_source
    assert "not is_loopback_host(local_ip)" in method_source
    assert "_sign_in_thread, 300" in method_source
    assert "if not allow_cloud or not fleet_token" in method_source
    assert "device_command_body(fleet_base, din, signed_cloud)" in method_source


FLEET_SPACING = {
    "POWERWALL_FLEET_STRINGS_INTERVAL_SECONDS": 120,
    "POWERWALL_FLEET_STRINGS_UNAVAILABLE_SECONDS": 3600,
    "POWERWALL_FLEET_STRINGS_RETRY_SECONDS": 600,
}


def _make_spaced_poll(fetch_result, clock):
    tree = ast.parse(INIT_PATH.read_text())
    poll = next(node for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "_poll_powerwall_solar_strings")
    factory = ast.parse("def make_poll():\n    solar_strings_in_progress = False\n    solar_strings_next_fleet = 0.0\n    solar_strings_seen = False\n    return _poll_powerwall_solar_strings").body[0]
    factory.body.insert(2, poll)
    results = fetch_result if isinstance(fetch_result, list) else None
    fetch = AsyncMock(side_effect=(lambda _entry, **_kw: results.pop(0) if len(results) > 1 else results[0]) if results else (lambda _entry, **_kw: fetch_result))
    namespace = {
        "DOMAIN": "power_sync",
        "CONF_POWERWALL_LOCAL_PAIRED": "paired",
        "POWERWALL_LOCAL_STRING_MAX_AGE": 6,
        "hass": SimpleNamespace(data={"power_sync": {"entry": {"powerwall_local_solar_scan": None}}}),
        "entry": SimpleNamespace(entry_id="entry", data={"paired": True}),
        "time": SimpleNamespace(monotonic=lambda: clock[0]),
        "battery_health_view": SimpleNamespace(_try_fleet_api_solar_strings_fetch=fetch),
        "async_dispatcher_send": Mock(),
        "_LOGGER": Mock(),
        **FLEET_SPACING,
    }
    exec(compile(ast.Module(body=[factory], type_ignores=[]), str(INIT_PATH), "exec"), namespace)
    return namespace["make_poll"](), fetch


@pytest.mark.asyncio
@pytest.mark.parametrize("result, spacing", [
    ({"available": True, "strings": [1]}, 120),
    ({"available": False, "strings": []}, 3600),
    (None, 600),
])
async def test_fleet_string_fallback_is_spaced_not_every_30s(result, spacing):
    """Each Fleet fallback is a billed Cloud proxy call; the 30 s timer must not
    send one every tick."""
    clock = [1000.0]
    poll, fetch = _make_spaced_poll(result, clock)
    calls = 0
    for _ in range(int(2 * spacing / 30) + 1):
        await poll()
        clock[0] += 30
    calls = fetch.await_count
    assert calls == 3, f"expected 3 Fleet reads over {2 * spacing}s, got {calls}"


@pytest.mark.asyncio
@pytest.mark.parametrize("local_scan", [None, 75.0, 98.0])
@pytest.mark.parametrize("local_arrives_during_fallback", [False, True])
async def test_slow_string_poll_yields_to_fresh_local_scan(local_scan, local_arrives_during_fallback):
    tree = ast.parse(INIT_PATH.read_text())
    poll = next(node for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "_poll_powerwall_solar_strings")
    factory = ast.parse("def make_poll():\n    solar_strings_in_progress = False\n    solar_strings_next_fleet = 0.0\n    solar_strings_seen = False\n    return _poll_powerwall_solar_strings").body[0]
    factory.body.insert(1, poll)
    entry_data = {"powerwall_local_solar_scan": local_scan}
    local_payload = {"source": "pw3_components"}
    fallback_payload = {"source": "legacy_pvac"}

    async def fetch(_entry, **_kw):
        if local_arrives_during_fallback:
            entry_data["powerwall_local_solar_scan"] = 100.1
            entry_data["solar_string_diagnostics"] = local_payload
        return fallback_payload

    poll_fetch = AsyncMock(side_effect=fetch)
    publish = Mock()
    namespace = {
        "DOMAIN": "power_sync",
        "CONF_POWERWALL_LOCAL_PAIRED": "paired",
        "POWERWALL_LOCAL_STRING_MAX_AGE": 6,
        "hass": SimpleNamespace(data={"power_sync": {"entry": entry_data}}),
        "entry": SimpleNamespace(entry_id="entry", data={"paired": True}),
        "time": SimpleNamespace(monotonic=lambda: 100.0),
        "battery_health_view": SimpleNamespace(_try_fleet_api_solar_strings_fetch=poll_fetch),
        "async_dispatcher_send": publish,
        "_LOGGER": Mock(),
        **FLEET_SPACING,
    }
    exec(compile(ast.Module(body=[factory], type_ignores=[]), str(INIT_PATH), "exec"), namespace)

    await namespace["make_poll"]()()

    if local_scan == 98.0:
        poll_fetch.assert_not_awaited()
        publish.assert_not_called()
    elif local_arrives_during_fallback:
        poll_fetch.assert_awaited_once()
        assert entry_data["solar_string_diagnostics"] is local_payload
        publish.assert_not_called()
    else:
        poll_fetch.assert_awaited_once()
        assert entry_data["solar_string_diagnostics"] is fallback_payload
        publish.assert_called_once()


def test_pw3_components_strings_include_active_voltages_and_groups():
    mod = _fleet_api_bms_module()
    payload = {
        "components": {
            "pch": [
                {
                    "serialNumber": "PCH123",
                    "signals": [
                        {"name": "PCH_PvState_A", "textValue": "PV_Active"},
                        {"name": "PCH_PvVoltageA", "value": 295.2},
                        {"name": "PCH_PvCurrentA", "value": 3.1},
                        {"name": "PCH_PvState_B", "textValue": "PV_Active"},
                        {"name": "PCH_PvVoltageB", "value": 294.8},
                        {"name": "PCH_PvCurrentB", "value": 2.9},
                    ],
                }
            ]
        }
    }

    diagnostics = mod.normalize_pw3_components_strings(payload)

    assert diagnostics["source"] == "pw3_components"
    assert diagnostics["strings"][0]["label"] == "A"
    assert diagnostics["strings"][0]["voltage_v"] == 295.2
    assert round(diagnostics["strings"][0]["power_w"], 1) == 915.1
    assert diagnostics["groups"][0]["label"] == "MPPT A+B"
    assert diagnostics["groups"][0]["connected"] is True


def test_pw3_components_standby_only_is_suppressed():
    mod = _fleet_api_bms_module()
    payload = {
        "components": {
            "pch": [
                {
                    "signals": [
                        {"name": "PCH_PvState_A", "textValue": "PV_Standby"},
                        {"name": "PCH_PvVoltageA", "value": 14.2},
                        {"name": "PCH_PvCurrentA", "value": 0},
                        {"name": "PCH_PvState_B", "textValue": "PV_Standby"},
                        {"name": "PCH_PvVoltageB", "value": 14.1},
                        {"name": "PCH_PvCurrentB", "value": 0},
                    ],
                }
            ]
        }
    }

    assert mod.normalize_pw3_components_strings(payload) is None


def test_pw3_components_distinguish_zero_current_from_missing_or_invalid():
    mod = _fleet_api_bms_module()
    payload = {
        "components": {
            "pch": [
                {
                    "signals": [
                        {"name": "PCH_PvState_A", "textValue": "PV_Active"},
                        {"name": "PCH_PvVoltageA", "value": 295.2},
                        {"name": "PCH_PvCurrentA", "value": 0},
                        {"name": "PCH_PvVoltageB", "value": 294.8},
                        {"name": "PCH_PvVoltageC", "value": 295.0},
                        {"name": "PCH_PvCurrentC", "value": -1},
                    ],
                }
            ]
        }
    }

    diagnostics = mod.normalize_pw3_components_strings(payload)

    assert [string["current_a"] for string in diagnostics["strings"]] == [0.0, None, None]
    assert [string["power_w"] for string in diagnostics["strings"]] == [0.0, None, None]


def test_legacy_pvac_strings_use_pvs_connected_flags():
    mod = _fleet_api_bms_module()
    payload = {
        "esCan": {
            "bus": {
                "PVAC": [
                    {
                        "packageSerialNumber": "PVAC123",
                        "PVAC_Logging": {
                            "PVAC_PVMeasuredVoltage_A": 360.5,
                            "PVAC_PVCurrent_A": 4.2,
                            "PVAC_PVMeasuredVoltage_B": 0,
                            "PVAC_PVCurrent_B": 0,
                        },
                    }
                ],
                "PVS": [
                    {
                        "PVS_Status": {
                            "PVS_StringA_Connected": True,
                            "PVS_StringB_Connected": False,
                        }
                    }
                ],
            }
        }
    }

    diagnostics = mod.normalize_legacy_pvac_strings(payload)

    assert diagnostics["source"] == "legacy_pvac"
    assert [reading["label"] for reading in diagnostics["strings"]] == ["A"]
    assert diagnostics["strings"][0]["voltage_v"] == 360.5
    assert diagnostics["strings"][0]["current_a"] == 4.2
    assert diagnostics["strings"][0]["connected"] is True


@pytest.mark.asyncio
async def test_site_with_strings_keeps_short_spacing_through_standby():
    """PV_Standby at night reads as no strings; a site known to have strings
    must not wait an hour once production resumes."""
    clock = [1000.0]
    poll, fetch = _make_spaced_poll(
        [{"available": True, "strings": [1]}, {"available": False, "strings": []}], clock)
    for _ in range(int(240 / 30) + 1):
        await poll()
        clock[0] += 30
    assert fetch.await_count == 3, "available, standby, standby: every 2 min, not hourly"


@pytest.mark.asyncio
@pytest.mark.parametrize("reachable, allow_cloud", [(True, False), (False, True), (None, True)])
async def test_lan_reachable_site_never_uses_the_cloud_relay_for_strings(reachable, allow_cloud):
    """A paired site whose LAN gateway answers meter polls must not fall back to
    the billed Cloud proxy when one string read misses (Dec 2026: 36 V1R sites
    were sending device_command through the proxy)."""
    clock = [1000.0]
    poll, fetch = _make_spaced_poll(None, clock)
    entry_data = poll.__globals__["hass"].data["power_sync"]["entry"]
    if reachable is not None:
        entry_data["powerwall_local"] = {"coordinator": SimpleNamespace(reachable=reachable)}
    await poll()
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs == {"allow_cloud": allow_cloud}
