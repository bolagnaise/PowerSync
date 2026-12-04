"""Settings diagnostics follow current journal owners without control I/O."""
from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
import importlib
import json
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace as NS

import aiohttp
from aiohttp import web
import pytest


ROOT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
PKG = "powerwall_control_diagnostics_probe"
package = ModuleType(PKG)
package.__path__ = [str(ROOT)]
sys.modules[PKG] = package
core = importlib.import_module(f"{PKG}.powerwall_control")


class Reply:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        pass

    async def json(self):
        return {"response": {"backup_reserve_percent": 30, "default_real_mode": "autonomous", "components": {}}}


@pytest.fixture(scope="module")
def settings_view_type():
    tree = ast.parse((ROOT / "__init__.py").read_text())
    node = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PowerwallSettingsView")
    # The view resolves the battery brand through the real module helpers.
    helpers = [next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == name)
               for name in ("_active_battery_system", "_entry_is_goodwe")]
    module = ast.Module([*helpers, node], type_ignores=[])
    namespace = {
        "__package__": PKG, "HomeAssistantView": object, "web": web, "aiohttp": aiohttp,
        "DOMAIN": "power_sync", "_LOGGER": logging.getLogger(__name__),
        "_get_neovolt_entry_ids": lambda *_args: [],
        "get_effective_solar_curtailment_configuration": lambda _entry: (False, False),
        "get_tesla_api_token": lambda *_args: ("test-token", "fleet"),
        "get_tesla_api_base_url": lambda *_args: "https://tesla.invalid",
        "async_get_clientsession": lambda _hass: NS(get=lambda *_args, **_kwargs: Reply()),
        "tesla_grid_charging_enabled_from_site_info": lambda _info: True,
        "confirmed_local_powerwall_setting": lambda *_args, **_kwargs: None,
        "TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS": 30,
    }
    for item in ast.walk(module):
        if isinstance(item, ast.Name) and item.id.startswith("CONF_"):
            namespace[item.id] = item.id[5:].lower()
        elif isinstance(item, ast.Name) and item.id.startswith("BATTERY_SYSTEM_"):
            namespace[item.id] = item.id[15:].lower()
    exec(compile(ast.fix_missing_locations(module), "<actual settings GET>", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), namespace)
    return namespace["PowerwallSettingsView"]


def setup_site():
    entry = NS(entry_id="entry-a", data={"tesla_energy_site_id": "00123", "battery_system": "tesla"}, options={})
    hass = NS(data={"power_sync": {}}, config_entries=NS(async_entries=lambda _domain: [entry]))
    site = core.coordinator_for(hass, entry=entry)
    native = NS(pending=True)
    runtime = {"powerwall_site_control": site, "powerwall_native_max_charge": native}
    hass.data["power_sync"][entry.entry_id] = runtime
    return hass, site, runtime, native


async def read_status(view_type, hass):
    response = await view_type(hass).get({"hass_user": NS(is_admin=True)})
    assert response.status == 200
    body = json.loads(response.body)
    assert body["success"] is True
    return body["control_status"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_context",
    [
        pytest.param({"hass_user": NS(is_admin=False)}, id="non-admin"),
        pytest.param({}, id="missing-user"),
    ],
)
async def test_settings_get_reserves_journal_for_administrators(settings_view_type, request_context):
    hass, site, _, _ = setup_site()

    response = await settings_view_type(hass).get(request_context)

    assert response.status == 200
    body = json.loads(response.body)
    assert body["success"] is True
    assert body["backup_reserve"] == 30
    assert body["operation_mode"] == "autonomous"
    assert body["control_status"] is None
    assert site.snapshot()["obligations"] == {}


@pytest.mark.asyncio
async def test_actual_settings_get_follows_watcher_completion_without_new_control(settings_view_type):
    hass, site, runtime, native = setup_site()
    site.set_obligations("entry-a", core.control_obligations(runtime))
    assert (await read_status(settings_view_type, hass))["obligations"]["entry-a"]["native_restore_pending"] is True
    # The watcher retires its own journal after the service has returned.
    native.pending = False
    assert site.snapshot()["obligations"]["entry-a"]["native_restore_pending"] is True
    current = await read_status(settings_view_type, hass)
    assert current["obligations"]["entry-a"]["native_restore_pending"] is False
    assert current["obligations"]["entry-a"]["runtime_available"] is True
    assert current["effects"] == [] and current["operations"] == []
    assert runtime["powerwall_native_max_charge"] is native


@pytest.mark.asyncio
async def test_actual_get_refreshes_shared_site_entries_and_keeps_other_sites_independent(settings_view_type):
    hass, site, runtime, native = setup_site()
    other = core.coordinator_for(hass, site_id=456)
    peer_native = NS(pending=True)
    peer = {"powerwall_site_control": core.coordinator_for(hass, site_id=123), "powerwall_native_max_charge": peer_native}
    unrelated = {"powerwall_site_control": other, "powerwall_native_max_charge": NS(pending=True)}
    hass.data["power_sync"].update({"entry-b": peer, "entry-c": unrelated})
    site.set_obligations("entry-b", core.control_obligations(peer))
    other.set_obligations("entry-c", core.control_obligations(unrelated))
    native.pending = peer_native.pending = unrelated["powerwall_native_max_charge"].pending = False
    status = await read_status(settings_view_type, hass)
    assert status["obligations"]["entry-a"]["native_restore_pending"] is False
    assert status["obligations"]["entry-b"]["native_restore_pending"] is False
    assert other.snapshot()["obligations"]["entry-c"]["native_restore_pending"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unloaded", "replaced", "rebound"])
async def test_actual_get_marks_unavailable_entry_unknown_and_preserves_incident(settings_view_type, change):
    hass, site, runtime, _ = setup_site()
    runtime["powerwall_settings_pending"] = {"id": "incident", "resume_cloud": True}
    site.set_obligations("entry-a", core.control_obligations(runtime))
    unknown = {"state": "unknown", "receipt": "existing external obligation"}
    site.set_obligations("external", unknown)
    supplied_unknown = {key: True for key in core._OBLIGATION_FLAGS}
    supplied_unknown["state"] = "unknown"
    site.set_obligations("external_owner", supplied_unknown)
    peer_entry = NS(entry_id="entry-b", data={"tesla_energy_site_id": 123}, options={})
    hass.config_entries.async_entries = lambda _domain: [peer_entry]
    hass.data["power_sync"]["entry-b"] = {"powerwall_site_control": site}
    if change == "unloaded":
        del hass.data["power_sync"]["entry-a"]
    elif change == "replaced":
        hass.data["power_sync"]["entry-a"] = {}
    else:
        runtime["powerwall_site_control"] = core.coordinator_for(hass, site_id=456)
    status = await read_status(settings_view_type, hass)
    previous = status["obligations"]["entry-a"]
    assert previous["runtime_available"] is False
    assert previous["native_restore_pending"] is None and previous["local_settings_unresolved"] is None
    assert previous["settings_incident_id"] == "incident"
    assert status["obligations"]["external"] == unknown
    assert status["obligations"]["external_owner"] == supplied_unknown
    assert runtime["powerwall_settings_pending"] == {"id": "incident", "resume_cloud": True}


@pytest.mark.asyncio
async def test_settings_diagnostics_remain_responsive_during_unknown_provider_effect(settings_view_type):
    hass, site, runtime, native = setup_site()
    site.set_obligations("entry-a", core.control_obligations(runtime))
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed_provider():
        async with site.write_context("existing driver") as receipt:
            site.mark_effect_uncertain(receipt, "provider_outcome_unknown")
            entered.set()
            await release.wait()
    driver = asyncio.create_task(delayed_provider())
    await entered.wait()
    native.pending = False
    try:
        before = deepcopy(site.snapshot()["uncertain_effects"])
        status = await asyncio.wait_for(read_status(settings_view_type, hass), timeout=2)
        assert status["obligations"]["entry-a"]["native_restore_pending"] is False
        assert status["uncertain_effects"] == before
        assert not driver.done()
    finally:
        release.set()
        await driver
    assert site.snapshot()["uncertain_effects"] == before


def register_journal(hass):
    """Exercise the action, its required field and its response registration."""
    from unittest.mock import Mock
    import voluptuous as vol

    tree = ast.parse((ROOT / "__init__.py").read_text())
    node = next(node for node in tree.body if getattr(node, "name", "") == "_register_powerwall_journal_action")
    namespace = {
        "__package__": PKG, "DOMAIN": "power_sync", "HomeAssistantError": ValueError,
        "SupportsResponse": NS(ONLY="only"),
    }
    exec(compile(ast.Module([node], type_ignores=[]), "<journal registration>", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), namespace)
    hass.services = Mock()
    namespace[node.name](hass)
    args, kwargs = hass.services.async_register.call_args
    assert args[:2] == ("power_sync", "get_powerwall_command_journal")
    assert kwargs["supports_response"] == "only"
    with pytest.raises(vol.Invalid):
        kwargs["schema"]({})
    return args[2]


@pytest.mark.asyncio
async def test_read_local_journal_during_upstream_401(settings_view_type, monkeypatch):
    from unittest.mock import AsyncMock

    hass, site, runtime, _ = setup_site()
    peer = {"powerwall_site_control": site, "pending_tesla_restore": {"site_id": "123"}}
    other = core.coordinator_for(hass, site_id="456")
    hass.data["power_sync"].update({"peer": peer, "other": {"powerwall_site_control": other}})
    hass.config_entries.async_get_entry = lambda key: NS(domain="power_sync") if key in hass.data["power_sync"] else None
    hass.auth = NS(async_get_user=AsyncMock(return_value=NS(is_admin=True)))
    call = NS(context=NS(user_id="admin"), data={"entry_id": "entry-a"})
    runtime["powerwall_settings_pending"] = {"id": "incident", "resume_cloud": True}

    class Unauthorised(Reply):
        status = 401

        async def text(self):
            return "provider rejected credentials"

    monkeypatch.setitem(settings_view_type.get.__globals__, "async_get_clientsession",
                        lambda _: NS(get=lambda *args, **kwargs: Unauthorised()))
    response = await settings_view_type(hass).get(None)
    assert response.status == 502
    error = json.loads(response.body)
    assert error["success"] is False and error["upstream_status"] == 401
    assert error["journal_action"] == "power_sync.get_powerwall_command_journal"
    assert "backup_reserve" not in error
    handler = register_journal(hass)
    monkeypatch.setitem(settings_view_type.get.__globals__, "async_get_clientsession",
                        lambda _: pytest.fail("journal contacted upstream"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def pending():
        entered.set()
        await release.wait()

    writer = asyncio.create_task(site.run_write("test write", pending, entry_id="entry-a"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer
        before = site.snapshot()
        snapshot = await asyncio.wait_for(handler(call), 2)
        assert snapshot["site_id"] == "123"
        for key in ("operations", "effects", "uncertain_effects", "submitted_tasks"):
            assert snapshot[key] == before[key] and snapshot[key]
        assert set(snapshot["obligations"]) == {"entry-a", "peer"}
        assert snapshot["obligations"]["entry-a"]["settings_incident_id"] == "incident"
        assert snapshot["obligations"]["peer"]["legacy_restore_pending"] is True
        assert not other.snapshot()["obligations"]
    finally:
        release.set()
        await asyncio.gather(writer, return_exceptions=True)
        await asyncio.gather(*site._jobs, return_exceptions=True)


@pytest.mark.asyncio
async def test_journal_refuses_unauthorised_or_unavailable_entry():
    from unittest.mock import AsyncMock

    hass, site, _, _ = setup_site()
    handler = register_journal(hass)
    hass.auth = NS(async_get_user=AsyncMock(return_value=NS(is_admin=False)))
    call = NS(context=NS(user_id="user"), data={"entry_id": "entry-a"})
    for user_id in ("user", None):
        call.context.user_id = user_id
        with pytest.raises(ValueError, match="administrator"):
            await handler(call)
    hass.auth.async_get_user.return_value.is_admin = True
    call.context.user_id = "admin"
    hass.config_entries.async_get_entry = lambda key: NS(domain="power_sync") if key == "unloaded" else None
    for key in ("missing", "unloaded"):
        call.data["entry_id"] = key
        with pytest.raises(ValueError, match="unavailable"):
            await handler(call)
    assert not site.snapshot()["obligations"]
