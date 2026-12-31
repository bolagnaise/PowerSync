"""A confirmed Tesla force discharge that never starts notifies once (ticket 21)."""
from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).parents[1] / "custom_components/power_sync"
START = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def probe(monkeypatch):
    package = "no_discharge_probe"
    root = ModuleType(package)
    root.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, package, root)
    const = ModuleType(package + ".const")
    const.DOMAIN = "power_sync"
    monkeypatch.setitem(sys.modules, const.__name__, const)
    actions = ModuleType(package + ".automations.actions")
    actions._send_expo_push = AsyncMock()
    monkeypatch.setitem(sys.modules, actions.__name__, actions)
    persistent = SimpleNamespace(async_create=Mock(), async_dismiss=Mock())
    components = ModuleType("homeassistant.components")
    components.persistent_notification = persistent
    monkeypatch.setitem(sys.modules, components.__name__, components)
    module = importlib.import_module(package + ".tesla_discharge_watch")
    state = {"active": True, "command_status": "accepted", "tariff_confirmed_at": START}
    queued = []
    hass = SimpleNamespace(
        data={"power_sync": {"push_tokens": {"d": {}}, "one": {"force_discharge_state": state}}},
        async_create_task=queued.append)
    yield SimpleNamespace(
        state=state, persistent=persistent, push=actions._send_expo_push, queued=queued,
        sample=lambda minute, kw, soc=80.0: module.update_no_discharge_alert(
            hass, "one", kw, soc, START + timedelta(minutes=minute)))
    for pending in queued:
        pending.close()


@pytest.mark.asyncio
async def test_twelve_minutes_without_discharge_notifies_once_then_clears(probe):
    for minute in range(0, 12):
        probe.sample(minute, -4.0)
        assert probe.persistent.async_create.call_count == (1 if minute >= 5 else 0)
    await probe.queued[0]
    probe.push.assert_awaited_once()
    assert len(probe.queued) == 1
    probe.sample(12, 14.4)
    probe.persistent.async_dismiss.assert_called_once()
    probe.sample(30, 0.0)
    probe.persistent.async_create.assert_called_once()


def test_ending_the_discharge_clears_and_a_new_one_is_watched(probe):
    probe.sample(6, 0.0)
    probe.state["active"] = False
    probe.sample(7, 0.0)
    probe.persistent.async_dismiss.assert_called_once()
    probe.state.update(active=True, tariff_confirmed_at=START + timedelta(minutes=10))
    probe.sample(11, 0.0)
    assert probe.persistent.async_create.call_count == 1
    probe.sample(15, 0.0)
    assert probe.persistent.async_create.call_count == 2


@pytest.mark.parametrize("change", [
    {"command_status": "restore_pending"}, {"tariff_confirmed_at": None},
    {"native_tariff_force": True}, {"powerwall_local_dispatch": True}, {"active": False},
])
def test_other_states_do_not_notify(probe, change):
    probe.state.update(change)
    probe.sample(0, 0.0)
    probe.sample(20, 0.0)
    probe.persistent.async_create.assert_not_called()


def test_missing_reading_and_empty_battery_do_not_notify(probe):
    probe.sample(6, None)
    probe.sample(7, 0.0, soc=1.0)
    probe.persistent.async_create.assert_not_called()


def test_tariff_refresh_keeps_what_the_watch_already_saw(probe):
    """A poll during a re-upload must not restart an elapsed watch."""
    probe.sample(2, 8.0)
    probe.state["command_status"] = "awaiting_grid_confirmation"
    probe.sample(20, 8.0)
    probe.state["command_status"] = "accepted"
    probe.sample(21, 0.0)
    probe.persistent.async_create.assert_not_called()


def test_tariff_refresh_does_not_repeat_the_notice(probe):
    probe.sample(6, 0.0)
    probe.state["command_status"] = "awaiting_grid_confirmation"
    probe.sample(7, 0.0)
    probe.state["command_status"] = "accepted"
    probe.sample(8, 0.0)
    probe.persistent.async_create.assert_called_once()


@pytest.mark.parametrize("minute", [-0.5, 0.5])
def test_house_load_from_before_the_force_does_not_count(probe, minute):
    probe.sample(minute, 0.6)
    probe.sample(6, 0.0)
    probe.persistent.async_create.assert_called_once()
