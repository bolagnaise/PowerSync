"""Regression tests for custom external-controller mobile telemetry."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parent.parent
COORDINATOR_PATH = ROOT / "custom_components" / "power_sync" / "coordinator.py"
BATTERY_TELEMETRY_PATH = COORDINATOR_PATH.with_name("battery_telemetry.py")
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
SENSOR_PATH = ROOT / "custom_components" / "power_sync" / "sensor.py"


class _UpdateFailed(Exception):
    pass


class _DataUpdateCoordinator:
    def __init__(self, hass: Any, *_args: Any, **_kwargs: Any) -> None:
        self.hass = hass
        self.data = None


class _EnergyAccumulator:
    def __init__(self, _hass: Any, _store_key: str, _entry_id: str = "") -> None:
        self._last_update = None
        self.updated_with: tuple[Any, ...] | None = None

    async def async_restore(self) -> None:
        self._last_update = datetime(2026, 7, 17, tzinfo=timezone.utc)

    def update(self, *values: Any) -> None:
        self.updated_with = values

    def as_dict(self) -> dict[str, float]:
        return {"pv_today_kwh": 1.25}


def _custom_coordinator_namespace() -> dict[str, Any]:
    source = COORDINATOR_PATH.read_text()
    tree = ast.parse(source)
    normalize_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "normalize_custom_power_kw"
    )
    accumulator_update_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_update_energy_accumulator_with_ev_load"
    )
    class_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "CustomEntityEnergyCoordinator"
    )
    module = ast.Module(
        body=[
            *ast.parse(BATTERY_TELEMETRY_PATH.read_text()).body,
            normalize_node,
            accumulator_update_node,
            class_node,
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    namespace: dict[str, Any] = {
        "Any": Any,
        "HomeAssistant": object,
        "DataUpdateCoordinator": _DataUpdateCoordinator,
        "EnergyAccumulator": _EnergyAccumulator,
        "UpdateFailed": _UpdateFailed,
        "DOMAIN": "power_sync",
        "timedelta": timedelta,
        "UPDATE_INTERVAL_ENERGY": timedelta(seconds=15),
        "math": math,
        "dt_util": SimpleNamespace(
            utcnow=lambda: datetime(2026, 7, 17, 7, 30, tzinfo=timezone.utc)
        ),
        "_get_current_prices": lambda _hass, _entry_id: (0.25, 0.08),
        "_fresh_site_ev_load": lambda *_args, **_kwargs: (0.0, True),
        "_LOGGER": SimpleNamespace(
            debug=lambda *_args, **_kwargs: None,
            warning=lambda *_args, **_kwargs: None,
        ),
    }
    exec(compile(module, str(COORDINATOR_PATH), "exec"), namespace)
    return namespace


def _custom_coordinator_class():
    return _custom_coordinator_namespace()["CustomEntityEnergyCoordinator"]


def _solplanet_coordinator_class():
    namespace = _custom_coordinator_namespace()
    tree = ast.parse(COORDINATOR_PATH.read_text())
    names = {
        "NativeBatteryIntegrationReadinessMixin",
        "DiscoveredEntityEnergyCoordinator",
        "SolplanetTelemetryCoordinator",
    }
    nodes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name in names]
    module = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
    exec(compile(module, str(COORDINATOR_PATH), "exec"), namespace)
    return namespace["SolplanetTelemetryCoordinator"]


@pytest.mark.parametrize("load,expected,estimated", [
    (None, 2.5, True),
    ("1800", 1.8, False),
    ("unavailable", 2.5, True),
])
def test_solplanet_telemetry_load_and_read_only(load, expected, estimated):
    states = {
        "sensor.soc": _state("72", "%"),
        "sensor.battery": _state("-2", "kW"),
        "sensor.grid": _state("500", "W"),
        "sensor.pv": _state("0.004", "MW"),
        "sensor.soh": _state("96", "%"),
    }
    if load is not None:
        states["sensor.load"] = _state(load, "W")
    coordinator = _solplanet_coordinator_class()(
        SimpleNamespace(states=SimpleNamespace(get=states.get)),
        {"battery_level": "sensor.soc", "battery_power": "sensor.battery",
         "grid_power": "sensor.grid", "solar_power": "sensor.pv",
         "load_power": "sensor.load", "battery_soh": "sensor.soh"},
        "entry", profile_id="solplanet_ha",
    )
    data = asyncio.run(coordinator._async_update_data())
    assert data["solar_power"] == 4
    assert data["grid_power"] == 0.5
    assert data["battery_power"] == -2
    assert data["battery_level"] == 72
    assert data["battery_soh"] == 96
    assert data["load_power"] == expected
    assert data["load_power_estimated"] is estimated
    assert data["control_available"] is False
    assert not coordinator.startup_control_ready()
    assert not asyncio.run(coordinator.force_discharge(30, 2000))


def test_solplanet_missing_required_power_is_unavailable():
    states = {
        "sensor.soc": _state("72", "%"),
        "sensor.battery": _state("unavailable", "W"),
        "sensor.grid": _state("500", "W"),
        "sensor.pv": _state("4000", "W"),
    }
    coordinator = _solplanet_coordinator_class()(
        SimpleNamespace(states=SimpleNamespace(get=states.get)),
        {"battery_level": "sensor.soc", "battery_power": "sensor.battery",
         "grid_power": "sensor.grid", "solar_power": "sensor.pv"},
        "entry", profile_id="solplanet_ha",
    )
    with pytest.raises(_UpdateFailed):
        asyncio.run(coordinator._async_update_data())


def _state(value: str, unit: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        state=value,
        attributes={"unit_of_measurement": unit},
        last_reported=datetime(2026, 7, 17, 7, 29, 58, tzinfo=timezone.utc),
    )


def _coordinator(
    states: dict[str, Any],
    *,
    power_multipliers: dict[str, float] | None = None,
):
    coordinator_class = _custom_coordinator_class()
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda entity_id: states.get(entity_id))
    )
    return coordinator_class(
        hass,
        source_entities={
            "battery_level": "sensor.source_soc",
            "battery_power": "sensor.source_battery",
            "grid_power": "sensor.source_grid",
            "solar_power": "sensor.source_solar",
            "load_power": "sensor.source_load",
        },
        entry_id="custom-entry",
        power_multipliers=power_multipliers,
    )


def test_custom_entity_coordinator_normalizes_mobile_energy_data():
    coordinator = _coordinator(
        {
            "sensor.source_soc": _state("62.5", "%"),
            "sensor.source_battery": _state("-2400", "W"),
            "sensor.source_grid": _state("-1.1", "kW"),
            "sensor.source_solar": _state("0.004", "MW"),
            "sensor.source_load": _state("1800", "W"),
        }
    )

    data = asyncio.run(coordinator._async_update_data())

    assert data["battery_level"] == pytest.approx(62.5)
    assert data["battery_power"] == pytest.approx(-2.4)
    assert data["telemetry_observed_at"] == {
        "battery_level": datetime(2026, 7, 17, 7, 29, 58, tzinfo=timezone.utc),
        "battery_power": datetime(2026, 7, 17, 7, 29, 58, tzinfo=timezone.utc),
    }
    assert data["grid_power"] == pytest.approx(-1.1)
    assert data["solar_power"] == pytest.approx(4.0)
    assert data["load_power"] == pytest.approx(1.8)
    assert data["energy_summary"] == {"pv_today_kwh": 1.25}
    assert coordinator._energy_acc.updated_with == pytest.approx(
        (4.0, -1.1, -2.4, 1.8, 0.25, 0.08)
    )


def test_sigenergy_monitoring_multiplier_normalizes_discharge_before_publish():
    """A native negative discharge must become canonical positive discharge."""
    coordinator = _coordinator(
        {
            "sensor.source_soc": _state("15.8", "%"),
            "sensor.source_battery": _state("-905", "W"),
            "sensor.source_grid": _state("712", "W"),
            "sensor.source_solar": _state("0", "W"),
            "sensor.source_load": _state("0", "W"),
        },
        power_multipliers={"battery_power": -1.0},
    )

    data = asyncio.run(coordinator._async_update_data())

    assert data["battery_power"] == pytest.approx(0.905)
    assert coordinator._energy_acc.updated_with[2] == pytest.approx(0.905)


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (2400, "W", 2.4),
        (-2.4, "kW", -2.4),
        (0.004, "MW", 4.0),
        (2400, "", 2.4),
        (2.4, "", 2.4),
        (float("nan"), "kW", None),
        (float("inf"), "W", None),
    ],
)
def test_custom_power_normalization_is_finite_and_unit_aware(
    value: float,
    unit: str,
    expected: float | None,
):
    normalize = _custom_coordinator_namespace()["normalize_custom_power_kw"]

    result = normalize(value, unit)

    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_custom_entity_coordinator_retries_initially_unavailable_source():
    coordinator = _coordinator(
        {
            "sensor.source_soc": _state("62.5", "%"),
            "sensor.source_battery": _state("unavailable", "W"),
            "sensor.source_grid": _state("0", "W"),
            "sensor.source_solar": _state("0", "W"),
            "sensor.source_load": _state("0", "W"),
        }
    )

    with pytest.raises(_UpdateFailed, match="sensor.source_battery"):
        asyncio.run(coordinator._async_update_data())


def test_custom_entity_coordinator_marks_post_success_outage_failed():
    states = {
        "sensor.source_soc": _state("62.5", "%"),
        "sensor.source_battery": _state("-2400", "W"),
        "sensor.source_grid": _state("-1.1", "kW"),
        "sensor.source_solar": _state("4", "kW"),
        "sensor.source_load": _state("1800", "W"),
    }
    coordinator = _coordinator(states)
    coordinator.data = asyncio.run(coordinator._async_update_data())
    states["sensor.source_grid"] = _state("unavailable", "kW")

    with pytest.raises(_UpdateFailed, match="sensor.source_grid"):
        asyncio.run(coordinator._async_update_data())


def test_custom_entity_coordinator_rejects_non_finite_source_value():
    coordinator = _coordinator(
        {
            "sensor.source_soc": _state("62.5", "%"),
            "sensor.source_battery": _state("nan", "W"),
            "sensor.source_grid": _state("0", "W"),
            "sensor.source_solar": _state("0", "W"),
            "sensor.source_load": _state("0", "W"),
        }
    )

    with pytest.raises(_UpdateFailed, match="sensor.source_battery"):
        asyncio.run(coordinator._async_update_data())


def test_custom_mobile_bridge_is_wired_to_sensors_and_calendar_history():
    init_source = INIT_PATH.read_text()
    sensor_source = SENSOR_PATH.read_text()

    assert "CustomEntityEnergyCoordinator(" in init_source
    assert '"custom_energy_coordinator": custom_energy_coordinator' in init_source
    assert '"is_custom_battery": is_custom_battery' in init_source
    assert 'custom_energy_coordinator = domain_data.get("custom_energy_coordinator")' in sensor_source
    assert "elif is_custom_battery:\n        energy_coordinator = custom_energy_coordinator" in sensor_source
    assert "description.key == SENSOR_TYPE_GRID_STATUS" in sensor_source
    assert (
        '("custom_energy_coordinator", "Custom external controller")'
        in init_source
    )
