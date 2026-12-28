"""Test the DeviceControllerQuery → PowerwallSnapshot mapper."""

from __future__ import annotations

import asyncio
import pytest
from datetime import datetime, timedelta, timezone
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
PKG = "power_sync_dcq_test"
LOCAL_PKG = f"{PKG}.powerwall_local"


def _ensure_test_package() -> None:
    if PKG in sys.modules:
        return
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(ROOT)]
    sys.modules[PKG] = pkg
    local = types.ModuleType(LOCAL_PKG)
    local.__path__ = [str(ROOT / "powerwall_local")]
    sys.modules[LOCAL_PKG] = local


def _load_module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_ensure_test_package()
# Stub Home Assistant modules for the local coordinator import.
ha_config_entries = types.ModuleType("homeassistant.config_entries")
ha_core = types.ModuleType("homeassistant.core")
ha_update = types.ModuleType("homeassistant.helpers.update_coordinator")
ha_dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")

ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
ha_core.HomeAssistant = type("HomeAssistant", (), {})


class _DataUpdateCoordinator:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, *args, **kwargs):
        self.hass = hass
        self.data = None

    def async_add_listener(self, *args, **kwargs):
        return lambda: None


ha_update.DataUpdateCoordinator = _DataUpdateCoordinator
ha_update.UpdateFailed = Exception
ha_dispatcher.async_dispatcher_send = lambda *args, **kwargs: None
sys.modules["homeassistant.config_entries"] = ha_config_entries
sys.modules["homeassistant.core"] = ha_core
sys.modules["homeassistant.helpers.update_coordinator"] = ha_update
sys.modules["homeassistant.helpers.dispatcher"] = ha_dispatcher

const_stub = types.ModuleType(f"{PKG}.const")
const_stub.CONF_POWERWALL_LOCAL_PAIRED = "powerwall_local_paired"
const_stub.DOMAIN = "power_sync"
const_stub.POWERWALL_LOCAL_POLL_INTERVAL = 5
const_stub.TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS = 30
sys.modules[f"{PKG}.const"] = const_stub

# Stub modules the client imports but the test doesn't exercise.
exceptions_stub = types.ModuleType(f"{LOCAL_PKG}.exceptions")
class _PowerwallLocalError(Exception):
    pass
class _PowerwallUnreachableError(_PowerwallLocalError):
    pass
class _PowerwallAuthError(_PowerwallLocalError):
    pass
class _PowerwallPairingError(_PowerwallLocalError):
    pass
class _PowerwallSignatureError(_PowerwallLocalError):
    pass
exceptions_stub.PowerwallLocalError = _PowerwallLocalError
exceptions_stub.PowerwallUnreachableError = _PowerwallUnreachableError
exceptions_stub.PowerwallAuthError = _PowerwallAuthError
exceptions_stub.PowerwallPairingError = _PowerwallPairingError
exceptions_stub.PowerwallSignatureError = _PowerwallSignatureError
sys.modules[f"{LOCAL_PKG}.exceptions"] = exceptions_stub

# Stub fleet_api_bms — _snapshot_from_dcq doesn't use it, but client imports it.
fleet_stub = types.ModuleType(f"{LOCAL_PKG}.fleet_api_bms")
fleet_stub.build_device_controller_query_envelope = lambda din: b""
fleet_stub.parse_device_controller_response = lambda b: None
fleet_stub.device_command_body = lambda base, din, signed: {}
fleet_stub.is_teslemetry_base = lambda base: False
sys.modules[f"{LOCAL_PKG}.fleet_api_bms"] = fleet_stub

# Stub signaling.
signaling_stub = types.ModuleType(f"{LOCAL_PKG}.signaling")
class _TeslaSignalingClient:
    def __init__(self, *a, **kw):
        pass
signaling_stub.TeslaSignalingClient = _TeslaSignalingClient
sys.modules[f"{LOCAL_PKG}.signaling"] = signaling_stub

# Stub transport — just enough to not blow up the client import.
transport_stub = types.ModuleType(f"{LOCAL_PKG}.transport")
class _TEDAPIv1rTransport:
    def __init__(self, *a, **kw):
        pass
    @property
    def din(self):
        return None
transport_stub.TEDAPIv1rTransport = _TEDAPIv1rTransport
sys.modules[f"{LOCAL_PKG}.transport"] = transport_stub

client_mod = _load_module(
    f"{LOCAL_PKG}.client",
    ROOT / "powerwall_local" / "client.py",
)
normalization_mod = sys.modules[f"{LOCAL_PKG}.normalization"]
coordinator_mod = _load_module(
    f"{LOCAL_PKG}.coordinator",
    ROOT / "powerwall_local" / "coordinator.py",
)
calibration_mod = sys.modules[f"{PKG}.tesla_calibration"]


@pytest.mark.asyncio
@pytest.mark.parametrize("listener_removed", [False, True])
@pytest.mark.parametrize("concurrent", [False, True])
async def test_shutdown_completes_after_entry_listener_removal(listener_removed, concurrent):
    """HA can remove entry listeners before explicit local shutdown/unpair."""
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    listeners = {} if listener_removed else {1: object()}
    removals = []

    def unsubscribe():
        removals.append(1)
        del listeners[1]

    coord._keepalive_unsub = unsubscribe
    notification = asyncio.create_task(asyncio.Event().wait())
    diagnostic = asyncio.create_task(asyncio.Event().wait())
    components = asyncio.create_task(asyncio.Event().wait())
    coord._calibration_notification_tasks = {notification}
    coord._v1r_diagnostics_task = diagnostic
    coord._v1r_components_task = components
    await asyncio.sleep(0)
    try:
        if concurrent:
            await asyncio.gather(coord.async_shutdown(), coord.async_shutdown())
        else:
            await coord.async_shutdown()
            await coord.async_shutdown()
        assert not listeners
        assert removals == [1]
        assert coord._keepalive_unsub is None
        assert notification.cancelled()
        assert diagnostic.cancelled()
        assert components.cancelled()
        assert not coord._calibration_notification_tasks
    finally:
        for task in (notification, diagnostic, components):
            task.cancel()
        await asyncio.gather(notification, diagnostic, components, return_exceptions=True)


@pytest.mark.asyncio
async def test_unpair_clears_runtime_after_listener_already_removed():
    """Exercise admitted unpair through local coordinator shutdown.

    Pairing recovery admission is covered by test_powerwall_pairing_recovery.
    """
    import ast

    tree = ast.parse((ROOT / "powerwall_local" / "views.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
               and n.name == "PowerwallPairUnpairView")
    post = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef)
                and n.name == "_post")
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord._keepalive_unsub = lambda: {}.pop(1)
    runtime = {"coordinator": coord, "client": object(), "pairing_manager": None}
    entry = SimpleNamespace(data={"keep": "value", "powerwall_local_paired": True})
    updates = []
    hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_update_entry=lambda entry, **kwargs: updates.append(kwargs)))
    namespace = {"_get_entry": lambda hass: entry, "_runtime": lambda hass, entry: runtime,
                 "web": SimpleNamespace(json_response=lambda payload, **kwargs: payload)}
    for node in ast.walk(post):
        if isinstance(node, ast.Name) and node.id.startswith("CONF_"):
            namespace[node.id] = node.id.removeprefix("CONF_").lower()
    post.returns = None
    for arg in post.args.args:
        arg.annotation = None
    exec(compile(ast.Module(body=[post], type_ignores=[]), "<unpair>", "exec"), namespace)
    result = await namespace["_post"](SimpleNamespace(_hass=hass), None, entry)
    assert result == {"success": True}
    assert runtime == {"coordinator": None, "client": None, "pairing_manager": None}
    assert updates == [{"data": {"keep": "value"}}]
    assert coord.update_interval is None


def test_loopback_host_is_not_treated_as_local_access():
    assert client_mod.is_loopback_host("127.0.0.1")
    assert client_mod.is_loopback_host("localhost")
    assert client_mod.is_loopback_host("::1")
    assert not client_mod.is_loopback_host("192.168.1.50")


def test_calibration_alert_matching_is_firmware_tolerant_and_specific():
    matches = calibration_mod.powerwall_calibration_alert_active

    assert matches(["BatteryCalibration"])
    assert matches(["battery_calibration"])
    assert matches([{"alert_name": "BATTERY-CALIBRATION"}])
    # Gateways that queue a calibration raise CalibrationRequested and then
    # drain the battery against owner force-charge commands.
    assert matches(["CalibrationRequested"])
    assert matches(["SiteMinPowerLimited", "CalibrationRequested", "EVSEMIA"])
    assert matches([{"name": "calibration_requested"}])
    assert not matches(["EnergyAccumulatorIrrational", "ChargeOnlyFromSolarOverride"])
    assert not matches(["SiteMinPowerLimited"])
    assert not matches({"name": "BatteryCalibration"})
    assert not matches(None)


def test_local_backup_reserve_readback_subtracts_hidden_reserve():
    normalize = normalization_mod.normalize_local_backup_reserve_percent

    assert normalize(0) == 0
    assert normalize(5) == 0
    assert normalize(10) == 5
    assert normalize(15) == 10
    assert normalize(100) == 100


def test_local_backup_reserve_readback_uses_detected_hidden_reserve():
    normalize = normalization_mod.normalize_local_backup_reserve_percent

    assert normalize(10, 10) == 0
    assert normalize(15, 10) == 5
    assert normalize(30, 10) == 20


def test_local_backup_reserve_write_adds_hidden_reserve():
    to_local = normalization_mod.local_backup_reserve_write_percent

    assert to_local(0) == 5
    assert to_local(5) == 10
    assert to_local(10) == 15
    assert to_local(80) == 85
    assert to_local(100) == 100


def test_local_backup_reserve_write_uses_detected_hidden_reserve():
    to_local = normalization_mod.local_backup_reserve_write_percent

    assert to_local(0, 10) == 10
    assert to_local(5, 10) == 15
    assert to_local(80, 10) == 90
    assert to_local(100, 10) == 100


def test_local_backup_reserve_offset_detected_from_local_and_cloud_readbacks():
    detect = normalization_mod.detect_local_backup_reserve_offset

    assert detect(10, 5) == 5
    assert detect(15, 5) == 10
    assert detect(5, 5) == 0
    assert detect(100, 80) is None
    assert detect(5, 10) is None
    assert detect(40, 5) is None


def test_cloud_only_client_does_not_poll_loopback_gateway():
    client = client_mod.PowerwallLocalClient(
        "127.0.0.1",
        version=client_mod.PowerwallVersion.PW3,
        private_key_pem=b"dummy",
        din="DIN123",
        local_access_enabled=True,
    )

    try:
        asyncio.run(client.get_snapshot())
    except exceptions_stub.PowerwallUnreachableError as err:
        assert "gateway IP" in str(err)
    else:
        raise AssertionError("loopback gateway host should not be polled")


def test_coordinator_skips_poll_when_local_access_disabled():
    class _NoLocalClient:
        local_access_enabled = False

        async def get_snapshot(self):
            raise AssertionError("disabled local client should not be polled")

    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord._client = _NoLocalClient()

    assert asyncio.run(coord._async_update_data()) is None


class _FakeLocalClient:
    """A local client that always returns a fresh (but still stale-basis,
    per PW-4) snapshot -- exercises _async_update_data's freshness stamp."""

    local_access_enabled = True

    async def get_snapshot(self):
        return client_mod.PowerwallSnapshot(
            soc=50.0,
            solar_w=0.0,
            battery_w=0.0,
            grid_w=0.0,
            load_w=0.0,
            grid_status="SystemGridConnected",
            operation_mode="self_consumption",
            backup_reserve_percent=10,
            raw={},
        )


def _make_poll_coordinator(entry_data: dict) -> "coordinator_mod.PowerwallLocalCoordinator":
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    coord._entry_id = "entry-1"
    coord._client = _FakeLocalClient()
    coord._consecutive_failures = 0
    coord._last_success_ts = 100.0
    coord._last_success_monotonic = 100.0
    return coord


def test_coordinator_skips_freshness_restamp_after_cloud_fallback_write():
    """PW-4 residual closure, part B: a poll that immediately follows a
    failed-local/succeeded-cloud write must not re-stamp _last_success_ts,
    because it is re-fetching the gateway's still-stale (unwritten) local
    snapshot -- stamping it fresh would make battery_controller's 30s
    LIVE-trust window treat the stale reserve as trustworthy.

    HD-26: the PW-4 skip must gate the monotonic stamp identically to the
    wall-clock stamp, since freshness consumers now compare monotonic time."""
    entry_data = {"powerwall_local_cloud_fallback_pending": True}
    coord = _make_poll_coordinator(entry_data)

    asyncio.run(coord._async_update_data())

    assert coord._last_success_ts == 100.0
    assert coord._last_success_monotonic == 100.0
    assert "powerwall_local_cloud_fallback_pending" not in entry_data


def test_coordinator_restamps_freshness_on_next_poll_after_marker_consumed():
    """The very next periodic poll (no marker set) must restamp normally --
    the self-correction the registry note describes."""
    entry_data = {"powerwall_local_cloud_fallback_pending": True}
    coord = _make_poll_coordinator(entry_data)

    asyncio.run(coord._async_update_data())
    assert coord._last_success_ts == 100.0
    assert coord._last_success_monotonic == 100.0

    asyncio.run(coord._async_update_data())
    assert coord._last_success_ts != 100.0
    assert coord._last_success_ts is not None
    assert coord._last_success_monotonic != 100.0
    assert coord._last_success_monotonic is not None


def test_coordinator_restamps_freshness_when_no_fallback_pending():
    entry_data: dict = {}
    coord = _make_poll_coordinator(entry_data)

    asyncio.run(coord._async_update_data())

    assert coord._last_success_ts != 100.0
    assert coord._last_success_ts is not None
    assert coord._last_success_monotonic != 100.0
    assert coord._last_success_monotonic is not None


def test_v1r_diagnostics_refresh_publishes_without_replacing_snapshot():
    class _DiagnosticsClient:
        async def get_v1r_diagnostics(self):
            return {
                "system_info": {"firmware_version": "24.44.0"},
                "networking": {"wifi": {"active_route": True}},
                "internet": {"wifi": {"connectivity": {"internet": True}}},
            }

    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord._client = _DiagnosticsClient()
    coord._v1r_diagnostics = {
        "available": False,
        "last_success_ts": None,
        "system_info": None,
        "networking": None,
        "internet": None,
    }
    coord.data = object()
    listener_calls = []
    coord.async_update_listeners = lambda: listener_calls.append(True)

    asyncio.run(coord._async_refresh_v1r_diagnostics())

    assert coord.data is not None
    assert coord._v1r_diagnostics["available"] is True
    assert coord._v1r_diagnostics["system_info"]["firmware_version"] == "24.44.0"
    assert coord._v1r_diagnostics["error"] is None
    assert listener_calls == [True]


def test_v1r_diagnostics_failure_clears_stale_values_and_marks_unavailable():
    class _FailingDiagnosticsClient:
        async def get_v1r_diagnostics(self):
            raise RuntimeError("gateway busy")

    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord._client = _FailingDiagnosticsClient()
    coord._v1r_diagnostics = {
        "available": True,
        "last_success_ts": 123.0,
        "system_info": {"firmware_version": "24.44.0"},
        "networking": None,
        "internet": None,
    }
    coord.async_update_listeners = lambda: None

    asyncio.run(coord._async_refresh_v1r_diagnostics())

    assert coord._v1r_diagnostics["available"] is False
    assert coord._v1r_diagnostics["last_success_ts"] == 123.0
    assert coord._v1r_diagnostics["system_info"] is None
    assert coord._v1r_diagnostics["error"] == "gateway busy"


def test_v1r_diagnostics_partial_success_keeps_working_endpoints():
    class _PartialDiagnosticsClient:
        async def get_v1r_diagnostics(self):
            return {
                "system_info": None,
                "networking": {"wifi": {"active_route": True}},
                "internet": {"wifi": {"connectivity": {"internet": True}}},
                "errors": {"system_info": "unsupported field"},
            }

    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord._client = _PartialDiagnosticsClient()
    coord._v1r_diagnostics = {}
    coord.async_update_listeners = lambda: None

    asyncio.run(coord._async_refresh_v1r_diagnostics())

    assert coord._v1r_diagnostics["available"] is True
    assert coord._v1r_diagnostics["system_info"] is None
    assert coord._v1r_diagnostics["networking"]["wifi"]["active_route"] is True
    assert "system_info: unsupported field" in coord._v1r_diagnostics["error"]


@pytest.mark.asyncio
async def test_failed_dcq_polls_retry_independent_diagnostics_at_bounded_interval(monkeypatch):
    """A failed startup diagnostic read must recover even if DCQ stays empty."""
    from unittest.mock import AsyncMock

    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    client = SimpleNamespace(
        local_access_enabled=True,
        get_snapshot=AsyncMock(side_effect=_PowerwallUnreachableError("empty DCQ")),
        get_v1r_diagnostics=AsyncMock(side_effect=[RuntimeError("busy"), {
            "system_info": {"device_type": "Gateway 3"},
            "networking": None, "internet": None, "errors": {},
        }]),
    )
    coord._client = client
    coord._entry_id = "entry"
    coord._consecutive_failures = 0
    coord._v1r_diagnostics = {}
    coord._last_success_ts = None
    snapshot = object()
    coord.data = snapshot
    coord.hass = SimpleNamespace(async_create_task=lambda coro, name: asyncio.create_task(coro, name=name))
    coord.async_update_listeners = lambda: None
    now = 100.0
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now)

    # Reproduce the initial independent attempt scheduled by ensure_coordinator.
    coord._schedule_v1r_diagnostics_if_due()
    await coord._v1r_diagnostics_task
    assert coord._v1r_diagnostics["error"] == "busy"
    for now in (101.0, 399.0, 400.0):
        with pytest.raises(Exception, match="empty DCQ"):
            await coord._async_update_data()
        await coord._v1r_diagnostics_task

    assert client.get_snapshot.await_count == 3
    assert client.get_v1r_diagnostics.await_count == 2
    assert coord._v1r_diagnostics["system_info"] == {"device_type": "Gateway 3"}
    assert coord._v1r_diagnostics["error"] is None
    assert coord.data is snapshot
    assert coord._last_success_ts is None


def _calibration_snapshot(active: bool, alerts=None):
    return client_mod.PowerwallSnapshot(
        soc=50.0,
        solar_w=0.0,
        battery_w=12000.0 if active else 0.0,
        grid_w=-10000.0 if active else 0.0,
        load_w=2000.0,
        grid_status="SystemGridConnected",
        operation_mode="self_consumption",
        backup_reserve_percent=0,
        raw={},
        alerts=(alerts or [{"name": "BatteryCalibration"}]) if active else [],
    )


@pytest.mark.parametrize(
    "active_alerts",
    [
        [{"name": "BatteryCalibration"}],
        # Observed gateway alert set while Tesla drained the battery against
        # an active force charge without ever raising BatteryCalibration.
        [
            {"name": "SiteMinPowerLimited"},
            {"name": "SelfConsumptionReservedLimit"},
            {"name": "ChargeOnlyFromSolarOverride"},
            {"name": "CalibrationRequested"},
            {"name": "EVSEMIA"},
        ],
    ],
    ids=["battery_calibration", "calibration_requested"],
)
def test_local_battery_calibration_alert_sets_and_stably_clears_guard(active_alerts):
    entry_data: dict = {}
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    coord._entry_id = "entry-1"
    notifications: list[bool] = []

    def _notify(*, started: bool):
        notifications.append(started)

    coord._schedule_calibration_transition_notification = _notify
    _arm_takeover(entry_data)

    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(True, active_alerts)))
    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(True, active_alerts)))

    assert entry_data["calibration_suspected"] is True
    assert entry_data["calibration_source"] == "local_alert"
    assert entry_data["calibration_sources"] == ["local_alert"]
    assert entry_data["calibration_detected_at"] is not None
    assert notifications == [True]

    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))
    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))
    assert entry_data["calibration_suspected"] is True

    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))
    assert entry_data["calibration_suspected"] is False
    assert entry_data["calibration_source"] is None
    assert entry_data["calibration_detected_at"] is None
    assert notifications == [True, False]


_LINGERING_REQUEST_ALERTS = [{"name": "SiteMinPowerLimited"}, {"name": "CalibrationRequested"}]


def _calibration_coordinator(entry_data):
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    coord._entry_id = "entry-1"
    notifications: list[bool] = []
    coord._schedule_calibration_transition_notification = (
        lambda *, started: notifications.append(started)
    )
    return coord, notifications


def _sync(coord, active, alerts=None):
    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(active, alerts)))


def _arm_takeover(entry_data):
    """Tesla has discharged against an active PowerSync force charge for 3+ minutes."""
    import time

    entry_data["force_charge_state"] = {"active": True}
    entry_data[calibration_mod.CALIBRATION_TAKEOVER_SINCE_KEY] = (
        time.monotonic() - calibration_mod.CALIBRATION_TAKEOVER_CONFIRM_SECONDS - 1
    )


def test_reset_acknowledges_lingering_calibration_requested_until_it_clears():
    # Ticket 202: CalibrationRequested stayed raised for days before and after
    # Tesla's calibration while the gateway still followed owner commands.
    # The reset service must not be undone by the next two-second poll.
    entry_data: dict = {}
    coord, notifications = _calibration_coordinator(entry_data)

    _arm_takeover(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is True
    assert notifications == [True]

    transition = calibration_mod.clear_calibration_sources(entry_data)
    assert transition.completed is True
    for _ in range(10):
        _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is False
    assert entry_data["calibration_sources"] == []
    assert notifications == [True]

    # An omitted alert payload is not an all-clear and keeps the acknowledgement.
    coord_snapshot = client_mod._snapshot_from_dcq({"control": {"alerts": None}}, None)
    asyncio.run(coord._sync_calibration_alert(coord_snapshot))
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is False

    # Once Tesla clears the request, the next observed takeover pauses again.
    _sync(coord, False)
    _arm_takeover(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is True
    assert notifications == [True, True]


@pytest.mark.parametrize(
    "battery_alerts",
    [
        [{"name": "BatteryCalibration"}],
        [{"name": "CalibrationRequested"}, {"name": "BatteryCalibration"}],
    ],
    ids=["battery_calibration", "both_alerts"],
)
def test_reset_never_acknowledges_battery_calibration(battery_alerts):
    entry_data: dict = {}
    coord, notifications = _calibration_coordinator(entry_data)

    _arm_takeover(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    calibration_mod.clear_calibration_sources(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is False

    # Explicit active calibration re-pauses immediately despite the reset.
    _sync(coord, True, battery_alerts)
    assert entry_data["calibration_suspected"] is True
    assert entry_data["calibration_source"] == "local_alert"
    assert notifications == [True, True]

    # A reset during BatteryCalibration is re-latched on the next poll.
    calibration_mod.clear_calibration_sources(entry_data)
    _sync(coord, True, battery_alerts)
    assert entry_data["calibration_suspected"] is True


def test_reset_without_active_guard_does_not_suppress_next_request():
    entry_data: dict = {}
    coord, _ = _calibration_coordinator(entry_data)
    calibration_mod.clear_calibration_sources(entry_data)
    _arm_takeover(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is True


def test_calibration_requested_alone_never_pauses_a_following_gateway():
    # Ticket 202: the request sat for days while the Powerwall obeyed commands.
    entry_data: dict = {}
    coord, notifications = _calibration_coordinator(entry_data)

    # No PowerSync charge/hold: ordinary discharge is not evidence of takeover.
    for _ in range(5):
        _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert not entry_data.get("calibration_suspected")

    # A force charge that the gateway follows (battery charging) is not either.
    entry_data["force_charge_state"] = {"active": True}
    charging = _calibration_snapshot(True, _LINGERING_REQUEST_ALERTS)
    charging.battery_w = -9000.0
    charging.grid_w = 2000.0
    for _ in range(5):
        asyncio.run(coord._sync_calibration_alert(charging))
    assert not entry_data.get("calibration_suspected")
    assert notifications == []


def test_calibration_requested_takeover_needs_sustained_contradiction():
    import time

    entry_data: dict = {"force_charge_state": {"active": True}}
    coord, notifications = _calibration_coordinator(entry_data)

    # Discharging against the force charge starts the confirmation timer only.
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert not entry_data.get("calibration_suspected")
    since = entry_data[calibration_mod.CALIBRATION_TAKEOVER_SINCE_KEY]

    # A grid outage (islanded) breaks the contradiction and restarts the timer.
    islanded = _calibration_snapshot(True, _LINGERING_REQUEST_ALERTS)
    islanded.grid_status = "SystemIslandedActive"
    asyncio.run(coord._sync_calibration_alert(islanded))
    assert calibration_mod.CALIBRATION_TAKEOVER_SINCE_KEY not in entry_data

    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    entry_data[calibration_mod.CALIBRATION_TAKEOVER_SINCE_KEY] = (
        time.monotonic() - calibration_mod.CALIBRATION_TAKEOVER_CONFIRM_SECONDS - 1
    )
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is True
    assert notifications == [True]
    assert since is not None

    # The pause survives PowerSync releasing its own force charge.
    entry_data["force_charge_state"] = {"active": False}
    for _ in range(5):
        _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is True


def _resting_snapshot(**changes):
    snap = _calibration_snapshot(True, _LINGERING_REQUEST_ALERTS)
    snap.soc = 10.0
    snap.battery_w = -280.0  # observed 0.28 kW trickle while the house imports
    snap.grid_w = 2400.0
    snap.grid_charging_enabled = True
    for key, value in changes.items():
        setattr(snap, key, value)
    return snap


def _confirm_after_window(coord, entry_data, snap):
    import time

    asyncio.run(coord._sync_calibration_alert(snap))
    if calibration_mod.CALIBRATION_TAKEOVER_SINCE_KEY in entry_data:
        entry_data[calibration_mod.CALIBRATION_TAKEOVER_SINCE_KEY] = (
            time.monotonic() - calibration_mod.CALIBRATION_TAKEOVER_CONFIRM_SECONDS - 1
        )
    asyncio.run(coord._sync_calibration_alert(snap))


def test_calibration_requested_takeover_detects_resting_against_force_charge():
    # Tesla app: "Powerwall resting to complete calibration" — the battery sits
    # idle at 10% while a PowerSync force charge is active and grid charging is
    # allowed.
    entry_data: dict = {"force_charge_state": {"active": True}}
    coord, notifications = _calibration_coordinator(entry_data)
    _confirm_after_window(coord, entry_data, _resting_snapshot())
    assert entry_data["calibration_suspected"] is True
    assert notifications == [True]


@pytest.mark.parametrize(
    "force_state, changes",
    [
        ({"active": True}, {"grid_charging_enabled": None}),
        ({"active": True}, {"grid_charging_enabled": False}),
        ({"active": True}, {"soc": 96.0}),
        ({"active": True}, {"battery_w": -3000.0}),
        ({"active": True, "grid_import_target_w": 0}, {}),
        ({"active": True, "power_w": 500}, {}),
        ({"active": False}, {}),
    ],
    ids=[
        "grid_charging_unknown", "grid_charging_disallowed", "nearly_full",
        "charging", "zero_import_target", "small_charge_target", "no_force_charge",
    ],
)
def test_idle_battery_is_not_takeover_when_idle_is_expected(force_state, changes):
    entry_data: dict = {"force_charge_state": force_state}
    coord, notifications = _calibration_coordinator(entry_data)
    _confirm_after_window(coord, entry_data, _resting_snapshot(**changes))
    assert not entry_data.get("calibration_suspected")
    assert notifications == []


def test_idle_battery_under_hold_soc_is_not_takeover():
    entry_data: dict = {"hold_soc_state": {"active": True}}
    coord, notifications = _calibration_coordinator(entry_data)
    _confirm_after_window(coord, entry_data, _resting_snapshot())
    assert not entry_data.get("calibration_suspected")


def test_calibration_requested_takeover_ends_after_drain_and_refill_cycle():
    entry_data: dict = {}
    coord, notifications = _calibration_coordinator(entry_data)
    _arm_takeover(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is True

    low = _calibration_snapshot(True, _LINGERING_REQUEST_ALERTS)
    low.soc = 6.0
    asyncio.run(coord._sync_calibration_alert(low))
    assert entry_data["calibration_suspected"] is True

    # The request lingers after Tesla refilled the battery; control resumes.
    full = _calibration_snapshot(True, _LINGERING_REQUEST_ALERTS)
    full.soc = 99.0
    full.battery_w = -500.0
    entry_data["force_charge_state"] = {"active": False}
    asyncio.run(coord._sync_calibration_alert(full))
    assert entry_data["calibration_suspected"] is False
    assert notifications == [True, False]

    # It stays resumed while the lingering request is obeyed.
    for _ in range(5):
        asyncio.run(coord._sync_calibration_alert(full))
    assert entry_data["calibration_suspected"] is False


def test_calibration_requested_takeover_is_bounded_by_tesla_72_hour_limit():
    import time

    entry_data: dict = {}
    coord, notifications = _calibration_coordinator(entry_data)
    _arm_takeover(entry_data)
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    entry_data["force_charge_state"] = {"active": False}
    latch = entry_data[calibration_mod.CALIBRATION_TAKEOVER_LATCH_KEY]
    latch["since"] = time.time() - calibration_mod.CALIBRATION_TAKEOVER_MAX_SECONDS - 1
    _sync(coord, True, _LINGERING_REQUEST_ALERTS)
    assert entry_data["calibration_suspected"] is False
    assert notifications == [True, False]


def test_battery_calibration_pauses_without_takeover_evidence():
    entry_data: dict = {}
    coord, notifications = _calibration_coordinator(entry_data)
    _sync(coord, True, [{"name": "BatteryCalibration"}])
    assert entry_data["calibration_suspected"] is True
    assert notifications == [True]


def test_request_only_matcher_distinguishes_battery_calibration():
    only = calibration_mod.powerwall_calibration_request_only
    assert only(["CalibrationRequested"])
    assert only([{"name": "calibration_requested"}, {"name": "EVSEMIA"}])
    assert not only(["BatteryCalibration"])
    assert not only(["CalibrationRequested", "BatteryCalibration"])
    assert not only([])
    assert not only(None)


@pytest.mark.parametrize("clear_polls_before_gap", [0, 1, 2])
@pytest.mark.parametrize("alert_data", [None, {}, {"active": None}, {"active": "BatteryCalibration"}])
def test_missing_alert_payload_preserves_calibration_and_requires_fresh_clear_sequence(
    clear_polls_before_gap, alert_data,
):
    entry_data = {}
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    coord._entry_id = "entry-1"
    notifications = []
    coord._schedule_calibration_transition_notification = (
        lambda *, started: notifications.append(started)
    )

    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(True)))
    detected_at = entry_data["calibration_detected_at"]
    for _ in range(clear_polls_before_gap):
        asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))

    # A successful snapshot can still omit the alert field. It is not an
    # authoritative all-clear, even when other local telemetry is available.
    missing = client_mod._snapshot_from_dcq({"control": {"alerts": alert_data}}, None)
    assert missing.alerts is None
    for _ in range(3):
        asyncio.run(coord._sync_calibration_alert(missing))
        assert entry_data["calibration_suspected"] is True
        assert entry_data["calibration_sources"] == ["local_alert"]
        assert entry_data["calibration_detected_at"] == detected_at
        assert entry_data["_calibration_alert_clear_polls"] == 0
        assert notifications == [True]

    # Pre-gap clear readings must not shorten the new confirmation window.
    for _ in range(2):
        asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))
        assert entry_data["calibration_suspected"] is True
    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))
    assert entry_data["calibration_suspected"] is False
    assert notifications == [True, False]


def test_explicit_calibration_alert_supersedes_mode_stick_recovery():
    cancelled: list[bool] = []
    entry_data = {
        "calibration_suspected": True,
        "calibration_source": "mode_stick",
        "calibration_sources": ["mode_stick"],
        "_calibration_sources": ["mode_stick"],
        "_calibration_check_unsub": lambda: cancelled.append(True),
    }
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data}})
    coord._entry_id = "entry-1"

    def _notify(*, started: bool):
        raise AssertionError("already-active calibration must not notify twice")

    coord._schedule_calibration_transition_notification = _notify

    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(True)))

    assert entry_data["calibration_sources"] == ["local_alert"]
    assert entry_data["_calibration_check_unsub"] is None
    assert cancelled == [True]


@pytest.mark.parametrize("raw,cloud,age,offset,pending", [
    (35, 20, 1800, 5, None),
    (35, 30, 0, 5, None),
    (35, 25, 0, 10, None),
    (55, 50, 0, 15, 40),
    (35, None, None, None, None),
    (24, None, None, 10, 14),
    (5, 0, 0, 5, 0),
    (100, 100, 0, 5, 100),
])
def test_coordinator_discards_uncorrelated_reserve_state(raw, cloud, age, offset, pending):
    entry_data = {
        "powerwall_local_low_soe_reserve_pct": offset,
        "powerwall_local_backup_reserve_write_local_pct": raw,
        "powerwall_local_backup_reserve_write_user_pct": pending,
        "tesla_coordinator": SimpleNamespace(
            _site_info_cache={"backup_reserve_percent": cloud},
            _site_info_last_fetch=None if age is None else coordinator_mod.time.monotonic() - age,
        ),
    }
    other_entry = {"powerwall_local_low_soe_reserve_pct": 10}
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(coordinator_mod.PowerwallLocalCoordinator)
    coord.hass = SimpleNamespace(data={"power_sync": {"entry-1": entry_data, "other": other_entry}})
    coord._entry_id = "entry-1"
    snap = SimpleNamespace(backup_reserve_percent=raw - 5,
                           raw={"config": {"site_info": {"backup_reserve_percent": raw}}})
    coord._discard_unverified_backup_reserve(snap)
    assert snap.backup_reserve_percent is None
    assert snap.raw["config"]["site_info"]["backup_reserve_percent"] == raw
    assert list(entry_data) == ["tesla_coordinator"]
    assert other_entry == {"powerwall_local_low_soe_reserve_pct": 10}


def _coordinator_with_snapshot(ev_power_kw: float = 0.0):
    coord = coordinator_mod.PowerwallLocalCoordinator.__new__(
        coordinator_mod.PowerwallLocalCoordinator
    )
    coord.hass = SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {
                    "tesla_coordinator": SimpleNamespace(
                        data={"ev_power": ev_power_kw}
                    )
                }
            }
        }
    )
    coord._entry_id = "entry-1"
    coord._consecutive_failures = 0
    coord._last_success_ts = 123.0
    coord._last_success_monotonic = __import__("time").monotonic()
    coord._needs_repair = False
    coord._client = SimpleNamespace(
        host="gateway.local",
        din="DIN123",
        version=SimpleNamespace(value="tesla-protobuf-v1r2"),
    )
    coord.data = client_mod.PowerwallSnapshot(
        soc=88.0,
        solar_w=3000.0,
        battery_w=-8200.0,
        grid_w=15900.0,
        load_w=10700.0,
        grid_status="SystemGridConnected",
        operation_mode="autonomous",
        backup_reserve_percent=20,
        raw={},
        pw_count=2,
        battery_blocks=[],
        alerts=[],
    )
    return coord


def _sample_dcq() -> dict:
    """A representative DeviceControllerQuery JSON payload."""
    return {
        "control": {
            "meterAggregates": [
                {"location": "site", "realPowerW": 1234.5},
                {"location": "battery", "realPowerW": -2000.0},
                {"location": "solar", "realPowerW": 4500.0},
                {"location": "load", "realPowerW": 3500.0},
            ],
            "systemStatus": {
                "nominalFullPackEnergyWh": 27000.0,
                "nominalEnergyRemainingWh": 8100.0,
            },
            "islanding": {
                "customerIslandMode": "OnGrid",
                "contactorClosed": True,
                "microGridOK": True,
                "gridOK": True,
                "disableReasons": [],
            },
            "alerts": {"active": ["DummyAlert"]},
            "batteryBlocks": [
                {"din": "PW3--SN1", "disableReasons": []},
                {"din": "PW3--SN2", "disableReasons": []},
            ],
            "siteShutdown": {"isShutDown": False, "reasons": []},
        }
    }


def _sample_cfg() -> dict:
    return {
        "site_info": {
            "default_real_mode": "self_consumption",
            "backup_reserve_percent": 15,
            "disallow_charge_from_grid_with_solar_installed": True,
            "customer_preferred_export_rule": "pv_only",
        }
    }


def test_snapshot_from_dcq_full_payload():
    snap = client_mod._snapshot_from_dcq(_sample_dcq(), _sample_cfg())
    assert snap.solar_w == 4500.0
    assert snap.battery_w == -2000.0
    assert snap.grid_w == 1234.5
    assert snap.load_w == 3500.0
    # PowerSync reports Tesla app SOC, scaled across the usable 5-100% range.
    assert snap.soc == 26.31578947368421
    assert snap.grid_status == "SystemGridConnected"
    assert snap.operation_mode == "self_consumption"
    assert snap.backup_reserve_percent is None
    assert snap.grid_charging_enabled is False
    assert snap.grid_export_rule == "pv_only"
    assert snap.pw_count == 2
    assert snap.total_pack_full_wh == 27000.0
    assert snap.total_pack_remaining_wh == 8100.0
    assert snap.battery_blocks is not None and len(snap.battery_blocks) == 2
    assert snap.alerts == [{"name": "DummyAlert"}]


def test_snapshot_from_dcq_missing_meters():
    """Locations the gateway didn't return should map to None, not crash."""
    dcq = _sample_dcq()
    dcq["control"]["meterAggregates"] = [
        {"location": "site", "realPowerW": 100.0},
    ]
    snap = client_mod._snapshot_from_dcq(dcq, _sample_cfg())
    assert snap.grid_w == 100.0
    assert snap.solar_w is None
    assert snap.battery_w is None
    assert snap.load_w is None


def test_snapshot_from_dcq_uppercase_meter_locations():
    """PW3 DCQ can return uppercase meter locations."""
    dcq = _sample_dcq()
    for meter in dcq["control"]["meterAggregates"]:
        meter["location"] = meter["location"].upper()
    snap = client_mod._snapshot_from_dcq(dcq, _sample_cfg())
    assert snap.grid_w == 1234.5
    assert snap.battery_w == -2000.0
    assert snap.solar_w == 4500.0
    assert snap.load_w == 3500.0


def test_snapshot_from_dcq_no_config():
    """A failed config.json read should leave operation_mode/backup_reserve None."""
    snap = client_mod._snapshot_from_dcq(_sample_dcq(), None)
    assert snap.operation_mode is None
    assert snap.backup_reserve_percent is None
    # Other fields still populate from DCQ.
    assert snap.soc == 26.31578947368421
    assert snap.grid_w == 1234.5


def test_local_status_api_load_excludes_observed_ev_power():
    api = _coordinator_with_snapshot(ev_power_kw=7.1).snapshot_as_api()

    assert api["load_w"] == 3600.0
    assert api["raw_load_w"] == 10700.0
    assert api["ev_power_w"] == 7100.0


def test_local_status_api_prefers_complete_site_ev_snapshot_over_zero_coordinator():
    coord = _coordinator_with_snapshot(ev_power_kw=0.0)
    ev_load = sys.modules.get("power_sync_ev_load_dcq")
    if ev_load is None:
        spec = importlib.util.spec_from_file_location(
            "power_sync_ev_load_dcq", ROOT / "ev_load.py"
        )
        assert spec and spec.loader
        ev_load = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = ev_load
        spec.loader.exec_module(ev_load)
    coord.hass.data["power_sync"]["entry-1"]["observed_ev_load_snapshot"] = (
        ev_load.ObservedEvLoadSnapshot(
            power_kw=1.0,
            components=(),
            observed_at=datetime.now(timezone.utc),
            quality=ev_load.EvLoadQuality.COMPLETE,
        )
    )

    api = coord.snapshot_as_api()

    assert api["load_w"] == 9700.0
    assert api["ev_power_w"] == 1000.0
    assert api["home_load_normalization_quality"] == "complete"


def test_local_status_api_reconciles_direct_same_vehicle_stop_and_restart():
    """Ticket #204: local status uses the same VIN-scoped direct observation."""
    ev_load = _load_module(f"{PKG}.ev_load", ROOT / "ev_load.py")
    vehicle_key = "vehicle:5yjtest0000000001"
    observed_at = datetime.now(timezone.utc)

    for cached_power_kw, direct_power_kw, expected_load_w in (
        (7.1, 0.0, 10700.0),
        (0.0, 7.1, 3600.0),
    ):
        coord = _coordinator_with_snapshot(ev_power_kw=direct_power_kw)
        coord.hass.data["power_sync"]["entry-1"][
            "observed_ev_load_snapshot"
        ] = ev_load.ObservedEvLoadSnapshot(
            power_kw=cached_power_kw,
            components=(
                ev_load.EvLoadObservation(
                    physical_load_key=vehicle_key,
                    source_key="cached_vehicle",
                    power_kw=cached_power_kw,
                    observed_at=observed_at,
                    active=cached_power_kw > 0.05,
                    measurement_kind=ev_load.EvMeasurementKind.VEHICLE,
                ),
            ),
            observed_at=observed_at,
            quality=ev_load.EvLoadQuality.COMPLETE,
        )
        coord.hass.data["power_sync"]["entry-1"]["tesla_coordinator"].data[
            "ev_power_fallback_by_physical_key"
        ] = {vehicle_key: direct_power_kw}
        coord.hass.data["power_sync"]["entry-1"]["tesla_coordinator"].data[
            "last_update"
        ] = observed_at

        api = coord.snapshot_as_api()

        assert api["load_w"] == expected_load_w
        assert api["ev_power_w"] == direct_power_kw * 1000.0
        assert api["home_load_normalization_quality"] == "complete"


@pytest.mark.parametrize(
    ("scenario", "expected_load_w", "expected_quality"),
    [
        ("asleep", 3700.0, "complete"),
        ("offline", 3700.0, "complete"),
        ("stale_charging", None, "incomplete"),
    ],
)
def test_local_status_api_ignores_asleep_or_offline_restored_charging_car(
    scenario, expected_load_w, expected_quality,
):
    """W3RT1E: a reload-restored Charging car must not blank V1R Home Load.

    Observation shapes match ``_get_ev_load_observations`` for each case
    (pinned in test_ev_vehicle_status.py); a second car is live at 7 kW.
    """
    ev_load = _load_module(f"{PKG}.ev_load", ROOT / "ev_load.py")
    now = datetime.now(timezone.utc)
    w3rt1e = {
        "asleep": (0.0, now - timedelta(hours=5, minutes=34), False),
        "offline": (None, now, False),
        "stale_charging": (None, now - timedelta(seconds=120), True),
    }[scenario]
    coord = _coordinator_with_snapshot(ev_power_kw=7.0)
    coord.hass.data["power_sync"]["entry-1"][
        "observed_ev_load_snapshot"
    ] = ev_load.aggregate_ev_load(
        [
            ev_load.EvLoadObservation(
                "vehicle:5yjtest0000000201", "5YJTEST0000000201", *w3rt1e,
                ev_load.EvMeasurementKind.VEHICLE,
            ),
            ev_load.EvLoadObservation(
                "vehicle:5yjtest0000000001", "5YJTEST0000000001", 7.0, now, True,
                ev_load.EvMeasurementKind.VEHICLE,
            ),
        ],
        at=now,
    )

    api = coord.snapshot_as_api()

    assert api["raw_load_w"] == 10700.0
    assert api["load_w"] == expected_load_w
    assert api["home_load_normalization_quality"] == expected_quality


def test_local_status_api_load_never_goes_negative_after_ev_subtraction():
    coord = _coordinator_with_snapshot(ev_power_kw=12.0)

    assert coord.snapshot_as_api()["load_w"] == 0.0


def test_local_status_api_exposes_v1r_dcq_status_and_alert_details():
    coord = _coordinator_with_snapshot()
    coord.data.system_island_state = "SystemGridConnected"
    coord.data.total_pack_full_wh = 27000.0
    coord.data.total_pack_remaining_wh = 13500.0
    coord.data.battery_blocks = [{"din": "BATTERY--1"}]
    coord.data.alerts = [
        {
            "name": "BatteryCalibration",
            "severity": "warning",
            "code": "CAL-1",
        }
    ]

    api = coord.snapshot_as_api()

    assert api["system_island_state"] == "SystemGridConnected"
    assert api["pw_count"] == 2
    assert api["total_pack_full_wh"] == 27000.0
    assert api["total_pack_remaining_wh"] == 13500.0
    assert api["battery_blocks"] == [{"din": "BATTERY--1"}]
    assert api["alerts"] == [
        {
            "name": "BatteryCalibration",
            "severity": "warning",
            "code": "CAL-1",
        }
    ]


def test_local_status_api_marks_stale_snapshot_unavailable_when_unreachable():
    coord = _coordinator_with_snapshot()
    coord._consecutive_failures = 2

    api = coord.snapshot_as_api()

    assert api["available"] is False
    assert api["reachable"] is False
    assert api["snapshot_available"] is True
    assert api["soc_percent"] == 88.0


def test_local_status_api_marks_aged_snapshot_unavailable_without_failure():
    coord = _coordinator_with_snapshot()
    coord._last_success_monotonic = 0.0

    api = coord.snapshot_as_api()

    assert api["available"] is False
    assert api["reachable"] is False
    assert api["snapshot_available"] is True


def test_local_status_api_marks_missing_snapshot_unavailable():
    coord = _coordinator_with_snapshot()
    coord.data = None
    coord._consecutive_failures = 1

    api = coord.snapshot_as_api()

    assert api["available"] is False
    assert api["reachable"] is False
    assert api["snapshot_available"] is False


@pytest.mark.parametrize("mode", ["BACKUP", "ISLAND", "Backup", "OffGrid", None, "unexpected-status"])
@pytest.mark.parametrize("closed,grid_ok,expected", [
    (True, True, "SystemGridConnected"),
    (False, False, "SystemIslandedActive"),
    (False, True, "SystemIslandedActive"),
])
def test_snapshot_grid_state_uses_contactor_readback_not_requested_mode(mode, closed, grid_ok, expected):
    """BACKUP is observed on the owner's connected gateway (ticket #409)."""
    dcq = _sample_dcq()
    dcq["control"]["islanding"].update(
        customerIslandMode=mode, contactorClosed=closed, gridOK=grid_ok, microGridOK=True,
    )
    snap = client_mod._snapshot_from_dcq(dcq, _sample_cfg())
    assert snap.grid_status == expected
    assert snap.system_island_state == expected


@pytest.mark.parametrize("field", ["contactorClosed", "gridOK", "microGridOK"])
@pytest.mark.parametrize("value", [None, "true", "false", 0, 1, {}, []])
def test_snapshot_grid_state_requires_boolean_readback(field, value):
    dcq = _sample_dcq()
    dcq["control"]["islanding"][field] = value
    snap = client_mod._snapshot_from_dcq(dcq, _sample_cfg())
    assert snap.grid_status is None
    assert snap.system_island_state is None


@pytest.mark.parametrize("closed,grid_ok,microgrid_ok", [
    (True, False, True), (True, True, False), (False, False, False), (False, True, False),
])
def test_snapshot_grid_state_keeps_unhealthy_readback_unknown(closed, grid_ok, microgrid_ok):
    dcq = _sample_dcq()
    dcq["control"]["islanding"].update(
        contactorClosed=closed, gridOK=grid_ok, microGridOK=microgrid_ok,
    )
    assert client_mod._snapshot_from_dcq(dcq, _sample_cfg()).grid_status is None


@pytest.mark.parametrize("mode", ["BACKUP", "OnGrid", "Normal", "OffGrid", "Backup", "ISLAND_MODE_UNKNOWN", "SystemTransitionToGrid", "SystemTransitionToIsland"])
def test_snapshot_grid_state_does_not_infer_connection_from_mode_or_grid_health(mode):
    dcq = _sample_dcq()
    dcq["control"]["islanding"].pop("contactorClosed")
    dcq["control"]["islanding"]["customerIslandMode"] = mode
    snap = client_mod._snapshot_from_dcq(dcq, _sample_cfg())
    assert snap.grid_status is None
    assert snap.system_island_state is None


@pytest.mark.parametrize("islanding", [None, "BACKUP", [], True, 1])
def test_snapshot_grid_state_malformed_islanding_is_unknown(islanding):
    dcq = _sample_dcq()
    dcq["control"]["islanding"] = islanding
    assert client_mod._snapshot_from_dcq(dcq, _sample_cfg()).grid_status is None


def test_snapshot_site_shutdown_is_not_proof_of_islanding():
    dcq = _sample_dcq()
    dcq["control"]["islanding"] = {}
    dcq["control"]["siteShutdown"] = {"isShutDown": True, "reasons": []}
    snap = client_mod._snapshot_from_dcq(dcq, _sample_cfg())
    assert snap.grid_status is None
    assert snap.system_island_state is None


def test_snapshot_from_dcq_zero_full_pack_energy():
    """SOC must stay None when full-pack energy is missing or zero."""
    dcq = _sample_dcq()
    dcq["control"]["systemStatus"]["nominalFullPackEnergyWh"] = 0
    snap = client_mod._snapshot_from_dcq(dcq, None)
    assert snap.soc is None


def test_snapshot_from_dcq_empty_alerts():
    dcq = _sample_dcq()
    dcq["control"]["alerts"] = {"active": []}
    snap = client_mod._snapshot_from_dcq(dcq, None)
    assert snap.alerts == []


@pytest.mark.asyncio
async def test_fresh_components_read_keeps_paired_leader_recipient_and_signature(monkeypatch):
    from unittest.mock import AsyncMock
    client = object.__new__(client_mod.PowerwallLocalClient)
    client._host = '192.168.1.42'
    client._local_access_enabled = True
    client._din = '1707000-30-L--TEST_LEADER'
    client._transport = SimpleNamespace(post_v1r=AsyncMock(
        return_value=SimpleNamespace(ok=True, inner_bytes=b'reply')))
    requested = []
    def build(din):
        requested.append(din)
        return b'components-envelope'
    monkeypatch.setattr(fleet_stub, 'build_pw3_components_query_envelope', build, raising=False)
    expected = {'components': {'baggr': []}}
    monkeypatch.setattr(client_mod, 'parse_device_controller_response', lambda raw: expected if raw == b'reply' else None)
    assert await client.get_pw3_components() is expected
    assert requested == [client._din]
    client._transport.post_v1r.assert_awaited_once_with(
        b'components-envelope', client._din, offload_signing=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [SimpleNamespace(ok=False, inner_bytes=b'rejected'),
                                     SimpleNamespace(ok=True, inner_bytes=None)])
async def test_components_read_does_not_treat_missing_or_rejected_payload_as_topology(monkeypatch, response):
    from unittest.mock import AsyncMock
    client = object.__new__(client_mod.PowerwallLocalClient)
    client._host = '192.168.1.42'
    client._local_access_enabled = True
    client._din = 'test-leader'
    client._transport = SimpleNamespace(post_v1r=AsyncMock(return_value=response))
    monkeypatch.setattr(fleet_stub, 'build_pw3_components_query_envelope', lambda din: b'query', raising=False)
    assert await client.get_pw3_components() is None


@pytest.mark.asyncio
async def test_components_read_preserves_pairing_rejection(monkeypatch):
    from unittest.mock import AsyncMock
    client = object.__new__(client_mod.PowerwallLocalClient)
    client._host = '192.168.1.42'
    client._local_access_enabled = True
    client._din = 'test-leader'
    client._transport = SimpleNamespace(post_v1r=AsyncMock(side_effect=_PowerwallSignatureError('revoked')))
    monkeypatch.setattr(fleet_stub, 'build_pw3_components_query_envelope', lambda din: b'query', raising=False)
    with pytest.raises(_PowerwallSignatureError):
        await client.get_pw3_components()


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,host', [(False, '192.168.1.42'), (True, '127.0.0.1')])
async def test_components_read_never_connects_when_local_access_is_disabled(enabled, host):
    from unittest.mock import AsyncMock
    client = object.__new__(client_mod.PowerwallLocalClient)
    client._host = host
    client._local_access_enabled = enabled
    client._transport = SimpleNamespace(post_v1r=AsyncMock())
    with pytest.raises(_PowerwallUnreachableError):
        await client.get_pw3_components()
    client._transport.post_v1r.assert_not_awaited()


def _local_telemetry_coordinator(monkeypatch, client):
    decoder = _load_module("real_local_string_decoder", ROOT / "powerwall_local" / "fleet_api_bms.py")
    for name in ("normalize_pw3_components_strings", "normalize_legacy_pvac_strings"):
        monkeypatch.setattr(fleet_stub, name, getattr(decoder, name), raising=False)
    entry_data = {}
    hass = SimpleNamespace(
        data={"power_sync": {"entry": entry_data}},
        async_create_task=lambda coro, name: asyncio.create_task(coro, name=name),
    )
    coord = coordinator_mod.PowerwallLocalCoordinator(
        hass, client, entry=SimpleNamespace(entry_id="entry"),
    )
    entry_data["powerwall_local"] = {"coordinator": coord}
    return coord, entry_data


@pytest.mark.asyncio
async def test_pw3_meter_snapshot_publishes_while_components_wait_then_carries_every_group(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    pending = asyncio.get_running_loop().create_future()
    fetch_started = asyncio.Event()

    async def read_components():
        fetch_started.set()
        return await pending

    client = SimpleNamespace(
        version=client_mod.PowerwallVersion.PW3, host="192.168.1.42", din="leader",
        local_access_enabled=True,
        get_snapshot=AsyncMock(side_effect=lambda: client_mod._snapshot_from_dcq(_sample_dcq(), None)),
        get_pw3_components=AsyncMock(side_effect=read_components),
    )
    dispatch = Mock()
    monkeypatch.setattr(coordinator_mod, "async_dispatcher_send", dispatch)
    coord, entry_data = _local_telemetry_coordinator(monkeypatch, client)
    try:
        first = await coord._async_update_data()
        await fetch_started.wait()
        assert first.v1r_components is None
        assert first.solar_w is not None
        assert (await coord._async_update_data()).solar_w == first.solar_w
        client.get_pw3_components.assert_awaited_once()
        dispatch.assert_not_called()

        signals = [
            {"name": "PCH_PvState_A", "textValue": "PV_Active", "timestamp": 42},
            {"name": "PCH_PvVoltageA", "value": 300, "timestamp": 42},
            {"name": "PCH_PvCurrentA", "value": 4, "timestamp": 42},
        ]
        components = {
            "pch": [{"signals": signals}],
            **{group: [{"signals": [{"name": group, "value": 0}]}]
               for group in ("bms", "hvp", "pws", "baggr")},
        }
        firmware = {"firmwareUpdate": {"isUpdating": False}}
        pending.set_result({"components": components, "pw3Can": firmware})
        await coord._v1r_components_task
        published = entry_data["solar_string_diagnostics"]
        assert published["transport_source"] == "ha_local_tedapi"
        assert published["strings"][0]["power_w"] == 1200
        dispatch.assert_called_once_with(coord.hass, "power_sync_solar_strings_update_entry", published)

        coord.data = await coord._async_update_data()
        assert coord.data.v1r_components == {
            "last_scan": published["last_scan"], "components": components, "pw3_can": firmware,
        }
        api = coord.snapshot_as_api()
        assert api["v1r_components"] == coord.data.v1r_components
        assert api["solar_strings"]["strings"][0]["current_a"] == 4
        # Ticket-21: components refresh on their slow cadence, not every poll.
        assert client.get_pw3_components.await_count == 1
        coord._v1r_components_next_at = 0.0
        await coord._async_update_data()
        await coord._v1r_components_task
        assert client.get_pw3_components.await_count == 2
    finally:
        await coord.async_shutdown()


@pytest.mark.asyncio
async def test_slow_meter_scan_does_not_start_an_extra_request(monkeypatch):
    from unittest.mock import AsyncMock

    snapshot = client_mod._snapshot_from_dcq(_sample_dcq(), None)
    snapshot.observed_monotonic = coordinator_mod.time.monotonic() - 15
    client = SimpleNamespace(
        version=client_mod.PowerwallVersion.PW3, local_access_enabled=True,
        get_snapshot=AsyncMock(return_value=snapshot), get_pw3_components=AsyncMock(),
    )
    coord, _ = _local_telemetry_coordinator(monkeypatch, client)
    try:
        assert await coord._async_update_data() is snapshot
        assert coord._v1r_components_task is None
        client.get_pw3_components.assert_not_awaited()
    finally:
        await coord.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("powerwall_version", ["pw2", "pw3"])
async def test_legacy_dcq_is_reused_when_pw3_components_are_unavailable(monkeypatch, powerwall_version):
    from unittest.mock import AsyncMock

    dcq = _sample_dcq()
    dcq["esCan"] = {"bus": {"PVAC": [{"PVAC_Logging": {
        "PVAC_PVMeasuredVoltage_A": 320,
        "PVAC_PVCurrent_A": 2.5,
    }}]}}
    client = SimpleNamespace(
        version=client_mod.PowerwallVersion(powerwall_version), local_access_enabled=True,
        get_snapshot=AsyncMock(side_effect=lambda: client_mod._snapshot_from_dcq(dcq, None)),
        get_pw3_components=AsyncMock(side_effect=RuntimeError("gateway busy")),
    )
    coord, _ = _local_telemetry_coordinator(monkeypatch, client)
    try:
        await coord._async_update_data()
        if powerwall_version == "pw3":
            await coord._v1r_components_task
            client.get_pw3_components.assert_awaited_once()
        snap = await coord._async_update_data()
        assert snap.v1r_components is None
        assert snap.solar_strings["source"] == "legacy_pvac"
        assert snap.solar_strings["strings"][0]["power_w"] == 800
        # During backoff, the legacy data continues to use the latest DCQ.
        assert client.get_pw3_components.await_count == (powerwall_version == "pw3")
    finally:
        await coord.async_shutdown()


@pytest.mark.asyncio
async def test_normal_signed_scan_latency_still_refreshes_pw3_components(monkeypatch):
    """A 3 s signed DCQ + config read is normal; it must not starve the string
    scan (that left V1R sites falling back to the Fleet relay)."""
    from unittest.mock import AsyncMock, Mock

    assert coordinator_mod.POWERWALL_COMPONENTS_TIMEOUT >= 5
    snapshot = client_mod._snapshot_from_dcq(_sample_dcq(), None)
    snapshot.observed_monotonic = coordinator_mod.time.monotonic() - 3
    client = SimpleNamespace(
        version=client_mod.PowerwallVersion.PW3, local_access_enabled=True,
        get_snapshot=AsyncMock(return_value=snapshot),
        get_pw3_components=AsyncMock(return_value={}),
    )
    monkeypatch.setattr(coordinator_mod, "async_dispatcher_send", Mock())
    coord, _ = _local_telemetry_coordinator(monkeypatch, client)
    try:
        await coord._async_update_data()
        await coord._v1r_components_task
        client.get_pw3_components.assert_awaited_once()
    finally:
        await coord.async_shutdown()


@pytest.mark.asyncio
async def test_pw3_standby_strings_are_a_fresh_local_scan(monkeypatch):
    """PV_Standby (night) is a valid local answer: stamp the scan and report no
    strings once, so the Fleet fallback does not re-read it."""
    from unittest.mock import AsyncMock, Mock

    standby = {"components": {"pch": [{"signals": [
        {"name": "PCH_PvState_A", "textValue": "PV_Standby"},
        {"name": "PCH_PvVoltageA", "value": 14.2},
        {"name": "PCH_PvCurrentA", "value": 0},
    ]}]}}
    client = SimpleNamespace(
        version=client_mod.PowerwallVersion.PW3, local_access_enabled=True,
        get_snapshot=AsyncMock(side_effect=lambda: client_mod._snapshot_from_dcq(_sample_dcq(), None)),
        get_pw3_components=AsyncMock(return_value=standby),
    )
    dispatch = Mock()
    monkeypatch.setattr(coordinator_mod, "async_dispatcher_send", dispatch)
    coord, entry_data = _local_telemetry_coordinator(monkeypatch, client)
    entry_data["solar_string_diagnostics"] = {"available": True, "strings": [1]}
    try:
        await coord._async_update_data()
        await coord._v1r_components_task
        first_scan = entry_data["powerwall_local_solar_scan"]
        published = entry_data["solar_string_diagnostics"]
        assert published["available"] is False
        assert published["strings"] == []
        assert published["transport_source"] == "ha_local_tedapi"
        dispatch.assert_called_once()

        coord._v1r_components_next_at = 0.0
        await coord._async_update_data()
        await coord._v1r_components_task
        assert entry_data["powerwall_local_solar_scan"] >= first_scan
        assert entry_data["solar_string_diagnostics"] is published
        dispatch.assert_called_once()
    finally:
        await coord.async_shutdown()


@pytest.mark.asyncio
async def test_pw2_dcq_without_pvac_stamps_local_scan_and_keeps_readings(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    client = SimpleNamespace(
        version=client_mod.PowerwallVersion.PW2, local_access_enabled=True,
        get_snapshot=AsyncMock(side_effect=lambda: client_mod._snapshot_from_dcq(_sample_dcq(), None)),
        get_pw3_components=AsyncMock(),
    )
    dispatch = Mock()
    monkeypatch.setattr(coordinator_mod, "async_dispatcher_send", dispatch)
    coord, entry_data = _local_telemetry_coordinator(monkeypatch, client)
    previous = {"available": True, "strings": [1]}
    entry_data["solar_string_diagnostics"] = previous
    try:
        await coord._async_update_data()
        assert entry_data["powerwall_local_solar_scan"] is not None
        assert entry_data["solar_string_diagnostics"] is previous
        dispatch.assert_not_called()
        client.get_pw3_components.assert_not_awaited()
    finally:
        await coord.async_shutdown()


def _refused_discharge_snapshot(**changes):
    """Owner site 2026-11-27 20:05: force discharge accepted, battery held."""
    snap = _calibration_snapshot(True, _LINGERING_REQUEST_ALERTS)
    snap.soc = 77.0
    snap.battery_w = -180.0
    snap.grid_w = 2500.0
    snap.load_w = 2320.0
    snap.backup_reserve_percent = 5
    snap.operation_mode = "autonomous"
    for key, value in changes.items():
        setattr(snap, key, value)
    return snap


def _confirm_export_refusal(coord, entry_data, snap):
    import time

    asyncio.run(coord._sync_calibration_alert(snap))
    if calibration_mod.CALIBRATION_EXPORT_REFUSED_SINCE_KEY in entry_data:
        entry_data[calibration_mod.CALIBRATION_EXPORT_REFUSED_SINCE_KEY] = (
            time.monotonic() - calibration_mod.CALIBRATION_TAKEOVER_CONFIRM_SECONDS - 1
        )
    asyncio.run(coord._sync_calibration_alert(snap))


def _export_refusal_coordinator(force_state):
    replans: list[bool] = []
    entry_data: dict = {
        "force_discharge_state": force_state,
        "optimization_coordinator": SimpleNamespace(
            _schedule_settings_reoptimization=lambda: replans.append(True)
        ),
    }
    coord, notifications = _calibration_coordinator(entry_data)
    return coord, entry_data, notifications, replans


def test_refused_force_discharge_latches_export_only_protection():
    coord, entry_data, notifications, replans = _export_refusal_coordinator(
        {"active": True, "source": "optimizer"}
    )

    # One poll only starts the confirmation window.
    asyncio.run(coord._sync_calibration_alert(_refused_discharge_snapshot()))
    assert not entry_data.get("calibration_export_refused")

    _confirm_export_refusal(coord, entry_data, _refused_discharge_snapshot())
    assert entry_data["calibration_export_refused"] is True
    assert replans == [True]
    # Charging still works on this gateway, so the full pause stays off.
    assert not entry_data.get("calibration_suspected")
    assert notifications == []

    # The latch survives PowerSync releasing its refused force discharge.
    entry_data["force_discharge_state"] = {"active": False}
    asyncio.run(coord._sync_calibration_alert(
        _refused_discharge_snapshot(battery_w=2300.0, grid_w=0.0)
    ))
    assert entry_data["calibration_export_refused"] is True


def test_export_refusal_clears_when_calibration_request_clears():
    coord, entry_data, _notifications, replans = _export_refusal_coordinator(
        {"active": True}
    )
    _confirm_export_refusal(coord, entry_data, _refused_discharge_snapshot())
    assert entry_data["calibration_export_refused"] is True
    asyncio.run(coord._sync_calibration_alert(_refused_discharge_snapshot(alerts=[])))
    assert entry_data["calibration_export_refused"] is False
    assert replans == [True, True]


def test_export_refusal_ends_after_drain_and_refill_cycle():
    coord, entry_data, _notifications, _replans = _export_refusal_coordinator(
        {"active": True}
    )
    _confirm_export_refusal(coord, entry_data, _refused_discharge_snapshot())
    entry_data["force_discharge_state"] = {"active": False}
    for soc in (40.0, 15.0, 60.0, 98.5):
        asyncio.run(coord._sync_calibration_alert(
            _refused_discharge_snapshot(soc=soc, battery_w=1000.0, grid_w=0.0)
        ))
    assert entry_data["calibration_export_refused"] is False


def test_refresh_calibration_clears_export_refusal_until_request_clears():
    coord, entry_data, _notifications, _replans = _export_refusal_coordinator(
        {"active": True}
    )
    _confirm_export_refusal(coord, entry_data, _refused_discharge_snapshot())
    calibration_mod.clear_calibration_sources(entry_data)
    assert entry_data["calibration_export_refused"] is False
    # Acknowledged: the lingering request does not re-latch immediately.
    _confirm_export_refusal(coord, entry_data, _refused_discharge_snapshot())
    assert entry_data["calibration_export_refused"] is False


@pytest.mark.parametrize(
    "force_state, changes",
    [
        ({"active": True}, {"battery_w": 2300.0, "grid_w": 0.0}),
        ({"active": True}, {"battery_w": 9000.0, "grid_w": -6700.0}),
        ({"active": True}, {"grid_w": 300.0}),
        ({"active": True}, {"soc": 15.0}),
        ({"active": True}, {"soc": 30.0, "backup_reserve_percent": 25}),
        ({"active": True, "power_w": 500}, {}),
        ({"active": True}, {"grid_status": "SystemIslandedActive"}),
        ({"active": True}, {"alerts": []}),
        ({"active": True}, {"alerts": [{"name": "BatteryCalibration"}]}),
        ({"active": False}, {}),
    ],
    ids=[
        "covering_load", "exporting", "small_import", "low_soc", "at_reserve",
        "small_discharge_target", "islanded", "no_calibration_request",
        "battery_calibration_already_pauses", "no_force_discharge",
    ],
)
def test_force_discharge_is_not_refusal_when_behaviour_is_expected(force_state, changes):
    coord, entry_data, _notifications, replans = _export_refusal_coordinator(force_state)
    _confirm_export_refusal(coord, entry_data, _refused_discharge_snapshot(**changes))
    assert not entry_data.get("calibration_export_refused")
    assert replans == []


def test_calibration_request_flag_tracks_raw_request_for_controlled_calibration():
    """Controlled calibration plans on the raw request, even with no takeover."""
    entry_data: dict = {}
    coord, _notifications = _calibration_coordinator(entry_data)
    request = _calibration_snapshot(False, _LINGERING_REQUEST_ALERTS)
    request.alerts = list(_LINGERING_REQUEST_ALERTS)

    asyncio.run(coord._sync_calibration_alert(request))
    assert entry_data["calibration_request_raised"] is True
    # A request alone never pauses control.
    assert not entry_data.get("calibration_suspected")

    unknown = _calibration_snapshot(False)
    unknown.alerts = None
    asyncio.run(coord._sync_calibration_alert(unknown))
    assert entry_data["calibration_request_raised"] is True

    asyncio.run(coord._sync_calibration_alert(_calibration_snapshot(False)))
    assert entry_data["calibration_request_raised"] is False


@pytest.mark.asyncio
async def test_ticket21_pw3_components_are_read_on_slow_cadence_not_every_poll(monkeypatch):
    """Ticket-21: a 2s meter poll must not add a components read every poll."""
    from unittest.mock import AsyncMock

    now = 1000.0
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now)

    def snapshot():
        snap = client_mod._snapshot_from_dcq(_sample_dcq(), None)
        snap.observed_monotonic = now
        return snap

    client = SimpleNamespace(
        version=client_mod.PowerwallVersion.PW3, local_access_enabled=True,
        get_snapshot=AsyncMock(side_effect=snapshot),
        get_pw3_components=AsyncMock(return_value={"components": {
            "pch": [{"signals": [{"name": "PCH_PvVoltageA", "value": 300}]}],
        }}),
    )
    coord, entry_data = _local_telemetry_coordinator(monkeypatch, client)
    try:
        polls = int(coordinator_mod.POWERWALL_COMPONENTS_INTERVAL // 2)
        for _ in range(polls):
            await coord._async_update_data()
            if coord._v1r_components_task is not None:
                await coord._v1r_components_task
            now += 2.0
        assert client.get_snapshot.await_count == polls
        assert client.get_pw3_components.await_count == 1
        # The local scan stays authoritative between slow refreshes, so the
        # 30s cloud fallback poll does not take over.
        assert coordinator_mod.POWERWALL_LOCAL_STRING_MAX_AGE > coordinator_mod.POWERWALL_COMPONENTS_INTERVAL
        await coord._async_update_data()
        await coord._v1r_components_task
        assert client.get_pw3_components.await_count == 2
    finally:
        await coord.async_shutdown()


def _backoff_coordinator(get_snapshot):
    from unittest.mock import AsyncMock

    client = SimpleNamespace(local_access_enabled=True, get_snapshot=AsyncMock(side_effect=get_snapshot))
    coord = _make_poll_coordinator({})
    coord._client = client
    coord.update_interval = timedelta(seconds=coordinator_mod.POWERWALL_LOCAL_POLL_INTERVAL)
    coord._schedule_v1r_diagnostics_if_due = lambda: None
    return coord


@pytest.mark.parametrize("failure", ["timeout", "unreachable", "incomplete"])
def test_ticket21_meter_poll_backs_off_while_gateway_struggles_then_resets(failure, monkeypatch):
    """Ticket-21: timeouts and incomplete DCQ reads slow the poll; a good read restores 2s."""
    monkeypatch.setattr(coordinator_mod, "POWERWALL_LOCAL_POLL_INTERVAL", 2)
    state = {"bad": True}

    async def get_snapshot():
        if state["bad"] and failure == "timeout":
            raise asyncio.TimeoutError
        if state["bad"] and failure == "unreachable":
            raise _PowerwallUnreachableError("Gateway returned no DeviceControllerQuery data")
        snap = await _FakeLocalClient().get_snapshot()
        if state["bad"]:
            snap.battery_w = None
        return snap

    coord = _backoff_coordinator(get_snapshot)
    if failure == "incomplete":
        # The gateway has already shown it reports every meter.
        state["bad"] = False
        asyncio.run(coord._async_update_data())
        state["bad"] = True
    intervals = []
    for _ in range(5):
        try:
            asyncio.run(coord._async_update_data())
        except Exception:
            pass
        intervals.append(coord.update_interval.total_seconds())
    assert intervals == [4.0, 8.0, 10.0, 10.0, 10.0]

    state["bad"] = False
    asyncio.run(coord._async_update_data())
    assert coord.update_interval == timedelta(seconds=2)


def test_ticket21_backoff_never_rearms_a_stopped_poll():
    async def get_snapshot():
        raise asyncio.TimeoutError

    coord = _backoff_coordinator(get_snapshot)
    coord.update_interval = None
    with pytest.raises(Exception):
        asyncio.run(coord._async_update_data())
    assert coord.update_interval is None


def test_ticket21_site_that_never_reports_every_meter_keeps_normal_poll(monkeypatch):
    monkeypatch.setattr(coordinator_mod, "POWERWALL_LOCAL_POLL_INTERVAL", 2)

    async def get_snapshot():
        snap = await _FakeLocalClient().get_snapshot()
        snap.solar_w = None
        return snap

    coord = _backoff_coordinator(get_snapshot)
    for _ in range(3):
        asyncio.run(coord._async_update_data())
    assert coord.update_interval == timedelta(seconds=2)


def test_ticket21_replaced_client_starts_from_normal_poll(monkeypatch):
    monkeypatch.setattr(coordinator_mod, "POWERWALL_LOCAL_POLL_INTERVAL", 2)

    async def get_snapshot():
        raise asyncio.TimeoutError

    coord = _backoff_coordinator(get_snapshot)
    for _ in range(2):
        with pytest.raises(Exception):
            asyncio.run(coord._async_update_data())
    assert coord.update_interval == timedelta(seconds=8)
    coord._seen_complete_snapshot = True
    coord._v1r_components_task = None
    coord.replace_client(_FakeLocalClient())
    assert coord.update_interval == timedelta(seconds=2)
    assert coord._seen_complete_snapshot is False
