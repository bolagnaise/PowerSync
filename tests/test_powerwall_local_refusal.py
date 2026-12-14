"""Firmware that refuses local battery control (Powerwall 27.2.0, operation 1770).

The hold lasts until the gateway firmware changes, survives a restart through
the Repairs notice, and Local V1R owners can switch to Automatic from it.
"""
from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from conftest import load_power_sync_submodule
from test_powerwall_control_method import policy


def _runtime(firmware):
    diagnostics = {"system_info": {"firmware_version": firmware} if firmware is not None else None}
    return {"powerwall_local": {"coordinator": SimpleNamespace(_v1r_diagnostics=diagnostics)}}


def _set_firmware(runtime, firmware):
    runtime["powerwall_local"]["coordinator"]._v1r_diagnostics = {
        "system_info": {"firmware_version": firmware}}


def test_refusal_holds_until_the_gateway_firmware_changes():
    runtime = _runtime("27.2.0 ce38fd36")
    policy.record_gateway_fault(runtime, now=0, refused=True)
    assert runtime[policy.LOCAL_REFUSED_FIRMWARE_KEY] == "27.2.0 ce38fd36"
    # Long past the one-day fallback, the same firmware still refuses.
    later = 10 * policy.LOCAL_REFUSED_SECONDS
    assert policy.local_refusal_active(runtime, now=later)
    assert policy.gateway_fault_active(runtime, now=later)
    assert policy.local_retry_held(runtime, now=later)
    # An unreadable version keeps the hold.
    runtime["powerwall_local"]["coordinator"]._v1r_diagnostics = {"system_info": None}
    assert policy.local_refusal_active(runtime, now=later)
    # A firmware update ends it, so Local V1R is tried again.
    _set_firmware(runtime, "27.4.0 0123abcd")
    assert not policy.local_refusal_active(runtime, now=later)
    assert not policy.gateway_fault_active(runtime, now=later)
    assert not policy.local_retry_held(runtime, now=later)


def test_refusal_with_unknown_firmware_holds_for_a_day():
    runtime = _runtime(None)
    policy.record_gateway_fault(runtime, now=0, refused=True)
    assert policy.LOCAL_REFUSED_FIRMWARE_KEY not in runtime
    assert policy.local_refusal_active(runtime, now=policy.LOCAL_REFUSED_SECONDS - 1)
    assert not policy.local_refusal_active(runtime, now=policy.LOCAL_REFUSED_SECONDS + 1)


def test_accepted_command_clears_a_firmware_hold():
    runtime = _runtime("27.2.0")
    policy.arm_local_refusal(runtime, "27.2.0", now=0)
    assert policy.clear_local_refusal(runtime)
    assert policy.LOCAL_REFUSED_FIRMWARE_KEY not in runtime
    assert not policy.local_refusal_active(runtime, now=1)


@pytest.fixture
def notice(monkeypatch):
    module = load_power_sync_submodule("powerwall_local.refusal_notice", package="_pw_refusal_test")
    issues = {}
    calls = []

    def create(hass, domain, issue_id, **kwargs):
        calls.append(("create", issue_id, kwargs))
        issues[issue_id] = SimpleNamespace(data=kwargs.get("data"))

    def delete(hass, domain, issue_id):
        calls.append(("delete", issue_id, {}))
        issues.pop(issue_id, None)

    registry = SimpleNamespace(
        IssueSeverity=SimpleNamespace(WARNING="warning"),
        async_create_issue=create, async_delete_issue=delete)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.issue_registry", registry)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", SimpleNamespace(issue_registry=registry))
    return module, calls


@pytest.mark.parametrize("method,fixable,key", [
    ("local", True, "powerwall_local_control_refused_local"),
    ("auto", False, "powerwall_local_control_refused"),
])
def test_notice_records_the_firmware_and_offers_automatic_on_local(notice, method, fixable, key):
    module, calls = notice
    module.async_raise_refusal_notice(object(), "entry1", method, "27.2.0")
    _, issue_id, kwargs = calls[-1]
    assert issue_id == module.issue_id("entry1")
    assert kwargs["is_persistent"] is True
    assert kwargs["is_fixable"] is fixable
    assert kwargs["translation_key"] == key
    assert kwargs["data"] == {"entry_id": "entry1", "firmware": "27.2.0"}


def test_refusal_survives_a_restart_and_the_switch_to_automatic(notice, monkeypatch):
    """The hold is stored apart from the notice, which the fix deletes."""
    module, _ = notice
    saved = {}

    class Store:
        def __init__(self, hass, version, key):
            self.key = key

        async def async_load(self):
            return saved.get(self.key)

        async def async_save(self, data):
            saved[self.key] = data

    storage = SimpleNamespace(Store=Store)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    sys.modules["homeassistant.helpers"].storage = storage
    hass = object()

    async def run():
        assert await module.async_load_refusal(hass, "entry1") is None
        module.async_raise_refusal_notice(hass, "entry1", "local", "27.2.0")
        await module.async_record_refusal(hass, "entry1", "27.2.0")
        await module.async_record_refusal(hass, "entry2", None)
        # The Switch to Automatic fix deletes the notice; the record stays.
        module.async_clear_refusal_notice(hass, "entry1")
        record = await module.async_load_refusal(hass, "entry1")
        assert record == ("27.2.0", None)
        firmware2, until2 = await module.async_load_refusal(hass, "entry2")
        assert firmware2 == "" and until2 is not None
        # After the restart the runtime is fresh; the record re-arms the hold.
        runtime = _runtime("27.2.0")
        assert policy.restore_local_refusal(runtime, *record, now=0)
        assert policy.local_refusal_active(runtime, now=10 * policy.LOCAL_REFUSED_SECONDS)
        await module.async_forget_refusal(hass, "entry1")
        assert await module.async_load_refusal(hass, "entry1") is None
        assert (await module.async_load_refusal(hass, "entry2"))[0] == ""

    asyncio.run(run())


@pytest.fixture
def repairs(monkeypatch):
    class RepairsFlow:
        hass = None

        def async_show_form(self, *, step_id):
            return {"type": "form", "step_id": step_id}

        def async_abort(self, *, reason):
            return {"type": "abort", "reason": reason}

        def async_create_entry(self, *, data):
            return {"type": "create_entry", "data": data}

    class HomeAssistantError(Exception):
        pass

    stubs = {
        "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.data_entry_flow": SimpleNamespace(FlowResult=dict),
        "homeassistant.components": types.ModuleType("homeassistant.components"),
        "homeassistant.components.repairs": SimpleNamespace(RepairsFlow=RepairsFlow),
        "homeassistant.core": SimpleNamespace(HomeAssistant=object),
        "homeassistant.exceptions": SimpleNamespace(HomeAssistantError=HomeAssistantError),
    }
    stubs["homeassistant"].data_entry_flow = stubs["homeassistant.data_entry_flow"]
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    module = load_power_sync_submodule("repairs", package="_pw_repairs_test")
    return module, HomeAssistantError


def _flow(module, entry, change):
    flow = module.SwitchToAutomaticFlow("entry1")
    runtime = {"set_tesla_control_method": change}
    flow.hass = SimpleNamespace(
        data={"power_sync": {"entry1": runtime}},
        config_entries=SimpleNamespace(async_get_entry=lambda entry_id: entry))
    return flow


def test_fix_flow_switches_local_v1r_to_automatic(repairs):
    module, _ = repairs
    flow = asyncio.run(module.async_create_fix_flow(
        None, "powerwall_local_control_refused_entry1", {"entry_id": "entry1"}))
    assert isinstance(flow, module.SwitchToAutomaticFlow)
    change = AsyncMock()
    flow = _flow(module, SimpleNamespace(entry_id="entry1"), change)
    assert asyncio.run(flow.async_step_init())["step_id"] == "confirm"
    change.assert_not_awaited()
    assert asyncio.run(flow.async_step_confirm({}))["type"] == "create_entry"
    change.assert_awaited_once_with("auto")


def test_fix_flow_aborts_when_the_switch_fails_or_the_entry_is_gone(repairs):
    module, error = repairs
    flow = _flow(module, SimpleNamespace(entry_id="entry1"), AsyncMock(side_effect=error("busy")))
    assert asyncio.run(flow.async_step_confirm({})) == {"type": "abort", "reason": "switch_failed"}
    flow = _flow(module, None, AsyncMock())
    assert asyncio.run(flow.async_step_confirm({})) == {"type": "abort", "reason": "entry_missing"}
    with pytest.raises(ValueError):
        asyncio.run(module.async_create_fix_flow(None, "other_issue", {}))


def test_unknown_firmware_refusal_keeps_its_expiry_across_restarts():
    """A restart neither extends nor revives the one-day hold."""
    day = policy.LOCAL_REFUSED_SECONDS
    # Six hours left at restart: the hold runs out six hours later, not a day.
    runtime = _runtime(None)
    assert policy.restore_local_refusal(runtime, "", 1000 + 6 * 3600, now=50, wall=1000)
    assert policy.local_refusal_active(runtime, now=50 + 6 * 3600 - 1)
    assert not policy.local_refusal_active(runtime, now=50 + 6 * 3600 + 1)
    # Expired while Home Assistant was stopped: nothing is re-armed.
    runtime = _runtime(None)
    assert not policy.restore_local_refusal(runtime, "", 1000 - 1, now=50, wall=1000)
    assert not policy.local_refusal_active(runtime, now=51)
    # A record with no expiry at all is not revived either.
    assert not policy.restore_local_refusal(_runtime(None), "", None, now=50, wall=1000)
    # A firmware-keyed refusal ignores the clock.
    runtime = _runtime("27.2.0")
    assert policy.restore_local_refusal(runtime, "27.2.0", None, now=50, wall=1000)
    assert policy.local_refusal_active(runtime, now=50 + 10 * day)


def test_subscriber_with_remote_service_access_off_gets_that_notice_instead(notice):
    """The cloud route was refused too: the one fix is Remote Service Access."""
    module, calls = notice
    cloud = sys.modules[module.__name__.rsplit(".", 1)[0] + ".cloud_dispatch"]
    relay = cloud.CloudDispatchRelay(entitled=lambda: True, send=AsyncMock())
    relay.note_cloud_refused(remote_access=True)
    hass = SimpleNamespace(data={"power_sync": {"entry1": {cloud.RUNTIME_KEY: relay}}})

    module.async_raise_refusal_notice(hass, "entry1", "auto", "27.2.0")
    created = [c for c in calls if c[0] == "create"]
    assert [c[1] for c in created] == [cloud.remote_access_issue_id("entry1")]
    assert created[0][2]["translation_key"] == "powerwall_remote_service_access_off"
    # Any older local-refusal notice is replaced.
    assert ("delete", module.issue_id("entry1"), {}) in calls

    # An accepted command clears both notices.
    module.async_clear_refusal_notice(hass, "entry1")
    assert ("delete", cloud.remote_access_issue_id("entry1"), {}) in calls


def test_a_failed_relay_keeps_the_local_notice(notice):
    module, calls = notice
    cloud = sys.modules[module.__name__.rsplit(".", 1)[0] + ".cloud_dispatch"]
    relay = cloud.CloudDispatchRelay(entitled=lambda: True, send=AsyncMock())
    relay.note_cloud_refused()  # relay failed on the way, not Remote Service Access
    hass = SimpleNamespace(data={"power_sync": {"entry1": {cloud.RUNTIME_KEY: relay}}})

    module.async_raise_refusal_notice(hass, "entry1", "auto", "27.2.0")
    assert calls[-1][1] == module.issue_id("entry1")
