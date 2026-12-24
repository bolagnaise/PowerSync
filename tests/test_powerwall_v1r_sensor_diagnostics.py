"""Common API failures must remain inspectable without entity registry writes."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"


class _CoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    @property
    def capability_attributes(self):
        return getattr(self.coordinator, "sensor_capabilities", None)

    @property
    def available(self):
        return self.coordinator.last_update_success

    def _handle_coordinator_update(self):
        self.async_write_ha_state()


def _sensor_classes():
    """Execute the real sensor classes without importing the integration."""
    tree = ast.parse((ROOT / "sensor.py").read_text())
    names = {
        "_PowerwallLocalSensorBase", "_PowerwallV1rSensorBase",
        "PowerwallV1rDeviceSensor", "PowerwallV1rFirmwareSensor",
        "PowerwallV1rNetworkSensor", "PowerwallV1rInternetSensor", "PowerwallV1rComponentsSensor",
    }
    nodes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in names]
    namespace = {
        "CoordinatorEntity": _CoordinatorEntity,
        "SensorEntity": type("SensorEntity", (), {}),
        "ConfigEntry": object,
        "Any": Any,
        "datetime": datetime,
        "timedelta": timedelta,
        "SensorDeviceClass": SimpleNamespace(TIMESTAMP="timestamp"),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "sensor.py"), "exec"), namespace)
    return namespace


SENSORS = _sensor_classes()


def _ha_state(sensor):
    # HA Entity.__async_calculate_state always publishes capability_attributes,
    # but reads extra_state_attributes only when available. See core
    # homeassistant/helpers/entity.py (2026.10), also true before this release.
    attrs = dict(sensor.capability_attributes or {})
    if not sensor.available:
        return "unavailable", attrs
    attrs.update(sensor.extra_state_attributes or {})
    return sensor.native_value, attrs


def test_v1r_components_sensor_exposes_snapshot_timestamp_and_component_groups():
    telemetry = {
        "last_scan": "2026-11-21T01:02:03+00:00",
        "components": {"pch": [{"signals": [{"name": "PCH_PvCurrentA", "value": 0}]}]},
        "pw3_can": {"firmwareUpdate": {"isUpdating": False}},
    }
    coordinator = SimpleNamespace(
        data=SimpleNamespace(v1r_components=telemetry), last_update_success=True,
    )
    sensor = SENSORS["PowerwallV1rComponentsSensor"](coordinator, SimpleNamespace(entry_id="entry"))
    state, attrs = _ha_state(sensor)
    assert state == datetime(2026, 11, 21, 1, 2, 3, tzinfo=timezone.utc)
    assert attrs == {key: telemetry[key] for key in ("components", "pw3_can")}
    coordinator.last_update_success = False
    assert _ha_state(sensor) == ("unavailable", {})


def test_v1r_components_sensor_rate_limits_recorder_writes_from_two_second_polls():
    """Ticket 215: a new scan timestamp every 2 s wrote 344k recorder rows."""
    coordinator = SimpleNamespace(data=SimpleNamespace(v1r_components=None), last_update_success=True)
    sensor = SENSORS["PowerwallV1rComponentsSensor"](coordinator, SimpleNamespace(entry_id="entry"))
    written = []
    sensor.async_write_ha_state = lambda: written.append(_ha_state(sensor))
    start = datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc)

    def poll(seconds, value=1.0, success=True):
        coordinator.last_update_success = success
        coordinator.data = SimpleNamespace(v1r_components={
            "last_scan": (start + timedelta(seconds=seconds)).isoformat(),
            "components": {"pch": [{"signals": [{"name": "PCH_PvCurrentA", "value": value}]}]},
        })
        sensor._handle_coordinator_update()

    for seconds in range(0, 180, 2):
        poll(seconds, value=seconds)
    assert [state for state, _ in written] == [start + timedelta(seconds=s) for s in (0, 60, 120)]
    # Between writes HA keeps showing the last published scan and its readings.
    assert _ha_state(sensor) == written[-1]

    poll(182, success=False)
    assert written[-1] == ("unavailable", {})
    poll(184)
    assert written[-1][0] == start + timedelta(seconds=184)
    coordinator.data = SimpleNamespace(v1r_components=None)
    sensor._handle_coordinator_update()
    assert written[-1] == ("unavailable", {})
    # A wall-clock step backwards publishes instead of freezing the sensor.
    poll(184)
    poll(100)
    assert written[-1][0] == start + timedelta(seconds=100)


@pytest.mark.parametrize("sensor_name,key", [
    ("PowerwallV1rDeviceSensor", "system_info"),
    ("PowerwallV1rFirmwareSensor", "system_info"),
    ("PowerwallV1rNetworkSensor", "networking"),
    ("PowerwallV1rInternetSensor", "internet"),
])
@pytest.mark.parametrize("whole_refresh_failure", [False, True])
def test_failed_endpoint_publishes_attempt_and_error_as_unknown(sensor_name, key, whole_refresh_failure):
    diagnostics = {
        "system_info": None, "networking": None, "internet": None,
        "last_attempt_ts": 200.0, "last_success_ts": 100.0,
        "errors": {"diagnostics" if whole_refresh_failure else key: "gateway busy"},
    }
    coord = SimpleNamespace(_v1r_diagnostics=diagnostics, last_update_success=False)
    sensor = SENSORS[sensor_name](coord, SimpleNamespace(entry_id="entry"))

    state, attrs = _ha_state(sensor)

    assert state is None
    assert attrs == {
        "last_attempt_ts": 200.0, "last_success_ts": 100.0, "error": "gateway busy",
    }


@pytest.mark.parametrize("sensor_name", [
    "PowerwallV1rDeviceSensor", "PowerwallV1rFirmwareSensor",
    "PowerwallV1rNetworkSensor", "PowerwallV1rInternetSensor",
])
def test_diagnostic_refreshes_never_change_registry_capabilities(sensor_name):
    """Ticket 267: HA rewrites the entity registry when capabilities change."""
    coord = SimpleNamespace(_v1r_diagnostics={}, last_update_success=True)
    sensor = SENSORS[sensor_name](coord, SimpleNamespace(entry_id="entry"))
    capabilities = [sensor.capability_attributes]
    published = []
    for cycle in range(1, 7):
        at = 300.0 * cycle
        ok = cycle % 3 != 0
        payload = {} if ok else None
        coord._v1r_diagnostics = {
            "system_info": payload, "networking": payload, "internet": payload,
            "last_attempt_ts": at, "last_success_ts": at if ok else at - 300.0,
            "errors": {} if ok else {"diagnostics": f"timeout {cycle}"},
        }
        capabilities.append(sensor.capability_attributes)
        published.append(_ha_state(sensor)[1])

    assert capabilities == [None] * 7
    # The refresh evidence still reaches the state, including failed attempts.
    assert [attrs["last_attempt_ts"] for attrs in published] == [
        300.0 * cycle for cycle in range(1, 7)
    ]
    assert [attrs.get("error") for attrs in published] == [
        None, None, "timeout 3", None, None, "timeout 6",
    ]


def test_diagnostic_recovery_and_partial_failure_do_not_depend_on_dcq():
    coord = SimpleNamespace(last_update_success=False, _v1r_diagnostics={
        "system_info": {"device_type": "Gateway 3", "firmware_version": "test"},
        "networking": None, "internet": None,
        "last_attempt_ts": 200.0, "last_success_ts": 200.0,
        "errors": {"networking": "unsupported field"},
    })
    entry = SimpleNamespace(entry_id="entry")
    device = SENSORS["PowerwallV1rDeviceSensor"](coord, entry)
    network = SENSORS["PowerwallV1rNetworkSensor"](coord, entry)

    assert _ha_state(device) == ("Gateway 3", {
        "last_attempt_ts": 200.0, "last_success_ts": 200.0,
    })
    assert _ha_state(network)[1]["error"] == "unsupported field"
    coord._v1r_diagnostics = {
        "system_info": None, "networking": {"wifi": {"active_route": True}},
        "last_attempt_ts": 500.0, "last_success_ts": 500.0, "errors": {},
    }
    assert _ha_state(network) == ("wifi", {
        "last_attempt_ts": 500.0, "last_success_ts": 500.0,
        "interfaces": {"wifi": {"active_route": True}},
    })
    assert _ha_state(device)[0] is None
    assert "error" not in _ha_state(device)[1]


def test_unattempted_diagnostics_remain_unavailable_without_invented_values():
    coord = SimpleNamespace(_v1r_diagnostics={}, last_update_success=False)
    sensor = SENSORS["PowerwallV1rDeviceSensor"](coord, SimpleNamespace(entry_id="entry"))
    assert _ha_state(sensor) == ("unavailable", {})


def test_failed_endpoint_preserves_inherited_sensor_capabilities():
    coord = SimpleNamespace(
        sensor_capabilities={"inherited_capability": "retained"},
        _v1r_diagnostics={
            "last_attempt_ts": 200.0, "errors": {"system_info": "empty reply"},
        },
    )
    sensor = SENSORS["PowerwallV1rDeviceSensor"](coord, SimpleNamespace(entry_id="entry"))
    assert _ha_state(sensor) == (None, {
        "inherited_capability": "retained", "last_attempt_ts": 200.0,
        "error": "empty reply",
    })
    assert sensor.capability_attributes == {"inherited_capability": "retained"}
