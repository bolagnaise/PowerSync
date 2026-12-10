"""Per-phase gateway CT readings are exposed read-only for three-phase diagnosis."""

from __future__ import annotations

import ast
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"


def _load_fleet_api_bms():
    spec = importlib.util.spec_from_file_location(
        "phase_readings_fleet_api_bms", ROOT / "powerwall_local" / "fleet_api_bms.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BMS = _load_fleet_api_bms()


def _dcq():
    data = {
        "control": {"meterAggregates": [
            {"location": "SITE", "realPowerW": -14500},
            {"location": "LOAD", "realPowerW": 1200},
        ]},
        "esCan": {"bus": {
            "SYNC": {
                "METER_X_AcMeasurements": {
                    "isMIA": False, "isComplete": True,
                    "METER_X_CTA_InstRealPower": -6100, "METER_X_CTA_InstReactivePower": 40,
                    "METER_X_CTA_I": 25.4, "METER_X_VL1N": 246.1,
                    "METER_X_CTB_InstRealPower": -4200, "METER_X_CTB_InstReactivePower": 30,
                    "METER_X_CTB_I": 17.5, "METER_X_VL2N": 247.3,
                    "METER_X_CTC_InstRealPower": -4200, "METER_X_CTC_InstReactivePower": 20,
                    "METER_X_CTC_I": 17.6, "METER_X_VL3N": 245.9,
                },
                "METER_Y_AcMeasurements": {"isMIA": True},
            },
            "ISLANDER": {"ISLAND_AcMeasurements": {
                "ISLAND_VL1N_Main": 246.0, "ISLAND_FreqL1_Main": 50.01,
                "ISLAND_VL2N_Main": 247.2, "ISLAND_VL3N_Main": 245.8,
                "ISLAND_GridState": "ISLAND_GridState_Grid_Compliant",
            }},
        }},
        "teslaRemoteMeter": {"meters": [{"din": "1234567-00-A--TG000000001ABC", "reading": {"ctReadings": [
            {"voltageV": 246.0, "realPowerW": -6000, "reactivePowerVAR": 10, "currentA": 25.0},
            {"voltageV": None, "realPowerW": None},
        ]}}]},
        "components": {"msa": [{"serialNumber": "TG9876543210MSA1", "signals": [
            {"name": "METER_Z_CTA_InstRealPower", "value": -5900},
            {"name": "METER_Z_CTA_I", "value": 24.0},
            {"name": "METER_Z_VL1G", "value": 245.5},
            {"name": "METER_Z_CTB_InstRealPower", "value": 4100},
        ]}]},
    }
    # phaseDetection lives under esCan, as DEVICE_CONTROLLER_QUERY requests it.
    data["esCan"]["phaseDetection"] = {"inProgress": False, "lastUpdateTimestamp": "2026-11-01T00:00:00Z", "powerwalls": [
        {"din": "1707000-11-J--TG123456789XYZ", "progress": 100, "phase": "PHASE_B"},
        {"din": "1707000-11-J--TG123456789QRS", "progress": 100, "phase": "PHASE_C"},
    ]}
    return data


def test_phase_diagnostics_report_each_gateway_ct_phase():
    readings = BMS.normalize_phase_diagnostics(_dcq())

    assert readings["gateway_meters"] == [{"meter": "meter_x", "phases": {
        "A": {"power_w": -6100, "reactive_var": 40, "current_a": 25.4, "voltage_v": 246.1},
        "B": {"power_w": -4200, "reactive_var": 30, "current_a": 17.5, "voltage_v": 247.3},
        "C": {"power_w": -4200, "reactive_var": 20, "current_a": 17.6, "voltage_v": 245.9},
    }}]
    assert readings["gateway_voltages"]["B"] == {"main_v": 247.2, "load_v": None, "main_hz": None}
    assert readings["meter_aggregates"][0] == {"location": "SITE", "power_w": -14500}
    assert readings["msa_meters"] == [{"serial": "…MSA1", "phases": {
        "A": {"power_w": -5900, "reactive_var": None, "current_a": 24.0, "voltage_v": 245.5},
        "B": {"power_w": 4100, "reactive_var": None, "current_a": None, "voltage_v": None},
    }}]
    assert readings["remote_meters"] == [{"din": "…1ABC", "cts": [
        {"power_w": -6000, "reactive_var": 10, "current_a": 25.0, "voltage_v": 246.0},
    ]}]


def test_phase_diagnostics_mask_powerwall_serials():
    readings = BMS.normalize_phase_diagnostics(_dcq())

    assert readings["powerwall_phases"] == [
        {"din": "…9XYZ", "phase": "PHASE_B", "progress": 100},
        {"din": "…9QRS", "phase": "PHASE_C", "progress": 100},
    ]
    assert "TG123456789" not in repr(readings)
    assert readings["phase_detection_in_progress"] is False


def test_phase_diagnostics_absent_without_phase_data():
    assert BMS.normalize_phase_diagnostics(None) is None
    assert BMS.normalize_phase_diagnostics({"control": {"systemStatus": {}}}) is None
    assert BMS.normalize_phase_diagnostics({"esCan": {"bus": {"SYNC": {
        "METER_X_AcMeasurements": {"isMIA": True, "METER_X_CTA_InstRealPower": 5},
    }}}}) is None


class _CoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.writes = 0

    @property
    def available(self):
        return self.coordinator.last_update_success

    def _handle_coordinator_update(self):
        self.writes += 1


def _sensor_class():
    tree = ast.parse((ROOT / "sensor.py").read_text())
    names = {"_PowerwallLocalSensorBase", "PowerwallPhaseReadingsSensor"}
    nodes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in names]
    namespace = {
        "CoordinatorEntity": _CoordinatorEntity,
        "SensorEntity": type("SensorEntity", (), {}),
        "ConfigEntry": object,
        "Any": Any,
        "datetime": datetime,
        "timedelta": timedelta,
        "DOMAIN": "power_sync",
        "SensorDeviceClass": SimpleNamespace(TIMESTAMP="timestamp"),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "sensor.py"), "exec"), namespace)
    return namespace["PowerwallPhaseReadingsSensor"]


def test_phase_readings_sensor_publishes_only_new_readings():
    runtime: dict[str, Any] = {}
    sensor = _sensor_class()(SimpleNamespace(last_update_success=True), SimpleNamespace(entry_id="entry"))
    sensor.hass = SimpleNamespace(data={"power_sync": {"entry": runtime}})

    assert sensor.available is False
    sensor._handle_coordinator_update()
    assert sensor.writes == 0

    readings = BMS.normalize_phase_diagnostics(_dcq())
    runtime["powerwall_phase_diagnostics"] = {**readings, "observed_at": "2026-12-10T12:00:00+00:00"}
    sensor._handle_coordinator_update()
    sensor._handle_coordinator_update()

    assert sensor.writes == 1
    assert sensor.available is True
    assert sensor.native_value == datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    attrs = sensor.extra_state_attributes
    assert "observed_at" not in attrs
    assert attrs["gateway_meters"][0]["phases"]["C"]["power_w"] == -4200


def test_phase_readings_are_stored_from_the_battery_health_query():
    source = (ROOT / "__init__.py").read_text()
    start = source.index("async def _try_fleet_api_bms_fetch")
    body = source[start:source.index("\n    async def ", start + 10)]
    assert "normalize_phase_diagnostics(data)" in body
    assert 'entry_runtime["powerwall_phase_diagnostics"]' in body
