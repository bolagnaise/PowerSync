"""Tests for PowerSync's own update entity."""

from __future__ import annotations

import asyncio
import enum
import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
OWN = "update.powersync_update"
PROVIDER = "update.powersync"


class _Feature(enum.IntFlag):
    INSTALL = 1
    SPECIFIC_VERSION = 2
    RELEASE_NOTES = 16


class _CoordinatorEntity:
    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator

    async def async_added_to_hass(self) -> None:
        return None

    def async_on_remove(self, func) -> None:
        return None

    def async_write_ha_state(self) -> None:
        self.writes = getattr(self, "writes", 0) + 1


class _DataUpdateCoordinator:
    def __class_getitem__(cls, item):
        return cls


class _HomeAssistantError(Exception):
    pass


def _module(monkeypatch, name: str, **attrs) -> None:
    module = types.ModuleType(name)
    module.__path__ = []
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture
def setup(monkeypatch):
    """Build the entity beside a Marketplace whose version list is stale."""
    env = types.SimpleNamespace(
        on_disk="2.12.2213", provider=None, calls=[], refuse=False, listener=None
    )
    ha = "homeassistant"
    _module(monkeypatch, ha)
    _module(monkeypatch, f"{ha}.components")
    _module(
        monkeypatch,
        f"{ha}.components.update",
        UpdateDeviceClass=types.SimpleNamespace(FIRMWARE="firmware"),
        UpdateEntity=type("UpdateEntity", (), {"_context": "user-context"}),
        UpdateEntityFeature=_Feature,
    )
    _module(monkeypatch, f"{ha}.config_entries", ConfigEntry=object)
    _module(
        monkeypatch,
        f"{ha}.const",
        ATTR_ENTITY_ID="entity_id",
        EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"),
    )
    _module(
        monkeypatch,
        f"{ha}.core",
        Event=object,
        HomeAssistant=object,
        callback=lambda func: func,
    )
    _module(monkeypatch, f"{ha}.exceptions", HomeAssistantError=_HomeAssistantError)
    _module(monkeypatch, f"{ha}.helpers")
    _module(monkeypatch, f"{ha}.helpers.aiohttp_client", async_get_clientsession=None)
    _module(monkeypatch, f"{ha}.helpers.entity_platform", AddEntitiesCallback=object)

    def _track(hass, track, action):
        env.listener = action
        return types.SimpleNamespace(async_remove=lambda: None)

    _module(
        monkeypatch,
        f"{ha}.helpers.event",
        TrackStates=lambda *args: args,
        async_track_state_change_filtered=_track,
    )
    _module(
        monkeypatch,
        f"{ha}.helpers.update_coordinator",
        CoordinatorEntity=_CoordinatorEntity,
        DataUpdateCoordinator=_DataUpdateCoordinator,
        UpdateFailed=Exception,
    )
    package = "power_sync_update_entity_test"
    _module(monkeypatch, package)
    sys.modules[package].__path__ = [str(ROOT)]
    _module(monkeypatch, f"{package}.const", DOMAIN="power_sync")
    _module(
        monkeypatch,
        f"{package}.notification_preferences",
        update_alerts_enabled=lambda hass: False,
    )
    _module(
        monkeypatch,
        f"{package}.auto_update",
        SERVICE_INSTALL="install",
        UPDATE_DOMAIN="update",
        UPDATE_PROVIDER_PLATFORMS=("marketplace", "hacs"),
        find_update_provider=lambda hass: env.provider,
        read_installed_version=lambda: env.on_disk,
        update_entity_platform=lambda hass, entity_id: {
            PROVIDER: "marketplace",
            OWN: "power_sync",
        }.get(entity_id),
    )
    # Imported again each time, against the stand-ins of this test
    sys.modules.pop(f"{package}.update", None)
    update = importlib.import_module(f"{package}.update")

    class _Hass:
        def __init__(self) -> None:
            self.services = self
            self.tasks: list = []

        async def async_add_executor_job(self, func, *args):
            return func(*args)

        def async_create_task(self, coro, name=None):
            self.tasks.append(coro)

        async def async_call(self, domain, service, data, *, blocking, context):
            env.calls.append((domain, service, data, blocking, context))
            if env.refuse:
                raise _HomeAssistantError("warning not accepted")
            env.on_disk = data["version"].lstrip("v")

    coordinator = types.SimpleNamespace(data={"latest_version": "2.12.2214"})
    env.entity = update.PowerSyncUpdateEntity(
        coordinator, types.SimpleNamespace(entry_id="e"), env.on_disk
    )
    env.entity.hass = _Hass()
    env.entity.entity_id = OWN
    env.available = types.SimpleNamespace(entity_id=PROVIDER)
    return env


def _fire(env, entity_id: str) -> int:
    """Deliver a state change and return how many refreshes it caused."""
    env.listener(types.SimpleNamespace(data={"entity_id": entity_id}))
    tasks, env.entity.hass.tasks = env.entity.hass.tasks, []

    async def _run():
        for task in tasks:
            await task

    asyncio.run(_run())
    return len(tasks)


def test_update_becomes_installable_once_the_marketplace_is_loaded(setup):
    asyncio.run(setup.entity.async_added_to_hass())
    assert setup.entity.supported_features == _Feature.RELEASE_NOTES

    setup.provider = setup.available
    assert _fire(setup, OWN) == 0
    assert _fire(setup, "update.something_else") == 0
    assert _fire(setup, PROVIDER) == 1
    assert _Feature.INSTALL in setup.entity.supported_features
    assert _Feature.SPECIFIC_VERSION in setup.entity.supported_features


def test_install_hands_the_new_release_to_the_marketplace(setup):
    setup.provider = setup.available
    asyncio.run(setup.entity.async_install(None, False))

    assert setup.calls == [
        (
            "update",
            "install",
            {"entity_id": PROVIDER, "version": "v2.12.2214"},
            True,
            "user-context",
        )
    ]
    assert setup.entity.installed_version == "2.12.2214"

    # "Update all" reaches this entity after the Marketplace one: nothing to do.
    asyncio.run(setup.entity.async_install("v2.12.2214", False))
    assert len(setup.calls) == 1


def test_download_made_elsewhere_stops_offering_the_update(setup):
    setup.provider = setup.available
    asyncio.run(setup.entity.async_added_to_hass())
    setup.on_disk = None  # Files are being replaced
    _fire(setup, PROVIDER)
    assert setup.entity.installed_version == "2.12.2213"

    setup.on_disk = "2.12.2214"
    _fire(setup, PROVIDER)
    assert setup.entity.installed_version == setup.entity.latest_version


def test_refusal_reaches_the_user_and_keeps_the_update(setup):
    with pytest.raises(_HomeAssistantError, match="Marketplace or HACS"):
        asyncio.run(setup.entity.async_install(None, False))

    setup.provider = setup.available
    setup.refuse = True
    with pytest.raises(_HomeAssistantError, match="warning not accepted"):
        asyncio.run(setup.entity.async_install(None, False))
    assert setup.entity.installed_version == "2.12.2213"
