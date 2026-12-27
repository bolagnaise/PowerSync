"""Tests for PowerSync auto-update helpers."""

from __future__ import annotations

import asyncio
import enum
import importlib
import sys
import types
from datetime import date, datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_components = sys.modules.setdefault(
    "homeassistant.components",
    types.ModuleType("homeassistant.components"),
)
_ha_update = sys.modules.setdefault(
    "homeassistant.components.update",
    types.ModuleType("homeassistant.components.update"),
)
_ha_root.components = _ha_components
_ha_components.update = _ha_update


class _UpdateEntityFeature(enum.IntFlag):
    INSTALL = 1
    SPECIFIC_VERSION = 2


_ha_update.UpdateEntityFeature = _UpdateEntityFeature

_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries",
    types.ModuleType("homeassistant.config_entries"),
)
_ha_config_entries.ConfigEntry = object

_ha_const = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
_ha_const.ATTR_ENTITY_ID = "entity_id"

_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_core.HomeAssistant = object
_ha_core.callback = lambda func: func

_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event",
    types.ModuleType("homeassistant.helpers.event"),
)
_ha_event.async_track_time_change = lambda *args, **kwargs: lambda: None
_ha_event.async_call_later = lambda *args, **kwargs: lambda: None
_ha_helpers.event = _ha_event

_ha_dispatcher = sys.modules.setdefault(
    "homeassistant.helpers.dispatcher",
    types.ModuleType("homeassistant.helpers.dispatcher"),
)
_ha_dispatcher.async_dispatcher_send = lambda *args, **kwargs: None

_ha_storage = sys.modules.setdefault(
    "homeassistant.helpers.storage",
    types.ModuleType("homeassistant.helpers.storage"),
)


class _Store:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def async_load(self):
        return None

    async def async_save(self, data):
        return None


_ha_storage.Store = _Store
_ha_helpers.storage = _ha_storage

_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_dt.utcnow = lambda: datetime(2026, 5, 2, tzinfo=timezone.utc)
_ha_dt.now = lambda: datetime(2026, 5, 2, tzinfo=timezone.utc)
_ha_util.dt = _ha_dt

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_ps_const = types.ModuleType("power_sync.const")
_ps_const.CONF_AUTO_UPDATE_ENABLED = "auto_update_enabled"
_ps_const.CONF_AUTO_UPDATE_TIME = "auto_update_time"
_ps_const.DEFAULT_AUTO_UPDATE_TIME = "03:00"
_ps_const.DOMAIN = "power_sync"
sys.modules["power_sync.const"] = _ps_const

sys.modules.pop("power_sync.auto_update", None)
auto_update = importlib.import_module("power_sync.auto_update")


class _State:
    def __init__(self, entity_id: str, state: str, attrs: dict) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = attrs


class _States:
    def __init__(self, states: list[_State]) -> None:
        self._states = states

    def async_all(self, domain: str) -> list[_State]:
        assert domain == "update"
        return self._states

    def get(self, entity_id: str) -> _State | None:
        for state in self._states:
            if state.entity_id == entity_id:
                return state
        return None


class _Services:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, bool]] = []

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict | None = None,
        *,
        blocking: bool = False,
    ) -> None:
        self.calls.append((domain, service, data, blocking))


@pytest.fixture(autouse=True)
def installation(monkeypatch):
    """Stand in for the entity registry, the loader and the files on disk."""
    install = types.SimpleNamespace(platforms={}, running=None, on_disk=None)

    registry = types.ModuleType("homeassistant.helpers.entity_registry")
    registry.async_get = lambda hass: types.SimpleNamespace(
        async_get=lambda entity_id: (
            types.SimpleNamespace(platform=install.platforms[entity_id])
            if entity_id in install.platforms
            else None
        )
    )
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    # Another test module may have put its own helpers package in place by now
    monkeypatch.setattr(
        sys.modules["homeassistant.helpers"], "entity_registry", registry, raising=False
    )

    loader = types.ModuleType("homeassistant.loader")
    loader.IntegrationNotLoaded = type("IntegrationNotLoaded", (Exception,), {})

    def _loaded(hass, domain):
        if install.running is None:
            raise loader.IntegrationNotLoaded(domain)
        return types.SimpleNamespace(version=install.running)

    loader.async_get_loaded_integration = _loaded
    monkeypatch.setitem(sys.modules, loader.__name__, loader)
    monkeypatch.setattr(
        auto_update, "read_installed_version", lambda: install.on_disk
    )
    return install


class _Hass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def __init__(self, states: list[_State]) -> None:
        self.states = _States(states)
        self.services = _Services()
        self.data = {}

    def async_create_task(self, coro, *, name: str) -> None:
        asyncio.run(coro)


class _PrivateHacsRepository:
    """HACS internals that PowerSync must never call or mutate."""

    def __init__(self) -> None:
        self.refresh_count = 0
        self.content = types.SimpleNamespace(
            path=types.SimpleNamespace(remote="custom_components")
        )

    async def update_repository(
        self,
        *,
        ignore_issues: bool = False,
        force: bool = False,
    ) -> None:
        self.refresh_count += 1
        self.content.path.remote = "custom_components/None"
        raise RuntimeError("HACS repository tree is not initialized")


def test_auto_update_time_normalizes_hhmm_and_hhmmss():
    assert auto_update.normalize_auto_update_time("3:05") == "03:05"
    assert auto_update.normalize_auto_update_time("03:05:30") == "03:05"


def test_auto_update_time_rejects_out_of_range_values():
    try:
        auto_update.parse_auto_update_time("24:00")
    except ValueError:
        pass
    else:
        raise AssertionError("Expected invalid hour to raise ValueError")


def test_find_power_sync_update_entities_requires_install_capability():
    hass = _Hass([
        _State(
            "update.power_sync_update",
            "on",
            {"friendly_name": "PowerSync Update", "supported_features": 16},
        ),
        _State(
            "update.tesla_amber_sync_update",
            "on",
            {"friendly_name": "Tesla Amber Sync", "supported_features": 1},
        ),
        _State(
            "update.other_addon_update",
            "on",
            {"friendly_name": "Other Add-on", "supported_features": 1},
        ),
    ])

    assert auto_update.find_power_sync_update_entities(hass) == [
        "update.tesla_amber_sync_update",
    ]
    assert auto_update.find_power_sync_update_entities(
        hass,
        require_install=False,
    ) == [
        "update.power_sync_update",
        "update.tesla_amber_sync_update",
    ]


def _marketplace_state(state: str = "off", **attrs) -> _State:
    return _State(
        "update.powersync",
        state,
        {
            "friendly_name": "PowerSync",
            "supported_features": 23,
            "installed_version": "v2.12.2213",
            "latest_version": "v2.12.2213",
            **attrs,
        },
    )


def test_only_marketplace_or_hacs_entities_are_candidates(installation):
    """PowerSync's own entity and bridge firmware do not download PowerSync."""
    installation.platforms = {
        "update.powersync": "marketplace",
        "update.powersync_update": "power_sync",
        "update.powersync_ble_firmware": "esphome",
    }
    hass = _Hass([
        _State(entity_id, "on", {"friendly_name": "PowerSync", "supported_features": 19})
        for entity_id in installation.platforms
    ])

    assert auto_update.find_power_sync_update_entities(hass) == ["update.powersync"]
    assert auto_update.find_update_provider(hass).entity_id == "update.powersync"


@pytest.mark.parametrize(
    ("platform", "state"),
    [
        (None, _marketplace_state()),
        ("marketplace", _marketplace_state("unavailable")),
        ("hacs", _marketplace_state(supported_features=1)),
    ],
)
def test_no_update_provider_unless_it_can_install_a_release(
    installation, platform, state
):
    if platform:
        installation.platforms = {state.entity_id: platform}
    assert auto_update.find_update_provider(_Hass([state])) is None


@pytest.mark.parametrize("on_disk", ["2.12.2213", "2.12.2212", None])
def test_download_waiting_for_restart_is_finished_overnight(
    installation, monkeypatch, on_disk
):
    """The Marketplace shows a downloaded update as done before the restart."""

    async def _nothing_newer(hass):
        return None

    async def _no_wait(seconds):
        return None

    monkeypatch.setattr(
        auto_update, "async_get_latest_published_release", _nothing_newer
    )
    monkeypatch.setattr(auto_update.asyncio, "sleep", _no_wait)
    installation.platforms = {"update.powersync": "marketplace"}
    installation.running = "2.12.2212"
    installation.on_disk = on_disk

    result = asyncio.run(
        auto_update.async_install_power_sync_update(_Hass([_marketplace_state()]))
    )

    assert result == (
        auto_update.AutoUpdateInstallResult(
            entity_id="update.powersync",
            action=auto_update.AUTO_UPDATE_ACTION_PENDING_RESTART,
        )
        if on_disk == "2.12.2213"
        else None
    )


def test_install_does_not_mutate_hacs_repository_internals():
    state = _State(
        "update.power_sync_update",
        "on",
        {
            "friendly_name": "PowerSync Update",
            "supported_features": 1,
            "installed_version": "2.12.272",
            "latest_version": "2.12.273",
        },
    )
    hass = _Hass([state])
    repository = _PrivateHacsRepository()
    hass.data["hacs"] = types.SimpleNamespace(
        repositories=types.SimpleNamespace(list_downloaded=[repository])
    )

    result = asyncio.run(auto_update.async_install_power_sync_update(hass))

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.power_sync_update",
        action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert repository.refresh_count == 0
    assert repository.content.path.remote == "custom_components"
    assert (
        "update",
        "install",
        {"entity_id": "update.power_sync_update"},
        True,
    ) in hass.services.calls


def test_install_handles_hacs_pending_restart_without_reinstalling():
    state = _State(
        "update.power_sync_update",
        "off",
        {
            "friendly_name": "PowerSync Update",
            "supported_features": 1,
            "installed_version": "2.12.273",
            "latest_version": "2.12.273",
            "release_summary": "Restart of Home Assistant required",
        },
    )
    hass = _Hass([state])

    result = asyncio.run(auto_update.async_install_power_sync_update(hass))

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.power_sync_update",
        action=auto_update.AUTO_UPDATE_ACTION_PENDING_RESTART,
    )
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_install_uses_published_tag_when_hacs_metadata_stays_stale():
    """A generic entity refresh must not hide a newly published release."""
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 3,
            "installed_version": "2.12.1238",
            "latest_version": "2.12.1238",
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        return auto_update.PublishedRelease("v2.12.1246", "2.12.1246")

    original_release_lookup = auto_update.async_get_latest_published_release
    auto_update.async_get_latest_published_release = _published_release
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.powersync_update",
        action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert hass.services.calls == [
        (
            "homeassistant",
            "update_entity",
            {"entity_id": ["update.powersync_update"]},
            True,
        ),
        (
            "update",
            "install",
            {
                "entity_id": "update.powersync_update",
                "version": "v2.12.1246",
            },
            True,
        ),
    ]


@pytest.mark.parametrize(
    ("features", "installed", "listed", "published", "expected_version"),
    [
        # HACS cached 2.12.2173 while 2.12.2186 was already published (#480).
        (3, "2.12.2171", "2.12.2173", "2.12.2186", "v2.12.2186"),
        (3, "2.12.2171", "2.12.2186", "2.12.2186", None),
        # A newer listed version (e.g. a beta) is never downgraded.
        (3, "2.12.2171", "2.12.2190", "2.12.2186", None),
        # Lookup unavailable, no version support, or branch tracking.
        (3, "2.12.2171", "2.12.2173", None, None),
        (1, "2.12.2171", "2.12.2173", "2.12.2186", None),
        (3, "abc1234", "def5678", "2.12.2186", None),
    ],
)
def test_pending_hacs_update_installs_newest_published_release(
    monkeypatch, features, installed, listed, published, expected_version
):
    state = _State(
        "update.powersync_update",
        "on",
        {
            "friendly_name": "PowerSync update",
            "supported_features": features,
            "installed_version": installed,
            "latest_version": listed,
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        if published is None:
            return None
        return auto_update.PublishedRelease(f"v{published}", published)

    monkeypatch.setattr(
        auto_update, "async_get_latest_published_release", _published_release
    )
    result = asyncio.run(auto_update.async_install_power_sync_update(hass))

    expected = {"entity_id": "update.powersync_update"}
    if expected_version:
        expected["version"] = expected_version
    assert result.action == auto_update.AUTO_UPDATE_ACTION_INSTALLED
    assert [
        data for domain, service, data, _ in hass.services.calls
        if (domain, service) == ("update", "install")
    ] == [expected]


def test_malformed_release_response_is_treated_as_unavailable(monkeypatch):
    """A bad GitHub reply must not stop the listed update installing."""

    class _Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def json(self):
            raise ValueError("not JSON")

    helper = types.ModuleType("homeassistant.helpers.aiohttp_client")
    helper.async_get_clientsession = lambda _hass: types.SimpleNamespace(
        get=lambda *_args, **_kwargs: _Response()
    )
    monkeypatch.setitem(sys.modules, helper.__name__, helper)

    assert asyncio.run(auto_update.async_get_latest_published_release(None)) is None


def test_stale_hacs_metadata_fails_closed_without_specific_version_support():
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 1,
            "installed_version": "2.12.1238",
            "latest_version": "2.12.1238",
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        return auto_update.PublishedRelease("v2.12.1246", "2.12.1246")

    original_release_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    original_interval = auto_update.HACS_REFRESH_INTERVAL_S
    auto_update.async_get_latest_published_release = _published_release
    auto_update.HACS_REFRESH_RETRIES = 1
    auto_update.HACS_REFRESH_INTERVAL_S = 0
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup
        auto_update.HACS_REFRESH_RETRIES = original_retries
        auto_update.HACS_REFRESH_INTERVAL_S = original_interval

    assert result is None
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_stale_hacs_metadata_does_not_install_a_non_newer_release():
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 3,
            "installed_version": "2.12.1246",
            "latest_version": "2.12.1246",
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        return auto_update.PublishedRelease("v2.12.1246", "2.12.1246")

    original_release_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    auto_update.async_get_latest_published_release = _published_release
    auto_update.HACS_REFRESH_RETRIES = 1
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup
        auto_update.HACS_REFRESH_RETRIES = original_retries

    assert result is None
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_stale_hacs_metadata_fails_closed_when_release_lookup_is_unavailable():
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 3,
            "installed_version": "2.12.1238",
            "latest_version": "2.12.1238",
        },
    )
    hass = _Hass([state])

    async def _unavailable_release(_hass):
        return None

    original_release_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    auto_update.async_get_latest_published_release = _unavailable_release
    auto_update.HACS_REFRESH_RETRIES = 1
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup
        auto_update.HACS_REFRESH_RETRIES = original_retries

    assert result is None
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_install_retries_when_hacs_entity_appears_after_scheduler_starts():
    state = _State(
        "update.power_sync_update",
        "on",
        {
            "friendly_name": "PowerSync Update",
            "supported_features": 1,
            "installed_version": "2.12.1231",
            "latest_version": "2.12.1232",
        },
    )

    class _DelayedStates(_States):
        def __init__(self) -> None:
            super().__init__([state])
            self.discovery_count = 0

        def async_all(self, domain: str) -> list[_State]:
            assert domain == "update"
            self.discovery_count += 1
            return [] if self.discovery_count == 1 else self._states

    hass = _Hass([])
    hass.states = _DelayedStates()
    original_interval = auto_update.HACS_REFRESH_INTERVAL_S
    auto_update.HACS_REFRESH_INTERVAL_S = 0
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.HACS_REFRESH_INTERVAL_S = original_interval

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.power_sync_update",
        action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert hass.states.discovery_count == 2


def test_scheduler_dispatches_state_refresh_for_already_ran_decision():
    captured: dict[str, object] = {}

    class _Entry:
        entry_id = "ticket-213"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "09:40",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return {"last_run_date": "2026-09-04"}

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    original_send = auto_update.async_dispatcher_send
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    auto_update.async_dispatcher_send = (
        lambda hass, signal: captured.setdefault("signals", []).append(signal)
    )
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        captured["callback"](datetime(2026, 9, 4, 9, 40))
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker
        auto_update.async_dispatcher_send = original_send

    entry_data = hass.data["power_sync"]["ticket-213"]
    assert entry_data["auto_update_last_check_decision"] == "already_ran_today"
    assert captured["signals"] == ["power_sync_ticket-213_auto_update_state"]


def test_scheduler_keeps_late_evening_window_across_midnight():
    captured: dict[str, object] = {}
    runs: list[date] = []

    class _Entry:
        entry_id = "ticket-401"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "23:00",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return {"last_run_date": "2026-09-04"}

    async def _record_run(_hass, _entry, _store, *, scheduled_date):
        runs.append(scheduled_date)

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    original_run = auto_update.async_run_power_sync_auto_update
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    auto_update.async_run_power_sync_auto_update = _record_run
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        callback = captured["callback"]
        callback(datetime(2026, 9, 6, 0, 30))
        assert hass.data["power_sync"]["ticket-401"][
            "auto_update_last_check_decision"
        ] == "triggered"
        callback(datetime(2026, 9, 6, 23, 0))
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker
        auto_update.async_run_power_sync_auto_update = original_run

    assert runs == [date(2026, 9, 5), date(2026, 9, 6)]


def test_scheduler_keeps_before_and_end_boundaries_for_late_evening_slot():
    captured: dict[str, object] = {}

    class _Entry:
        entry_id = "ticket-401-boundaries"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "23:00",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return None

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        callback = captured["callback"]
        callback(datetime(2026, 9, 5, 22, 59))
        assert hass.data["power_sync"]["ticket-401-boundaries"][
            "auto_update_last_check_decision"
        ] == "before_window"
        callback(datetime(2026, 9, 6, 3, 0))
        assert hass.data["power_sync"]["ticket-401-boundaries"][
            "auto_update_last_check_decision"
        ] == "before_window"
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker


def test_scheduler_does_not_repeat_persisted_prior_evening_slot_after_midnight():
    captured: dict[str, object] = {}

    class _Entry:
        entry_id = "ticket-401-persisted"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "23:00",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return {"last_run_date": "2026-09-05"}

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        captured["callback"](datetime(2026, 9, 6, 0, 30))
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker

    assert hass.data["power_sync"]["ticket-401-persisted"][
        "auto_update_last_check_decision"
    ] == "already_ran_today"


def test_auto_update_runner_persists_logical_scheduled_date():
    class _RunStore:
        saved: dict | None = None

        async def async_save(self, data):
            self.saved = data

    async def _no_update(_hass):
        return None

    original_install = auto_update.async_install_power_sync_update
    auto_update.async_install_power_sync_update = _no_update
    try:
        store = _RunStore()
        asyncio.run(
            auto_update.async_run_power_sync_auto_update(
                _Hass([]),
                types.SimpleNamespace(entry_id="ticket-401"),
                store,
                scheduled_date=date(2026, 9, 5),
            )
        )
    finally:
        auto_update.async_install_power_sync_update = original_install

    assert store.saved == {"last_run_date": "2026-09-05"}


def _stub_issue_registry(monkeypatch):
    calls: list[tuple] = []
    ir = types.ModuleType("homeassistant.helpers.issue_registry")

    class _Severity(enum.Enum):
        WARNING = "warning"

    ir.IssueSeverity = _Severity
    ir.async_create_issue = lambda hass, domain, issue_id, **kw: calls.append(
        ("create", domain, issue_id, kw)
    )
    ir.async_delete_issue = lambda hass, domain, issue_id: calls.append(
        ("delete", domain, issue_id)
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.issue_registry", ir)
    monkeypatch.setattr(_ha_helpers, "issue_registry", ir, raising=False)
    return calls


class _NoopStore:
    async def async_save(self, data):
        return None


def test_failed_overnight_install_raises_repairs_notice_and_success_clears_it(
    monkeypatch,
):
    calls = _stub_issue_registry(monkeypatch)

    async def _refused(_hass):
        raise RuntimeError(
            "Open the Marketplace and read the warning first, installing "
            "and updating work once it is accepted"
        )

    monkeypatch.setattr(auto_update, "async_install_power_sync_update", _refused)
    entry = types.SimpleNamespace(entry_id="nightly")
    hass = _Hass([])
    asyncio.run(auto_update.async_run_power_sync_auto_update(hass, entry, _NoopStore()))

    assert hass.data["power_sync"]["nightly"]["auto_update_last_result"] == "error"
    assert len(calls) == 1
    kind, domain, issue_id, kwargs = calls[0]
    assert (kind, domain, issue_id) == ("create", "power_sync", "auto_update_failed")
    assert kwargs["translation_key"] == "auto_update_failed"
    assert "read the warning first" in kwargs["translation_placeholders"]["error"]

    async def _nothing_new(_hass):
        return None

    monkeypatch.setattr(auto_update, "async_install_power_sync_update", _nothing_new)
    # No update entity found: updating hasn't been shown to work, keep it.
    asyncio.run(auto_update.async_run_power_sync_auto_update(hass, entry, _NoopStore()))
    assert len(calls) == 1

    hass.states = _States([_State(
        "update.tesla_amber_sync_update", "off",
        {"friendly_name": "Tesla Amber Sync", "supported_features": 1},
    )])
    asyncio.run(auto_update.async_run_power_sync_auto_update(hass, entry, _NoopStore()))
    assert calls[-1] == ("delete", "power_sync", "auto_update_failed")


def test_repairs_notice_failure_never_breaks_the_run(monkeypatch):
    calls = _stub_issue_registry(monkeypatch)

    def _broken(*args, **kwargs):
        raise RuntimeError("issue registry unavailable")

    sys.modules["homeassistant.helpers.issue_registry"].async_create_issue = _broken

    async def _refused(_hass):
        raise RuntimeError("x" * 1000)

    monkeypatch.setattr(auto_update, "async_install_power_sync_update", _refused)
    entry = types.SimpleNamespace(entry_id="nightly")
    hass = _Hass([])
    asyncio.run(auto_update.async_run_power_sync_auto_update(hass, entry, _NoopStore()))
    assert hass.data["power_sync"]["nightly"]["auto_update_last_result"] == "error"
    assert calls == []


def test_repairs_notice_error_text_is_bounded(monkeypatch):
    calls = _stub_issue_registry(monkeypatch)

    async def _refused(_hass):
        raise RuntimeError("line one\n" + "x" * 1000)

    monkeypatch.setattr(auto_update, "async_install_power_sync_update", _refused)
    asyncio.run(auto_update.async_run_power_sync_auto_update(
        _Hass([]), types.SimpleNamespace(entry_id="nightly"), _NoopStore()))
    error = calls[0][3]["translation_placeholders"]["error"]
    assert len(error) == auto_update.AUTO_UPDATE_ERROR_MAX_CHARS
    assert error.startswith("line one x") and error.endswith("…")
